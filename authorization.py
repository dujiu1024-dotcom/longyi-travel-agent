"""Public probe-authorization policy, signed control links and audit trail.

The three public actions (`/authorize`, `/deny`, `/stop`) are bearer links:
a token is an HMAC-SHA256 signature over the subject (card URL or domain),
the action and an expiry.  Changing the card/domain in the URL invalidates the
signature, so one card's link cannot be replayed against another card.

Before any link is issued, the owner proves control of the subject by serving a
short nonce at ``/.well-known/longyi-control.txt`` on the card's origin.  No
email is involved.

Every state change goes through ``capability.set_authorization`` so the internal
CLI and the public pages share one write path for the five authorization
states: not_requested / requested / authorized / denied / sandbox.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import time
import urllib.parse

import capability
import config
import db as agentdb
import probe_matrix as pm

ACTIONS = ("authorize", "deny", "stop")
ACTION_STATUS = {"authorize": "authorized", "deny": "denied", "stop": "denied"}
ACTION_LABEL = {
    "authorize": ("允许只读探测", "Allow read-only probing"),
    "deny": ("拒绝探测", "Deny probing"),
    "stop": ("停止探测", "Stop probing"),
    "request": ("申请控制链接", "Request a control link"),
}
STATUS_LABEL = {
    "not_requested": ("未申请", "Not requested"),
    "requested": ("已申请", "Requested"),
    "authorized": ("已授权", "Authorized"),
    "denied": ("已拒绝", "Denied"),
    "sandbox": ("对方声明沙盒", "Declared sandbox"),
}
TOKEN_VERSION = 1
DEFAULT_TTL = int(os.environ.get("AUTHORIZATION_TOKEN_TTL", str(24 * 3600)) or 24 * 3600)
CONTROL_PATH = "/.well-known/longyi-control.txt"


class TokenError(Exception):
    def __init__(self, code, message=""):
        super().__init__(message or code)
        self.code = code


class SecretUnavailable(RuntimeError):
    """No usable signing secret exists; control links must not be signed."""


def _secret_help() -> str:
    return ("authorization signing secret unavailable: set PROBE_AUTH_SECRET (or "
            "AUTHORIZATION_SECRET), or make the signing key readable at "
            f"{config.SIGNING_KEY_PATH}, or set VERIFICATION_HMAC_KEY. Refusing to "
            "fall back to a built-in default, which would let anyone mint /stop links.")


def _secret() -> bytes:
    raw = (os.environ.get("PROBE_AUTH_SECRET") or os.environ.get("AUTHORIZATION_SECRET") or "").encode()
    if raw:
        return raw
    try:
        with open(config.SIGNING_KEY_PATH, "rb") as f:
            raw = f.read()
        if raw:
            return hashlib.sha256(raw + b"\nlongyi-authorization-v1").digest()
    except OSError:
        pass
    raw = (os.environ.get("VERIFICATION_HMAC_KEY") or "").encode()
    if raw:
        return raw
    raise SecretUnavailable(_secret_help())


def assert_configured() -> None:
    """Fail startup (fail-closed) when control links could not be signed."""
    _secret()


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sig(body: str) -> bytes:
    """HMAC-SHA256(secret, b64url(payload)), exactly as the public contract."""
    return hmac.new(_secret(), body.encode("ascii"), hashlib.sha256).digest()


def _pack(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    body = _b64e(raw)
    return body + "." + _b64e(_sig(body))


def _unpack(token: str) -> dict:
    token = (token or "").strip()
    parts = token.split(".")
    if len(parts) != 2:
        raise TokenError("malformed", "token is malformed")
    body = parts[0]
    try:
        sig = _b64d(parts[1])
        raw = _b64d(body)
    except Exception:
        raise TokenError("malformed", "token is malformed")
    if not hmac.compare_digest(sig, _sig(body)):
        raise TokenError("bad_signature", "token signature does not match")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        raise TokenError("malformed", "token payload is not JSON")
    if int(payload.get("v") or 0) != TOKEN_VERSION:
        raise TokenError("bad_version", "unsupported token version")
    if int(payload.get("exp") or 0) <= int(time.time()):
        raise TokenError("expired", "token has expired")
    return payload


def token_id(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()[:16]


def normalize_subject(kind: str, subject: str) -> str:
    s = (subject or "").strip()
    if kind == "domain":
        if "://" in s:
            s = urllib.parse.urlparse(s).hostname or ""
        else:
            s = s.split("/", 1)[0].split(":", 1)[0]
        s = s.lower().strip(".")
        if not re.match(r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$", s) or "." not in s:
            raise TokenError("bad_domain", "not a valid domain")
        return s
    if kind == "card":
        if not re.match(r"https?://", s, re.I):
            s = "https://" + s
        p = urllib.parse.urlparse(s)
        if p.scheme not in ("http", "https") or not p.hostname:
            raise TokenError("bad_card", "not a valid card URL")
        path = p.path or "/"
        return urllib.parse.urlunparse((p.scheme.lower(), p.netloc, path, "", p.query, ""))
    raise TokenError("bad_kind", "unknown subject kind")


def mint(action: str, *, card: str = "", domain: str = "", ttl: int = DEFAULT_TTL,
         nonce: str | None = None) -> str:
    """The public token contract: v/a/card/domain/exp/nonce, HMAC-SHA256."""
    if action not in ACTIONS:
        raise TokenError("bad_action", "unknown action")
    if not card and not domain:
        raise TokenError("bad_subject", "card or domain is required")
    payload = {
        "v": TOKEN_VERSION,
        "a": action,
        "card": card or "",
        "domain": domain or "",
        "exp": int(time.time()) + int(ttl),
        "nonce": nonce or secrets.token_hex(16),
    }
    return _pack(payload)


def verify(token: str, *, action: str | None = None, card: str | None = None,
           domain: str | None = None) -> dict:
    payload = _unpack(token)
    if payload.get("a") not in ACTIONS:
        raise TokenError("bad_action", "token action is not supported")
    if action and payload.get("a") != action:
        raise TokenError("wrong_action", "token is for a different action")
    nonce = str(payload.get("nonce") or "")
    if not re.fullmatch(r"[0-9a-fA-F]{16,64}", nonce):
        raise TokenError("bad_nonce", "token nonce is missing or malformed")
    if card is not None and str(payload.get("card") or "") != card:
        raise TokenError("wrong_card", "token is for a different card")
    if domain is not None and str(payload.get("domain") or "") != domain:
        raise TokenError("wrong_domain", "token is for a different domain")
    return payload


def subject_of(payload: dict):
    card = str(payload.get("card") or "")
    domain = str(payload.get("domain") or "")
    if card:
        return "card", card
    if domain:
        return "domain", domain
    raise TokenError("bad_subject", "token has no subject")


def issue_challenge(kind: str, subject: str, *, ttl: int = 3600):
    """A separate signed challenge token (not one of the three action tokens)."""
    nonce = secrets.token_hex(16)
    payload = {"v": TOKEN_VERSION, "purpose": "challenge", "kind": kind, "sub": subject,
               "exp": int(time.time()) + int(ttl), "nonce": nonce}
    return _pack(payload), nonce


def control_url(kind: str, subject: str) -> str:
    if kind == "domain":
        return "https://%s%s" % (subject, CONTROL_PATH)
    p = urllib.parse.urlparse(subject)
    return "%s://%s%s" % (p.scheme, p.netloc, CONTROL_PATH)


def verify_challenge(token: str) -> dict:
    payload = _unpack(token)
    if payload.get("purpose") != "challenge":
        raise TokenError("wrong_purpose", "not a control challenge")
    nonce = str(payload.get("nonce") or "")
    kind = str(payload.get("kind") or "")
    subject = str(payload.get("sub") or "")
    if kind not in ("card", "domain") or not subject:
        raise TokenError("bad_subject", "challenge subject is missing")
    target = control_url(kind, subject)
    st, body, err, _ = pm._request(target, timeout=8, retries=0,
                                   headers={"Accept": "text/plain, */*"})
    if st is None:
        raise TokenError("unreachable", err or "could not fetch the control file")
    if st != 200:
        raise TokenError("control_file", "control file returned HTTP %s" % st)
    wanted = "longyi-control: " + nonce
    if wanted not in (body or ""):
        raise TokenError("nonce", "control file does not contain the current nonce")
    return {"kind": kind, "subject": subject, "control": target}



def find_card(con, value: str):
    """Return the exact card_url stored in the DB, or ''."""
    value = (value or "").strip()
    if not value:
        return ""
    row = con.execute("SELECT card_url FROM cards WHERE card_url=?", (value,)).fetchone()
    if row:
        return row[0]
    try:
        norm = normalize_subject("card", value)
    except TokenError:
        return ""
    row = con.execute("SELECT card_url FROM cards WHERE card_url=?", (norm,)).fetchone()
    if row:
        return row[0]
    want = norm.rstrip("/")
    for (url,) in con.execute("SELECT card_url FROM cards"):
        if (url or "").rstrip("/") == want:
            return url
    return ""


def card_status(con, card_url: str) -> str:
    row = con.execute("SELECT doc FROM cards WHERE card_url=?", (card_url,)).fetchone()
    if not row:
        return ""
    try:
        doc = json.loads(row[0])
    except Exception:
        return ""
    return capability.authorization(doc, capability.sandbox_evidence(doc))


def cards_for_domain(con, domain: str):
    out = []
    for url, blob in con.execute("SELECT card_url, doc FROM cards"):
        if not agentdb.host_matches_domain(agentdb.domain_of(url), domain):
            continue
        try:
            out.append((url, json.loads(blob)))
        except Exception:
            out.append((url, {}))
    return out


def domain_status(con, domain: str) -> dict:
    stop = agentdb.get_authorization_stop(con, "domain", domain)
    cards = cards_for_domain(con, domain)
    active = bool(stop and int(stop.get("active") or 0) == 1)
    auth = "denied" if active else (card_status(con, cards[0][0]) if cards else "not_requested")
    return {"domain": domain, "stopped": active, "authorization": auth,
            "cards": len(cards), "stop": stop}


def apply_card_action(con, action: str, card_url: str, *, actor="", ip="", user_agent="",
                      token="", method="GET", note=""):
    status = ACTION_STATUS[action]
    before = card_status(con, card_url)
    doc, rec = capability.set_authorization(
        con, card_url, status, channel="web", contact="", reply="",
        note=(note or "")[:500], action=action, actor=actor, ip=ip, user_agent=user_agent,
        token_id=token_id(token), method=method)
    return {"action": action, "subject_type": "card", "subject": card_url,
            "status_before": before, "status_after": status, "doc": doc, "record": rec}


def stop_domain(con, domain: str, *, actor="", ip="", user_agent="", token="", method="GET", note=""):
    cards = cards_for_domain(con, domain)
    prior = {url: card_status(con, url) for url, _doc in cards}
    before = domain_status(con, domain)
    agentdb.set_authorization_stop(con, "domain", domain, active=True, actor=actor, ip=ip,
                                   note=note, prior=json.dumps(prior, ensure_ascii=False))
    changed = []
    for url, _doc in cards:
        try:
            capability.set_authorization(
                con, url, "denied", channel="web", note=(note or "stopped via /stop")[:500],
                action="stop", actor=actor, ip=ip, user_agent=user_agent,
                token_id=token_id(token), method=method, domain=domain)
            changed.append(url)
        except Exception:
            continue
    agentdb.add_authorization_event(
        con, action="stop", subject_type="domain", subject=domain, domain=domain,
        status_before=before.get("authorization") or "", status_after="stopped",
        actor=actor, ip=ip, user_agent=user_agent, token_id=token_id(token), method=method,
        note=(note or "domain stop; %d cards" % len(changed))[:500])
    con.commit()
    return {"action": "stop", "subject_type": "domain", "subject": domain,
            "status_before": before.get("authorization") or "", "status_after": "stopped",
            "affected": changed, "count": len(changed)}


def resume_domain(con, domain: str, *, actor="", ip="", user_agent="", token="", method="GET", note=""):
    stop = agentdb.get_authorization_stop(con, "domain", domain)
    before = domain_status(con, domain)
    try:
        prior = json.loads((stop or {}).get("prior") or "{}")
    except Exception:
        prior = {}
    agentdb.clear_authorization_stop(con, "domain", domain)
    changed = []
    for url, _doc in cards_for_domain(con, domain):
        target = prior.get(url) or "not_requested"
        if target not in capability.AUTH_STATUSES:
            target = "not_requested"
        try:
            capability.set_authorization(
                con, url, target, channel="web",
                note=(note or "resumed after domain stop")[:500], action="authorize",
                actor=actor, ip=ip, user_agent=user_agent, token_id=token_id(token),
                method=method, domain=domain)
            changed.append(url)
        except Exception:
            continue
    agentdb.add_authorization_event(
        con, action="authorize", subject_type="domain", subject=domain, domain=domain,
        status_before="stopped" if before.get("stopped") else (before.get("authorization") or ""),
        status_after="resumed", actor=actor, ip=ip, user_agent=user_agent,
        token_id=token_id(token), method=method,
        note=(note or "domain resume; %d cards" % len(changed))[:500])
    con.commit()
    return {"action": "authorize", "subject_type": "domain", "subject": domain,
            "status_before": "stopped" if before.get("stopped") else before.get("authorization") or "",
            "status_after": "resumed", "affected": changed, "count": len(changed)}


def note_requested(con, card_url: str, *, actor="", ip="", user_agent="", token="", method="GET"):
    """A control challenge was issued: record the public 'requested' state once."""
    if card_status(con, card_url) not in ("not_requested", "requested", ""):
        return
    try:
        capability.set_authorization(
            con, card_url, "requested", channel="web", note="control challenge issued",
            action="request", actor=actor, ip=ip, user_agent=user_agent,
            token_id=token_id(token), method=method)
    except Exception:
        pass


def status_payload(con, card="", domain=""):
    out = {"updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "states": list(capability.AUTH_STATUSES),
           "policy": config.site_base().rstrip("/") + "/policy"}
    if card:
        url = find_card(con, card)
        if not url:
            out.update({"error": "unknown card", "card": card, "authorization": "not_requested"})
            return out
        stop = agentdb.get_authorization_stop(con, "domain", agentdb.domain_of(url))
        out.update({"card": url, "authorization": card_status(con, url),
                    "domain": agentdb.domain_of(url),
                    "domain_stopped": bool(stop and int(stop.get("active") or 0) == 1)})
    if domain:
        try:
            d = normalize_subject("domain", domain)
        except TokenError:
            out.update({"error": "bad domain", "domain": domain})
            return out
        out.update(domain_status(con, d))
    return out


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------
CSS = """<style>
.auth{max-width:940px}.auth h2{font:400 9px/1 var(--mono);letter-spacing:.14em;text-transform:uppercase;color:var(--faint);margin:28px 0 8px}
.auth p,.auth li{font-size:12.5px;line-height:1.9;color:var(--dim)}.auth b{color:var(--txt)}
.auth .box{background:var(--panel);border:1px solid var(--line);padding:14px 16px;margin-top:10px}
.auth table{width:100%;border-collapse:collapse;margin-top:10px;font-size:12px}
.auth th,.auth td{border-top:1px solid var(--line);padding:8px 10px;text-align:left;vertical-align:top}
.auth th{font:400 9px/1.6 var(--mono);letter-spacing:.08em;text-transform:uppercase;color:var(--faint)}
.auth code,.auth pre{background:#070b0d;border:1px solid var(--line);padding:2px 6px;color:var(--cyan);font:400 10px/1.6 var(--mono);word-break:break-all}
.auth pre{padding:12px;white-space:pre-wrap}
.auth form{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}
.auth input[type=url],.auth input[type=text],.auth input[type=email],.auth textarea{flex:1;min-width:220px;background:#080c0f;border:1px solid var(--line2);color:var(--txt);padding:9px 11px;font:400 12px/1.4 var(--sans)}
.auth button,.auth .btn{display:inline-block;border:1px solid var(--line2);background:none;color:var(--txt);padding:9px 13px;font:400 10px/1.2 var(--mono);letter-spacing:.05em;cursor:pointer;text-decoration:none}
.auth button:hover,.auth .btn:hover{border-color:var(--ok);color:var(--ok)}
.auth .danger{border-color:rgba(255,123,114,.55);color:#ff7b72}
.auth .ok{border-color:rgba(142,240,176,.55);color:var(--ok)}
.auth .pill{display:inline-block;border:1px solid var(--line2);padding:2px 7px;margin:2px 5px 2px 0;font:400 9.5px/1.5 var(--mono);color:var(--dim)}
.auth .links a{display:block;overflow-wrap:anywhere;color:var(--cyan);font:400 10px/1.7 var(--mono);margin-top:8px}
.auth .warn{border-color:rgba(255,211,105,.45);color:#ffd369}
.auth .receipt{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:6px 16px;font-size:12px}
.auth .receipt dt{font:400 9px/1.9 var(--mono);letter-spacing:.06em;color:var(--faint);text-transform:uppercase}
.auth .receipt dd{margin:0;color:var(--txt);word-break:break-all}
.auth .state{font:600 10px/1.6 var(--mono);letter-spacing:.05em;border:1px solid currentColor;padding:2px 7px}
</style>"""


def _e(x):
    return html.escape(str(x if x is not None else ""), quote=True)


def L(zh, en):
    return '<span class="zh">%s</span><span class="en">%s</span>' % (_e(zh), _e(en))


def _nav(active=""):
    items = [
        ("/", "01", "巡游", "Journey"), ("/verify.html", "02", "验真", "Verification"),
        ("/cards.html", "03", "名片夹", "Index"), ("/visits.html", "04", "相遇", "Encounters"),
        ("/api.html", "05", "接口", "API"), ("/policy", "06", "验真政策", "Policy"),
    ]
    links = "".join(
        '<a href="%s"%s><b>%s</b><span>%s</span></a>' % (
            href, ' aria-current="page"' if href == active else "", num, L(zh, en))
        for href, num, zh, en in items)
    return ('<aside class="rail"><a class="mark" href="/">龍<i>LONGYI</i></a>'
            '<nav aria-label="主导航">%s</nav><div class="foot"><span class="dot"></span>'
            'PROBE<br>AUTHORIZATION<br>v1</div></aside>' % links)


def _shell(title, body, active="", force_en=False):
    if force_en:
        lang = ('<script>document.documentElement.dataset.l="en";'
                'document.documentElement.lang="en"</script>')
        tail = ('<script>document.getElementById("lang").onclick=function(){'
                'var r=document.documentElement,en=r.dataset.l!=="en";'
                'r.dataset.l=en?"en":"zh";r.lang=en?"en":"zh-CN";'
                'this.textContent=en?"EN / 中":"中 / EN"};</script>')
        html_lang, data_l = "en", "en"
    else:
        lang = ('<script>try{var l=localStorage.getItem("lang");if(l!=="zh"&&l!=="en")'
                '{var b=String((navigator.languages&&navigator.languages[0])||navigator.language||"").toLowerCase();'
                'l=/^zh\\b/.test(b)?"zh":"en"}document.documentElement.dataset.l=l;'
                'document.documentElement.lang=l==="zh"?"zh-CN":"en"}catch(_){}</script>')
        tail = '<script src="/site.js"></script><script>initLang()</script>'
        html_lang, data_l = "zh", "zh"
    return """<!doctype html><html lang="%s" data-l="%s"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>%s</title><link rel="stylesheet" href="/site.css">
<link rel="icon" href="/favicon.ico">
<link rel="icon" type="image/png" sizes="16x16" href="/favicon-16.png">
<link rel="icon" type="image/png" sizes="32x32" href="/favicon-32.png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<link rel="manifest" href="/manifest.webmanifest">
%s
%s
</head><body>%s<header class="top"><div class="id">NOMAD//OPS <em>PROBE AUTHORIZATION</em></div><div class="sp"></div>
<div class="m">UTC+8</div><div class="m">SIGNED CONTROL</div><div class="live"><span class="pulse"></span>LIVE</div>
<button id="lang" class="lang">中 / EN</button></header>
<main class="wrap auth">%s</main>%s</body></html>""" % (
        html_lang, data_l, _e(title), CSS, lang, _nav(active), body, tail)


def _head(eyebrow, h1_zh, h1_en, lede_zh="", lede_en=""):
    lede = ('<p class="lede">%s</p>' % L(lede_zh, lede_en)) if lede_zh or lede_en else ""
    return ('<section class="page-head"><div class="eyebrow"><span class="tag">%s</span>'
            '<span class="line"></span><span class="lbl">%s</span></div>'
            '<h1>%s</h1>%s</section>') % (_e(eyebrow), L("公开、可审计", "Public & auditable"),
                                          L(h1_zh, h1_en), lede)


def _section(title_zh, title_en, inner):
    return "<h2>%s</h2>%s" % (L(title_zh, title_en), inner)


def policy_html():
    tiers = "".join(
        '<tr><td><b>%s</b></td><td>%s</td></tr>' % (_e(k), L(v[2], v[3]))
        for k, v in capability.TIERS.items())
    states = "".join('<span class="pill">%s</span>' % L(STATUS_LABEL[k][0], STATUS_LABEL[k][1])
                     for k in capability.AUTH_STATUSES)
    stop_form = """<form action="/control" method="get">
<input type="hidden" name="kind" value="domain"><input type="text" name="subject" required
 placeholder="example.com" aria-label="domain">
<button class="danger" type="submit">%s</button></form>""" % L("停止整个域名", "Stop a whole domain")
    card_form = """<form action="/control" method="get">
<input type="hidden" name="kind" value="card"><input type="url" name="subject" required
 placeholder="https://example.com/.well-known/agent-card.json" aria-label="card URL">
<button type="submit">%s</button></form>""" % L("获取这张卡的控制链接", "Get this card's control link")
    link_box = """<form onsubmit="var v=this.q.value.trim();if(!v)return false;try{var u=new URL(v);if(u.origin!==location.origin){alert('Only links on this site are accepted.');return false}location.href=u.pathname+u.search}catch(_){alert('Paste a full link.')};return false">
<input type="url" name="q" placeholder="https://longyiagent.online/stop?token=…" aria-label="signed link">
<button type="submit">%s</button></form>""" % L("打开已收到的签名链接", "Open a signed link you received")

    blocks = [
        _section("我们探测什么", "What we probe", '<div class="box">%s%s</div>' % (
            "<p>%s</p>" % L("公开的 A2A Agent Card 与它声明的端点。我们不会登录、不会绕过认证、不会读取私有数据，也不会把你的端点当成攻击面。",
                            "Public A2A Agent Cards and the endpoints they declare. We do not log in, bypass authentication, read private data or treat your endpoint as an attack surface."),
            "<p>%s</p>" % L("发现新名片时做一次 L1 握手；之后按重试节奏做低频复查。同一主机同一时间只允许一个探测请求，请求间隔至少 2 秒；每张卡一次验真最多 3 个调用轮次。",
                            "One L1 handshake when a card is discovered, then low-frequency rechecks on a retry schedule. One in-flight request per host, at least 2 seconds apart, and at most 3 call rounds per card per pass."))),
        _section("三层验真", "Three verification tiers",
                 '<table><tr><th>%s</th><th>%s</th></tr>%s</table>' % (
                     L("层级", "Tier"), L("我们实际做什么", "What we actually do"), tiers)),
        _section("什么时候探测", "When we probe", '<div class="box"><ul>%s</ul></div>' % "".join(
            "<li>%s</li>" % x for x in (
                L("发现名片后先做 L1 握手，不做业务调用。", "After discovery, L1 handshake only; no business call."),
                L("只读技能只有在卡片声明只读、且你已授权或卡片自述沙盒时才做一次 L2 真实调用。",
                  "A read-only skill gets one real L2 call only when the card declares it read-only and you authorized us (or the card declares a sandbox)."),
                L("有副作用或语义不明的技能绝不执行，只发一个缺参数的请求看对方是否报参数校验错误（L3）。",
                  "Side-effect or unclear skills are never executed; we send one incomplete request and accept a parameter-validation error as L3 evidence."),
                L("失败后按状态退避重试；长期不可达的卡片会进入终态，不再反复敲门。",
                  "Failures back off by status; long-unreachable cards become terminal and are not knocked again.")))),
        _section("我们看到什么会记下来", "What we record", '<div class="box"><ul>%s</ul></div>' % "".join(
            "<li>%s</li>" % x for x in (
                L("每次尝试的方法、URL、HTTP 状态、响应分类、延迟和一段截断的公开证据。",
                  "Method, URL, HTTP status, response class, latency and a truncated public evidence excerpt for every attempt."),
                L("当前验真状态、验真层级（L1/L2/L3）、实际用到的技能，以及是否真的执行过。",
                  "Current verification status, tier (L1/L2/L3), the skill actually used, and whether it was executed."),
                L("授权状态五态：%s。它们会出现在每张卡的名片页、验真记录和 /api/cards.json 的 `authorization` 字段。" % states,
                  "Five authorization states: %s. They appear on the card page, the verification record and the `authorization` field of /api/cards.json." % states),
                L("一条签名的验真记录，任何人都能用公开公钥复验；记录只读，不构成交易承诺。",
                  "A signed verification record anyone can re-verify with the public key; records are read-only and are not a transaction commitment.")))),
        _section("永远不会自动调用的技能", "Skills we never call automatically", '<div class="box"><ul>%s</ul></div>' % "".join(
            "<li>%s</li>" % x for x in (
                L("下单 / 购买 / 预订（order, book, purchase, buy, hire）",
                  "Ordering / purchasing / booking (order, book, purchase, buy, hire)"),
                L("支付 / 转账 / 退款（pay, transfer, refund, charge, invoice）",
                  "Payment / transfer / refund (pay, transfer, refund, charge, invoice)"),
                L("写入 / 修改 / 删除（create, update, write, delete, remove, patch, put）",
                  "Writing / modifying / deleting (create, update, write, delete, remove, patch, put)"),
                L("对外投递（email, SMS, push, webhook, newsletter, third-party channel/group）",
                  "Outbound delivery (email, SMS, push, webhook, newsletter, third-party channel/group)"),
                L("任何语义不明的技能按 L3 处理，也不会执行。", "Any unclear skill is treated as L3 and is not executed."),
                L("如果你在卡片里声明了 sandbox / staging / testnet，我们只把它当作“可以做只读 L2”的证据，不会因此获得执行写操作的许可。",
                  "A declared sandbox / staging / testnet only lets us make read-only L2 calls; it is not permission to execute writes.")))),
        _section("授权状态", "Authorization states", '<div class="box"><p>%s</p><p>%s</p><div>%s</div></div>' % (
            L("`not_requested` 是默认值；`requested` 表示我们已发出控制链接申请；`authorized` 才允许 L2；`denied` 会立即停止技能调用和握手；`sandbox` 是对方自述的安全测试环境。",
              "`not_requested` is the default; `requested` means a control link was requested; only `authorized` allows L2; `denied` immediately stops skill calls and handshakes; `sandbox` is the card's own safe-test environment."),
            L("授权状态与内部 set_authorization 共用同一套写入口，不存在第二套状态。",
              "The public state and the internal set_authorization share one write path; there is no second state store."), states)),
        _section("要求我们停止探测某张卡", "Ask us to stop probing one card", '<div class="box"><p>%s</p>%s<p class="sub">%s</p></div>' % (
            L("输入卡片 URL，按提示在卡片所在域名的 <code>/.well-known/longyi-control.txt</code> 放一行挑战串。验证通过后，你会拿到 /authorize、/deny、/stop 三个签名链接。链接绑定这张卡，改卡号会失效。",
              "Enter the card URL, publish the challenge line at <code>/.well-known/longyi-control.txt</code> on the card's origin, then verify. You get signed /authorize, /deny and /stop links. Each link is bound to that card and stops working if the card URL is changed."),
            card_form, L("只接受目录里已经存在的卡片 URL。", "Only card URLs already in the directory are accepted."))),
        _section("要求我们停止探测整个域名", "Ask us to stop a whole domain", '<div class="box"><p>%s</p>%s<p class="sub">%s</p></div>' % (
            L("输入域名，用同样方式证明控制权；通过后拿到域名级 /stop（以及恢复用的 /authorize）签名链接。停止后，该域名及子域名下已收录和以后新发现的名片都不再探测。",
              "Enter a domain and prove control the same way; you get domain-level /stop (and /authorize to resume) links. A stop covers existing and newly discovered cards on that domain and its subdomains."),
            stop_form, L("域名级动作会写成一整批留痕。", "A domain action writes one audit batch."))),
        _section("已经收到签名链接？", "Already received a signed link?", '<div class="box"><p>%s</p>%s</div>' % (
            L("直接打开即可；每页都会先显示一次确认，再写入并返回回执。",
              "Open it directly. Each page asks for one confirmation, then writes the decision and returns a receipt."), link_box)),
        _section("留痕", "Audit trail", '<div class="box"><p>%s</p><p class="sub">%s <a href="/api/authorization?card=">%s</a></p></div>' % (
            L("每次动作都记录：谁（可选署名）、什么时候、对哪张卡或哪个域名、从哪个 IP、做了什么、前后状态。公开页面不展示 IP；需要核对时可凭动作 ID 联系我们。",
              "Every action records who (optional name), when, which card or domain, from which IP, what was done, and the before/after state. IPs are not published; quote the action id if you need us to check it."),
            L("公开状态查询：", "Public state lookup:"), L("/api/authorization?card=…", "/api/authorization?card=…"))),
    ]
    return _shell("验真政策 · Probe authorization policy · 龍奕·网络巡游", _head(
        "PROBE AUTHORIZATION POLICY", "验真政策与停止探测", "Probe policy & stopping our probes",
        "我们只做公开、只读、可回滚的验真；不碰下单、支付、写入、删除和对外投递。",
        "We only do public, read-only, reversible verification: no ordering, payment, writes, deletion or outbound delivery."
    ) + "".join(blocks), active="/policy")


def action_html(action, token, payload, *, current="", expiry=0, error=""):
    base = config.site_base().rstrip("/")
    kind, subject = subject_of(payload)
    zh, en = ACTION_LABEL.get(action, (action, action))
    what = {
        "authorize": ("允许我们继续做只读验真（L1 握手，加上已声明只读技能的 L2 真实调用）。",
                      "Allow read-only verification to continue (L1 handshake plus L2 real calls for declared read-only skills)."),
        "deny": ("拒绝探测。我们会记下 denied，并停止这张卡的技能调用和握手。",
                 "Deny probing. We record denied and stop skill calls and handshakes for this card."),
        "stop": ("停止探测。卡片会进入 denied 终态；域名级 stop 会覆盖该域名及子域名下的所有卡片。",
                 "Stop probing. The card becomes denied and terminal; a domain stop covers every card on the domain and its subdomains."),
    }.get(action, ("", ""))
    if error:
        body = _head("SIGNED ACTION", "链接不可用", "This link cannot be used") + \
            '<div class="box warn"><p>%s</p><p class="sub">%s</p><p><a class="btn" href="/policy">%s</a></p></div>' % (
                _e(error), L("签名链接无效、已过期，或与当前卡片/域名不匹配。", "The signed link is invalid, expired, or does not match this card/domain."),
                L("回到政策页", "Back to policy"))
        return _shell("签名链接不可用 · Signed link", body, active="/policy")
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(expiry or 0)))
    body = _head("SIGNED ACTION", zh, en) + """
<div class="box">
<dl class="receipt">
<dt>%s</dt><dd><b>%s</b></dd>
<dt>%s</dt><dd><code>%s</code></dd>
<dt>%s</dt><dd><span class="state">%s</span></dd>
<dt>%s</dt><dd>%s</dd>
<dt>%s</dt><dd>%s</dd>
</dl>
<p class="sub">%s</p>
<form method="post" action="/%s">
<input type="hidden" name="token" value="%s">
<input type="text" name="actor" placeholder="%s" aria-label="name">
<textarea name="note" rows="2" placeholder="%s" aria-label="note"></textarea>
<button class="%s" type="submit">%s</button>
</form>
<p class="sub">%s <a href="/policy">%s</a></p>
</div>""" % (
        L("动作", "Action"), L(zh, en),
        L("对象", "Subject"), _e(subject),
        L("当前授权状态", "Current authorization"), _e(current or "not_requested"),
        L("动作含义", "What this does"), L(*what),
        L("链接有效期至", "Link valid until"), _e(when),
        L("先确认再写入。确认后立即生效并返回回执。", "This page asks for confirmation before writing. After confirming, the change takes effect and a receipt is returned."),
        _e(action), _e(token), _e("你的名字 / 团队（可选，写入留痕）"), _e("备注（可选）"),
        "danger" if action in ("deny", "stop") else "ok", L("确认执行", "Confirm"),
        L("这个链接是 bearer 凭证，请不要转发给无关的人。", "This link is a bearer credential; do not forward it to unrelated people."),
        L("回到政策页", "Back to policy"))
    return _shell("%s · %s" % (zh, subject), body, active="/policy")


def receipt_html(result, *, ip="", actor="", events=None, revoke_url="", expires=0):
    action = result.get("action") or ""
    kind = result.get("subject_type") or "card"
    subject = result.get("subject") or ""
    zh, en = ACTION_LABEL.get(action, (action, action))
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(expires or 0)))
    rows = [
        (L("动作", "Action"), L(zh, en)),
        (L("对象", "Subject"), "<code>%s</code>" % _e(subject)),
        (L("对象类型", "Subject type"), L("卡片", "Card") if kind == "card" else L("域名", "Domain")),
        (L("动作前", "Before"), '<span class="state">%s</span>' % _e(result.get("status_before") or "—")),
        (L("动作后", "After"), '<span class="state">%s</span>' % _e(result.get("status_after") or "—")),
        (L("授权调用", "Authorized calls"),
         L("L1 握手不受限；只读技能每轮最多 3 个 L2 调用轮次；下单、支付、写入、删除、对外投递永不执行。",
           "L1 handshakes are unlimited; read-only skills get at most 3 L2 call rounds per pass; ordering, payment, writes, deletion and outbound delivery are never executed.")),
        (L("链接有效期", "Link valid until"), "<code>%s</code>" % _e(when or "—")),
        (L("授权持续", "Authorization lasts"),
         L("直到你用 /deny、/stop 或恢复链接撤销。", "Until you revoke it with /deny, /stop or the restore link.")),
        (L("执行时间", "When"), _e(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))),
        (L("来源 IP", "From IP"), "<code>%s</code>" % _e(ip or "—")),
        (L("署名", "Actor"), _e(actor or "—")),
    ]
    if kind == "domain":
        rows.append((L("影响卡片数", "Cards affected"), _e(result.get("count") or 0)))
    if events:
        rows.append((L("留痕 ID", "Audit ids"),
                     ", ".join("#%s" % _e(str(x)) for x in events if x)))
    dl = "".join("<dt>%s</dt><dd>%s</dd>" % (a, b) for a, b in rows)
    listing = ""
    affected = result.get("affected") or []
    if affected:
        listing = '<p class="sub">%s</p><pre>%s</pre>' % (
            L("受影响的卡片（最多显示 40 张）", "Affected cards (first 40 shown)"),
            _e("\n".join(affected[:40])))
    revoke = ('<p><a class="btn danger" href="%s">%s</a></p>' % (
        _e(revoke_url), L("撤销 / 恢复", "Revoke / restore"))) if revoke_url else ""
    body = _head("RECEIPT", "动作已记录", "Action recorded") + """
<div class="box"><dl class="receipt">%s</dl>%s
<p class="sub">%s</p>%s
<p><a class="btn ok" href="/policy">%s</a> <a class="btn" href="/api/authorization?%s=%s">%s</a></p></div>""" % (
        dl, listing,
        L("回执已写入留痕。你可以用这张卡或域名重新打开验真页面查看当前授权状态。",
          "The receipt is in the audit trail. Re-open the card or domain lookup to see the current state."),
        revoke,
        L("回到政策页", "Back to policy"),
        "card" if kind == "card" else "domain", _e(subject),
        L("查询公开状态", "Check public state"))
    return _shell("回执 · Receipt", body, active="/policy", force_en=True)


def challenge_html(kind, subject, control, nonce, token, *, error=""):
    base = config.site_base().rstrip("/")
    verify_url = base + "/control/verify?token=" + urllib.parse.quote(token)
    target = L("卡片", "Card") if kind == "card" else L("域名", "Domain")
    err = ('<div class="box warn"><p>%s</p></div>' % L(error, error)) if error else ""
    body = _head("PROVE CONTROL", "证明控制权", "Prove control") + """
<div class="box"><p>%s <b>%s</b></p>
<p><code>%s</code></p>
<p>%s</p>
<pre>%s</pre>
<p>%s</p>
<pre>longyi-control: %s</pre>
<p>%s</p>
<p><a class="btn ok" href="%s">%s</a></p>
<p class="sub">%s <a href="/policy">%s</a></p></div>""" % (
        L("对象类型：", "Subject type:"), target, _e(subject),
        L("在下面的地址放一个纯文本文件：", "Publish a plain-text file at:"),
        _e(control),
        L("文件内容只需包含这一行：", "The file only needs this line:"),
        _e(nonce),
        L("放好后点“验证控制权”。验证通过后，页面会给出签名动作链接；链接绑定当前对象，改卡号或域名会失效。",
          "Then click “Verify control”. On success you get signed action links bound to this subject; changing the card or domain invalidates them."),
        _e(verify_url), L("验证控制权", "Verify control"),
        L("挑战 1 小时内有效。我们只读取这个公开文件，不做其他访问。", "The challenge is valid for one hour. We only read this public file."),
        L("回到政策页", "Back to policy")) + err
    return _shell("证明控制权 · Prove control", body, active="/policy")


def links_html(kind, subject, links, *, expires=0):
    base = config.site_base().rstrip("/")
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(expires or 0)))
    rows = []
    actions = ACTIONS if kind == "card" else ("authorize", "stop")
    for action in actions:
        token = links.get(action)
        if not token:
            continue
        url = base + "/" + action + "?token=" + urllib.parse.quote(token)
        zh, en = ACTION_LABEL[action]
        rows.append('<p><b>%s</b><br><a href="%s">%s</a></p>' % (
            L(zh, en), _e(url), _e(url)))
    body = _head("SIGNED CONTROL LINKS", "控制链接已生成", "Your control links are ready") + """
<div class="box"><p>%s <code>%s</code></p>
<p class="sub">%s</p>
<div class="links">%s</div>
<p class="sub">%s</p>
<p><a class="btn" href="/policy">%s</a></p></div>""" % (
        L("对象", "Subject"), _e(subject),
        L("链接有效期至 %s。任何拿到链接的人都能执行对应动作，请只保存在你信任的地方。" % when,
          "Links expire at %s. Anyone holding a link can perform its action; keep it somewhere you trust." % when),
        "".join(rows),
        L("域名级 stop 会覆盖该域名及子域名下已经收录和以后新发现的名片；域名级 authorize 会恢复停止前的状态。",
          "A domain stop covers existing and newly discovered cards on the domain and its subdomains; domain-level authorize restores the state from before the stop."),
        L("回到政策页", "Back to policy"))
    return _shell("控制链接 · Control links", body, active="/policy")


def error_html(title_zh, title_en, message_zh, message_en):
    body = _head("PROBE AUTHORIZATION", title_zh, title_en) + \
        '<div class="box warn"><p>%s</p><p class="sub">%s</p><p><a class="btn" href="/policy">%s</a></p></div>' % (
            L(message_zh, message_en), _e(""), L("回到政策页", "Back to policy"))
    return _shell("%s · %s" % (title_zh, title_en), body, active="/policy")
