"""Liveness and freshness checks for the watchdog timer.

Three questions, in order of what a visitor feels first: is the public site
answering, is the roamer still taking laps, and is the backup still moving.
The same heartbeat is embedded in /healthz so the check and the page agree.

Acceptance metrics live here too (locks, memory, backup push, hello reply rate)
so the watchdog and `selfcheck.py` share one definition rather than drifting;
`deploy/probe.sh` reads the same numbers independently, and its `--preflight`
mode checks the inputs those readings depend on.  Thresholds are in DEPLOY.md.
"""
import calendar, json, os, subprocess, time, urllib.request

import config

WORKER_STALE_SECONDS = int(os.environ.get("WORKER_STALE_SECONDS", "10800"))   # 3h
BACKUP_MAX_AGE_HOURS = float(os.environ.get("BACKUP_MAX_AGE_HOURS", "48"))
BACKUP_REPO = os.environ.get("BACKUP_REPO", "/srv/longyi-backup")
BACKUP_STATUS_FILE = os.environ.get(
    "BACKUP_STATUS_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "backup-status.json"))

# --- acceptance metrics -----------------------------------------------------
LOCK_WINDOW_HOURS = float(os.environ.get("LOCK_WINDOW_HOURS", "2") or 2)
LOCK_MAX = int(os.environ.get("LOCK_MAX", "20") or 20)
WEB_SERVICE = os.environ.get("WEB_SERVICE", "longyi-travel-agent")
WORKER_SERVICE = os.environ.get("WORKER_SERVICE", "longyi-travel-agent-worker")
MEMORY_LIMIT_BYTES = {
    WEB_SERVICE: int(os.environ.get("WEB_MEMORY_LIMIT_BYTES", str(1024 ** 3)) or 1024 ** 3),
    WORKER_SERVICE: int(os.environ.get("WORKER_MEMORY_LIMIT_BYTES", str(512 * 1024 ** 2))
                        or 512 * 1024 ** 2),
}
MEMORY_FAIL_RATIO = float(os.environ.get("MEMORY_FAIL_RATIO", "0.9") or 0.9)
WORKER_ERRORS = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "data", "worker-errors.log")

LOCK_DEFINITION = (
    "lower bound: db.py opens with timeout=30 and PRAGMA busy_timeout=20000, so a "
    "writer that wins the lock within 20s never raises and is invisible here; only "
    "waits that outlast the busy timeout are counted")
MEMORY_DEFINITION = (
    "systemctl MemoryCurrent is the cgroup v2 accounting for the unit; MemoryMax is "
    "the enforced cap (1G web / 512M worker), so the ratio is heap+anon+rss, not the "
    "Python heap alone")
BACKUP_DEFINITION = (
    "judged from the remote side: commits the upstream has not taken (ahead) fail, "
    "whatever the local git log says")
HELLO_DEFINITION = (
    "report only: hello reply rate and needs_skill ratio come from /api/trust.json; "
    "they describe outreach quality, not availability, so they never fail a check")


def heartbeat(con):
    """Last completed lap and how long ago it was."""
    last, last_ts = None, 0.0
    for (d,) in con.execute("SELECT doc FROM laps"):
        try:
            l = json.loads(d)
        except Exception:
            continue
        t = str(l.get("t") or "")
        if t > (last or ""):
            try:
                last_ts = calendar.timegm(time.strptime(t, "%Y-%m-%dT%H:%M:%SZ"))
            except Exception:
                continue
            last = t
    age = int(time.time() - last_ts) if last else None
    return {"last_lap": last, "age_s": age, "stale": age is None or age > WORKER_STALE_SECONDS,
            "stale_after_s": WORKER_STALE_SECONDS}


def _get(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": "LongyiWatchdog/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(65536).decode("utf-8", "replace"), ""
    except Exception as e:
        return None, "", "%s: %s" % (type(e).__name__, str(e)[:160])


def _run(argv, timeout=15):
    """Run a read-only command; never raise, so one missing tool cannot hide others."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, (p.stderr or "").strip()
    except Exception as e:
        return 127, "", "%s: %s" % (type(e).__name__, str(e)[:120])


def _git_argv(repo, *args):
    """Read a root-owned backup checkout as an unprivileged service user.

    safe.directory is scoped to this one repository; it does not disable Git's
    ownership check globally for every repository the process may touch.
    """
    return ["git", "-c", "safe.directory=" + repo, "-C", repo] + list(args)


def _backup_status():
    """Read the non-secret status written by the root backup service."""
    try:
        with open(BACKUP_STATUS_FILE, encoding="utf-8") as f:
            doc = json.load(f)
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError):
        return None


def _successful_backup_status():
    """Only the latest run may vouch for a pushed head.

    backup.sh resets PUSHED_HEAD on every invocation and retains the previous
    hash in the JSON; a nonzero latest exit code therefore invalidates it.
    """
    doc = _backup_status()
    if not doc or doc.get("last_exit_code") != 0:
        return None
    if doc.get("last_success_at") != doc.get("last_attempt_at"):
        return None
    head = str(doc.get("last_push_head") or "")
    pushed_at = str(doc.get("last_push_success_at") or "")
    if len(head) != 40 or not all(c in "0123456789abcdef" for c in head.lower()):
        return None
    if not pushed_at:
        return None
    return doc


def _backup_age_from_status(doc):
    try:
        ts = calendar.timegm(time.strptime(doc["last_success_at"], "%Y-%m-%dT%H:%M:%SZ"))
    except (KeyError, TypeError, ValueError):
        return None
    age_h = round((time.time() - ts) / 3600, 1)
    return {"repo": BACKUP_REPO, "last_commit": doc["last_success_at"],
            "age_h": age_h, "ok": age_h <= BACKUP_MAX_AGE_HOURS,
            "source": "backup-status.json"}


def backup_age():
    err = ""
    try:
        out = subprocess.run(_git_argv(BACKUP_REPO, "log", "-1", "--format=%ct"),
                             capture_output=True, text=True, timeout=10)
        if out.returncode == 0 and out.stdout.strip():
            ts = int(out.stdout.strip())
            age_h = round((time.time() - ts) / 3600, 1)
            return {"repo": BACKUP_REPO, "last_commit": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
                    "age_h": age_h, "ok": age_h <= BACKUP_MAX_AGE_HOURS}
        err = out.stderr.strip()[:160]
    except Exception as e:
        err = "%s: %s" % (type(e).__name__, str(e)[:160])
    status = _successful_backup_status()
    if status:
        age = _backup_age_from_status(status)
        if age is not None:
            return age
    return {"repo": BACKUP_REPO, "age_h": None, "ok": False, "error": err or "no backup status"}


def _count_worker_log(path, cutoff):
    """`database is locked` records the worker logged itself, inside the window."""
    total = 0
    for name in (path, path + ".1"):
        try:
            with open(name, encoding="utf-8") as f:
                lines = f.readlines()[-20000:]
        except OSError:
            continue
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if str(rec.get("t") or "") < cutoff:
                continue
            text = ("%s %s" % (rec.get("message") or "", rec.get("error") or "")).lower()
            if "database is locked" in text:
                total += 1
    return total


def db_lock_counts(hours=None, path=None, runner=None):
    """`database is locked` counts from the worker log and from journald.

    Both numbers are lower bounds, because a wait shorter than the 20s busy
    timeout is served silently and leaves no trace (see LOCK_DEFINITION).
    """
    hours = LOCK_WINDOW_HOURS if hours is None else hours
    path = path or WORKER_ERRORS
    runner = runner or _run
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - hours * 3600))

    worker_count = _count_worker_log(path, cutoff)
    by_unit, journal_error, journal_available = {}, "", False
    for unit in (WEB_SERVICE, WORKER_SERVICE):
        rc, out, err = runner(["journalctl", "--no-pager", "-q", "-o", "cat",
                               "--since", "-%dmin" % int(hours * 60), "-u", unit])
        if rc != 0:
            journal_error = err or ("journalctl exit %d" % rc)
            continue
        journal_available = True
        by_unit[unit] = sum(1 for line in out.splitlines() if "database is locked" in line.lower())
    journal_count = sum(by_unit.values())
    return {
        "window_h": hours,
        "since": cutoff,
        "limit": LOCK_MAX,
        "lower_bound": True,
        "worker_log": {"source": path, "count": worker_count, "ok": worker_count <= LOCK_MAX},
        "journal": {"source": "journalctl -u %s -u %s" % (WEB_SERVICE, WORKER_SERVICE),
                    "available": journal_available, "count": journal_count,
                    "by_unit": by_unit, "error": journal_error,
                    "ok": journal_count <= LOCK_MAX},
        "count": max(worker_count, journal_count),
        "ok": worker_count <= LOCK_MAX and journal_count <= LOCK_MAX,
        "definition": LOCK_DEFINITION,
    }


def memory(units=None, limits=None, runner=None):
    """Current cgroup memory of the web and worker units against their caps."""
    runner = runner or _run
    limits = limits or MEMORY_LIMIT_BYTES
    rows = {}
    for unit in (units or (WEB_SERVICE, WORKER_SERVICE)):
        rc, out, err = runner(["systemctl", "show", "-p", "MemoryCurrent",
                               "-p", "MemoryMax", unit])
        cur = cap = None
        for line in out.splitlines():
            key, _, value = line.partition("=")
            value = value.strip()
            if key == "MemoryCurrent" and value.isdigit():
                cur = int(value)
            elif key == "MemoryMax" and value.isdigit():
                cap = int(value)
        if rc != 0 or cur is None:
            rows[unit] = {"unit": unit, "available": False,
                          "error": (err or "no MemoryCurrent from systemctl")[:120]}
            continue
        limit = limits.get(unit)
        effective = cap or limit
        ratio = round(cur / effective, 3) if effective else None
        rows[unit] = {"unit": unit, "available": True, "current_bytes": cur,
                      "max_bytes": effective, "limit_bytes": limit, "ratio": ratio,
                      "ok": ratio is not None and ratio <= MEMORY_FAIL_RATIO}
    seen = [r for r in rows.values() if r.get("available")]
    return {"units": rows, "fail_ratio": MEMORY_FAIL_RATIO,
            "ok": all(r.get("ok") for r in seen) if seen else None,
            "available": bool(seen), "definition": MEMORY_DEFINITION}


def backup_push(repo=None, runner=None):
    """Did the last backup actually reach the remote? ahead>0 is a failure."""
    repo = repo or BACKUP_REPO
    runner = runner or _run
    def git(*args):
        return runner(_git_argv(repo, *args))
    rc, head, err = git("rev-parse", "HEAD")
    head = head.strip()
    status = _successful_backup_status() if repo == BACKUP_REPO else None
    if rc != 0 or not head:
        if status:
            status_head = status["last_push_head"]
            return {"repo": repo, "ok": True, "ahead": 0, "head": status_head,
                    "remote_checked": False, "source": "backup-status.json",
                    "definition": BACKUP_DEFINITION,
                    "error": ("git refs unreadable; using latest successful root backup status: "
                              + (err or "")[:100])}
        return {"repo": repo, "ok": False, "ahead": None, "definition": BACKUP_DEFINITION,
                "error": (err or "not a git checkout")[:160]}
    _rc, branch, _e = git("rev-parse", "--abbrev-ref", "HEAD")
    branch = branch.strip() or "HEAD"
    _rc, upstream, _e = git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    upstream = upstream.strip()
    rc, out, _e = git("rev-list", "--count", "@{u}..HEAD")
    if rc != 0 or not out.strip().isdigit():
        # No upstream configured: compare against every remote-tracking ref instead
        # of silently reporting a clean tree.
        rc, out, _e = git("rev-list", "--count", "HEAD", "--not", "--remotes")
    ahead = int(out.strip()) if rc == 0 and out.strip().isdigit() else None
    if ahead is None and status and head == status["last_push_head"]:
        # The commit itself is readable, but root-only refs prevent rev-list
        # from comparing upstream. The latest successful push attests this SHA.
        ahead = 0
    remote_head, remote_checked = None, False
    if upstream:
        rc, out, _e = git("ls-remote", "--heads", "origin", "refs/heads/" + upstream.split("/", 1)[-1])
        if rc == 0 and out.strip():
            remote_head, remote_checked = out.split()[0], True
    ok = ahead == 0 and (not remote_checked or remote_head == head)
    return {"repo": repo, "branch": branch, "upstream": upstream,
            "head": head, "ahead": ahead, "remote_head": remote_head,
            "remote_checked": remote_checked, "ok": ok,
            "definition": BACKUP_DEFINITION}


def hello_rates(base=None, fetcher=None):
    """Hello reply rate and needs_skill ratio; reported, never alerted on."""
    base = (base or config.public_base() or "").rstrip("/")
    if not base:
        return {"ok": True, "report_only": True, "available": False,
                "error": "no public base url", "definition": HELLO_DEFINITION}
    url = base + "/api/trust.json"
    status, body, err = (fetcher or _get)(url)
    if not status or status >= 400 or not body:
        return {"ok": True, "report_only": True, "available": False, "url": url,
                "error": err or ("http %s" % status), "definition": HELLO_DEFINITION}
    try:
        doc = json.loads(body)
    except ValueError as e:
        return {"ok": True, "report_only": True, "available": False, "url": url,
                "error": "bad trust.json: %s" % str(e)[:100], "definition": HELLO_DEFINITION}
    hello = doc.get("hello") or {}
    skill = doc.get("needs_skill") or {}
    checks = doc.get("checks") or {}
    return {"ok": True, "report_only": True, "available": True, "url": url,
            "reply_rate": hello.get("reply_rate"), "hello_sent": hello.get("sent"),
            "hello_ok": hello.get("ok"), "window_days": hello.get("window_days"),
            "needs_skill_ratio": skill.get("ratio"), "needs_skill_count": skill.get("count"),
            "attempts": skill.get("attempts"),
            "targets": {k: checks.get(k) for k in ("reply", "needs_skill")},
            "definition": HELLO_DEFINITION}


def run():
    url = config.public_base().rstrip("/") + "/healthz"
    status, body, err = _get(url)
    web = {"url": url, "status": status, "ok": bool(status and status < 400), "error": err}
    worker = {"ok": False, "last_lap": None, "age_s": None, "error": "web not reachable"}
    if web["ok"]:
        try:
            hb = json.loads(body).get("worker") or {}
            worker = {"ok": bool(hb) and not hb.get("stale"), "last_lap": hb.get("last_lap"),
                      "age_s": hb.get("age_s"), "stale_after_s": hb.get("stale_after_s")}
        except Exception as e:
            worker = {"ok": False, "error": "bad healthz: " + str(e)[:120]}
    age, push = backup_age(), backup_push()
    # Both halves must hold: a fresh local commit that never left the host is not
    # a backup, and a pushed commit from three days ago is not a fresh one.
    backup = dict(age)
    backup["push"] = push
    backup["ok"] = bool(age.get("ok")) and bool(push.get("ok"))
    locks, mem = db_lock_counts(), memory()
    hello = hello_rates()
    checks = {"web": web, "worker": worker, "backup": backup,
              "db_locks": locks, "memory": mem, "hello": hello}
    # hello is report-only; a missing MemoryCurrent (no cgroup/systemctl) is not a
    # verdict either, so only an explicit False from an available source fails.
    failed = [k for k, v in checks.items() if v.get("ok") is False]
    return {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "ok": not failed,
            "checks": checks, "failed": failed}
