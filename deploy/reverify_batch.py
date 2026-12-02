#!/usr/bin/env python3
"""Re-check a deterministic sample of cards so freshly signed records exist.

Used after a key rotation to produce records signed by the new key. It performs
the same read-only card GET as the worker (`do_handshake=False`), writes through
the normal `verification.verify_card` path, and reports how many rows now carry
each key id.

Run on the VPS with the app modules and the signing key available (for example
through systemd-run with LoadCredential), never from a git checkout:
  PYTHONPATH=/srv/longyi-travel-agent-app \
    python3 deploy/reverify_batch.py --db /srv/.../data/agent.db --limit 150 --workers 8
"""
import argparse
import json
import os
import random
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import db  # noqa: E402
import verification  # noqa: E402


def card_urls(db_path: str, limit: int, seed: int) -> list:
    con = sqlite3.connect(db_path)
    try:
        rows = con.execute("SELECT card_url FROM cards WHERE card_url LIKE 'http%'").fetchall()
    finally:
        con.close()
    urls = sorted({r[0] for r in rows if r[0] and "longyiagent.online" not in r[0]})
    if len(urls) <= limit:
        return urls
    return random.Random(seed).sample(urls, limit)


def one(url: str):
    con = db.connect()
    try:
        rec = verification.verify_card(url, do_handshake=False, con=con)
        return (url, (rec.get("signature") or {}).get("key_id"),
                (rec.get("check") or {}).get("result"))
    except Exception as e:
        return (url, None, "error: %s" % type(e).__name__)
    finally:
        con.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", required=True)
    ap.add_argument("--limit", type=int, default=150)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--seed", type=int, default=20261202)
    args = ap.parse_args(argv)

    db.PATH = args.db
    urls = card_urls(args.db, args.limit, args.seed)
    by_key = {}
    errors = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [pool.submit(one, u) for u in urls]
        for fut in as_completed(futures):
            url, kid, result = fut.result()
            if kid:
                by_key[kid] = by_key.get(kid, 0) + 1
            else:
                errors.append({"url": url, "result": result})
    print(json.dumps({
        "requested": len(urls),
        "records_written": sum(by_key.values()),
        "by_key_id": by_key,
        "errors": errors[:10],
    }, ensure_ascii=False, indent=2))
    return 0 if by_key else 1


if __name__ == "__main__":
    sys.exit(main())
