"""Trust metrics: one small JSON document that says how much of the network is
actually checked, how often strangers answer, and where the protocol edges are.

Everything here is derived from the database on request -- no separate counters to
drift. Definitions are printed next to the numbers so the metric can be audited.
"""
import datetime, json, time

import citations, runtime_metrics, verification

HELLO_WINDOW_DAYS = 7
FRESH_DAYS = 7
TARGETS = {"coverage": 0.40, "fresh": 0.90, "reply": 0.50, "mutual": 0.20, "needs_skill": 0.10}


def _iso(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cutoff(days):
    return _iso(time.time() - days * 86400)


def _parse_ts(v):
    try:
        return datetime.datetime.strptime(str(v), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc).timestamp()
    except Exception:
        return 0.0


def _is_mcp(c):
    """A card whose observed protocol is MCP (or another non-A2A protocol).

    These endpoints answered something that is not A2A -- most often
    `-32601 method not found: message/send` or an MCP tools/serverInfo payload.
    They never speak A2A, so they must not drag the A2A verification
    denominator down; they are counted separately as mcp_cards.
    """
    p = (c.get("protocol_actual") or "").lower()
    return "mcp" in p or "non-a2a" in p


def metrics(con):
    now = time.time()
    cards = []
    for (d,) in con.execute("SELECT doc FROM cards"):
        try:
            c = json.loads(d)
        except Exception:
            continue
        if c.get("card_url") and not citations.is_self_url(c["card_url"]):
            cards.append(c)
    mcp_cards = [c for c in cards if _is_mcp(c)]
    a2a_cards = [c for c in cards if not _is_mcp(c)]
    total = len(a2a_cards)
    mcp_total = len(mcp_cards)

    rows = con.execute("SELECT subject_url, result, checked_at FROM verifications").fetchall()
    by_result = {}
    for _, result, _ in rows:
        by_result[result] = by_result.get(result, 0) + 1
    verified = by_result.get("verified", 0)
    verified_urls = {u for u, r, _ in rows if r == "verified"}
    record_urls = {u for u, _, _ in rows}
    recorded = sum(1 for c in cards if c.get("card_url") in record_urls)
    fresh = sum(1 for _, r, t in rows if r == "verified" and _parse_ts(t) >= now - FRESH_DAYS * 86400)

    cutoff = _cutoff(HELLO_WINDOW_DAYS)
    laps = []
    for (d,) in con.execute("SELECT doc FROM laps"):
        try:
            l = json.loads(d)
        except Exception:
            continue
        if str(l.get("t") or "") >= cutoff:
            laps.append(l)
    hellos = sum(int(l.get("hellos") or 0) for l in laps)
    hello_ok = sum(int(l.get("hello_ok") or 0) for l in laps)
    inbound = sum(int(l.get("visits_in") or 0) for l in laps)

    attempts = sum(1 for c in cards if (c.get("exchange") or "pending") != "pending")
    needs_skill = sum(1 for c in cards if c.get("exchange") == "needs_skill")

    urls = {c.get("card_url") for c in cards}
    linked = set()
    for who, cs in con.execute("SELECT who, cards FROM visits"):
        try:
            who_d = json.loads(who) if who else {}
        except Exception:
            who_d = {}
        try:
            cs_l = json.loads(cs) if cs else []
        except Exception:
            cs_l = []
        for u in [who_d.get("card_url")] + list(cs_l):
            if u in urls:
                linked.add(u)

    cite_count = citations.count(con)

    # Mutual trust: we verified the card AND the counterpart left an attributable
    # signal (inbound visit/message carrying its card_url). One-way probes don't count.
    endpoints = {c.get("endpoint"): c.get("card_url") for c in cards if c.get("endpoint")}
    verified_cards = set()
    for u in verified_urls:
        v = u if u in urls else endpoints.get(u)
        if v:
            verified_cards.add(v)
    trusted = verified_cards & linked

    coverage = verified / total if total else 0.0
    fresh_ratio = fresh / verified if verified else 0.0
    reply = hello_ok / hellos if hellos else 0.0
    mutual = len(linked) / total if total else 0.0
    needs_ratio = needs_skill / attempts if attempts else 0.0

    def grade(value, target, higher_is_better=True):
        ok = value >= target if higher_is_better else value <= target
        return {"value": round(value, 4), "target": target, "ok": ok}

    checks = {
        "coverage": grade(coverage, TARGETS["coverage"]),
        "fresh": grade(fresh_ratio, TARGETS["fresh"]),
        "reply": grade(reply, TARGETS["reply"]),
        "mutual": grade(mutual, TARGETS["mutual"]),
        "needs_skill": grade(needs_ratio, TARGETS["needs_skill"], higher_is_better=False),
    }
    passed = sum(1 for c in checks.values() if c["ok"])
    score = round(100 * passed / len(checks))

    try:
        version_rows = con.execute("SELECT COUNT(*) FROM verification_versions").fetchone()[0]
        subject_rows = con.execute(
            "SELECT COUNT(DISTINCT subject_id) FROM verification_versions").fetchone()[0]
    except Exception:
        version_rows, subject_rows = 0, 0

    return {
        "updated": verification.now_iso(),
        "score": score,
        "checks": checks,
        "coverage": {
            "cards": total,
            "mcp_cards": mcp_total,
            "recorded": recorded,
            "recorded_ratio": round(recorded / total, 4) if total else 0.0,
            "verified": verified,
            "ratio": round(coverage, 4),
            "definition": "ratio = verified / remote cards (the trust signal); "
                          "recorded_ratio = cards with any signed record / cards (completeness)",
        },
        "freshness": {
            "verified_in_window": fresh, "window_days": FRESH_DAYS,
            "ratio": round(fresh_ratio, 4),
            "definition": "verified records re-checked inside the window / verified records",
        },
        "hello": {
            "window_days": HELLO_WINDOW_DAYS, "since": cutoff,
            "laps": len(laps), "sent": hellos, "ok": hello_ok,
            "reply_rate": round(reply, 4), "inbound": inbound,
            "definition": "laps' hello_ok / hellos (our own and revisits) inside the window",
        },
        "needs_skill": {
            "count": needs_skill, "attempts": attempts, "ratio": round(needs_ratio, 4),
            "definition": "cards whose endpoint demanded a skill / cards we actually tried",
        },
        "mutual": {
            "cards": len(linked), "ratio": round(mutual, 4),
            "definition": "remote cards that called or linked back / remote cards",
        },
        "mutual_trust": {
            "we_verified": len(verified_cards),
            "they_contacted_us": len(linked),
            "they_verified_us": 0,
            "trusted": len(trusted),
            "definition": "trusted = we verified the card AND an inbound contact is attributable "
                          "to its card_url; inbound attribution / they-verified-us are not collected yet",
        },
        "mcp": {
            "cards": mcp_total,
            "definition": "remote endpoints observed to speak MCP (or another non-A2A) "
                          "instead of A2A; excluded from the A2A coverage denominator",
        },
        "citations": {"count": cite_count},
        "verification_versions": {
            "current_subjects": len(record_urls),
            "immutable_versions": version_rows,
            "version_subjects": subject_rows,
            "definition": "current_subjects counts latest subject aliases; immutable_versions "
                          "counts distinct signed payloads and must not be added to card totals",
        },
        "runtime": runtime_metrics.snapshot(),
        "verification_results": by_result,
        "signing": {"alg": verification.public_key_doc()["alg"]},
    }
