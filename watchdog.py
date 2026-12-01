#!/usr/bin/env python3
"""Watchdog: run by longyi-watchdog.timer every five minutes.

Prints one JSON line (journald picks it up) and exits non-zero when a check
fails, so `systemctl status` shows the failure. If ALERT_WEBHOOK is set, the
same line is POSTed there.
"""
import json, os, sys, urllib.request

import monitor


def notify(text):
    hook = (os.environ.get("ALERT_WEBHOOK") or "").strip()
    if not hook:
        return False
    try:
        req = urllib.request.Request(hook, data=json.dumps({"text": text}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.status < 400
    except Exception as e:
        print("alert webhook failed: %s: %s" % (type(e).__name__, str(e)[:160]), flush=True)
        return False


def main():
    doc = monitor.run()
    print(json.dumps(doc, ensure_ascii=False), flush=True)
    if not doc["ok"]:
        detail = "; ".join("%s: %s" % (k, (doc["checks"][k].get("error") or doc["checks"][k].get("age_s")
                                           or doc["checks"][k].get("status"))) for k in doc["failed"])
        notify("longyi watchdog: %s failed (%s)" % (", ".join(doc["failed"]), detail))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
