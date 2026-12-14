#!/usr/bin/env python3
"""Export the SQLite database to deterministic text files for git backups.

One JSONL file per table, rows ordered by rowid, keys sorted, so unchanged
data produces byte-identical files and git only stores real changes.
No .db / .sqlite binary is ever written here.
"""
import base64
import datetime
import json
import os
import sqlite3
import sys

DB = os.environ.get("BACKUP_DB", "/srv/longyi-travel-agent-app/data/agent.db")
PAYMENTS_DB = os.environ.get(
    "BACKUP_PAYMENTS_DB", "/srv/longyi-travel-agent-app/data/payments.db")
OUT = sys.argv[1] if len(sys.argv) > 1 else "/srv/longyi-backup/export"
# 0 disables row pruning and keeps all history permanently. Set e.g. 180 to
# stop append-only event tables from growing the text backup forever.
RETENTION_DAYS = int(os.environ.get("BACKUP_RETENTION_DAYS", "180") or 0)

# table -> column holding the timestamp; ISO strings for visits/messages,
# epoch seconds for events.
_TIME_COLUMNS = {"visits": "t", "messages": "t", "events": "t"}
_EPOCH_TABLES = {"events"}


def retention_where(table, days=None, now=None):
    """Return (sql_suffix, params) for a retention cutoff, or ('', [])."""
    days = RETENTION_DAYS if days is None else days
    if days <= 0 or table not in _TIME_COLUMNS:
        return "", []
    now = now or datetime.datetime.now(datetime.timezone.utc)
    cutoff = now - datetime.timedelta(days=days)
    col = _TIME_COLUMNS[table]
    if table in _EPOCH_TABLES:
        return " WHERE %s >= ?" % col, [cutoff.timestamp()]
    return " WHERE %s >= ?" % col, [cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")]


def enc(v):
    if isinstance(v, (bytes, bytearray)):
        return {"__b64__": base64.b64encode(bytes(v)).decode("ascii")}
    return v


def export_database(db_path, out_dir, *, prefix="", retention=True):
    """Export one SQLite DB. A prefix keeps multiple databases in one backup."""
    con = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    try:
        # Keep all table reads on one WAL snapshot so ledger/credits/payments
        # (and foreign-key-related agent tables) cannot span different commits.
        con.execute("BEGIN")
        tables = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        counts = {}
        for t in tables:
            where, params = retention_where(t) if retention else ("", [])
            cur = con.execute('SELECT * FROM "%s"%s ORDER BY rowid' % (t, where), params)
            cols = [d[0] for d in cur.description]
            path = os.path.join(out_dir, prefix + t + ".jsonl")
            tmp = path + ".tmp"
            n = 0
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                for row in cur:
                    d = {k: enc(v) for k, v in zip(cols, row)}
                    f.write(json.dumps(d, ensure_ascii=False, sort_keys=True,
                                       separators=(",", ":")) + "\n")
                    n += 1
            os.replace(tmp, path)
            counts[prefix + t] = n
        schema = [r[0] for r in con.execute(
            "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL "
            "AND type IN ('table','index','trigger','view') "
            "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 "
            "WHEN 'view' THEN 2 ELSE 3 END, name")]
        schema_name = (prefix + "schema.sql") if prefix else "schema.sql"
        with open(os.path.join(out_dir, schema_name), "w", encoding="utf-8", newline="\n") as f:
            f.write(";\n".join(schema) + ";\n")
        return counts
    finally:
        con.close()


def main():
    os.makedirs(OUT, exist_ok=True)
    counts = export_database(DB, OUT)
    if PAYMENTS_DB and os.path.isfile(PAYMENTS_DB):
        pay_dir = os.path.join(OUT, "payments")
        os.makedirs(pay_dir, exist_ok=True)
        pay_counts = export_database(PAYMENTS_DB, pay_dir, retention=False)
        with open(os.path.join(pay_dir, "_tables.json"), "w", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(pay_counts, ensure_ascii=False, sort_keys=True, indent=1) + "\n")
        counts["_payments"] = pay_counts
        print("exported payments: %d tables, %d rows" %
              (len(pay_counts), sum(pay_counts.values())))
    elif os.environ.get("BACKUP_REQUIRE_PAYMENTS") == "1":
        raise SystemExit("required payments database not found: %s" % PAYMENTS_DB)
    else:
        print("payments database not found; skipped: %s" % PAYMENTS_DB)
    with open(os.path.join(OUT, "_tables.json"), "w", encoding="utf-8", newline="\n") as f:
        public_counts = {k: v for k, v in counts.items() if k != "_payments"}
        f.write(json.dumps(public_counts, ensure_ascii=False, sort_keys=True, indent=1) + "\n")
    print("exported %d tables, %d rows -> %s" %
          (len([k for k in counts if k != "_payments"]),
           sum(v for k, v in counts.items() if k != "_payments"), OUT))


if __name__ == "__main__":
    main()
