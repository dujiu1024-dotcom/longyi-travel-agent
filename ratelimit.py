"""Per-client quotas for the public write endpoints.

In-memory sliding windows, one list of timestamps per (route, client). This is a
single-box service, so a process-local counter is enough; it survives neither a
restart nor a second worker, and both are acceptable for abuse damping.
"""
import threading, time

# route: (requests, window seconds)
RULES = {"verify": (12, 60), "a2a": (60, 60), "cite": (10, 60), "actions": (30, 60),
         "beacon": (120, 60), "authorize": (30, 60), "control": (10, 60),
         # Every page/API request. One IP sent 8,526 hits in 58 seconds and
         # dominated an hour of the traffic chart; 120/min leaves room for a
         # browser session and a polite crawler while cutting that burst.
         "page": (120, 60),
         # Public, unauthenticated and expensive on a miss: every distinct
         # query used to rebuild six whole-table aggregates.
         "encounters": (60, 60)}

_BUCKETS = {}
_LOCK = threading.Lock()
MAX_KEYS = 20000


def allow(route, client, limit=None, window=None):
    """Return (allowed, retry_after_seconds)."""
    lim, win = RULES.get(route, (30, 60))
    if limit is not None:
        lim = limit
    if window is not None:
        win = window
    now = time.time()
    key = (route, client or "?")
    with _LOCK:
        if len(_BUCKETS) > MAX_KEYS:
            for k in [k for k, v in _BUCKETS.items() if not v or now - v[-1] > win]:
                _BUCKETS.pop(k, None)
        bucket = [t for t in _BUCKETS.get(key, []) if now - t < win]
        if len(bucket) >= lim:
            _BUCKETS[key] = bucket
            return False, max(1, int(win - (now - bucket[0])) + 1)
        bucket.append(now)
        _BUCKETS[key] = bucket
        return True, 0


def stats():
    with _LOCK:
        return {"keys": len(_BUCKETS), "rules": {k: {"limit": v[0], "window": v[1]} for k, v in RULES.items()}}
