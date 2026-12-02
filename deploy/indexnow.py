#!/usr/bin/env python3
"""Submit the deployed sitemap URLs to IndexNow.

The key file lives at https://<host>/<key>.txt and must contain exactly the key.
Deploy calls this after a successful smoke test; network/API errors are non-fatal.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

DEFAULT_KEY = "5120e40f7bb7d33467b5018a3d6f1f7d"
DEFAULT_HOST = "longyiagent.online"
ENDPOINT = "https://api.indexnow.org/indexnow"


def sitemap_locs(paths):
    urls = []
    for path in paths:
        try:
            root = ET.parse(path).getroot()
        except (OSError, ET.ParseError):
            continue
        for el in root.iter():
            if el.tag.endswith("loc") and el.text:
                u = el.text.strip()
                if u.startswith("http"):
                    urls.append(u)
    return list(dict.fromkeys(urls))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sitemap", action="append", default=[])
    ap.add_argument("--host", default=os.environ.get("INDEXNOW_HOST", DEFAULT_HOST))
    ap.add_argument("--key", default=os.environ.get("INDEXNOW_KEY", DEFAULT_KEY))
    ap.add_argument("--endpoint", default=os.environ.get("INDEXNOW_ENDPOINT", ENDPOINT))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    paths = args.sitemap or ["sitemap.xml", "sitemap-diary.xml"]
    urls = sitemap_locs(paths)
    if not urls:
        print("indexnow: no sitemap URLs; skipped")
        return 0
    payload = {"host": args.host, "key": args.key,
               "keyLocation": "https://%s/%s.txt" % (args.host, args.key),
               "urlList": urls}
    if args.dry_run:
        print("indexnow dry-run: %d URLs, first=%s" % (len(urls), urls[0]))
        return 0
    data = json.dumps(payload).encode("utf-8")
    for attempt in range(2):
        req = urllib.request.Request(args.endpoint, data=data,
                                     headers={"Content-Type": "application/json; charset=utf-8"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                print("indexnow: %d URLs -> HTTP %s" % (len(urls), r.status))
            return 0
        except urllib.error.HTTPError as e:
            # A brand-new key file can take a moment to propagate; one retry.
            if attempt == 0 and e.code in (403, 429):
                time.sleep(5)
                continue
            print("indexnow: submit failed (non-fatal): %s" % str(e)[:200], file=sys.stderr)
            return 0
        except Exception as e:
            print("indexnow: submit failed (non-fatal): %s" % str(e)[:200], file=sys.stderr)
            return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
