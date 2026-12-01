#!/usr/bin/env python3
"""Export the SQLite database to deterministic text files for git backups.

One JSONL file per table, rows ordered by rowid, keys sorted, so unchanged
data produces byte-identical files and git only stores real changes.
No .db / .sqlite binary is ever written here.
"""
import base64
import json
import os
import sqlite3
import sys

DB = os.environ.get("BACKUP_DB", "/srv/longyi-travel-agent-app/data/agent.db")
OUT = sys.argv[1] if len(sys.argv) > 1 else "/srv/longyi-backup/export"


def enc(v):
    if isinstance(v, (bytes, bytearray)):
        return {"__b64__": base64.b64encode(bytes(v)).decode("ascii")}
    return v


def main():
    os.makedirs(OUT, exist_ok=True)
    con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
    try:
        tables = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        counts = {}
        for t in tables:
            cur = con.execute('SELECT * FROM "%s" ORDER BY rowid' % t)
            cols = [d[0] for d in cur.description]
            path = os.path.join(OUT, t + ".jsonl")
            tmp = path + ".tmp"
            n = 0
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                for row in cur:
                    d = {k: enc(v) for k, v in zip(cols, row)}
                    f.write(json.dumps(d, ensure_ascii=False, sort_keys=True,
                                       separators=(",", ":")) + "\n")
                    n += 1
            os.replace(tmp, path)
            counts[t] = n
        schema = [r[0] for r in con.execute(
            "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL "
            "AND type IN ('table','index','trigger','view') "
            "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 "
            "WHEN 'view' THEN 2 ELSE 3 END, name")]
        with open(os.path.join(OUT, "schema.sql"), "w", encoding="utf-8", newline="\n") as f:
            f.write(";\n".join(schema) + ";\n")
        with open(os.path.join(OUT, "_tables.json"), "w", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(counts, ensure_ascii=False, sort_keys=True, indent=1) + "\n")
        print("exported %d tables, %d rows -> %s" %
              (len(tables), sum(counts.values()), OUT))
    finally:
        con.close()


if __name__ == "__main__":
    main()
