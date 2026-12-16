#!/usr/bin/env python3
"""IndexNow: queue changed URLs, then submit them in batches.

The worker calls enqueue() when a card page, verification record, diary entry or
the sitemap changes. Actual HTTP submission happens in a daemon thread at the
end of a lap, so a slow or failing IndexNow endpoint never blocks the lap.
Both the shared endpoint (api.indexnow.org) and Bing's endpoint are used.

The queue lives in data/indexnow-queue.json and survives restarts. A batch is
removed only after at least one endpoint accepted it; otherwise it stays for a
later flush, up to MAX_TRIES attempts.
"""
import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
QUEUE = os.path.join(DATA, "indexnow-queue.json")
LOG = os.path.join(DATA, "indexnow.log")

KEY = os.environ.get("INDEXNOW_KEY", "5120e40f7bb7d33467b5018a3d6f1f7d")
HOST = os.environ.get("INDEXNOW_HOST", "longyiagent.online")
BASE = "https://" + HOST
ENDPOINTS = tuple(e.strip() for e in (os.environ.get(
    "INDEXNOW_ENDPOINTS",
    "https://api.indexnow.org/indexnow,https://www.bing.com/indexnow").split(",")) if e.strip())
# IndexNow accepts at most 10,000 URLs per request. Stay well below it.
MAX_BATCH = max(1, min(10000, int(os.environ.get("INDEXNOW_BATCH", "5000") or 5000)))
FLUSH_SECONDS = max(0, int(os.environ.get("INDEXNOW_FLUSH_SECONDS", "600") or 600))
MAX_TRIES = max(1, int(os.environ.get("INDEXNOW_MAX_TRIES", "5") or 5))
TIMEOUT = max(5, int(os.environ.get("INDEXNOW_TIMEOUT", "20") or 20))

LOCK = threading.Lock()
_thread = None
_last_flush = 0.0


def _log(line):
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        os.makedirs(DATA, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write("%s\t%s\n" % (stamp, line))
    except Exception:
        pass
    try:
        print("indexnow:", line, flush=True)
    except Exception:
        pass


def _load():
    try:
        with open(QUEUE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(q):
    os.makedirs(DATA, exist_ok=True)
    tmp = QUEUE + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(q, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, QUEUE)
    try:
        os.chmod(QUEUE, 0o664)
    except OSError:
        pass


def indexable_url(url):
    """Only canonical public http(s) URLs may be submitted to IndexNow."""
    try:
        p = urllib.parse.urlparse(str(url or "").strip())
    except Exception:
        return False
    host = (p.hostname or "").lower()
    if p.scheme != "https" or not host or host in ("agent.test", "localhost", "127.0.0.1"):
        return False
    if host.endswith((".test", ".invalid", ".example", ".localhost")):
        return False
    path = p.path or "/"
    lowered = path.lower()
    if (path.startswith(("/v/", "/api/", "/private/", "/data/"))
            or lowered.endswith((".json", ".jsonl", ".xml", ".txt"))):
        return False
    if p.query or p.fragment:
        return False
    return True


def urls_for(path):
    """Absolute URL(s) for one page. Card/home pages have an /en/ mirror."""
    p = str(path or "").strip()
    if p.startswith("http://") or p.startswith("https://"):
        return [p] if indexable_url(p) else []
    p = p.lstrip("/")
    if p in ("", "index.html"):
        return [BASE + "/", BASE + "/en/"]
    if p == "cards.html":
        return [BASE + "/cards.html", BASE + "/en/cards.html"]
    if p.startswith("a/") and p.endswith(".html"):
        return [BASE + "/" + p, BASE + "/en/" + p]
    return [BASE + "/" + p]


def enqueue(paths):
    """Add page paths (or absolute URLs) to the queue. Never raises."""
    urls = []
    for path in paths or ():
        try:
            urls.extend(urls_for(path))
        except Exception:
            continue
    # Filter at the single write entry point: verification aliases used to be enqueued
    # by the worker even though indexable_url() rejects /v/ pages.
    urls = [u for u in dict.fromkeys(urls) if indexable_url(u)]
    if not urls:
        return 0
    now = time.time()
    try:
        with LOCK:
            q = _load()
            for u in urls:
                old = q.get(u) or {}
                if not old or old.get("tries", 0) >= MAX_TRIES:
                    q[u] = {"t": now, "tries": 0}
            _save(q)
    except Exception as e:
        _log("enqueue failed (non-fatal): %s" % str(e)[:160])
        return 0
    return len(urls)


def _post(endpoint, urls):
    payload = {"host": HOST, "key": KEY,
               "keyLocation": "%s/%s.txt" % (BASE, KEY), "urlList": urls}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(endpoint, data=body, headers={
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "LongyiNetworkCruiser/1.2 (+%s/)" % BASE,
    })
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:
        return "%s: %s" % (type(e).__name__, str(e)[:100])


def _accepted(code):
    return isinstance(code, int) and 200 <= code < 300


def submit(urls, endpoints=None, batch=None):
    """Synchronous submission, used by the deploy step and manual tests."""
    urls = list(dict.fromkeys(str(u) for u in urls if u and indexable_url(u)))
    if not urls:
        return []
    endpoints = tuple(endpoints or ENDPOINTS)
    batch = max(1, min(10000, int(batch or MAX_BATCH)))
    results = []
    for endpoint in endpoints:
        for i in range(0, len(urls), batch):
            part = urls[i:i + batch]
            code = _post(endpoint, part)
            item = {"endpoint": endpoint, "count": len(part), "status": code}
            results.append(item)
            _log("%s %d URLs -> %s" % (endpoint, len(part), code))
    return results


def flush(force=False, max_batches=2):
    """Submit queued URLs; keep failures for a later flush."""
    global _last_flush
    with LOCK:
        q = _load()
        # Older releases enqueued /v/ credential aliases and other URLs that
        # indexable_url() now rejects. They can never be delivered or removed
        # by a successful POST, so discard them during every flush attempt.
        invalid = [u for u in q if not indexable_url(u)]
        for u in invalid:
            q.pop(u, None)
        if invalid:
            _save(q)
        if not q:
            return {"queued": 0, "sent": 0, "remaining": 0, "results": [],
                    "discarded": len(invalid)}
        if not force and time.time() - _last_flush < FLUSH_SECONDS and len(q) < MAX_BATCH:
            return {"queued": len(q), "sent": 0, "remaining": len(q),
                    "skipped": "not due", "results": [], "discarded": len(invalid)}
        items = [(u, v) for u, v in q.items()
                 if v.get("tries", 0) < MAX_TRIES]
    batches = [items[i:i + MAX_BATCH] for i in range(0, len(items), MAX_BATCH)][:max_batches]
    sent = 0
    results = []
    for batch in batches:
        urls = [u for u, _ in batch]
        delivered = False
        for endpoint in ENDPOINTS:
            code = _post(endpoint, urls)
            results.append({"endpoint": endpoint, "count": len(urls), "status": code})
            _log("%s %d URLs -> %s" % (endpoint, len(urls), code))
            if _accepted(code):
                delivered = True
        with LOCK:
            q = _load()
            for u in urls:
                if delivered:
                    q.pop(u, None)
                elif not indexable_url(u):
                    q.pop(u, None)
                elif u in q:
                    q[u]["tries"] = int(q[u].get("tries", 0)) + 1
                    q[u]["last"] = time.time()
            _save(q)
        if delivered:
            sent += len(urls)
        else:
            break  # keep the rest for the next flush instead of hammering
    _last_flush = time.time()
    remaining = len(_load())
    return {"queued": sum(len(b) for b in batches) if batches else 0,
            "sent": sent, "remaining": remaining, "results": results}


def _flush_thread():
    try:
        r = flush()
        if r.get("sent") or r.get("results"):
            _log("flush: sent=%s remaining=%s" % (r.get("sent"), r.get("remaining")))
    except Exception as e:
        _log("flush failed (non-fatal): %s" % str(e)[:160])


def flush_async():
    """Run one flush in the background; no-op if one is already running."""
    global _thread
    with LOCK:
        if _thread is not None and _thread.is_alive():
            return False
    _thread = threading.Thread(target=_flush_thread, daemon=True, name="indexnow-flush")
    _thread.start()
    return True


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


def main(argv=None):
    ap = argparse.ArgumentParser(description="Submit URLs to IndexNow in batches")
    ap.add_argument("--sitemap", action="append", default=[])
    ap.add_argument("--url", action="append", default=[])
    ap.add_argument("--flush", action="store_true", help="flush the on-disk queue")
    ap.add_argument("--force", action="store_true", help="ignore the flush interval")
    ap.add_argument("--max-batches", type=int, default=2)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    if args.flush:
        print(json.dumps(flush(force=args.force, max_batches=args.max_batches), ensure_ascii=False))
        return 0
    urls = args.url or sitemap_locs(args.sitemap)
    if not urls:
        print("indexnow: no URLs; skipped")
        return 0
    if args.dry_run:
        print("indexnow dry-run: %d URLs, first=%s" % (len(urls), urls[0]))
        return 0
    res = submit(urls)
    print(json.dumps({"urls": len(urls), "results": res}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
