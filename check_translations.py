#!/usr/bin/env python3
"""Re-check stored translations against their originals. No translation calls.

Demand messages must keep their budget, region, item keywords and every number
in both languages.  Rows that fail are marked trans='review' with a note, so a
human sees them instead of the row silently counting as translated.

    python3 check_translations.py --limit 10            # report only
    python3 check_translations.py --limit 10 --apply    # persist review flags
"""
import argparse
import json
import time

import db as agentdb
import translation_quality as tq


def city_map(con):
    try:
        return {str(city).lower(): zh for city, zh in
                con.execute("SELECT city, zh FROM geo_names WHERE zh IS NOT NULL")}
    except Exception:
        return {}


def run(con, limit=None, apply=False):
    cmap = city_map(con)
    sql = ("SELECT id,t,text,text_zh,text_en,trans FROM visits "
           "WHERE length(trim(coalesce(text_zh,'')))>0 AND length(trim(coalesce(text_en,'')))>0 "
           "ORDER BY t DESC, id DESC")
    rows = con.execute(sql + (" LIMIT ?" if limit else ""),
                       ((limit,) if limit else ())).fetchall()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    out = []
    for rid, when, text, zh, en, trans in rows:
        q = tq.check(text, zh, en, cmap)
        item = {"id": rid, "t": when, "demand": q["demand"], "ok": q["ok"],
                "issues": q["issues"], "amounts": q["amounts"], "region": q["region"],
                "items": q["items"], "text": (text or "")[:200],
                "zh": (zh or "")[:200], "en": (en or "")[:200]}
        out.append(item)
        if apply and trans != "failed":
            con.execute("UPDATE visits SET trans=?, quality=?, quality_note=?, quality_at=? WHERE id=?",
                        ("ok" if q["ok"] else "review", "ok" if q["ok"] else "review",
                         None if q["ok"] else tq.note(q)[:500], stamp, rid))
    if apply:
        con.commit()
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="Check stored translations; no network.")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json")
    args = ap.parse_args(argv)
    con = agentdb.connect()
    try:
        rows = run(con, args.limit, args.apply)
    finally:
        con.close()
    for r in rows:
        print(json.dumps(r, ensure_ascii=False))
    review = [r for r in rows if not r["ok"]]
    print("checked %d · pass %d · review %d" % (len(rows), len(rows) - len(review), len(review)))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
