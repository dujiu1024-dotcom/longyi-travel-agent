"""Reconstruct one UTC+8 day's hourly counts from badge renders.

The access log rotates at 8 MB, so a day's morning can be gone before anyone
looks at it. citation_hits keeps per-card badge renders with first/last
timestamps, so the hours those renders fall in can be rebuilt — marked
`estimated`, because a badge is only a subset of the requests in that hour.

    python3 deploy/backfill_traffic_hours.py --db data/agent.db --day 2026-12-19 \
        --before-hour 12 --apply
"""
import argparse
import datetime
import json
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import db  # noqa: E402

TZ = datetime.timezone(datetime.timedelta(hours=8))


def hour_counts(con, day, before_hour=None):
    """{hour: badge hits} for `day`, splitting rows that span several hours."""
    out = {}
    rows = con.execute(
        "SELECT first_ts, last_ts, hits FROM citation_hits WHERE day=?", (day,)).fetchall()
    for first, last, hits in rows:
        a = datetime.datetime.fromtimestamp(first, datetime.timezone.utc).astimezone(TZ)
        b = datetime.datetime.fromtimestamp(last, datetime.timezone.utc).astimezone(TZ)
        if a.date().isoformat() != day:
            continue
        hours = [a.hour] if a.hour == b.hour else list(range(a.hour, b.hour + 1))
        # Split across the real span first, then drop the hours we were told to
        # leave alone: a row ending at 04:10 still owns half its hits in 03.
        base, rem = divmod(int(hits), len(hours))
        for i, h in enumerate(hours):
            if before_hour is not None and h >= before_hour:
                continue
            out[h] = out.get(h, 0) + base + (1 if i < rem else 0)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=os.path.join(ROOT, "data", "agent.db"))
    ap.add_argument("--day", required=True, help="UTC+8 day, e.g. 2026-12-19")
    ap.add_argument("--before-hour", type=int, default=None,
                    help="only rebuild hours before this one (0-23)")
    ap.add_argument("--apply", action="store_true", help="write; default is a dry run")
    args = ap.parse_args(argv)

    # The running service keeps the DB open; wait for its writer instead of
    # failing with "database is locked".
    con = sqlite3.connect(args.db, timeout=60)
    con.execute("PRAGMA busy_timeout=60000")
    try:
        counts = hour_counts(con, args.day, args.before_hour)
        print(json.dumps({str(k): v for k, v in sorted(counts.items())}, ensure_ascii=False))
        print("hours: %d, badge hits: %d" % (len(counts), sum(counts.values())))
        if args.apply and counts:
            db.save_traffic_hours(con, args.day, counts, estimated=1)
            print("saved as estimated for %s" % args.day)
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
