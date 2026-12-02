"""Small in-process job queue for work that must not block an HTTP request.

Today this is only used by A2A verification: an inbound message asking to
verify a URL used to run card discovery + the whole probe matrix inside the
request thread (up to ~53s).  It is now accepted immediately and processed by
one background worker with its own SQLite connection.
"""
import os
import queue
import threading
import time

import db
import verification

_QUEUE = None
_LOCK = threading.Lock()
_INFLIGHT = set()
_STARTED = False


def _maxsize():
    try:
        return max(1, int(os.environ.get("VERIFY_QUEUE_MAX", "100")))
    except ValueError:
        return 100


def _ensure_queue():
    global _QUEUE
    with _LOCK:
        if _QUEUE is None:
            _QUEUE = queue.Queue(maxsize=_maxsize())
        return _QUEUE


def _run(url):
    con = db.connect()
    try:
        verification.verify_card(url, do_handshake=True, con=con)
    finally:
        con.close()


def _worker(q):
    while True:
        url = q.get()
        try:
            _run(url)
        except Exception:
            # A failed verification must not kill the worker; the record (if any)
            # is written by verify_card itself, and the operator can retry.
            pass
        finally:
            with _LOCK:
                _INFLIGHT.discard(url)
            q.task_done()


def _start_worker(q):
    global _STARTED
    with _LOCK:
        if _STARTED:
            return
        t = threading.Thread(target=_worker, args=(q,), name="verify-job", daemon=True)
        t.start()
        _STARTED = True


def submit_verify(url):
    """Queue one verification. Returns False only when the queue is full."""
    url = (url or "").strip()
    if not url:
        return False
    q = _ensure_queue()
    with _LOCK:
        if url in _INFLIGHT:
            return True
        _INFLIGHT.add(url)
    try:
        q.put_nowait(url)
    except queue.Full:
        with _LOCK:
            _INFLIGHT.discard(url)
        return False
    _start_worker(q)
    return True


def wait_idle(timeout=5.0):
    """Test helper: wait until the queue has no outstanding work."""
    q = _QUEUE
    if q is None:
        return True
    end = time.time() + timeout
    while time.time() < end:
        if q.unfinished_tasks == 0:
            return True
        time.sleep(0.01)
    return q.unfinished_tasks == 0


def pending():
    q = _QUEUE
    return 0 if q is None else q.qsize()
