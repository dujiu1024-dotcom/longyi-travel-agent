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
import verification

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
    "version_mismatch": "version", "method_mismatch": "method",
    "input_shape_mismatch": "method", "needs_skill": "needs_skill",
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
        prev_status = vstatus.key(card.get("status")) if card.get("status") else ""
        old = old_verify(card)
        hist = agentdb.probe_history(con, card_url)
        if not hist and prev_status in ("protocol_mismatch",):
            # A legacy blanket label with no trail must be re-derived, not kept:
            # "no response" is a transient, not a protocol disagreement.
            hist = [{"checked_at": card.get("exchanged_at") or card.get("last_checked") or "",
                     "network": vstatus.network_name(),
                     "status": prev_status}]
        new = vstatus.classify_card(card, hist)
        before[old] += 1
        after[new] += 1
        is_old_down = (exchange or "") in DOWN
        if is_old_down:
            old_down += 1
            down_before[new] += 1
        orig_at = card.get("exchanged_at") or ""
        status_changed = prev_status != new
        if status_changed:
            # exchange/_result must move with the badge, otherwise the signed
            # record (and every "previous" label) keeps the old verdict.
            card["previous_exchange"] = exchange
            if new == "protocol_mismatch" and exchange in ("version", "method", "needs_skill", "proto"):
                pass  # keep the specific mismatch reason
            else:
                card["exchange"] = EXCHANGE_FOR_STATUS.get(new, "transient")
            for k in ("_result", "_level", "_confidence"):
                card.pop(k, None)
        card["status"] = new
        card["next_retry"] = vstatus.next_retry_from(card, hist)
        # Derived from the stored trail, so re-running the backfill is idempotent.
        if new in ("transient", "unreachable"):
            card["consecutive_failures"] = vstatus.leading_failures(hist) + 1
        elif new == "rate_limited":
            card["consecutive_failures"] = vstatus.leading_rate_limits(hist) + 1
        else:
            card["consecutive_failures"] = 0
        sec = vstatus.secondary_cause(card.get("exchange_note"),
                                      (card.get("probe") or {}).get("attempts"), new)
        if sec:
            card["secondary_status"] = sec
        else:
            card.pop("secondary_status", None)
        if new == "verified" and not card.get("last_success_at"):
            card["last_success_at"] = card.get("exchanged_at") or ""
        ec = vstatus.error_class_from_note(card.get("exchange_note"))
        if ec:
            card["last_error_class"] = ec
        card["last_checked"] = card.get("exchanged_at") or card.get("last_seen")
        card["status_checked_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        changed.append((card_url, card, old, new, status_changed, doc))
    if apply:
        for card_url, card, _old, new, status_changed, orig_doc in changed:
            row = con.execute("SELECT doc FROM cards WHERE card_url=?", (card_url,)).fetchone()
            if not row:
                continue
            # Full-document compare closes the same-second race that an
            # exchanged_at-only guard lets through.
            if row[0] != orig_doc:
                continue
            con.execute("UPDATE cards SET exchange=?, doc=? WHERE card_url=? AND doc=?",
                        (card.get("exchange"), json.dumps(card, ensure_ascii=False),
                         card_url, orig_doc))
            old_rec = verification.get(con, verification.record_id(card_url))
            want_result = verification.STATUS_RESULT.get(new, ("self_described",))[0]
            if old_rec and (status_changed
                            or vstatus.key((old_rec.get("check") or {}).get("status")) != new
                            or (old_rec.get("check") or {}).get("result") != want_result):
                chk = old_rec.get("check") or {}
                at = chk.get("checked_at") or card.get("exchanged_at") or card.get("last_seen")
                rec = verification.build_record(
                    card, checked_at=at,
                    method=chk.get("method") or "a2a.message/send",
                    http_status=chk.get("http_status"),
                    response_state=card.get("exchange"),
                    latency_ms=chk.get("latency_ms"),
                    evidence_note=card.get("exchange_note"),
                    attempts=chk.get("attempts") or (card.get("probe") or {}).get("attempts"),
                    endpoint_used=chk.get("endpoint_used"),
                    protocol=chk.get("protocol"),
                    blocked_step=chk.get("blocked_step") or "",
                )
                verification.upsert(con, rec, force=True)
        con.commit()
    return {
        "cards": len(rows),
        "old_down_cards": old_down,
        "before": dict(before),
        "after": dict(after),
        "old_down_after": dict(down_before),
        "applied": bool(apply),
    }


def recategorize(con, apply=False):
    """Re-run the domain classifier over every card, reading both languages.

    Reports where the old English-only classifier fell through, and why the
    cards that still land in `other` could not be placed.
    """
    import exchange
    rows = con.execute("SELECT card_url, doc FROM cards").fetchall()
    before, after, moved, reasons = (collections.Counter() for _ in range(4))
    zh_recovered = 0
    changed = 0
    for card_url, doc in rows:
        try:
            card = json.loads(doc)
        except Exception:
            continue
        old = card.get("category") or "other"
        # Only fill holes: a category already assigned by the ingest path stays,
        # so adding Chinese keywords cannot reshuffle 1,700 cards users saw.
        new = old if old != "other" else exchange.categorize(card)
        en_only = exchange.categorize(card, english_only=True)
        before[old] += 1
        after[new] += 1
        if new != old:
            moved[(old, new)] += 1
            changed += 1
            if apply:
                card["category"] = new
                con.execute("UPDATE cards SET doc=? WHERE card_url=?",
                            (json.dumps(card, ensure_ascii=False), card_url))
        if old == "other":
            if en_only == "other" and new != "other":
                reasons["中文线索（旧分类器只读英文）"] += 1
                zh_recovered += 1
            elif new != "other":
                reasons["英文/技能线索（旧分类器未命中）"] += 1
            elif not (card.get("description") or card.get("description_zh")):
                reasons["描述为空"] += 1
            elif card.get("skills"):
                reasons["技能名无匹配关键词"] += 1
            else:
                reasons["领域无对应关键词"] += 1
    if apply:
        con.commit()
    return {"cards": len(rows), "before": dict(before), "after": dict(after),
            "moved": {"%s->%s" % k: v for k, v in moved.items()},
            "reasons": dict(reasons), "zh_recovered": zh_recovered,
            "changed": changed, "applied": bool(apply)}


def resign_all(con):
    """Append replacement credentials from current cards; never rewrite history.

    Kept as an explicit maintenance operation.  Each changed payload gets a new
    immutable version; identical payloads are idempotent.  The checked_at value
    is preserved only as the original observation timestamp, while version
    creation time is stored separately.
    """
    n = 0
    rows = con.execute("SELECT card_url, doc FROM cards").fetchall()
    for card_url, doc in rows:
        try:
            card = json.loads(doc)
        except Exception:
            continue
        rid = verification.record_id(card_url)
        old = verification.get(con, rid)
        if not old:
            continue
        chk = old.get("check") or {}
        rec = verification.build_record(
            card,
            checked_at=chk.get("checked_at") or card.get("exchanged_at") or card.get("last_seen"),
            method=chk.get("method") or "a2a.probe.matrix",
            http_status=chk.get("http_status"),
            response_state=card.get("exchange"),
            latency_ms=chk.get("latency_ms"),
            evidence_note=card.get("exchange_note"),
            attempts=chk.get("attempts") or (card.get("probe") or {}).get("attempts"),
            endpoint_used=chk.get("endpoint_used"),
            protocol=chk.get("protocol"),
            blocked_step=chk.get("blocked_step") or "",
        )
        verification.upsert(con, rec, force=True)
        n += 1
    con.commit()
    return n


def consistency(con):
    """Page status must equal the signed record's status, for every card."""
    cards = {json.loads(d).get("card_url"): json.loads(d)
             for (d,) in con.execute("SELECT doc FROM cards")}
    recs = {url: json.loads(doc) for url, doc in
            con.execute("SELECT subject_url, record FROM verifications")}
    bad = []
    for url, card in cards.items():
        rec = recs.get(url)
        if not rec:
            continue
        page = vstatus.key(card.get("status"))
        signed = vstatus.key((rec.get("check") or {}).get("status"))
        if page != signed:
            bad.append({"card_url": url, "page": page, "signed": signed})
    return {"signed_records": len(recs), "cards": len(cards),
            "status_record_mismatches": len(bad), "examples": bad[:10]}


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
    ap.add_argument("--categories", action="store_true",
                    help="recompute every card's domain from both languages, then report before/after")
    ap.add_argument("--resign", action="store_true",
                    help="append replacement credential versions from current cards; old versions stay immutable")
    ap.add_argument("--seed-missing", action="store_true",
                    help="explicitly create initial signed records for cards without one")
    ap.add_argument("--seed-limit", type=int, help="optional cap for --seed-missing")
    ap.add_argument("--json", help="write the report JSON here")
    args = ap.parse_args(argv)
    con = agentdb.connect()
    try:
        cat_rep = recategorize(con, apply=args.apply) if args.categories else None
        rep = rejudge(con, apply=args.apply)
        rep["categories"] = cat_rep
        rep["seeded"] = (verification.seed_from_cards(con, limit=args.seed_limit)
                         if (args.seed_missing and args.apply) else 0)
        rep["resigned"] = resign_all(con) if (args.resign and args.apply) else 0
        rep["consistency"] = consistency(con)
        if args.rebuild:
            rebuild(con)
    finally:
        con.close()
    if cat_rep:
        print("categories before:", json.dumps(cat_rep["before"], ensure_ascii=False))
        print("categories after: ", json.dumps(cat_rep["after"], ensure_ascii=False))
        print("moved:", json.dumps(cat_rep["moved"], ensure_ascii=False))
        print("old-other reasons:", json.dumps(cat_rep["reasons"], ensure_ascii=False))
        print("recovered from Chinese:", cat_rep["zh_recovered"], "· changed:", cat_rep["changed"])
    labels = {k: vstatus.STATUS[k][0] for k in vstatus.ORDER}
    print("cards: %d · old 不可达(down): %d" % (rep["cards"], rep["old_down_cards"]))
    print("before:", json.dumps(rep["before"], ensure_ascii=False))
    print("after: ", json.dumps(rep["after"], ensure_ascii=False))
    print("old down -> new:", json.dumps(
        {labels.get(k, k): v for k, v in rep["old_down_after"].items()}, ensure_ascii=False))
    if rep.get("resigned"):
        print("re-signed records:", rep["resigned"])
    cs = rep["consistency"]
    print("signed records:", cs["signed_records"], "· page/record mismatches:", cs["status_record_mismatches"])
    if cs["examples"]:
        print("mismatch examples:", json.dumps(cs["examples"], ensure_ascii=False))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(rep, f, ensure_ascii=False, indent=1)
        print("wrote " + args.json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
