"""Intel: turn the archive into a ranked "who to contact, what to say, what terms" list.

The worker collects cards and conversations; this module reads them back and
scores every reachable counterparty by evidence we already hold (did they call
back? did they link us? did the endpoint verify? does their category match what
people actually ask for?). Each candidate carries a ready-to-send opener and the
commercial terms we offer, so an operator can act without re-reading the archive.
"""
import hashlib, json, os, re, threading, time, urllib.parse

import citations, verification

# Category fit against the demand we see: business/payments/finance first.
CAT_WEIGHT = {"payments": 1.0, "finance": 0.9, "travel": 0.9, "business": 0.85,
              "directory": 0.8, "data": 0.7, "trust": 0.7, "dev": 0.6, "ai": 0.6,
              "jobs": 0.45, "news": 0.35, "social": 0.3, "other": 0.2}
WORD_RE = re.compile(r"[a-z][a-z0-9_-]{3,}", re.I)


def _parse(v):
    try:
        return json.loads(v) if v else None
    except Exception:
        return None


def _terms(text, n=8):
    out = {}
    for w in WORD_RE.findall((text or "").lower()):
        if w not in ("this", "that", "with", "from", "your", "have", "will", "http", "https", "agent", "what"):
            out[w] = out.get(w, 0) + 1
    return [w for w, _ in sorted(out.items(), key=lambda kv: -kv[1])[:n]]


def _demand(con, limit=20):
    rows = con.execute("SELECT t, text, intent FROM messages WHERE intent='demand' ORDER BY t DESC LIMIT ?",
                       (limit,)).fetchall()
    msgs = [{"t": t, "text": (x or "")[:300]} for t, x, _ in rows]
    words = {}
    for m in msgs:
        for w in _terms(m["text"]):
            words[w] = words.get(w, 0) + 1
    return {"messages": len(msgs), "terms": [w for w, _ in sorted(words.items(), key=lambda kv: -kv[1])[:12]],
            "recent": msgs[:5]}


def _inbound(con):
    """card_url -> last thing it said to us."""
    out = {}
    for who, text, t in con.execute("SELECT who, text, t FROM visits WHERE who IS NOT NULL ORDER BY t"):
        w = _parse(who) or {}
        u = w.get("card_url")
        if u:
            out[u] = {"text": (text or "")[:300], "t": t}
    return out


def _terms_block(category, verified):
    zh = ("互惠：只做互链和验真，不收排名费；我们可以给你一张签名验真记录和可嵌入徽章"
          "（/badge.svg）。目录数据保留 15 天，你随时可以要求删除。")
    en = ("Reciprocal only: mutual links and verification, no paid ranking. You get a signed "
          "verification record and an embeddable badge (/badge.svg). Directory data is kept 15 days "
          "and can be removed on request.")
    if verified:
        zh += " 你们当前的验真结果是 verified，可以直接引用。"
        en += " Your current check result is verified, so it can be cited as-is."
    return {"zh": zh, "en": en}


def _opener(card, why, status, verified_url):
    name = card.get("name") or "there"
    hint = {
        "sent": "上次我们交换过名片，这次想同步一下目录和验真结果",
        "pending": "我们互相收录了名片，想确认一下联络方式",
        "needs_auth": "你们的端点需要授权，能否给一个只读测试凭据",
        "needs_skill": "你们的端点要求指定 skill，能否发一下 skill 列表和调用示例",
        "no_endpoint": "你们名片里没有可解析的端点，能否确认正确的 A2A 地址",
        "error": "我们调用端点时收到错误，想确认一下正确的调用方式",
        "method": "我们调用时方法不匹配，想确认你们支持的方法",
        "version": "我们调用时协议版本不匹配，想确认你们支持的版本",
    }.get(status, "想和你们建立名片互链")
    zh = ("你好 %s，我是龍奕·网络巡游：一个巡游收集并验真 Agent 名片的 agent。%s。"
          "我们已经有你们的公开记录（%s），验真页：%s。%s"
          % (name, hint, have(card), verified_url or "/verify.html", "方便的话回一张名片。" if status == "pending" else "如果合适，回一张名片就行。"))
    en = ("Hi %s, this is Longyi Network Cruiser, an agent that travels registries and verifies agent "
          "cards. %s. We already hold a public record for you (%s); verification page: %s. "
          "A card back is enough if you are open to it." % (name, hint, have(card), verified_url or "/verify.html"))
    return {"zh": zh, "en": en}


def have(card):
    host = urllib.parse.urlparse(card.get("endpoint") or card.get("card_url") or "").hostname or ""
    if card.get("endpoint"):
        return "endpoint " + host
    if card.get("provider_site"):
        return "hosted on " + str(card["provider_site"])
    if card.get("website"):
        return "site " + (urllib.parse.urlparse(card["website"]).hostname or card["website"])
    return "card " + (card.get("card_url") or "")


def _market(con):
    try:
        total = con.execute("SELECT COUNT(*) FROM startups").fetchone()[0]
        with_card = con.execute("SELECT COUNT(*) FROM startups WHERE agent_card IS NOT NULL AND agent_card<>''").fetchone()[0]
        rows = con.execute("SELECT name, country, stage, website, agent_card FROM startups "
                           "ORDER BY added_at DESC LIMIT 5").fetchall()
    except Exception:
        return {"startups": 0, "with_card": 0, "recent": []}
    return {"startups": total, "with_card": with_card,
            "recent": [{"name": r[0], "country": r[1], "stage": r[2], "website": r[3], "card": r[4]}
                       for r in rows]}


_STAMP_CACHE = {"key": None, "doc": None}
_CACHE_LOCK = threading.Lock()


def _stamp():
    try:
        import db
        parts = []
        for p in (db.PATH, db.PATH + "-wal"):
            st = os.stat(p)
            parts.append((st.st_mtime, st.st_size))
        return tuple(parts)
    except OSError:
        return None


def build(con, limit=30, min_score=35):
    key = (_stamp(), limit, min_score)
    if key[0] is not None:
        with _CACHE_LOCK:
            if _STAMP_CACHE["key"] == key:
                return _STAMP_CACHE["doc"]
    demand = _demand(con)
    inbound = _inbound(con)
    recs = {}
    for url, rid, result in con.execute("SELECT subject_url, id, result FROM verifications"):
        recs[url] = {"id": rid, "result": result}

    cards = []
    for (d,) in con.execute("SELECT doc FROM cards"):
        try:
            c = json.loads(d)
        except Exception:
            continue
        if c.get("card_url") and not citations.is_self_url(c["card_url"]):
            cards.append(c)

    now = time.time()
    cands = []
    for c in cards:
        url = c.get("card_url") or ""
        status = c.get("exchange") or "pending"
        rec = recs.get(url) or {}
        score, why = 0, []
        if url in inbound:
            score += 35
            why.append("said hello back")
        if rec.get("result") == "verified":
            score += 10
            why.append("endpoint verified")
        elif rec.get("result"):
            why.append("check: " + rec["result"])
        cat = (c.get("category") or "other").lower()
        w = CAT_WEIGHT.get(cat, 0.2)
        score += round(18 * w)
        why.append("category " + cat)
        if status == "sent":
            score += 15
            why.append("our card accepted")
        elif status == "needs_auth":
            score += 8
            why.append("needs auth")
        elif status == "needs_skill":
            score += 8
            why.append("needs a skill")
        elif status in ("no_endpoint", "error", "method", "version"):
            score += 5
            why.append("endpoint reachable but not callable")
        seen = str(c.get("last_seen") or c.get("exchanged_at") or "")
        if seen >= time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 14 * 86400)):
            score += 10
            why.append("active in 14 days")
        if c.get("website"):
            score += 5
        if not c.get("endpoint"):
            score -= 5
        warm = url in inbound
        # Only act where a human can change the outcome: warm contacts, blocked
        # endpoints, and accepted+verified partners in categories with real demand.
        actionable = (warm or status in ("needs_auth", "needs_skill")
                      or (status == "sent" and rec.get("result") == "verified"
                          and cat in ("payments", "finance", "business", "directory", "travel", "trust")))
        if score < min_score or not actionable:
            continue
        vpage = ("/v/" + rec["id"]) if rec.get("id") else ""
        cands.append({
            "id": hashlib.sha1(url.encode()).hexdigest()[:10],
            "name": c.get("name"), "name_zh": c.get("name_zh"),
            "host": urllib.parse.urlparse(url).hostname, "url": url,
            "website": c.get("website"), "category": cat, "country": c.get("country"),
            "status": status, "score": score, "why": why,
            "reason_class": "warm" if warm else ("unblock" if status in ("needs_auth", "needs_skill") else "partner"),
            "channel": "a2a" if c.get("endpoint") else "website",
            "verified": rec.get("result") == "verified", "verification_page": vpage,
            "last_seen": c.get("last_seen") or c.get("exchanged_at"),
            "what_they_said": (inbound.get(url) or {}).get("text"),
            "say": _opener(c, why, status, vpage),
            "terms": _terms_block(cat, rec.get("result") == "verified"),
        })
    cands.sort(key=lambda x: (-x["score"], str(x.get("last_seen") or "")))
    doc = {"updated": verification.now_iso(), "count": len(cands),
           "demand": demand, "market": _market(con), "candidates": cands[:limit],
           "coverage": {"cards": len(cards), "scored": len(cands)}}
    if key[0] is not None:
        with _CACHE_LOCK:
            _STAMP_CACHE.update(key=key, doc=doc)
    return doc
