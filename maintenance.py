"""Off-hours SQLite maintenance.

The exchange worker used to run ``VACUUM`` at the end of every 15-minute lap,
while the web process was still writing.  VACUUM needs an exclusive write lock,
so that was either a multi-second stall or a ``database is locked`` crash that
restarted the worker.  It now runs from a weekly systemd timer instead.

Usage: python3 maintenance.py [db-path]
"""
import json
import os
import sqlite3
import sys

import db


def vacuum(path=None):
    path = path or db.PATH
    before = os.path.getsize(path) if os.path.exists(path) else 0
    con = sqlite3.connect(path, timeout=60, isolation_level=None)
    try:
        con.execute("PRAGMA busy_timeout=60000")
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.execute("VACUUM")
        con.execute("PRAGMA optimize")
        integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        con.close()
    after = os.path.getsize(path) if os.path.exists(path) else 0
    return {"db": path, "before_bytes": before, "after_bytes": after, "integrity": integrity}


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else None
    print(json.dumps(vacuum(path), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
