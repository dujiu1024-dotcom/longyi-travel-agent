#!/usr/bin/env python3
"""Re-judge historical cards from stored evidence only. No network calls.

The old five-bucket badge put every 404, 5xx, timeout and payment wall into one
"不可达" pile.  This one-off walks data/agent.db, applies the shared 11-state
vocabulary to the evidence already recorded, and reports before/after counts.
It never fetches a card or sends an A2A message.

    python3 rejudge.py                 # dry-run report
    python3 rejudge.py --apply         # write status/next_retry back to cards
    python3 rejudge.py --apply --rebuild   # also regenerate static JSON/pages
"""
import argparse
import collections
import json
import os
import time

import db as agentdb
import fsutil
import status as vstatus

HERE = os.path.dirname(os.path.abspath(__file__))


def old_verify(card):
    """The five-bucket label the site used before this refactor."""
    st, note = card.get("exchange") or "pending", str(card.get("exchange_note") or "")
    if st == "sent":
        return "ok"
    if st == "pending":
        return "self"
    if st == "needs_auth":
        return "auth"
    if st == "not_a2a":
        return "non_a2a"
    if st in ("version", "method", "needs_skill"):
        return "proto"
    if st == "error" and '"jsonrpc"' in note:
        return "proto"
    return "down"


EXCHANGE_FOR_STATUS = {
    "verified": "sent", "self_described": "pending", "non_a2a": "not_a2a",
    "no_endpoint": "no_endpoint", "protocol_mismatch": "method",
    "invalid_endpoint": "invalid_endpoint", "auth_required": "needs_auth",
    "payment_required": "payment_required", "rate_limited": "rate_limited",
    "transient": "transient", "unreachable": "unreachable", "dormant": "dormant",
    "self_node": "self",
}
DOWN = ("error", "down", "no_endpoint")


def rejudge(con, apply=False):
    rows = con.execute("SELECT card_url, exchange, doc FROM cards").fetchall()
    before = collections.Counter()
    after = collections.Counter()
    down_before = collections.Counter()
    changed = []
    old_down = 0
    for card_url, exchange, doc in rows:
        try:
            card = json.loads(doc)
        except Exception:
            continue
        old = old_verify(card)
        hist = agentdb.probe_history(con, card_url)
        new = vstatus.classify_card(card, hist)
        before[old] += 1
        after[new] += 1
        is_old_down = (exchange or "") in DOWN
        if is_old_down:
            old_down += 1
            down_before[new] += 1
        orig_at = card.get("exchanged_at") or ""
        card["status"] = new
        card["next_retry"] = vstatus.next_retry_from(card, hist)
        # Derived from the stored trail, so re-running the backfill is idempotent.
        if new in ("transient", "unreachable"):
            card["consecutive_failures"] = vstatus.leading_failures(hist) + 1
        else:
            card["consecutive_failures"] = 0
        if new == "verified" and not card.get("last_success_at"):
            card["last_success_at"] = card.get("exchanged_at") or ""
        ec = vstatus.error_class_from_note(card.get("exchange_note"))
        if ec:
            card["last_error_class"] = ec
        card["last_checked"] = card.get("exchanged_at") or card.get("last_seen")
        card["status_checked_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if is_old_down:
            card["previous_exchange"] = exchange
            card["exchange"] = EXCHANGE_FOR_STATUS.get(new, "transient")
        changed.append((card_url, card, old, new, is_old_down, orig_at))
    if apply:
        for card_url, card, _old, new, is_old_down, orig_at in changed:
            row = con.execute("SELECT doc FROM cards WHERE card_url=?", (card_url,)).fetchone()
            if not row:
                continue
            try:
                cur_at = json.loads(row[0]).get("exchanged_at") or ""
            except Exception:
                cur_at = ""
            if cur_at != orig_at:
                continue  # a newer probe wrote while this offline pass was running
            con.execute("UPDATE cards SET exchange=?, doc=? WHERE card_url=? "
                        "AND coalesce(json_extract(doc,'$.exchanged_at'),'')=?",
                        (card.get("exchange"), json.dumps(card, ensure_ascii=False),
                         card_url, orig_at))
        con.commit()
    return {
        "cards": len(rows),
        "old_down_cards": old_down,
        "before": dict(before),
        "after": dict(after),
        "old_down_after": dict(down_before),
        "applied": bool(apply),
    }


def rebuild(con):
    """Re-export cards.json and the static site from the updated database."""
    import exchange
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    cards = sorted(agentdb.load_cards(con).values(),
                   key=lambda c: c.get("first_seen", ""), reverse=True)
    payload = {"updated": now, "agent": "龍奕·网络巡游", "count": len(cards),
               "categories": exchange.CAT_LABELS, "cards": cards}
    path = os.path.join(HERE, "cards.json")
    fsutil.atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=1))
    exchange.build_static(json.load(open(path, encoding="utf-8")))


def main(argv=None):
    ap = argparse.ArgumentParser(description="Re-judge historical cards from stored evidence; no network.")
    ap.add_argument("--apply", action="store_true", help="write status/next_retry back to data/agent.db")
    ap.add_argument("--rebuild", action="store_true", help="also rebuild cards.json and static pages")
    ap.add_argument("--json", help="write the report JSON here")
    args = ap.parse_args(argv)
    con = agentdb.connect()
    try:
        rep = rejudge(con, apply=args.apply)
        if args.rebuild:
            rebuild(con)
    finally:
        con.close()
    labels = {k: vstatus.STATUS[k][0] for k in vstatus.ORDER}
    print("cards: %d · old 不可达(down): %d" % (rep["cards"], rep["old_down_cards"]))
    print("before:", json.dumps(rep["before"], ensure_ascii=False))
    print("after: ", json.dumps(rep["after"], ensure_ascii=False))
    print("old down -> new:", json.dumps(
        {labels.get(k, k): v for k, v in rep["old_down_after"].items()}, ensure_ascii=False))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(rep, f, ensure_ascii=False, indent=1)
        print("wrote " + args.json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
