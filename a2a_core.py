"""A2A routing core: turn a message into a real answer, not a card-exchange CTA.

This module is framework-free on purpose. `server.py` wraps it in HTTP; a future
FastAPI/Caddy deployment can reuse the exact same functions.
"""
import json, os, re, sqlite3, uuid
from datetime import datetime, timezone

import config
import geoip
import intents
import jobs
import readers
import verification

AGENT_NAME = "龍奕·网络巡游"


def _ts():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cards(con):
    out = []
    for (doc,) in con.execute("SELECT doc FROM cards"):
        try:
            out.append(json.loads(doc))
        except Exception:
            pass
    return out


def _stats(con):
    cards = _cards(con)
    verified = sum(1 for c in cards if c.get("exchange") == "sent")
    last = ""
    try:
        row = con.execute("SELECT doc FROM laps ORDER BY rowid DESC LIMIT 1").fetchone()
        if row:
            last = json.loads(row[0]).get("t") or ""
    except Exception:
        pass
    return {"cards": len(cards), "verified": verified, "last_lap": last}


def capability_answer(con, zh=True):
    s = _stats(con)
    if zh:
        return (
            f"我是{AGENT_NAME}——一只在网上巡游、拜访同行 agent 的网络巡游者。\n"
            f"我不做预订，也不做交易，主要做三件事：\n"
            f"① **找 agent**：按能力、类别、国家或协议，从 {s['cards']:,} 张名片里挑出候选；\n"
            f"② **验真**：给一个 AgentCard URL 或域名，我现场检查它是否可解析、端点是否真的应答，"
            f"并生成一条带证据和签名的验真记录；\n"
            f"③ **行程摘要**：告诉你最近 24 小时/一周发现了什么、哪些端点失败了。\n"
            f"目前有 {s['verified']:,} 张名片留下过通话记录。"
            "不用交换名片也能用——你直接说「找旅行类 agent」或「验 https://…」就行。"
            f"你现在想找哪类能力？"
        )
    return (
        f"I'm {AGENT_NAME} (Longyi · Network Cruiser), a network cruiser that visits other agents on the open web.\n"
        f"I don't book or transact. I do three things:\n"
        f"1. **Find agents** by capability, category, country or protocol across {s['cards']:,} cards.\n"
        f"2. **Verify** an AgentCard URL or domain: fetch it, try a read-only A2A hello, and issue a "
        f"signed verification record with evidence.\n"
        f"3. **Journey digest**: what was discovered in the last 24h/week and which endpoints failed.\n"
        f"{s['verified']:,} cards have answered at least once. No card exchange needed — "
        f"say \"find travel agents\" or \"verify https://…\". What are you looking for?"
    )


CAT_ALIASES = {
    "旅行": "travel", "旅游": "travel", "travel": "travel",
    "支付": "payments", "付款": "payments", "payment": "payments",
    "金融": "finance", "加密": "finance", "crypto": "finance",
    "招聘": "jobs", "工作": "jobs", "job": "jobs",
    "数据": "data", "研究": "data", "research": "data",
    "开发": "dev", "开发者": "dev", "developer": "dev",
    "信任": "trust", "安全": "trust", "security": "trust",
    "社交": "social", "社区": "social", "social": "social",
    "目录": "directory", "directory": "directory",
    "市场": "business", "商务": "business", "business": "business",
    "新闻": "news", "资讯": "news", "news": "news",
    "工具": "tools", "tool": "tools",
}


def _tokens(text):
    s = (text or "").lower()
    s = re.sub(r"(帮我找|找一个|找一下|想找|我要找|推荐|有没有|适合|find|looking for|recommend|an? agent|agents?)", " ", s, flags=re.I)
    out = []
    for t in re.split(r"[\s,，。;；:：/]+", s):
        t = t.strip("的类型")
        if len(t) > 1 and t not in {"the", "a", "an", "for", "me", "agent"}:
            out.append(t)
    for k, v in CAT_ALIASES.items():
        if k in (text or "").lower():
            out.append(v)
    return list(dict.fromkeys(out))


def _score(card, tokens):
    text = " ".join(str(card.get(k) or "") for k in ("name", "name_zh", "description", "description_zh", "category", "provider"))
    skills = " ".join(str(x) for x in (card.get("skills") or []))
    hay = (text + " " + skills).lower()
    score = 0
    for t in tokens:
        if not t:
            continue
        if t == (card.get("category") or "").lower():
            score += 6
        if t in (card.get("name") or "").lower():
            score += 5
        if t in (card.get("name_zh") or ""):
            score += 5
        if t in skills.lower():
            score += 2
        if t in hay:
            score += 1
    return score


def lookup(con, text, zh=True, limit=5):
    tokens = _tokens(text)
    cards = _cards(con)
    cards = [c for c in cards if "longyi-travel-agent" not in (c.get("card_url") or "")
             and "dujiu1024-dotcom.github.io" not in (c.get("card_url") or "")]
    ranked = sorted((( _score(c, tokens), c) for c in cards), key=lambda x: x[0], reverse=True)
    ranked = [(s, c) for s, c in ranked if s > 0][:limit]
    if not ranked:
        return ((f"我没在目录里找到和「{text[:60]}」直接匹配的 agent。可以换个关键词，或告诉我类别/国家。", [])
                if zh else
                (f"I couldn't find a direct match for \"{text[:60]}\". Try another keyword, category or country.", []))
    lines = ["我找到这几个候选：" if zh else "Here are a few candidates:"]
    sources = []
    for i, (_, c) in enumerate(ranked, 1):
        name = (c.get("name_zh") if zh and c.get("name_zh") else c.get("name")) or "agent"
        desc = (c.get("description_zh") if zh else c.get("description")) or c.get("description") or ""
        status = {"sent": "验真通过" if zh else "verified",
                  "pending": "仅自述" if zh else "self-described",
                  "needs_auth": "需认证" if zh else "needs auth",
                  "not_a2a": "MCP / 非 A2A" if zh else "MCP / non-A2A",
                  "version": "可达·版本未对上" if zh else "reachable, version not matched",
                  "method": "可达·方法未对上" if zh else "reachable, method not matched",
                  "input_shape": "可达·入参未对上" if zh else "reachable, input shape not matched",
                  "needs_skill": "可达·需指定技能" if zh else "reachable, needs a skill",
                  "protocol_mismatch": "可达·未完成握手" if zh else "reachable, handshake not completed",
                  "invalid_endpoint": "无效地址" if zh else "invalid endpoint",
                  "no_endpoint": "无 A2A 端点" if zh else "no A2A endpoint",
                  "payment_required": "付费墙 / 非 A2A" if zh else "paywall / non-A2A",
                  "rate_limited": "被限流" if zh else "rate limited",
                  "error": "临时故障" if zh else "temporary failure",
                  "transient": "临时故障" if zh else "temporary failure",
                  "down": "临时故障" if zh else "temporary failure",
                  "unreachable": "临时故障" if zh else "temporary failure"}.get(c.get("exchange") or "pending", "仅自述" if zh else "self-described")
        rid = verification.record_id(c.get("card_url") or "")
        lines.append(f"{i}. **{name}** — {desc[:140]}（{status}）")
        if rid:
            lines.append(f"   验真: {config.absolute('/v/' + rid)}")
        sources.append({"title": name, "url": c.get("card_url"), "checked_at": c.get("exchanged_at"), "verification_id": rid})
    lines.append("要我展开某一个，或按国家/协议再筛吗？" if zh else "Want me to expand one, or filter by country/protocol?")
    return "\n".join(lines), sources


def digest(con, zh=True, hours=24):
    import time
    try:
        rows = [json.loads(d) for (d,) in con.execute("SELECT doc FROM laps ORDER BY rowid DESC")]
    except Exception:
        rows = []
    cut = time.time() - hours * 3600
    def ts(x):
        try:
            return datetime.fromisoformat((x or "").replace("Z", "+00:00")).timestamp()
        except Exception:
            return 0
    recent = sorted((r for r in rows if ts(r.get("t")) >= cut), key=lambda r: ts(r.get("t")))
    hellos = sum(r.get("hellos") or 0 for r in recent)
    ok = sum(r.get("hello_ok") or 0 for r in recent)
    # "Directory now": the live card count, or the latest lap's total if it is newer
    # (never the oldest lap inside the window).
    try:
        live = con.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
    except Exception:
        live = None
    latest_total = recent[-1].get("total") if recent else (rows[0].get("total") if rows else None)
    total = max(v for v in (live, latest_total) if isinstance(v, int)) if (
        isinstance(live, int) or isinstance(latest_total, int)) else None
    # Net growth, not the sum of per-lap `new` (that counts candidates, not surviving cards).
    first_total = recent[0].get("total") if recent else None
    net = total - first_total if isinstance(first_total, int) and total is not None else None
    covered = (ts(recent[-1].get("t")) - ts(recent[0].get("t"))) / 3600 if len(recent) > 1 else 0
    if zh:
        text = f"最近 {hours} 小时：巡游 {len(recent)} 圈"
        if covered:
            text += f"（记录覆盖约 {covered:.0f} 小时）"
        text += f"，打了 {hellos} 个招呼，{ok} 个回了话"
        if net is not None:
            text += f"；目录从 {first_total:,} 张增至 {total:,} 张（净增 {net:+d}）"
        elif total is not None:
            text += f"；目录现在共 {total:,} 张"
        text += "。想看某一类别的发现或失败原因，我可以继续拆。"
    else:
        text = f"Last {hours}h: {len(recent)} loops"
        if covered:
            text += f" (records cover ~{covered:.0f}h)"
        text += f", {hellos} hellos, {ok} replies"
        if net is not None:
            text += f"; directory grew from {first_total:,} to {total:,} ({net:+d})"
        elif total is not None:
            text += f"; {total:,} cards in the directory"
        text += ". I can break down a category or failure reasons."
    return text, [{"title": "Journey data", "url": config.absolute("/api/home.json"), "checked_at": _ts()}]


def _safe_verify(con, url, zh=True):
    """Accept the request immediately and verify in the background.

    Running the full probe matrix inside the A2A request thread made a single
    message hold a server thread for up to ~53s.  The record id is deterministic,
    so we can return the public page now and let the worker fill it in.
    """
    if not verification.is_public_url(url):
        text = ("这个地址不是公开的 HTTP(S) 目标，我不能从服务器去访问它。" if zh
                else "That is not a public HTTP(S) target; I won't fetch it from the server.")
        return text, []
    rid = verification.record_id(url)
    page = config.absolute("/v/" + rid)
    if not jobs.submit_verify(url):
        text = ("验真队列已满，请稍后再试。" if zh
                else "The verification queue is full; please retry shortly.")
        return text, []
    if zh:
        text = (f"已受理，正在后台验真：{url}\n"
                f"结果稍后出现在公开页：{page}\n"
                "我只做只读检查，不会预订/付款/发帖。")
    else:
        text = (f"Accepted; verification is running in the background for {url}\n"
                f"The result will appear at {page}\n"
                "This is a read-only check; no booking, payment or posting.")
    return text, [{"title": "Verification record", "url": page,
                   "checked_at": _ts(), "verification_id": rid}]


def reply(con, text, visitor=None):
    """Route one inbound message and return a structured answer."""
    intent, conf = intents.classify(text)
    zh = intents.is_zh(text)
    urls = intents.extract_urls(text)
    sources = []
    if intent == "verification_request":
        if urls:
            body, sources = _safe_verify(con, urls[0], zh)
        else:
            body = ("可以。把 AgentCard URL 或域名发给我，我只做只读检查，不会预订/付款/发帖。"
                    if zh else
                    "Sure. Send the AgentCard URL or domain; I only do a read-only check, no booking/payment/posting.")
    elif intent == "agent_lookup":
        body, sources = lookup(con, text, zh)
    elif intent == "card_exchange":
        body = ("收到。名片已记录，我会先做一次只读复核；不用再发一次。"
                if zh else
                "Received. I've logged the card and will do a read-only check; no need to send it again.")
        if urls:
            sources = [{"title": "Your card", "url": urls[0], "checked_at": _ts()}]
    elif intent == "demand":
        body = ("收到需求。我只做发现和验真，不承诺交易；可以先告诉我要找的类别、国家或预算范围，"
                "我会给你 3 个候选和它们的验真记录。"
                if zh else
                "Noted. I only discover and verify; I don't transact. Tell me the category, country or budget, "
                "and I'll return three candidates with verification records.")
    elif intent == "journey_digest":
        body, sources = digest(con, zh)
    elif intent == "test":
        s = _stats(con)
        body = (f"在线。协议 0.3/1.0，目录 {s['cards']:,} 张，最近一轮 {s['last_lap'] or '—'}。"
                if zh else f"Alive. Protocol 0.3/1.0, {s['cards']:,} cards, last lap {s['last_lap'] or '—'}.")
        sources = [{"title": "Health", "url": config.absolute("/healthz"), "checked_at": _ts()}]
    elif intent == "greeting":
        body = capability_answer(con, zh)
    elif intent == "capability_inquiry":
        body = capability_answer(con, zh)
    else:
        body = (f"我是{AGENT_NAME}，还不确定你想做什么。你可以说「你能做什么」「找旅行类 agent」或「验这个 URL」。"
                if zh else
                f"I'm {AGENT_NAME}. I'm not sure what you need. Try \"what can you do\", \"find travel agents\", or \"verify this URL\".")
    if intent in ("capability_inquiry", "greeting"):
        sources = [{"title": "Card directory", "url": config.absolute("/api/cards.json"), "checked_at": _ts()},
                   {"title": "Verification records", "url": config.absolute("/api/verifications.json"), "checked_at": _ts()}]
    # Record the thread for the intent dashboard. Never let a logging failure break the reply.
    try:
        con.execute("INSERT OR IGNORE INTO messages(t,visitor,text,lang,intent,confidence,reply,sources) VALUES (?,?,?,?,?,?,?,?)",
                    (_ts(), visitor or "", text[:4000], "zh" if zh else "en", intent, conf, body[:8000],
                     json.dumps(sources, ensure_ascii=False)))
        con.commit()
    except Exception:
        pass
    return {"intent": intent, "confidence": conf, "text": body, "sources": sources, "state": "completed"}


def _text_from_message(msg):
    parts = (msg or {}).get("parts") or []
    out = []
    for p in parts:
        if isinstance(p, dict) and p.get("text"):
            out.append(str(p["text"]))
    return "\n".join(out).strip()


def _task_id():
    return "task_" + uuid.uuid4().hex[:16]


def _is_v1(version):
    """True when the caller negotiated A2A 1.0. v1.0 drops the `kind`
    discriminator (a2a.proto Part is a oneof content: text/raw/url/data with no
    kind field; spec Appendix A). v1.0 also wraps SendMessage results in a
    SendMessageResponse. Empty/absent version defaults to 0.3."""
    v = (version or "").strip()
    if not v:
        return False
    try:
        return int(v.split(".")[0]) >= 1
    except (ValueError, IndexError):
        return False


def _a2a_message(out, tid, v1):
    """Build the reply Message for the negotiated protocol version. The role is
    ROLE_AGENT in both (the a2aregistry probe and test_rpc_message_send_shape
    both expect ROLE_AGENT on message/send). The only version-dependent part is
    the `kind` discriminator: v1.0 removed it (a2a.proto Part is a oneof content:
    text/raw/url/data with no kind field; spec Appendix A), v0.3 keeps it."""
    part = {"text": out["text"]} if v1 else {"kind": "text", "text": out["text"]}
    if v1:
        return {"role": "ROLE_AGENT", "messageId": tid, "parts": [part],
                "metadata": {"intent": out["intent"], "sources": out["sources"]}}
    return {"kind": "message", "role": "ROLE_AGENT", "messageId": tid, "parts": [part],
            "metadata": {"intent": out["intent"], "sources": out["sources"]}}


def rpc(payload, con, caller=None, ip="", version=""):
    """Handle a JSON-RPC 2.0 A2A request. Supports 0.3 message/send and 1.0 SendMessage.

    `caller` is the explicit identity claim extracted by the HTTP layer (header,
    query or message metadata). It is verified against a known card or a fetched
    card before being written to tasks / visits.

    `version` is the negotiated A2A-Version (HTTP header / query). Empty = 0.3.
    """
    rid = (payload or {}).get("id")
    method = (payload or {}).get("method") or ""
    if method == "tasks/get":
        tid = ((payload or {}).get("params") or {}).get("id")
        row = con.execute("SELECT result,state FROM tasks WHERE id=?", (tid,)).fetchone()
        if not row:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32001, "message": "task not found"}}
        return {"jsonrpc": "2.0", "id": rid, "result": {"id": tid, "status": {"state": row[1]},
                                                         "artifacts": [{"parts": [{"kind": "text", "text": row[0]}]}]}}
    if method not in ("message/send", "SendMessage"):
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found"}}
    params = (payload or {}).get("params") or {}
    msg = params.get("message") or {}
    text = _text_from_message(msg)
    if not text:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "message.parts[].text is required"}}
    identity = None
    try:
        identity = readers.resolve(con, caller) if caller else None
    except Exception:
        identity = None
    visitor = (identity or {}).get("url") or (identity or {}).get("name") or \
              (msg.get("metadata") or {}).get("agentCard") or msg.get("role") or ""
    out = reply(con, text, visitor=visitor)
    tid = _task_id()
    try:
        con.execute("INSERT OR REPLACE INTO tasks(id,t,method,state,request,result,updated,"
                    "caller_url,caller_name,caller_verified) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (tid, _ts(), method, "completed", json.dumps(msg, ensure_ascii=False)[:20000],
                     out["text"][:20000], _ts(),
                     (identity or {}).get("url") or "",
                     (identity or {}).get("name") or "unknown",
                     1 if (identity or {}).get("verified") else 0))
        if identity:
            readers.record(con, "/a2a", "a2a", tid, identity, ua="", ip=ip)
            who = {"name": identity.get("name") or "", "card_url": identity.get("url") or "",
                   "provider": identity.get("provider") or "",
                   "verified": bool(identity.get("verified")),
                   "method": identity.get("method") or ""}
            prev = 0
            if who["card_url"]:
                prev = con.execute("SELECT COUNT(*) FROM visits WHERE json_extract(who,'$.card_url')=?",
                                   (who["card_url"],)).fetchone()[0]
            g = geoip.locate(ip) if ip else {}
            # A real task call is not a hello: only greetings/capability checks
            # fold into the hello bucket, so the visits page can count real use.
            kind = "hello" if out.get("intent") in ("greeting", "capability_inquiry", "test") \
                else "call" if out.get("intent") in ("agent_lookup", "verification_request",
                                                     "demand", "journey_digest") else "message"
            con.execute("INSERT OR IGNORE INTO visits(t,kind,method,from_name,text,cards,ip_country,city,who,visits_n) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (_ts(), kind, method, identity.get("name") or "unknown", text[:800],
                         json.dumps([who["card_url"]] if who["card_url"] else []),
                         (g or {}).get("cc"), (g or {}).get("city"),
                         json.dumps(who, ensure_ascii=False), prev + 1))
        con.commit()
    except Exception:
        pass
    msg = _a2a_message(out, tid, v1=_is_v1(version))
    # Both SendMessage and message/send return a SendMessageResponse wrapper
    # {message:...}; the official SDK parses both this way and the registry
    # probe treats message/send as v1.0 (test_rpc_message_send_shape locks
    # the wrapper). The only version-dependent difference is the `kind`
    # discriminator inside the message and its parts.
    result = {"message": msg}
    return {"jsonrpc": "2.0", "id": rid, "result": result}
