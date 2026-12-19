"""Static site layer, called from exchange.build_static():
- enrich the slim export with verification status, reason, price, provenance (strategy / via / hop) and a slug
- write one detail page per card at a/<slug>.html (only rewritten when its content changes)
- write small JSON files for the itinerary home (api/home.json) and the encounters page (api/encounters.json)
Kept dependency-free and fast (~2000 cards in well under 10s)."""
import hashlib, html, json, os, re, sqlite3, time, urllib.parse

import atlas
import config
import db, fsutil, sitefacts, verification
import status as vstatus

HERE = os.path.dirname(os.path.abspath(__file__))
DBPATH = os.path.join(HERE, "data", "agent.db")

# ---------- verification ----------
REASON_BASE = {
    "non_a2a": ("不是 A2A 协议", "not an A2A protocol"),
    "no_endpoint": ("没有可用的 A2A 端点", "no usable A2A endpoint"),
    "protocol_mismatch": ("可达，但这次没敲对门（需按其接口调用）", "reachable, but our call missed its door"),
    "version_mismatch": ("可达，只是版本没对上", "reachable, only the version did not match"),
    "method_mismatch": ("可达，只是方法名没对上", "reachable, only the method name did not match"),
    "input_shape_mismatch": ("可达，只是入参没对上", "reachable, only the input shape did not match"),
    "needs_skill": ("可达，只需指定技能", "reachable, only needs a skill id"),
    "invalid_endpoint": ("地址不是绝对的 http(s) URL", "not an absolute http(s) URL"),
    "auth_required": ("端点要求认证", "endpoint requires authentication"),
    "payment_required": ("付费墙 / 非 A2A", "paywall / non-A2A"),
    "rate_limited": ("被对方限流", "rate limited by the target"),
    "transient": ("临时故障", "temporary failure"),
    "unreachable": ("网络不可达", "unreachable"),
    "dormant": ("长期没有 A2A 通话", "no A2A call for a long time"),
}


def _attempt_status(a):
    note = str(a.get("detail") or a.get("note") or "")
    code = a.get("http_status")
    if isinstance(code, int):
        note = f"HTTP {code} {note}"
    return vstatus._from_evidence(note, [a])


def _attempt_line(a):
    method = a.get("method") or "A2A"
    code = a.get("http_status")
    detail = re.sub(r"\s+", " ", str(a.get("detail") or a.get("note") or "")).strip()
    head = f"{method} → HTTP {code}" if code else f"{method} → {a.get('state') or 'no response'}"
    return re.sub(r"\s+", " ", head + (": " + detail if detail else ""))[:150]


def reason(c):
    """Short human reason, taken from the same judgement as the badge.

    The status decides the category; only an evidence line that classifies to
    that same status is appended, so a card cannot show `rate_limited` while
    quoting an unrelated HTTP 400.
    """
    st = verify(c)
    if st in ("verified", "self_described", "self_node"):
        return ""
    base = REASON_BASE.get(st, ("", ""))[0]
    probe = c.get("probe") or {}
    attempts = probe.get("attempts") or c.get("attempts") or []
    for a in attempts:
        code = a.get("http_status")
        if str(a.get("state") or "") in ("ok", "skipped") or isinstance(code, int) and 200 <= code < 300:
            continue
        try:
            if _attempt_status(a) != st:
                continue
        except Exception:
            continue
        line = _attempt_line(a)
        if line:
            return re.sub(r"\s+", " ", (base + " · " + line) if base else line)[:160]
    note = str(c.get("exchange_note") or "")
    for seg in note.split(" | "):
        seg = seg.strip()
        if not seg:
            continue
        if vstatus._from_evidence(seg, attempts) == st:
            return re.sub(r"\s+", " ", (base + " · " + seg) if base else seg)[:160]
    return base or note[:120]

def verify(c):
    """The shared 12-state vocabulary; a card may already carry a judged status."""
    pp = (c.get("protocol_actual") or "").lower()
    if "mcp" in pp or "non-a2a" in pp:
        # Observed to speak MCP (or another non-A2A): it never answers A2A
        # message/send, so separate it from A2A cards regardless of a stale
        # status recorded before the split.
        return "mcp_endpoint"
    if c.get("status"):
        return vstatus.key(c["status"])
    return vstatus.classify_card(c)

PRICE = [re.compile(r"\$\s?\d+(?:\.\d+)?(?:\s?(?:/|per)\s?(?:call|request|req|query|task|run|month|mo|1k|k|message|msg|page|minute|min))?", re.I),
         re.compile(r"(?<![\w.])\d+(?:\.\d+)?\s?USDC(?:\s?(?:/|per)\s?\w+)?", re.I)]
def price(c):
    txt = " ".join([c.get("description") or ""] + [str(s) for s in (c.get("skills") or [])])
    for rx in PRICE:
        m = rx.search(txt)
        if m: return m.group(0).strip()
    if re.search(r"\bx402\b", txt, re.I): return "x402"
    return None

def slug(c):
    s = re.sub(r"[^a-z0-9]+", "-", (c.get("name") or "").lower()).strip("-")[:40].strip("-") or "agent"
    return s + "-" + hashlib.sha1((c.get("card_url") or "").encode()).hexdigest()[:6]

# ---------- provenance ----------
def _host(u):
    try: return (urllib.parse.urlparse(u or "").hostname or "").removeprefix("www.")
    except Exception: return ""

def provenance(cards, con):
    fr = {}
    if con:
        for u, s, d, st in con.execute("SELECT url, source, depth, strategy FROM frontier WHERE kind='card'"): fr[u] = (s, d, st)
    out = {}
    for c in cards:
        rows = [fr[u] for u in [c.get("card_url")] + list(c.get("aliases") or []) if u in fr]
        rows = [r for r in rows if r[0] != "own-directory"]
        rows.sort(key=lambda r: (r[1] if r[1] is not None else 9))
        src = str(c.get("source") or "")
        if rows and rows[0][2]:
            s, d, st = rows[0]; s = s or ""
            m = re.search(r"https?://[^\s|]+", s); via = m.group(0) if m else ""
            hm = re.search(r"\b([a-z0-9-]+(?:\.[a-z0-9-]+)+\.[a-z]{2,})\b", s.lower())
            vh = _host(via) or (hm.group(1).removeprefix("www.") if hm else s.split(":")[-1].strip()[:60])
            out[c["card_url"]] = {"strategy": st, "via": vh or None, "via_url": via or None, "hop": d}
            continue
        # fall back to the card's own source label ("registry:", "crawl:host", "agentpeering.com", "roaming")
        k, _, rest = src.partition(":")
        if rest or src.endswith(":"):
            st = {"registry": "registry", "crawl": "crawl", "github": "github", "link": "link", "subdomain": "subdomain",
                  "peer": "peer", "search": "search", "awesome": "awesome", "sitemap": "sitemap",
                  "common-crawl": "common-crawl", "startup": "startup", "handed-over": "handed-over"}.get(k, k or None)
            via = rest or None
        elif src == "roaming": st, via = "roaming", None
        elif src: st, via = "registry", src
        else: st, via = None, None
        hop = rows[0][1] if rows else (0 if st == "registry" else None)
        out[c["card_url"]] = {"strategy": st, "via": via, "via_url": ("https://" + via) if via and "." in via and "/" not in via else None, "hop": hop}
    return out

def enrich_slim(cards, slim):
    """Add verification / provenance fields to the slim export (in place)."""
    try: con = sqlite3.connect(f"file:{DBPATH}?mode=ro", uri=True)
    except Exception: con = None
    try: prov = provenance(cards, con)
    except Exception as e: print("provenance failed:", e); prov = {}
    for c, s in zip(cards, slim):
        p = prov.get(c["card_url"]) or {}
        st = verify(c)
        cs = vstatus.causes(c)
        s.update({"slug": slug(c), "verify": st, "reason": reason(c), "exchanged_at": c.get("exchanged_at"),
                  "causes": cs, "secondary_status": cs[1] if len(cs) > 1 else "",
                  "last_checked": c.get("exchanged_at") or c.get("last_seen"),
                  "next_retry": c.get("next_retry") or vstatus.next_retry_from(c),
                  "retry_after_seconds": c.get("retry_after_seconds") or 0,
                  "price": price(c), "strategy": p.get("strategy"), "via": p.get("via"), "hop": p.get("hop"),
                  "protocol_actual": c.get("protocol_actual"), "blocked_step": c.get("blocked_step"),
                  "tries": (c.get("probe") or {}).get("tries"), "probe": c.get("probe"),
                  "exchange_reply": c.get("exchange_reply"),
                  "tier": c.get("verify_tier") or "unknown",
                  "skill_checked": c.get("skill_checked") or "",
                  "skill_executed": c.get("skill_executed"),
                  "skill_summary": c.get("skill_summary") or "",
                  "authorization": c.get("probe_authorization") or
                                   ("sandbox" if (c.get("capability") or {}).get("sandbox") else "not_requested"),
                  "vid": verification.record_id(c.get("card_url") or "")})
    return con

# ---------- detail pages ----------
STRAT = {"registry": ("A2A 注册表", "an A2A registry"), "link": ("别处的链接", "a link elsewhere"), "crawl": ("顺着网页爬到", "crawling pages"),
         "peer": ("同伴的访客/友链页", "a peer's guestbook / links"), "visitor": ("来访者留下的线索", "a visitor's message"),
         "subdomain": ("探测子域名", "probing subdomains"), "ct-log": ("证书透明日志", "certificate logs"), "github": ("GitHub 搜索", "GitHub search"),
         "search": ("开放网络搜索", "open-web search"), "awesome": ("公开清单/工具目录", "a public list / directory"),
         "sitemap": ("站点 sitemap / llms.txt", "a site sitemap / llms.txt"),
         "common-crawl": ("Common Crawl 快照", "a Common Crawl snapshot"),
         "startup": ("创业公司调研", "startup research"),
         "handed-over": ("别的 agent 递来", "handed over by an agent"), "roaming": ("沿途漫游", "roaming")}
VB = {k: (v[0], v[1], v[2], v[3]) for k, v in
      {key: vstatus.STATUS[key] for key in vstatus.ORDER}.items()}
TIER = {"L1": ("L1 握手通过", "L1 handshake"),
        "L2": ("L2 只读调用成功", "L2 read-only call succeeded"),
        "L3": ("L3 仅参数校验（未执行）", "L3 parameter check only (not executed)")}
AUTH = {"not_requested": ("未申请", "Not requested"),
        "requested": ("已申请", "Requested"),
        "authorized": ("已授权", "Authorized"),
        "denied": ("已拒绝", "Denied"),
        "sandbox": ("对方声明沙盒", "Declared sandbox")}
e = lambda x: html.escape(str(x if x is not None else ""), quote=True)
def cardver():
    # Keep a neutral data hook in generated pages; deploy/stamp_site_facts.py
    # fills it from the installed Agent Card at release time.
    return '<span data-site-version>%s</span>' % (
        "v" + e(config.agent_card_version()) if config.agent_card_version() else "—")
def L(zh, en): return f'<span class="zh">{zh}</span><span class="en">{en}</span>'

CSS = """.detail{max-width:1040px;overflow-wrap:anywhere}
.crumb{font:400 10px/1 var(--mono);letter-spacing:.12em;color:var(--faint);margin-bottom:16px}
.crumb b{color:var(--dim);font-weight:400}.crumb i{font-style:normal;margin:0 7px;color:var(--line2)}
.detail h1{font:700 clamp(26px,3.2vw,38px)/1.2 var(--sans);letter-spacing:-.02em;margin:10px 0 6px;color:#e6f0f3;word-break:break-word}
.detail h2{font:400 9px/1 var(--mono);letter-spacing:.14em;text-transform:uppercase;color:var(--faint);margin:26px 0 8px}
.sub{color:var(--dim);font-size:11.5px;font-family:var(--mono);line-height:1.8}
.b{display:inline-block;font:600 8.5px/1.6 var(--mono);letter-spacing:.05em;border:1px solid currentColor;padding:1px 7px}
.pill{display:inline-block;font:400 9px/1.6 var(--mono);border:1px solid var(--line2);color:var(--dim);padding:1px 6px;margin:0 5px 5px 0}
.box{background:var(--panel);border:1px solid var(--line);padding:12px 14px;margin-top:10px;font-size:12px;color:var(--txt);line-height:1.8}
dl{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:5px 14px;margin:0}dt{font:400 9px/1.9 var(--mono);letter-spacing:.06em;color:var(--faint);text-transform:uppercase}dd{margin:0;word-break:break-all;font-size:11.5px}
pre{background:#070b0d;border:1px solid var(--line);color:var(--dim);padding:12px;overflow:auto;font:400 9.5px/1.6 var(--mono);white-space:pre-wrap;word-break:break-all}
code{background:#070b0d;border:1px solid var(--line);padding:1px 5px;color:var(--cyan);font-family:var(--mono);font-size:10px;word-break:break-all}
button.cp{border:1px solid var(--line2);background:none;color:var(--dim);padding:2px 7px;cursor:pointer;font:400 9px/1.4 var(--mono)}
ul.sim{padding-left:18px;font-size:11.5px}ul.sim a{color:var(--txt)}
html[data-l=zh] .en,html[data-l=en] .zh{display:none}"""

def probe_block(c):
    """A readable trail for a card that answered but did not complete a call."""
    probe = c.get("probe") or {}
    atts = probe.get("attempts") or []
    if not atts and not (c.get("blocked_step") or c.get("protocol_actual")):
        return ""
    proto = c.get("protocol_actual") or probe.get("protocol") or "—"
    blocked = c.get("blocked_step") or probe.get("blocked_step") or "—"
    rows = "".join(
        '<div><span class="pm">%s</span> <span class="pu">%s</span> → <b>%s</b>%s%s%s</div>' % (
            e(a.get("method") or "?"), e(a.get("url") or ""), e(a.get("state") or "?"),
            (" · HTTP " + e(a.get("http_status"))) if a.get("http_status") else "",
            (" · " + e(a.get("protocol"))) if a.get("protocol") else "",
            (" · " + e(a.get("note"))) if a.get("note") else "")
        for a in atts)
    return (
        f'<h2>{L("探测过程","What was tried")}</h2>'
        f'<div class="panel probe"><div class="probe-meta">'
        f'<div><span class="lbl">{L("对方协议","Their protocol")}</span><b>{e(proto)}</b></div>'
        f'<div><span class="lbl">{L("卡在哪一步","Blocked at")}</span><b>{e(blocked)}</b></div>'
        f'<div><span class="lbl">{L("试过","Tried")}</span><b>{len(atts)}</b></div></div>'
        f'{f"<div class=tries>{rows}</div>" if rows else ""}</div>')


def reply_block(c):
    """What the other agent actually sent back, how many times, and the last receipt."""
    r = c.get("exchange_reply") or {}
    n = int(r.get("count") or 0)
    if not n:
        return ""
    last = r.get("last") or {}
    when = (last.get("t") or "")[:16].replace("T", " ")
    meta = (f'{e(last.get("method") or "A2A")} → HTTP {e(str(last.get("http") or "—"))}'
            f' · {e(last.get("state") or "")}' + (f' · {e(when)}' if when else ""))
    text = str(last.get("text") or "")
    return (
        f'<h2>{L("对方回复","Their reply")}</h2>'
        f'<div class="panel"><div class="ph"><span class="sq"></span>'
        f'{L("回复次数","Replies")} {n} · {L("尝试","Attempts")} {int(r.get("attempts") or 0)}'
        f'<span class="r">{e(last.get("state") or "")}</span></div>'
        f'<div class="crednote">{meta}</div>'
        + (f'<pre>{e(text[:500])}</pre>' if text else "")
        + '</div>')


def site(c):
    """A human homepage only: no card JSON, A2A/MCP endpoint or our detail page."""
    u = str(c.get("website") or "").strip()
    if not re.match(r"https?://", u, re.I): return ""
    if u in (c.get("card_url"), c.get("endpoint")): return ""
    if re.search(r"(/\.well-known|/a2a\b|/api/|/mcp\b|\.(json|md|txt|ya?ml)(\?|$))", u, re.I): return ""
    return u


def provider_site(c):
    """Hostname of the platform the card is hosted on (provider_site), or ''."""
    u = str(c.get("provider_site") or "").strip()
    if not u: return ""
    return re.sub(r"^https?://", "", u, flags=re.I).split("/")[0].lower()


# Fields whose change is worth telling search engines about. Probe timestamps,
# next-retry hints, attempt trails and raw replies change on every lap but do
# not represent a material edit to the indexable card page.
SEO_CONTENT_FIELDS = (
    "name", "name_zh", "description", "description_zh", "category", "provider",
    "endpoint", "website", "card_url", "skills", "protocol", "verify",
    "secondary_status", "tier", "authorization", "price", "vid", "skill_summary",
    "protocol_actual", "blocked_step",
)


def card_content_signature(c):
    payload = {k: c.get(k) for k in SEO_CONTENT_FIELDS}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


CONTENT_VERSION_FILE = os.path.join("data", "seo-content-versions.json")


def load_content_versions():
    """Load slug -> [signature, content_date] without reading every HTML page."""
    try:
        with open(os.path.join(HERE, CONTENT_VERSION_FILE), encoding="utf-8") as f:
            data = json.load(f)
        rows = data.get("versions", data) if isinstance(data, dict) else {}
        return {str(k): v for k, v in rows.items()
                if isinstance(v, (list, tuple)) and len(v) == 2}
    except (OSError, ValueError):
        return {}


def save_content_versions(versions):
    path = os.path.join(HERE, CONTENT_VERSION_FILE)
    payload = {"version": 1, "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "versions": versions}
    fsutil.atomic_write(path, json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


def detail_html(c, sim, base):
    vb = VB[c["verify"]]
    ep = c.get("endpoint") or ""
    curl = ""
    if ep:
        body = {"jsonrpc": "2.0", "id": 1, "method": "message/send", "params": {"message": {"role": "user", "messageId": "msg-1",
                "parts": [{"kind": "text", "text": "Hello! What can you do?"}]}}}
        curl = f"curl -s -X POST '{ep}' \\\n  -H 'Content-Type: application/json' \\\n  -d '{json.dumps(body, ensure_ascii=False)}'"
    st = STRAT.get(c.get("strategy") or "", None)
    hop = c.get("hop")
    via = c.get("via")
    why_zh = "它为什么被收录：" + (f"从 {e(via)} " if via else "") + (f"经「{st[0]}」" if st else "") + (f"，第 {hop} 跳发现" if hop is not None else "发现") + f"，{e((c.get('first_seen') or '')[:10])} 收进名片夹。"
    why_en = "Why it's here: found " + (f"via {e(st[1])} " if st else "") + (f"from {e(via)} " if via else "") + (f"at hop {hop}" if hop is not None else "") + f", collected {e((c.get('first_seen') or '')[:10])}."
    skill_names = [str(s) for s in (c.get("skills") or []) if s]
    skills = "".join(f'<span class="pill">{e(s)}</span>' for s in skill_names) or '<span class="sub">—</span>'
    tier = c.get("tier") or "unknown"
    auth = c.get("authorization") or "not_requested"
    tier_zh, tier_en = TIER.get(tier, ("—", "—"))
    auth_zh, auth_en = AUTH.get(auth, (auth, auth))
    skill_used = c.get("skill_checked") or (skill_names[0] if skill_names else "")
    sims = "".join(f'<li><a href="{e(s["slug"])}.html">{e(s["name"])}</a> <span class="b" style="color:{VB[s["verify"]][2]};background:{VB[s["verify"]][3]}">{L(VB[s["verify"]][0], VB[s["verify"]][1])}</span></li>' for s in sim)
    desc_en, desc_zh = c.get("description") or "", c.get("description_zh") or c.get("description") or ""
    name = c.get("name") or "agent"
    title = f"{name} · A2A Agent Card · 龍奕·网络巡游"
    ld = {"@context": "https://schema.org", "@type": "SoftwareApplication", "name": name, "description": desc_en[:300], "url": c.get("website") or ep or c.get("card_url"), "applicationCategory": "AI agent"}
    ld_json = json.dumps(ld, ensure_ascii=False).replace("</", "<\\/")
    # Compute outside the f-string: Python 3.10 rejects backslashes inside an
    # f-string expression, while 3.12 accepts them.
    verify_note = L(
        "验签：取记录 JSON（含 citation）。① 删掉 signature、citation、evidence.sha256、evidence.raw，按规范化 JSON（键排序、紧凑分隔符、UTF-8）计算 SHA-256，应等于 evidence.sha256；② 另删 signature、citation、evidence.raw（保留 evidence.sha256）即签名载荷；③ 按 signature.key_id 从 /.well-known/verification-key.json 的 keys 取公钥验证 signature.value。旧记录用已退役公钥仍可验。可直接运行的脚本见 <a href=\"/for-ai.md#verify-signature\">for-ai.md#verify-signature</a>。记录只读，不构成交易承诺。",
        "Verify: take the record JSON (citing block included). ① Remove signature, citation, evidence.sha256 and evidence.raw, canonicalise (sorted keys, compact separators, UTF-8) and SHA-256 it: it must equal evidence.sha256. ② Separately remove signature, citation and evidence.raw (keeping evidence.sha256) to get the signed payload. ③ Pick the key matching signature.key_id from keys at /.well-known/verification-key.json and verify signature.value. Retired-key records remain verifiable. Runnable checker: <a href=\"/for-ai.md#verify-signature\">for-ai.md#verify-signature</a>. Records are read-only, not a transaction promise.")
    return f"""<!doctype html><html lang="zh" data-l="zh"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(title)}</title><meta name="description" content="{e(desc_en[:180])}"><link rel="canonical" href="{base}a/{e(c['slug'])}.html">
<link rel="alternate" hreflang="zh-CN" href="{base}a/{e(c['slug'])}.html"><link rel="alternate" hreflang="en" href="{base}en/a/{e(c['slug'])}.html"><link rel="alternate" hreflang="x-default" href="{base}en/a/{e(c['slug'])}.html">
<link rel="alternate" type="application/json" href="{e(c['card_url'])}"><script type="application/ld+json">{ld_json}</script>
<link rel="stylesheet" href="../site.css"><link rel="stylesheet" href="style.css"><script>try{{var l=localStorage.getItem("lang");if(l!=="zh"&&l!=="en"){{var b=String((navigator.languages&&navigator.languages[0])||navigator.language||"").toLowerCase();l=/^zh\\b/.test(b)?"zh":"en"}}document.documentElement.dataset.l=l;document.documentElement.lang=l==="zh"?"zh-CN":"en"}}catch(_){{}}</script></head><body>
<aside class="rail">
  <a class="mark" href="../"><img class="logo" src="/logo-mark.png" alt="龍奕"><i>LONGYI</i></a>
  <nav aria-label="主导航">
    <a href="../"><b>01</b><span>{L("巡游","Journey")}</span></a>
    <a href="../verify.html"><b>02</b><span>{L("验真","Verify")}</span></a>
    <a href="../demand.html"><b>03</b><span>{L("需求墙","Demand wall")}</span></a>
    <a href="../cards.html"><b>04</b><span>{L("名片夹","Index")}</span></a>
    <a href="../visits.html"><b>05</b><span>{L("相遇","Encounters")}</span></a>
    <a href="../api.html"><b>06</b><span>{L("接口","API")}</span></a>
  </nav>
  <div class="foot"><span class="dot"></span>CARD<br>A2A NODE<br>{cardver()}</div>
</aside>
<header class="top">
  <div class="id"><img class="brandmark" src="/logo-mark.png" alt="">NOMAD//OPS <em>AGENT CARD</em></div>
  <div class="sp"></div>
  <div class="m">UTC+8</div>
  <div class="m">A2A NODE</div>
  <div class="live"><span class="pulse"></span>LIVE</div>
  <button class="lang" onclick="var l=document.documentElement.dataset.l==='zh'?'en':'zh';document.documentElement.dataset.l=l;document.documentElement.lang=l;localStorage.lang=l">中 / EN</button>
</header>
<nav class="mnav" aria-label="移动导航">
  <a href="../">01 {L("巡游","Journey")}</a><a href="../verify.html">02 {L("验真","Verify")}</a><a href="../demand.html">03 {L("需求墙","Demand wall")}</a><a href="../cards.html" aria-current="page">04 {L("名片夹","Index")}</a><a href="../visits.html">05 {L("相遇","Encounters")}</a><a href="../api.html">06 {L("接口","API")}</a><a href="../stats.html">07 {L("统计","Traffic")}</a><a href="/diary">08 {L("日记","Diary")}</a><a href="../ai-crawlers.html">09 {L("AI 收录","AI crawlers")}</a>
</nav>
<main class="wrap detail">
<div class="crumb"><b>LONGYI /</b><i>/</i>CREDENTIAL<i>/</i>{e(c['slug'])}</div>
<section class="page-head">
<div class="eyebrow"><span class="tag">SIGNED CREDENTIAL</span><span class="tag hot">● {L("可引用","CITABLE")}</span><span class="line"></span><span class="lbl">{L(c.get('category_label_zh',''), c.get('category_label_en',''))}{' · A2A ' + e(c['protocol']) if c.get('protocol') else ''}</span></div>
<h1>{e(name)}</h1>
<div class="credline"><span class="b" style="color:{vb[2]};background:{vb[3]}" title="{e(vstatus.meta(c['verify'])['explain_zh'])}">{e(vstatus.meta(c['verify'])['icon'])} {L(vb[0], vb[1])}</span><span class="sub">{L(c.get('category_label_zh',''), c.get('category_label_en',''))}{' · A2A ' + e(c['protocol']) if c.get('protocol') else ''}{' · ' + e(c['provider']) if c.get('provider') else ''}</span></div>
<div class="sub" style="margin-top:4px">{L(vstatus.meta(c['verify'])['explain_zh'], vstatus.meta(c['verify'])['explain_en'])}</div>
<div class="sub" style="margin-top:4px">{L("验真层级：","Tier: ")}<b>{L(tier_zh, tier_en)}</b> · {L("授权：","Authorization: ")}<b>{L(auth_zh, auth_en)}</b>{(' · ' + L("技能：","Skill: ") + e(skill_used)) if skill_used else ''}{(' · ' + L("结果：","Result: ") + e(c.get('skill_summary') or '')) if c.get('skill_summary') else ''}</div>
{f'<div class="sub" style="margin-top:4px">{L("同时还有：","Also: ")}<span class="b" style="color:{VB[c["secondary_status"]][2]};background:{VB[c["secondary_status"]][3]}">{e(vstatus.meta(c["secondary_status"])["icon"])} {L(VB[c["secondary_status"]][0], VB[c["secondary_status"]][1])}</span></div>' if c.get("secondary_status") in VB else ''}
{f'<div class="sub" style="margin-top:4px">{L("原因：","Reason: ")}{e(c["reason"])}</div>' if c.get("reason") else ''}
</section>

<h2>{L("凭证","Credential")}</h2>
<div class="panel"><div class="ph"><span class="sq"></span>STATUS · CHECK · EVIDENCE · SIGNATURE<span class="r">{e((c.get('exchanged_at') or c.get('first_seen') or '')[:10])}</span></div>
<div class="credgrid">
<div><span class="lbl">{L("状态","Status")}</span><b>{L(vb[0], vb[1])}</b></div>
<div><span class="lbl">{L("最近检测","Last check")}</span><b>{e((c.get('last_checked') or c.get('exchanged_at') or '—')[:16].replace('T',' '))}</b></div>
<div><span class="lbl">{L("下次重试","Next retry")}</span><b>{e(((c.get('next_retry') or vstatus.next_retry_at(c['verify'], c.get('last_checked') or c.get('exchanged_at'))) or '—')[:16].replace('T',' '))}</b></div>
<div><span class="lbl">{L("验真记录","Record")}</span><b>{f'<a href="/v/{e(c["vid"])}">/v/{e(c["vid"])} →</a>' if c.get("vid") else '—'}</b></div>
<div><span class="lbl">{L("证据 JSON","Evidence JSON")}</span><b>{f'<a href="/api/verifications/{e(c["vid"])}.json">JSON</a>' if c.get("vid") else '—'}</b></div>
<div><span class="lbl">{L("签名","Signature")}</span><b>{L("Ed25519 · 公钥","Ed25519 · public key")}</b></div>
<div><span class="lbl">{L("首次收录","First seen")}</span><b>{e((c.get('first_seen') or '')[:10])}</b></div>
</div></div>

<h2>{L("证据","Evidence")}</h2>
<div class="panel"><div class="credgrid">
<div><span class="lbl">{L("名片地址","Card URL")}</span><b><a href="{e(c['card_url'])}" rel="nofollow noopener">{e(c['card_url'])}</a></b></div>
{f'<div><span class="lbl">{L("官网","Website")}</span><b><a href="{e(site(c))}" target="_blank" rel="noopener">{e(site(c))} ↗</a></b></div>' if site(c) else (f'<div><span class="lbl">{L("托管于","Hosted on")}</span><b><a href="https://{e(provider_site(c))}" target="_blank" rel="noopener">{e(provider_site(c))} ↗</a></b></div>' if provider_site(c) else '')}
<div><span class="lbl">{L("A2A 端点","Endpoint")}</span><b>{e(ep or '—')}</b></div>
<div><span class="lbl">{L("证据文件","Evidence file")}</span><b>{f'<a href="/api/verifications/{e(c["vid"])}.json">/api/verifications/{e(c["vid"])}.json</a>' if c.get("vid") else '—'}</b></div>
<div><span class="lbl">{L("公钥","Public key")}</span><b><a href="../.well-known/verification-key.json">/.well-known/verification-key.json</a></b></div>
</div>
<div class="crednote">{verify_note}</div></div>

{probe_block(c)}
{reply_block(c)}
<h2>{L("调用示例","Call example")}</h2>
{f'<pre>{e(curl)}</pre>' if curl else f'<div class="empty"><span>{L("这张名片没有可调用的 A2A 端点。","This card has no callable A2A endpoint.")}</span></div>'}
{f'<h2>{L("相似 agent","Similar agents")}</h2><ul class="sim">{sims}</ul>' if sims else ''}

<h2>{L("说明","Notes")}</h2>
<div class="box"><div class="zh">{e(desc_zh)}</div><div class="en">{e(desc_en)}</div></div>
<div class="box sub">{L(why_zh, why_en)}</div>
<p class="sub"><a href="../cards.html">← {L("回到名片夹","Back to the directory")}</a> · <a href="../verify.html">{L("全部验真记录","All verification records")}</a> · <a href="../api.html">{L("接口","API")}</a></p>
</main><script src="../site.js"></script></body></html>
"""

def _en_mirror(page, slug, base):
    """The same card page under /en/, forced to English, with self-canonical URLs.

    Only home, the directory and card pages have an English mirror; links that
    would otherwise resolve under /en/ (verify, demand, CSS) are pointed at the
    root so nothing 404s.
    """
    p = page.replace('<html lang="zh" data-l="zh">', '<html lang="en" data-l="en">', 1)
    p = p.replace('<link rel="canonical" href="%sa/%s.html">' % (base, slug),
                  '<link rel="canonical" href="%sen/a/%s.html">' % (base, slug), 1)
    p = p.replace(' · 龍奕·网络巡游</title>', ' · Longyi · Network Cruiser</title>', 1)
    p = re.sub(r'<script>try\{var l=localStorage\.getItem\("lang"\).*?</script>',
               '<script>document.documentElement.dataset.l="en";document.documentElement.lang="en"</script>', p, count=1)
    p = p.replace('href="../site.css"', 'href="/site.css"')
    p = p.replace('href="style.css"', 'href="/a/style.css"')
    p = p.replace('src="../site.js"', 'src="/site.js"')
    for pg in ("verify.html", "demand.html", "visits.html", "api.html"):
        p = p.replace('href="../%s"' % pg, 'href="/%s"' % pg)
    p = p.replace('href="../.well-known/', 'href="/.well-known/')
    toggle = ('<button class="lang" onclick="try{localStorage.lang=\'zh\'}catch(_){};'
              'location.href=\'/a/%s.html\'">中 / EN</button>' % slug)
    p = re.sub(r'<button class="lang"[^>]*>中 / EN</button>', toggle, p, count=1)
    return p


def write_pages(slim, cat_labels, base):
    """a/<slug>.html (and the /en/a/ mirror) for every card; unchanged files are left alone."""
    d = os.path.join(HERE, "a"); os.makedirs(d, exist_ok=True)
    ed = os.path.join(HERE, "en", "a"); os.makedirs(ed, exist_ok=True)
    rank = {k: i for i, k in enumerate(vstatus.ORDER)}
    bycat = {}
    for s in slim: bycat.setdefault(s.get("category") or "other", []).append(s)
    for v in bycat.values(): v.sort(key=lambda s: (rank.get(s["verify"], 9), s.get("first_seen") or "", s["slug"]))
    keep, keep_en, written, changed = {"style.css"}, set(), 0, set()
    fsutil.atomic_write(os.path.join(d, "style.css"), CSS)
    today = time.strftime("%Y-%m-%d", time.gmtime())
    previous_versions = load_content_versions()
    versions = {}
    for s in slim:
        slug = s["slug"]
        zh_path = os.path.join(d, slug + ".html")
        existed = os.path.isfile(zh_path)
        signature = card_content_signature(s)
        previous = previous_versions.get(slug)
        first_seen = (s.get("first_seen") or "")[:10]
        if previous and previous[0] == signature and previous[1]:
            content_updated = previous[1]
        elif previous and previous[0] != signature:
            content_updated = today
        elif not existed:
            content_updated = first_seen or today
        else:
            # First release of the manifest: preserve the latest known probe
            # date as a stable baseline instead of marking every URL edited today.
            content_updated = (s.get("exchanged_at") or s.get("last_checked")
                               or first_seen or today)[:10]
        versions[slug] = [signature, content_updated]
        s["content_updated_at"] = content_updated
        sim = [x for x in bycat.get(s.get("category") or "other", []) if x is not s][:5]
        labels = cat_labels.get(s.get("category") or "other") or {}
        page = detail_html({**s, "category_label_zh": labels.get("zh", ""),
                            "category_label_en": labels.get("en", "")}, sim, base)
        material_change = (not existed) or bool(previous and previous[0] != signature)
        for folder, body, names in ((d, page, keep), (ed, _en_mirror(page, slug, base), keep_en)):
            p = os.path.join(folder, slug + ".html"); names.add(slug + ".html")
            try:
                with open(p, encoding="utf-8") as f:
                    if f.read() == body: continue
            except FileNotFoundError: pass
            fsutil.atomic_write(p, body)
            written += 1
        if material_change:
            changed.add(slug)
    for f in os.listdir(d):
        if f.endswith((".html", ".css")) and f not in keep: os.remove(os.path.join(d, f))
    for f in os.listdir(ed):
        if f.endswith(".html") and f not in keep_en: os.remove(os.path.join(ed, f))
    save_content_versions(versions)
    refresh_cards_shell(slim)
    return written, sorted(changed)


STATIC_CARDS_MARK = re.compile(r"<!--STATIC_CARDS_START-->.*?<!--STATIC_CARDS_END-->", re.S)


def _too_few(items, on_disk):
    """A read that saw well under half the detail pages is a partial read."""
    return on_disk >= 100 and len(items) * 2 < on_disk


def _keep_existing_block(existing, links):
    """True when a rebuild would shrink the crawlable index by more than half."""
    old = existing.count('href="a/')
    return old >= 100 and links.count('href="a/') * 2 < old


def refresh_cards_shell(slim):
    """Keep the crawlable directory index current between static deploys.

    Caddy serves APP_DIR/cards.html and APP_DIR/en/cards.html when present. The
    source shells retain their markers, so replacing only this block preserves
    the design, filters and bilingual metadata.
    """
    items = sorted({(str(s.get("name") or s.get("name_zh") or s["slug"]), s["slug"])
                    for s in slim if s.get("slug")}, key=lambda item: item[0].lower())
    # The detail pages on disk are the ground truth for the directory size: a
    # partial read of cards.json must not rewrite the index at all.
    try:
        on_disk = sum(1 for f in os.listdir(os.path.join(HERE, "a")) if f.endswith(".html"))
    except OSError:
        on_disk = 0
    if _too_few(items, on_disk):
        return
    try:
        inline = max(1, int(os.environ.get("CARDS_STATIC_INLINE", "300") or 300))
    except ValueError:
        inline = 300
    prefix = items[:inline]
    links = "".join('<li><a href="a/%s.html">%s</a></li>' % (html.escape(slug, quote=True), html.escape(name))
                    for name, slug in prefix)
    if len(items) > inline:
        more = len(items) - inline
        links += ('<li id="staticMore"><button type="button" onclick="expandStatic(this)" '
                  'data-total="%d"><span class="zh">展开全部 %s 条</span>'
                  '<span class="en">Show all %s</span></button></li>'
                  % (len(items), more, more))
    block = "<!--STATIC_CARDS_START-->%s<!--STATIC_CARDS_END-->" % links
    facts = sitefacts.facts(HERE)  # version + counts from the served files, never prose
    for rel in ("cards.html", os.path.join("en", "cards.html")):
        path = os.path.join(HERE, rel)
        try:
            with open(path, encoding="utf-8") as f:
                page = f.read()
        except OSError:
            continue
        match = STATIC_CARDS_MARK.search(page)
        if not match:
            continue
        # A build that only saw part of the directory must never shrink the
        # crawlable index: the release gate checks it, and a crawler hitting the
        # short version loses detail links.  Keep the previous block unless the
        # new one is at least half its size.
        if _keep_existing_block(match.group(0), links):
            continue
        updated = STATIC_CARDS_MARK.sub(lambda _: block, page, count=1)
        updated = sitefacts.stamp(updated, facts)
        if updated != page:
            fsutil.atomic_write(path, updated)

# ---------- home + encounters ----------
def _ts(s):
    import calendar
    try: return calendar.timegm(time.strptime(s, "%Y-%m-%dT%H:%M:%SZ"))
    except Exception: return 0

def home_and_encounters(slim, updated, con, w):
    now = time.time(); wk = now - 7 * 86400
    hosts = set()
    if con:
        try:
            for (u,) in con.execute("SELECT url FROM frontier WHERE tried_at > ?", (wk,)): hosts.add(_host(u))
            for (u,) in con.execute("SELECT url FROM pages WHERE fetched_at > ?", (wk,)): hosts.add(_host(u))
        except Exception as ex: print("week hosts failed:", ex)
    hosts.discard("")
    met = [s for s in slim if _ts(s.get("exchanged_at") or "") > wk]
    newc = [s for s in slim if _ts(s.get("first_seen") or "") > wk]
    okw = [s for s in met if s["exchange"] == "sent"]
    top = {}
    for s in newc:
        if s.get("via"): top[s["via"]] = top.get(s["via"], 0) + 1
    topvia = max(top.items(), key=lambda kv: kv[1]) if top else None
    keys = ("name", "name_zh", "slug", "card_url", "category", "description", "description_zh", "first_seen", "strategy", "via", "hop", "verify", "exchange", "country", "vid")
    latest = sorted(slim, key=lambda s: s.get("first_seen") or "", reverse=True)[:6]
    laps = []
    if con:
        try:
            for l in db.laps(con, 300):
                if _ts(l.get("t") or "") < now - 86400: continue
                laps.append({k: l.get(k) for k in ("t", "lap_started", "lap_end", "src", "new", "hellos", "hello_ok", "total", "unique", "probed", "known", "cooldown", "translated", "duplicates_merged", "visits_in")}
                            | {"pages_read": (l.get("explore") or {}).get("pages_read"), "frontier": (l.get("explore") or {}).get("frontier"), "frontier_todo": (l.get("explore") or {}).get("frontier_todo")})
        except Exception as ex: print("laps failed:", ex)
    laps.reverse()
    vc = {k: sum(1 for s in slim if s["verify"] == k) for k in VB}
    home = {"updated": updated, "count": len(slim), "verify": vc,
            "week": {"domains": len(hosts), "met": len({s["card_url"] for s in met}), "cards": len(newc), "handshakes_ok": len(okw), "top_via": topvia},
            "latest": [{k: s.get(k) for k in keys} for s in latest], "laps": laps,
            "recent_hellos": [{k: s.get(k) for k in ("name", "name_zh", "slug", "card_url", "exchange", "verify", "exchanged_at")} for s in sorted(met, key=lambda s: s.get("exchanged_at") or "", reverse=True)[:8]]}
    try: vis = json.load(open(os.path.join(HERE, "api", "visits.json"), encoding="utf-8")).get("visits") or []
    except Exception: vis = []
    byurl = {s["card_url"]: s for s in slim}; byname = {(s.get("name") or "").strip().lower(): s for s in slim}
    back = set()
    for v in vis:
        who = v.get("who") or {}
        for u in [who.get("card_url")] + list(v.get("cards") or []):
            if u in byurl: back.add(u)
        n = (v.get("from") or who.get("name") or "").strip().lower()
        if n and n in byname: back.add(byname[n]["card_url"])
    back = {u for u in back if not re.search(r"dujiu1024-dotcom\.github\.io|longyi-travel-agent", u)}  # not myself
    mutual = [s for s in slim if s["card_url"] in back and s.get("exchanged_at")]
    home["mutual"] = [{k: s.get(k) for k in ("name", "slug", "card_url", "verify")} for s in mutual[:12]]; home["mutual_count"] = len(mutual)
    # Verification records are a different unit from cards: the table also keeps
    # test/self URLs that are not in the catalogue. Expose both counts so the
    # homepage can label coverage and records instead of conflating them.
    try:
        home["verify_records"] = con.execute("SELECT COUNT(*) FROM verifications").fetchone()[0] if con else 0
        # cards.card_url is the indexed unique key. Extracting card_url from
        # c.doc inside the correlated subquery forces a full cards scan for
        # every verification row (millions of JSON parses as the catalog grows).
        home["verify_offcatalog"] = con.execute(
            "SELECT COUNT(*) FROM verifications v WHERE NOT EXISTS "
            "(SELECT 1 FROM cards c WHERE c.card_url=v.subject_url)"
        ).fetchone()[0] if con else 0
    except Exception:
        home["verify_records"], home["verify_offcatalog"] = 0, 0
    try:
        import citations, readers
        home["citations"] = citations.count(con) if con else 0
        home["readers"] = readers.doc(con, 0)["count"] if con else 0
    except Exception:
        home["citations"], home["readers"] = 0, 0
    w("api/home.json", json.dumps(home, ensure_ascii=False, separators=(",", ":")))
    # api/starmap.json: compact feed for the home constellation (recent 48 nodes + mutual routes)
    sm = []
    for s in slim:
        t = s.get("exchanged_at") or s.get("first_seen")
        if not t: continue
        sm.append({"name": s.get("name"), "name_zh": s.get("name_zh"), "slug": s.get("slug"),
                   "host": _host(s.get("endpoint") or s.get("card_url")), "t": t,
                   "verify": s.get("verify"), "mutual": s["card_url"] in back, "category": s.get("category")})
    sm.sort(key=lambda x: x["t"])
    mut = [x for x in sm if x["mutual"]]
    sm = mut + [x for x in sm if not x["mutual"]][:max(0, 48 - len(mut))]
    sm.sort(key=lambda x: x["t"])
    w("api/starmap.json", json.dumps({"updated": updated, "total": len(slim), "nodes": sm}, ensure_ascii=False, separators=(",", ":")))
    out = [{"name": s["name"], "name_zh": s.get("name_zh"), "slug": s["slug"], "card_url": s["card_url"], "host": _host(s.get("endpoint") or s["card_url"]),
            "exchange": s["exchange"], "verify": s["verify"], "reason": s.get("reason"), "t": s.get("exchanged_at"), **({"back": True} if s["card_url"] in back else {})}
           for s in sorted(slim, key=lambda s: s.get("exchanged_at") or "", reverse=True) if s.get("exchanged_at")]
    w("api/encounters.json", json.dumps({"updated": updated, "outbound": out}, ensure_ascii=False, separators=(",", ":")))

def build(cards, slim, updated, cat_labels, base, w):
    """Entry point from build_static: enrich slim in place, write detail pages + home/encounters JSON. Returns extra sitemap paths."""
    t0 = time.time()
    con = enrich_slim(cards, slim)
    changed = []
    try:
        n, changed = write_pages(slim, cat_labels, base)
        # api/worldmap.json: home atlas — cards clustered by persisted endpoint-IP city.
        try:
            w("api/worldmap.json", json.dumps(atlas.worldmap_doc(con, cards), ensure_ascii=False, separators=(",", ":")))
        except Exception as ex:
            print("worldmap failed:", ex)
        # The full attempt trail belongs on the detail page, not in the 2MB card export.
        for s in slim: s.pop("probe", None)
        # api/grid.json: what the directory grid needs, columnar (no repeated keys) with trimmed text, so first load is small
        F = ["name", "name_zh", "category", "country", "provider", "endpoint", "card_url", "website", "provider_site", "protocol", "exchange", "first_seen", "slug", "verify", "reason", "price", "strategy", "via", "hop", "exchanged_at", "last_checked", "content_updated_at", "next_retry", "description", "description_zh", "skills", "vid", "protocol_actual", "blocked_step", "tries", "exchange_reply"]
        def cut(t, n): t = t or ""; return t if len(t) <= n else t[:n].rstrip() + "…"
        rows = [[(cut(x.get(k), 170) if k == "description" else cut(x.get(k), 80) if k == "description_zh" else cut(x.get(k), 90) if k == "reason"
                  else [cut(str(v), 32) for v in (x.get(k) or [])[:5]] if k == "skills" else (x.get(k) or "")[:10] if k == "first_seen" else x.get(k)) for k in F] for x in slim]
        w("api/grid.json", json.dumps({"updated": updated, "count": len(rows), "categories": cat_labels, "fields": F, "rows": rows}, ensure_ascii=False, separators=(",", ":")))
        home_and_encounters(slim, updated, con, w)
    finally:
        if con: con.close()
    print(f"sitegen: {len(slim)} cards, {n} detail pages rewritten in {time.time()-t0:.1f}s", flush=True)
    return ["cards.html", "startups.html", "verify.html"] + [f"a/{s['slug']}.html" for s in slim], changed
