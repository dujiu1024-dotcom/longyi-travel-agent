"""Pricing intelligence over the directory's stored price hints.

Only cards that are both verified and alive are counted.  The module never
fetches anything: callers pass the grid cards plus the set of alive card URLs.
"""
import re
import statistics
from datetime import datetime, timezone

PRICE_RX = re.compile(r"\$\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*USDC", re.I)
PER_CALL_RX = re.compile(r"call|request|query|task|run|message|msg|lookup", re.I)
PER_MONTH_RX = re.compile(r"month|/mo\b|per\s+mo", re.I)
PER_ITEM_RX = re.compile(r"item|record|row", re.I)


def parse_price(raw):
    text = str(raw or "").strip()
    if not text:
        return {"raw": None, "usdc": None, "mode": None}
    low = text.lower()
    m = PRICE_RX.search(text)
    usdc = float(m.group(1) or m.group(2)) if m else None
    if usdc == 0 or "free" in low:
        mode = "free"
    elif usdc is None and "x402" in low:
        mode = "x402_unspecified"
    elif PER_MONTH_RX.search(text):
        mode = "per_month"
    elif PER_CALL_RX.search(text):
        mode = "per_call"
    elif PER_ITEM_RX.search(text):
        mode = "per_item"
    elif usdc is not None:
        mode = "fixed"
    else:
        mode = "unknown"
    return {"raw": text, "usdc": usdc, "mode": mode}


def _pct(values, p):
    vals = sorted(values)
    if not vals:
        return None
    k = (len(vals) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(vals) - 1)
    return round(vals[lo] + (vals[hi] - vals[lo]) * (k - lo), 6)


def stats(values):
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return {"count": 0}
    return {"count": len(vals), "min": round(vals[0], 6),
            "p25": _pct(vals, 0.25), "median": round(statistics.median(vals), 6),
            "p75": _pct(vals, 0.75), "max": round(vals[-1], 6)}


def build(cards, alive_urls, category=None, limit=20, now=None):
    """Aggregate stored price hints.

    ``cards`` are grid records; ``alive_urls`` is the set of card URLs whose
    endpoint passed both the host probe and verification liveness gate.
    """
    now = now or datetime.now(timezone.utc).isoformat(timespec="seconds")
    limit = min(50, max(1, int(limit or 20)))
    priced = [c for c in cards if c.get("price")]
    verified_priced = [c for c in priced if c.get("verify") == "verified"]
    usable = [c for c in verified_priced if c.get("card_url") in alive_urls]
    scoped = [c for c in usable if not category or (c.get("category") or "other") == category]

    items, modes, numeric, per_call = [], {}, [], []
    for c in scoped:
        p = parse_price(c.get("price"))
        modes[p["mode"]] = modes.get(p["mode"], 0) + 1
        if p["usdc"] and p["mode"] not in ("per_month", "free"):
            numeric.append(p["usdc"])
        if p["usdc"] and p["mode"] == "per_call":
            per_call.append(p["usdc"])
        items.append({
            "name": c.get("name"), "category": c.get("category") or "other",
            "endpoint": c.get("endpoint"), "card_url": c.get("card_url"),
            "price_raw": p["raw"], "price_usdc": p["usdc"],
            "billing_mode": p["mode"], "verify": c.get("verify"),
            "last_checked": c.get("last_checked"),
        })
    items.sort(key=lambda x: str(x.get("last_checked") or ""), reverse=True)

    by_category = {}
    for c in usable:
        p = parse_price(c.get("price"))
        cat = c.get("category") or "other"
        bucket = by_category.setdefault(cat, {"count": 0, "numeric": 0, "modes": {}})
        bucket["count"] += 1
        bucket["modes"][p["mode"]] = bucket["modes"].get(p["mode"], 0) + 1
        if p["usdc"] and p["mode"] not in ("per_month", "free"):
            bucket["numeric"] += 1

    total = len(cards)
    return {
        "as_of": None,
        "stats_at": now,
        "filters": {"category": category or None, "require": "verified+alive"},
        "coverage": {
            "total_cards": total,
            "priced_cards": len(priced),
            "verified_priced": len(verified_priced),
            "usable": len(usable),
            "usable_pct_of_priced": round(100.0 * len(usable) / len(priced), 1) if priced else 0.0,
            "filtered_usable": len(scoped),
            "numeric_usable": len(numeric),
            "note": "Dead or unverified price hints are excluded; x402 hints without a numeric amount are kept as a mode, not priced.",
        },
        "summary": {
            "count": len(scoped), "numeric_count": len(numeric),
            "currency": "USDC", "modes": modes,
            "numeric": stats(numeric),
            "per_call": stats(per_call),
        },
        "by_category": by_category,
        "items": items[:limit],
    }


def alive_urls(con):
    """card_urls whose endpoint is alive and verified, per stored probe data."""
    alive = set()
    for url, state in con.execute(
            "SELECT card_url, state FROM host_probe WHERE card_url IS NOT NULL"):
        if state == "valid":
            alive.add(url)
    seen = set()
    for url, status in con.execute(
            "SELECT subject_url, status FROM probe_history ORDER BY checked_at DESC"):
        if url in seen:
            continue
        seen.add(url)
        if status == "verified":
            alive.add(url)
    return alive
