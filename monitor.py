"""Liveness and freshness checks for the watchdog timer.

Three questions, in order of what a visitor feels first: is the public site
answering, is the roamer still taking laps, and is the backup still moving.
The same heartbeat is embedded in /healthz so the check and the page agree.
"""
import calendar, json, os, subprocess, time, urllib.request

import config

WORKER_STALE_SECONDS = int(os.environ.get("WORKER_STALE_SECONDS", "10800"))   # 3h
BACKUP_MAX_AGE_HOURS = float(os.environ.get("BACKUP_MAX_AGE_HOURS", "48"))
BACKUP_REPO = os.environ.get("BACKUP_REPO", "/srv/longyi-backup")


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


def backup_age():
    try:
        out = subprocess.run(["git", "-C", BACKUP_REPO, "log", "-1", "--format=%ct"],
                             capture_output=True, text=True, timeout=10)
        if out.returncode != 0 or not out.stdout.strip():
            return {"repo": BACKUP_REPO, "age_h": None, "ok": False, "error": out.stderr.strip()[:160]}
        ts = int(out.stdout.strip())
        age_h = round((time.time() - ts) / 3600, 1)
        return {"repo": BACKUP_REPO, "last_commit": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
                "age_h": age_h, "ok": age_h <= BACKUP_MAX_AGE_HOURS}
    except Exception as e:
        return {"repo": BACKUP_REPO, "age_h": None, "ok": False,
                "error": "%s: %s" % (type(e).__name__, str(e)[:160])}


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
    checks = {"web": web, "worker": worker, "backup": backup}
    failed = [k for k, v in checks.items() if not v.get("ok")]
    return {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "ok": not failed,
            "checks": checks, "failed": failed}
