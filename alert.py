#!/usr/bin/env python3
"""systemd OnFailure handler: longyi-alert@<unit>.service runs this with the unit name.

Posts to ALERT_WEBHOOK when configured, and always writes the line to the journal.
"""
import json, os, sys, urllib.request


def main():
    unit = sys.argv[1] if len(sys.argv) > 1 else "unknown"
    text = "longyi service failed: " + unit
    print(text, flush=True)
    hook = (os.environ.get("ALERT_WEBHOOK") or "").strip()
    if not hook:
        return 0
    try:
        req = urllib.request.Request(hook, data=json.dumps({"text": text}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=8) as r:
            print("alert posted: HTTP %s" % r.status, flush=True)
    except Exception as e:
        print("alert webhook failed: %s: %s" % (type(e).__name__, str(e)[:160]), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
