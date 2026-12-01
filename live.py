"""Hot updates: push what the agent is doing, the moment it happens, to the site's live feed (/api/live).
Events are queued and sent in small batches every ~2s by a background thread, so the crawl never waits on the network."""
import json, os, threading, time, queue, urllib.request, atexit
import config, db
URL = config.LIVE_URL
_q = queue.Queue(); _lq = queue.Queue(); _stop = threading.Event()
def _local(kind, data):
    _lq.put((time.time(), kind, data))
def _local_loop():
    """Background writer: retries while the crawl holds a write lock, so no event is dropped."""
    while not (_stop.is_set() and _lq.empty()):
        try: t, kind, data = _lq.get(timeout=1)
        except queue.Empty: continue
        for _ in range(180):
            con = None
            try:
                con = db.connect()
                con.execute("INSERT INTO events(t,type,doc) VALUES (?,?,?)",
                            (t, kind, json.dumps(data, ensure_ascii=False)))
                con.commit(); break
            except Exception as e:
                msg = str(e).lower()
                if "locked" in msg or "busy" in msg:
                    time.sleep(1); continue
                print("live local write failed:", str(e)[:100], flush=True); break
            finally:
                if con is not None:
                    try: con.close()
                    except Exception: pass
def _auth():
    if os.environ.get("DRAIN_OIDC"): return {"Authorization": "Bearer " + os.environ["DRAIN_OIDC"]}
    if os.environ.get("DRAIN_KEY"): return {"x-drain-key": os.environ["DRAIN_KEY"]}
    return None
def emit(kind, **data):
    if URL:
        _q.put({"t": int(time.time() * 1000), "type": kind, **data})
    else:
        _local(kind, data)
def _send(batch):
    if not URL: return
    try:
        r = urllib.request.Request(URL, data=json.dumps({"events": batch}).encode(), method="POST",
                                   headers={"Content-Type": "application/json", "User-Agent": "LongyiNetworkCruiser/1.2", **_auth()})
        urllib.request.urlopen(r, timeout=10).read()
    except Exception as e: print("live push failed:", str(e)[:100], flush=True)
def _loop():
    while not (_stop.is_set() and _q.empty()):
        batch = []
        try: batch.append(_q.get(timeout=2))
        except queue.Empty: continue
        time.sleep(1.5)
        while not _q.empty() and len(batch) < 100: batch.append(_q.get_nowait())
        _send(batch)
_t = threading.Thread(target=_loop, daemon=True); _t.start()
_lt = threading.Thread(target=_local_loop, daemon=True); _lt.start()
@atexit.register
def flush():
    _stop.set(); _t.join(timeout=15); _lt.join(timeout=30)
