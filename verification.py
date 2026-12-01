"""Citable verification records.

A record is a small, signed JSON document that says: "this agent card/endpoint
was checked at this time, by this method, with this result, and here is the
evidence". Records are stable by subject URL, stored in SQLite, and published at
/v/<id> and /api/verifications/<id>.json.

Signing is Ed25519 when `cryptography` is available; otherwise the code falls
back to HMAC-SHA256 so local development still works. The public key is served
at /.well-known/verification-key.json.
"""
import base64, hashlib, html, json, os, re, sqlite3, time, urllib.error, urllib.request
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
import ipaddress
import socket

import config

SCHEMA = "longyi.verification/v1"
UA = "LongyiNetworkCruiser/1.2 (+verification)"
_KEY_CACHE = {}


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso(dt) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def record_id(url: str) -> str:
    return "v_" + hashlib.sha256((url or "").strip().encode("utf-8")).hexdigest()[:16]


def is_public_url(url: str) -> bool:
    """Reject obvious SSRF targets before the server fetches a user-supplied URL."""
    if os.environ.get("VERIFY_ALLOW_LOCAL") == "1":
        return True
    try:
        u = urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            return False
        host = u.hostname.lower()
        if host in ("localhost",) or host.endswith(".local") or host.endswith(".internal"):
            return False
        try:
            ip = ipaddress.ip_address(host)
            return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast)
        except ValueError:
            pass
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
        return True
    except Exception:
        return False


def _load_key():
    """Return (private_key, public_raw, alg, key_id) or an HMAC fallback."""
    if "key" in _KEY_CACHE:
        return _KEY_CACHE["key"]
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except Exception:
        secret = (os.environ.get("VERIFICATION_HMAC_KEY") or "local-dev-only").encode()
        key = (None, None, "HMAC-SHA256", sha256_hex(secret)[:16])
        _KEY_CACHE["key"] = key
        return key

    path = config.SIGNING_KEY_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        with open(path, "rb") as f:
            private = serialization.load_pem_private_key(f.read(), password=None)
    else:
        private = Ed25519PrivateKey.generate()
        pem = private.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(pem)
    public_raw = private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )
    key = (private, public_raw, "Ed25519", sha256_hex(public_raw)[:16])
    _KEY_CACHE["key"] = key
    return key


def sign(unsigned: dict) -> dict:
    private, public_raw, alg, key_id = _load_key()
    data = canonical(unsigned)
    if alg == "Ed25519":
        sig = private.sign(data)
        value = base64.b64encode(sig).decode()
    else:
        secret = (os.environ.get("VERIFICATION_HMAC_KEY") or "local-dev-only").encode()
        import hmac
        value = base64.b64encode(hmac.new(secret, data, hashlib.sha256).digest()).decode()
    return {"alg": alg, "key_id": key_id, "value": value}


def public_key_doc() -> dict:
    _, public_raw, alg, key_id = _load_key()
    doc = {
        "schema": "longyi.verification-key/v1",
        "alg": alg,
        "key_id": key_id,
        "created_at": now_iso(),
    }
    if public_raw:
        doc["public_key_b64"] = base64.b64encode(public_raw).decode()
        doc["public_key_hex"] = public_raw.hex()
        doc["format"] = "Ed25519 raw public key, base64 and hex"
    else:
        doc["note"] = "HMAC fallback: verification requires the shared key; set up Ed25519 for public verification."
    return doc


def _parse_http(note: str):
    m = re.search(r"HTTP (\d{3})", note or "")
    return int(m.group(1)) if m else None


def _result_of(exchange: str):
    st = (exchange or "pending").strip()
    if st == "sent":
        return "verified", "endpoint_answered", 0.75
    if st == "pending":
        return "self_described", "card_ok", 0.2
    if st == "needs_auth":
        return "auth_required", "endpoint_auth", 0.65
    if st in ("version", "method", "needs_skill"):
        return "protocol_mismatch", "endpoint_answered", 0.6
    if st == "error":
        return "failed", "endpoint_error", 0.55
    return "unreachable", "endpoint_down", 0.5


CLAIMS = {
    "verified": ("对方在 A2A message/send 上回了话；未验证其任务输出质量。", "It answered an A2A message/send; output quality was not assessed."),
    "self_described": ("只有名片自述，尚无通话证据。", "Card self-description only; no handshake evidence."),
    "auth_required": ("端点存在，但要求认证；本次未带凭据。", "The endpoint exists but requires authentication; no credentials were sent."),
    "protocol_mismatch": ("端点有响应，但协议/方法不匹配；未完成完整调用。", "The endpoint answered, but the protocol/method did not match; the call was not completed."),
    "failed": ("调用返回错误；具体原因见证据。", "The call returned an error; see the evidence for details."),
    "unreachable": ("当前网络不可达，未取得可用响应。", "Unreachable from the current network; no usable response."),
    "invalid_card": ("目标地址没有返回可解析的 Agent Card。", "The target did not return a parseable Agent Card."),
    "card_ok": ("名片可解析，但本次没有发起通话；能力仍属自述。", "The card parsed, but no handshake was made; capabilities remain self-described."),
}


def build_record(card: dict, *, checked_at=None, method="a2a.message/send", http_status=None,
                 response_state=None, latency_ms=None, evidence_note=None, raw_evidence=None) -> dict:
    url = (card.get("card_url") or card.get("url") or "").strip()
    rid = record_id(url)
    result, level, confidence = _result_of(card.get("exchange"))
    if card.get("_result"):
        result = card["_result"]
        level = card.get("_level") or level
        confidence = card.get("_confidence", confidence)
    checked_at = checked_at or card.get("exchanged_at") or card.get("last_seen") or card.get("first_seen") or now_iso()
    note = evidence_note if evidence_note is not None else (card.get("exchange_note") or "")
    claim_zh, claim_en = CLAIMS.get(result, CLAIMS["self_described"])
    ttl = 168 if result == "verified" else 72
    try:
        next_check = _iso(datetime.fromisoformat(checked_at.replace("Z", "+00:00")) + timedelta(hours=ttl))
    except Exception:
        next_check = ""
    unsigned = {
        "schema": SCHEMA,
        "id": rid,
        "issuer": {"name": "龍奕·网络巡游", "card": "agent-card.json"},
        "subject": {
            "type": "agent_card",
            "url": url,
            "name": card.get("name"),
            "endpoint": card.get("endpoint") or card.get("url"),
        },
        "check": {
            "checked_at": checked_at,
            "method": method,
            "http_status": http_status if http_status is not None else _parse_http(note),
            "response_state": response_state or card.get("exchange") or "pending",
            "latency_ms": latency_ms,
            "result": result,
            "level": level,
        },
        "claim": {"zh": claim_zh, "en": claim_en},
        "confidence": round(float(confidence), 2),
        "ttl_hours": ttl,
        "next_check_at": next_check,
        "evidence": {
            "url": config.absolute(f"/api/verifications/{rid}.json"),
            "page": config.absolute(f"/v/{rid}"),
            "sha256": "",
            "excerpt": (note or "")[:1200],
        },
        "source": {
            "card_url": url,
            "card_sha256": sha256_hex(canonical(card.get("doc") or card)),
            "discovered_via": card.get("source"),
        },
    }
    # Hash the record with the hash field blanked, then sign the record containing it.
    unsigned["evidence"]["sha256"] = ""
    hash_base = json.loads(json.dumps(unsigned, ensure_ascii=False))
    hash_base["evidence"].pop("sha256", None)
    unsigned["evidence"]["sha256"] = sha256_hex(canonical(hash_base))
    unsigned["signature"] = sign(unsigned)
    if raw_evidence is not None:
        unsigned["evidence"]["raw"] = raw_evidence
    return unsigned


def upsert(con: sqlite3.Connection, record: dict):
    con.execute(
        """INSERT OR REPLACE INTO verifications
           (id, subject_url, subject_name, result, level, confidence, checked_at,
            record, signature, signature_alg, key_id, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (record["id"], record["subject"]["url"], record["subject"].get("name"),
         record["check"]["result"], record["check"]["level"], record["confidence"],
         record["check"]["checked_at"], json.dumps(record, ensure_ascii=False),
         record["signature"]["value"], record["signature"]["alg"], record["signature"]["key_id"],
         now_iso()),
    )
    con.commit()


def get(con, rid: str):
    row = con.execute("SELECT record FROM verifications WHERE id=?", (rid,)).fetchone()
    return json.loads(row[0]) if row else None


def seed_from_cards(con: sqlite3.Connection, limit=None):
    """Create the initial signed record for every card the roamer already has.

    This is a backfill, not a re-check: the evidence is the stored handshake note.
    Old records are left untouched so their original `checked_at` stays honest.
    """
    rows = con.execute("SELECT doc FROM cards").fetchall()
    n = 0
    for (doc,) in (rows[:limit] if limit else rows):
        try:
            card = json.loads(doc)
        except Exception:
            continue
        url = card.get("card_url") or ""
        if not url:
            continue
        if con.execute("SELECT 1 FROM verifications WHERE subject_url=?", (url,)).fetchone():
            continue
        upsert(con, build_record(card))
        n += 1
    return n


def list_records(con, limit=None):
    seed_from_cards(con, limit=limit)
    q = "SELECT record FROM verifications ORDER BY checked_at DESC"
    if limit:
        q += f" LIMIT {int(limit)}"
    return [json.loads(r[0]) for r in con.execute(q)]


def summary(record: dict) -> dict:
    return {
        "id": record["id"],
        "name": record["subject"].get("name"),
        "url": record["subject"].get("url"),
        "endpoint": record["subject"].get("endpoint"),
        "result": record["check"]["result"],
        "level": record["check"]["level"],
        "checked_at": record["check"]["checked_at"],
        "confidence": record["confidence"],
        "claim": record.get("claim"),
        "evidence_url": record["evidence"]["url"],
        "page": record["evidence"]["page"],
        "signature": record.get("signature"),
    }


def _norm_endpoint(card: dict):
    ep = (card.get("url") or card.get("endpoint") or "").strip()
    return ep


def verify_card(url: str, do_handshake=None, con=None):
    """Fetch a card and (optionally) say hello over A2A, then build a record.

    Only a read-only "what can you do?" message is sent. No booking, payment,
    posting or other side effects are attempted.
    """
    if do_handshake is None:
        do_handshake = config.VERIFY_HANDSHAKE
    checked = now_iso()
    if not is_public_url(url):
        card = {"card_url": url, "name": url, "endpoint": "", "exchange": "error",
                "_result": "invalid_card", "_level": "card_invalid", "_confidence": 0.9}
        rec = build_record(card, checked_at=checked, evidence_note="blocked: not a public HTTP(S) target")
        if con is not None:
            upsert(con, rec)
        return rec
    card, http_status, note, raw = {}, None, "", None
    started = time.time()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=12) as r:
            http_status = r.status
            body = r.read(300000)
        raw = body.decode("utf-8", "replace")[:20000]
        card = json.loads(raw)
        if not isinstance(card, dict) or not card.get("name"):
            raise ValueError("not an Agent Card")
        card["card_url"] = url
        card["endpoint"] = _norm_endpoint(card)
        result = "card_ok"
        note = f"GET {http_status}: card parsed"
        if do_handshake and card.get("endpoint"):
            msg = {"jsonrpc": "2.0", "id": "verify-" + record_id(url), "method": "message/send",
                   "params": {"message": {"role": "user", "messageId": "msg-verify",
                                          "parts": [{"kind": "text", "text": "What can you do? Reply briefly; do not make changes."}]}}}
            try:
                req2 = urllib.request.Request(card["endpoint"], data=json.dumps(msg).encode(),
                                              headers={"Content-Type": "application/json", "User-Agent": UA}, method="POST")
                with urllib.request.urlopen(req2, timeout=15) as r2:
                    http_status = r2.status
                    body2 = r2.read(200000)
                obj = json.loads(body2.decode("utf-8", "replace"))
                result_obj = (obj or {}).get("result") or {}
                state = ((result_obj.get("status") or {}).get("state") or "").lower()
                texts = []
                for part in (result_obj.get("parts") or []) + ((result_obj.get("status") or {}).get("message") or {}).get("parts", []):
                    if isinstance(part, dict) and part.get("text"):
                        texts.append(part["text"])
                if obj.get("error"):
                    result, note = "failed", f"POST {http_status}: {obj['error'].get('message', '') if isinstance(obj['error'], dict) else obj['error']}"
                elif state in ("completed", "succeeded") or texts:
                    result, note = "verified", f"POST {http_status}: {(' '.join(texts))[:300]}"
                elif state in ("submitted", "working", "input-required"):
                    result, note = "verified", f"POST {http_status}: state {state}"
                else:
                    result, note = "protocol_mismatch", f"POST {http_status}: no message"
            except urllib.error.HTTPError as e:
                result, note = "auth_required" if e.code in (401, 403) else "failed", f"POST HTTP {e.code}"
            except Exception as e:
                result, note = "unreachable", f"POST failed: {type(e).__name__}: {e}"
        card["exchange"] = {"verified": "sent", "card_ok": "pending", "auth_required": "needs_auth",
                            "protocol_mismatch": "version", "failed": "error", "unreachable": "down",
                            "invalid_card": "error"}.get(result, "error")
        card["exchange_note"] = note
        card["exchanged_at"] = checked
        card["_result"], card["_level"], card["_confidence"] = result, {
            "verified": "endpoint_answered", "card_ok": "card_ok", "auth_required": "endpoint_auth",
            "protocol_mismatch": "endpoint_answered", "failed": "endpoint_error", "unreachable": "endpoint_down",
            "invalid_card": "card_invalid"}.get(result, "card_ok"), {
            "verified": 0.8, "card_ok": 0.4, "auth_required": 0.6, "protocol_mismatch": 0.6,
            "failed": 0.55, "unreachable": 0.5, "invalid_card": 0.4}.get(result, 0.3)
        rec = build_record(card, checked_at=checked, http_status=http_status, response_state=card["exchange"],
                           latency_ms=int((time.time() - started) * 1000),
                           evidence_note=note, raw_evidence=raw)
    except Exception as e:
        card = {"card_url": url, "name": url, "endpoint": "", "exchange": "down", "exchange_note": "",
                "_result": "unreachable", "_level": "endpoint_down", "_confidence": 0.4}
        rec = build_record(card, checked_at=checked, http_status=http_status,
                           evidence_note=f"verify failed: {type(e).__name__}: {e}", raw_evidence=raw)
    if con is not None:
        upsert(con, rec)
    return rec


def render_page(rec: dict) -> str:
    e = lambda x: html.escape(str(x if x is not None else ""), quote=True)
    c = rec["check"]; s = rec["subject"]; sig = rec.get("signature") or {}
    status = c["result"]
    claim = rec.get("claim") or {}
    ev = rec.get("evidence") or {}
    body = json.dumps(rec, ensure_ascii=False, indent=2)
    cite = f"[龍奕·网络巡游 {rec['id']}]({ev.get('page')}) — {s.get('name') or s.get('url')}, {c.get('checked_at')}"
    return f"""<!doctype html><html lang="zh"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(s.get('name') or 'Agent')} · 验真凭证 · 龍奕·网络巡游</title>
<meta name="description" content="Signed verification credential for {e(s.get('url'))}">
<link rel="canonical" href="{e(ev.get('page'))}"><link rel="stylesheet" href="/site.css">
<style>.cred{{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:5px 16px;padding:12px 14px;font-size:11.5px}}.cred dt{{font:400 9px/1.8 var(--mono);letter-spacing:.06em;color:var(--faint);text-transform:uppercase}}.cred dd{{margin:0;word-break:break-all;color:var(--txt)}}.cred a{{color:var(--cyan)}}.cred pre{{grid-column:1/-1;margin:8px 0 0;background:#070b0d;border:1px solid var(--line);color:var(--dim);padding:10px;overflow:auto;font:400 9.5px/1.6 var(--mono);white-space:pre-wrap;word-break:break-all}}.cite{{font:400 10px/1.7 var(--mono);color:var(--dim);background:#070b0d;border:1px solid var(--line);padding:10px;word-break:break-all}}@media(max-width:720px){{.cred{{grid-template-columns:1fr}}}}</style></head>
<body>
<aside class="rail"><a class="mark" href="/">龍<i>LONGYI</i></a><nav aria-label="主导航">
<a href="/"><b>01</b><span>巡游</span></a><a href="/verify.html" aria-current="page"><b>02</b><span>验真</span></a><a href="/demand.html"><b>03</b><span>需求墙</span></a><a href="/cards.html"><b>04</b><span>名片夹</span></a><a href="/visits.html"><b>05</b><span>相遇</span></a><a href="/api.html"><b>06</b><span>接口</span></a></nav>
<div class="foot"><span class="dot"></span>SIGNED<br>ED25519<br>v1.2.2</div></aside>
<header class="top"><div class="id">NOMAD//OPS <em>SIGNED CREDENTIAL</em></div><div class="sp"></div><div class="m">UTC+8</div><div class="m">EVIDENCE + SIGNATURE</div><div class="live"><span class="pulse"></span>LIVE</div></header>
<main class="wrap">
<section class="page-head"><div class="eyebrow"><span class="tag">CITABLE CREDENTIAL</span><span class="tag hot">● {e(sig.get('alg') or 'SIGNED')}</span><span class="line"></span><span class="lbl">{e(rec['id'])}</span></div>
<h1>{e(s.get('name') or 'Agent')}</h1>
<p class="lede">{e(claim.get('zh') or '')}<br><span class="mute">{e(claim.get('en') or '')}</span></p></section>

<div class="stats"><div class="stat"><b>{e(status)}</b><span>状态</span></div><div class="stat"><b>{e((c.get('checked_at') or '')[:10])}</b><span>最近检测</span></div><div class="stat"><b>{e(rec.get('confidence'))}</b><span>置信度</span></div><div class="stat"><b>{e(c.get('latency_ms') if c.get('latency_ms') is not None else '—')}</b><span>延迟 ms</span></div></div>

<h2>凭证</h2><div class="panel"><dl class="cred">
<dt>主体</dt><dd><a href="{e(s.get('url'))}" rel="nofollow noopener">{e(s.get('url'))}</a></dd>
<dt>端点</dt><dd>{e(s.get('endpoint') or '—')}</dd>
<dt>检查</dt><dd>{e(c.get('method'))} · HTTP {e(c.get('http_status') or '—')} · {e(c.get('response_state') or '—')} · {e(c.get('level'))}</dd>
<dt>证据 SHA-256</dt><dd>{e(ev.get('sha256'))}</dd>
<dt>证据 JSON</dt><dd><a href="/api/verifications/{e(rec['id'])}.json">/api/verifications/{e(rec['id'])}.json</a></dd>
<dt>签名</dt><dd>{e(sig.get('alg'))} · key {e(sig.get('key_id'))}</dd>
<dt>签名值</dt><dd>{e(sig.get('value'))}</dd>
<dt>公钥</dt><dd><a href="/.well-known/verification-key.json">/.well-known/verification-key.json</a></dd>
</dl></div>

<h2>如何验签</h2><div class="panel"><div class="cred" style="grid-template-columns:1fr">
<p style="margin:0">Ed25519。取本页 JSON 的 <code>check</code>、<code>claim</code>、<code>evidence</code>、<code>source</code>；移除 <code>signature</code> 字段后按规范化 JSON 计算 SHA-256，应与 <code>evidence.sha256</code> 一致；再用公钥验证 <code>signature.value</code>。记录只读。</p>
<pre>{e(body)}</pre></div></div>

<h2>如何引用</h2><div class="panel"><div class="cred" style="grid-template-columns:1fr"><div class="cite">{e(cite)}</div>
<p style="margin:0;font-size:11.5px;color:var(--dim)">稳定页面：<a href="{e(ev.get('page'))}">{e(ev.get('page'))}</a> · JSON：<a href="/api/verifications/{e(rec['id'])}.json">/api/verifications/{e(rec['id'])}.json</a></p></div></div>

<p style="margin:18px 0 0"><a href="/verify.html">← 回到验真列表</a></p>
</main><script src="/site.js"></script></body></html>"""