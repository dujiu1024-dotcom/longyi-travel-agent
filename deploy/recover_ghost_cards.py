#!/usr/bin/env python3
"""Restore cards that were announced in `events` but never written to `cards`.

The worker used to save all new cards only at the end of a lap. When systemd
restarted it mid-lap (or the process was killed), the live event was already in
the database while the card row was not, leaving a "ghost" card. This one-off
replays the card events through the normal merge, so the recovered rows behave
exactly like cards found by a lap.

Run from the app directory, as the worker user:
    .venv/bin/python recover_ghost_cards.py --hours 24
"""
import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.getcwd())
import db  # noqa: E402
import status  # noqa: E402


def _norm(u):
    u = str(u or "").strip().lower().split("#")[0].rstrip("/")
    u = re.sub(r"^http://", "https://", u).replace("://www.", "://")
    return re.sub(r"/\.well-known/(agent-card|agent)\.json$|/agent-card\.json$", "", u)


def identity(c):
    name = re.sub(r"\s+", " ", str(c.get("name") or "").strip().lower())
    return (_norm(c.get("endpoint")) or _norm(c.get("card_url"))) + "|" + name


def recover(con, hours=24, now=None):
    now = now or __import__("time").time()
    cutoff = now - float(hours) * 3600
    rows = con.execute("SELECT t, doc FROM events WHERE t>=? AND type='card' ORDER BY t", (cutoff,)).fetchall()
    before = con.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
    have = {r[0] for r in con.execute("SELECT card_url FROM cards")}
    seen, restored, self_skipped, nameless = set(), 0, 0, 0
    for _, doc in rows:
        try:
            card = (json.loads(doc) or {}).get("card") or {}
        except Exception:
            continue
        url = str(card.get("card_url") or "").strip()
        if not url or url in have or url in seen:
            continue
        if not card.get("name"):
            nameless += 1
            continue
        if status.is_self_url(url) or status.is_self_url(card.get("endpoint")):
            self_skipped += 1
            continue
        seen.add(url)
        db.save_cards(con, {url: card}, identity)
        restored += 1
    con.commit()
    after = con.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
    return {"events": len(rows), "distinct_restored": restored, "self_skipped": self_skipped,
            "nameless": nameless, "cards_before": before, "cards_after": after,
            "delta": after - before, "hours": hours}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--hours", type=float, default=24)
    args = p.parse_args()
    con = db.connect()
    try:
        print(json.dumps(recover(con, args.hours), ensure_ascii=False))
    finally:
        con.close()


if __name__ == "__main__":
    main()
