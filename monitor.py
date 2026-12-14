"""Liveness and freshness checks for the watchdog timer.

Four questions, in order of what a visitor feels first: is the public site
answering, is the roamer still taking laps, is the backup still moving, and is
the host running out of memory.  The same heartbeat is embedded in /healthz so
the check and the page agree.

Two measurements exist because the earlier checks could not see the failure:

    backup_age()        a local `git log` looked fresh even when `git push` had
                        been failing for days; it now compares HEAD with
                        origin/<branch> and reports how far ahead we are.
    db_lock_events()    SQLite waits inside `busy_timeout`, so a lock storm is
                        silent.  This counts the ones that did surface.
"""
import calendar
import json
import os
import re
import subprocess
import time
import urllib.request

import config

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")

WORKER_STALE_SECONDS = int(os.environ.get("WORKER_STALE_SECONDS", "10800"))   # 3h
BACKUP_MAX_AGE_HOURS = float(os.environ.get("BACKUP_MAX_AGE_HOURS", "48"))
BACKUP_REPO = os.environ.get("BACKUP_REPO", "/srv/longyi-backup")

# How many surfaced "database is locked" errors in the window still count as
# normal.  The worker and the web process share one WAL database and a lap
# commits in bursts, so a handful per day is background noise; a sustained run
# means a writer is holding the lock long enough to matter.
DB_LOCKED_WINDOW_HOURS = float(os.environ.get("DB_LOCKED_WINDOW_HOURS", "24"))
DB_LOCKED_MAX = int(os.environ.get("DB_LOCKED_MAX_24H", "10"))
LOCKED_RE = re.compile(r"database (?:table )?is locked", re.I)

# cgroup memory.  Both units set MemoryMax (web 1G, worker 512M); we grade the
# anonymous+cache footprint against that hard limit, because crossing it is
# what triggers the OOM kill.  MemoryHigh is reported alongside for context.
MEM_UNITS = os.environ.get("MEM_UNITS", "longyi-travel-agent longyi-travel-agent-worker")
MEM_WARN_PCT = float(os.environ.get("MEM_WARN_PCT", "90"))
MEM_FAIL_PCT = float(os.environ.get("MEM_FAIL_PCT", "96"))
# Used only for a unit that has no MemoryMax (e.g. a local dev process).
MEM_RSS_WARN_MB = float(os.environ.get("MEM_RSS_WARN_MB", "900"))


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


def _git(repo, *args, timeout=10):
    """Run one git command.  Returns (stdout, error); never raises."""
    try:
        r = subprocess.run(["git", "-C", repo] + list(args), capture_output=True,
                           text=True, timeout=timeout)
    except Exception as e:
        return "", "%s: %s" % (type(e).__name__, str(e)[:160])
    if r.returncode != 0:
        return "", (r.stderr or r.stdout or "").strip()[:160]
    return r.stdout.strip(), ""


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def backup_age():
    """When the backup last reached the remote, not just the local checkout.

    `git log` only proves a commit exists locally: if `git push` fails, the
    local tip keeps advancing and every "last backup" reading stays fresh while
    the remote copy is days old.  Compare HEAD with origin/<branch> instead,
    and report the remote tip age as the freshness number.
    """
    repo = BACKUP_REPO
    out = {"repo": repo, "present": os.path.isdir(os.path.join(repo, ".git")),
           "ok": False, "age_h": None, "remote_age_h": None,
           "max_age_h": BACKUP_MAX_AGE_HOURS, "pushed": False,
           "ahead": None, "behind": None}
    if not out["present"]:
        out["error"] = "backup checkout not present"
        return out
    branch, err = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    branch = branch or "main"
    out["branch"] = branch
    if err:
        out["error"] = err
        return out
    head, err = _git(repo, "rev-parse", "--short", "HEAD")
    if err:
        out["error"] = err
        return out
    out["local_commit"] = head
    head_ts, err = _git(repo, "log", "-1", "--format=%ct", "HEAD")
    if err or not head_ts.isdigit():
        out["error"] = err or "unreadable HEAD timestamp"
        return out
    out["local_commit_at"] = _iso(int(head_ts))
    out["age_h"] = round((time.time() - int(head_ts)) / 3600, 1)
    remote_ref = "origin/%s" % branch
    out["remote_ref"] = remote_ref
    remote_ts, err = _git(repo, "log", "-1", "--format=%ct", remote_ref)
    if err or not remote_ts.isdigit():
        out["error"] = "remote ref %s missing or unreadable: %s" % (remote_ref, err or "?")
        return out
    out["remote_commit_at"] = _iso(int(remote_ts))
    out["remote_age_h"] = round((time.time() - int(remote_ts)) / 3600, 1)
    counts, err = _git(repo, "rev-list", "--left-right", "--count", "%s...HEAD" % remote_ref)
    parts = counts.split()
    if err or len(parts) != 2 or not all(p.isdigit() for p in parts):
        out["error"] = err or "unreadable rev-list: %r" % counts
        return out
    out["behind"], out["ahead"] = int(parts[0]), int(parts[1])
    out["pushed"] = out["ahead"] == 0
    out["ok"] = out["pushed"] and out["remote_age_h"] <= BACKUP_MAX_AGE_HOURS
    if not out["pushed"]:
        out["error"] = "%d commit(s) ahead of %s (push failing)" % (out["ahead"], remote_ref)
    elif not out["ok"]:
        out["error"] = "remote tip is %.1fh old (> %.0fh)" % (out["remote_age_h"], BACKUP_MAX_AGE_HOURS)
    return out


def _worker_error_files(path=None):
    if path:
        return [path] if os.path.exists(path) else []
    # exchange.log_worker_error rotates to .1, so a storm that filled the
    # current file still shows its tail.
    return [p for p in (os.path.join(DATA, "worker-errors.log"),
                        os.path.join(DATA, "worker-errors.log.1")) if os.path.exists(p)]


def db_lock_events(window_hours=None, path=None):
    """"database is locked" errors the worker actually surfaced in the window.

    db.connect() sets busy_timeout=20000, so SQLite retries internally and most
    contention never raises.  This is therefore a floor, not a total: it counts
    the waits long enough to become OperationalError.  Counting the silent ones
    needs a counter inside db.py (owned elsewhere); until then, a journal scan
    in deploy/probe.sh covers the web process, which never writes this file.
    """
    window = float(DB_LOCKED_WINDOW_HOURS if window_hours is None else window_hours)
    cutoff = time.time() - window * 3600
    files = _worker_error_files(path)
    events = []
    for fp in files:
        try:
            with open(fp, encoding="utf-8") as f:
                lines = f.readlines()[-5000:]
        except OSError:
            continue
        for line in lines:
            try:
                rec = json.loads(line)
                ts = calendar.timegm(time.strptime(str(rec.get("t") or ""), "%Y-%m-%dT%H:%M:%SZ"))
            except (TypeError, ValueError):
                continue
            if ts < cutoff:
                continue
            text = "%s %s" % (rec.get("error") or "", rec.get("message") or "")
            if not LOCKED_RE.search(text):
                continue
            events.append({"t": rec.get("t"), "kind": rec.get("kind"),
                           "signature": rec.get("signature"), "where": rec.get("where"),
                           "message": str(rec.get("message") or "")[:160]})
    events.sort(key=lambda e: str(e.get("t") or ""))
    return {"window_h": window, "count": len(events), "max": DB_LOCKED_MAX,
            "ok": len(events) <= DB_LOCKED_MAX, "events": events[-10:],
            "sources": files,
            "note": "only errors that exceeded busy_timeout=20000ms are counted"}


def _bytes(value):
    """Parse a systemd/cgroup byte count; None for infinity / empty / unset."""
    v = str(value or "").strip()
    if not v or v.lower() in ("infinity", "max", "[not set]", "n/a"):
        return None
    try:
        n = int(v)
    except ValueError:
        return None
    return n if n >= 0 else None


def _rss_bytes(pid):
    try:
        with open("/proc/%s/status" % int(pid), encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except (OSError, TypeError, ValueError):
        return None
    return None


def memory_usage(units=None, warn_pct=None, fail_pct=None):
    """cgroup MemoryCurrent / MemoryMax per unit, plus the main process RSS.

    A unit without systemd (or a container without cgroup v2) reports
    state="unknown" and is not counted as a failure.
    """
    warn = MEM_WARN_PCT if warn_pct is None else warn_pct
    fail = MEM_FAIL_PCT if fail_pct is None else fail_pct
    names = [u for u in str(MEM_UNITS if units is None else units).split() if u]
    rows = []
    for unit in names:
        row = {"unit": unit, "current": None, "max": None, "high": None, "rss": None,
               "pct": None, "state": "unknown"}
        try:
            proc = subprocess.run(
                ["systemctl", "show", "--no-pager", "-p",
                 "MemoryCurrent,MemoryMax,MemoryHigh,MainPID,ActiveState", unit],
                capture_output=True, text=True, timeout=8)
            props = {}
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    if "=" in line:
                        k, v = line.split("=", 1)
                        props[k.strip()] = v.strip()
        except Exception:
            props = {}
        row["active"] = props.get("ActiveState") or "unknown"
        row["current"] = _bytes(props.get("MemoryCurrent"))
        row["max"] = _bytes(props.get("MemoryMax"))
        row["high"] = _bytes(props.get("MemoryHigh"))
        row["rss"] = _rss_bytes(props.get("MainPID"))
        if row["current"] is not None and row["max"]:
            row["pct"] = round(100.0 * row["current"] / row["max"], 1)
            row["state"] = "fail" if row["pct"] >= fail else ("warn" if row["pct"] >= warn else "ok")
        elif row["rss"] is not None:
            # No cgroup limit: grade the process RSS against an absolute ceiling.
            row["state"] = "warn" if row["rss"] > MEM_RSS_WARN_MB * 1024 * 1024 else "ok"
        rows.append(row)
    known = [r for r in rows if r["state"] != "unknown"]
    return {"units": rows, "known": len(known),
            "over": sum(1 for r in known if r["state"] != "ok"),
            "ok": bool(known) and all(r["state"] == "ok" for r in known),
            "warn_pct": warn, "fail_pct": fail}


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
    backup = backup_age()
    memory = memory_usage()
    locked = db_lock_events()
    checks = {"web": web, "worker": worker, "backup": backup,
              "memory": {"ok": memory["ok"] or not memory["known"],
                         "units": memory["units"]},
              "db_locked": {"ok": locked["ok"], "count": locked["count"],
                            "window_h": locked["window_h"]}}
    failed = [k for k, v in checks.items() if not v.get("ok")]
    return {"ts": _iso(time.time()), "ok": not failed,
            "checks": checks, "failed": failed}
