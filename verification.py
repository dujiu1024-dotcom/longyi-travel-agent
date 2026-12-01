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
                 response_state=None, latency_ms=None, evidence_note=None, raw_evidence=None,
                 attempts=None, endpoint_used=None) -> dict:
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
    if endpoint_used:
        unsigned["check"]["endpoint_used"] = endpoint_used
    if attempts:
        unsigned["check"]["attempts"] = attempts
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
    sql = """INSERT OR REPLACE INTO verifications
           (id, subject_url, subject_name, result, level, confidence, checked_at,
            record, signature, signature_alg, key_id, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"""
    args = (record["id"], record["subject"]["url"], record["subject"].get("name"),
            record["check"]["result"], record["check"]["level"], record["confidence"],
            record["check"]["checked_at"], json.dumps(record, ensure_ascii=False),
            record["signature"]["value"], record["signature"]["alg"], record["signature"]["key_id"],
            now_iso())
    for i in range(4):
        try:
            con.execute(sql, args)
            con.commit()
            return
        except sqlite3.OperationalError as e:
            if "locked" not in str(e).lower() or i == 3:
                raise
            time.sleep(1.5)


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
    if not ep:
        for key in ("supportedInterfaces", "additionalInterfaces"):
            for i in card.get(key) or []:
                if isinstance(i, dict) and str(i.get("url", "")).startswith("http"):
                    return i["url"].strip()
    return ep


# --- auxiliary probes: do not write a target off after one mismatched call ---
CARD_PATHS = ("/.well-known/agent-card.json", "/.well-known/agent.json", "/agent-card.json", "/.well-known/a2a/agent-card.json")
CHECK_TEXT = "What can you do? Reply briefly; do not make changes."


class _OneRedirect(urllib.request.HTTPRedirectHandler):
    """Probes must be bounded: follow at most one redirect, never a long chain."""
    max_repeats = 1
    max_redirections = 1


_OPENER = urllib.request.build_opener(_OneRedirect)


def _origin(u):
    try:
        p = urlparse(u or "")
        if p.scheme in ("http", "https") and p.netloc:
            return f"{p.scheme}://{p.netloc}"
    except Exception:
        pass
    return ""


def _card_candidates(url):
    """The given URL first, then common well-known locations on the same origin."""
    url = (url or "").strip()
    out = [url] if url else []
    o = _origin(url)
    if o:
        for path in CARD_PATHS:
            c = o + path
            if c not in out:
                out.append(c)
    return [c for c in out if c.startswith("http")][:5]


def _fetch_json(u, timeout=8):
    req = urllib.request.Request(u, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return r.status, r.read(300000).decode("utf-8", "replace"), ""
    except urllib.error.HTTPError as e:
        return e.code, "", f"HTTP {e.code}"
    except Exception as e:
        return None, "", f"{type(e).__name__}: {e}"


def _is_card(obj):
    return isinstance(obj, dict) and bool(obj.get("name")) and bool(
        obj.get("url") or obj.get("endpoint") or obj.get("skills") or obj.get("description"))


def _post_json(u, body, headers, timeout=6):
    h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", "User-Agent": UA}
    h.update(headers or {})
    req = urllib.request.Request(u, data=json.dumps(body).encode(), headers=h, method="POST")
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return r.status, r.read(200000).decode("utf-8", "replace"), ""
    except urllib.error.HTTPError as e:
        try:
            detail = e.read(4000).decode("utf-8", "replace")
        except Exception:
            detail = ""
        return e.code, detail, f"HTTP {e.code}"
    except Exception as e:
        return None, "", f"{type(e).__name__}: {e}"


def _handshake_plan(endpoint):
    """Every sensible read-only call: JSON-RPC (0.3 / 1.0 / 0.2) and REST, on the
    advertised path and the common /a2a, /a2a/v1 variants."""
    ep = (endpoint or "").strip().rstrip("/")
    if not ep.startswith("http"):
        return []
    targets = [ep]
    path = urlparse(ep).path.rstrip("/")
    extra = []
    if path.endswith("/a2a/v1"):
        extra.append(ep[:-3].rstrip("/"))
    elif path.endswith("/a2a"):
        extra.append(ep + "/v1")
    elif not path:
        extra += [ep + "/a2a", ep + "/a2a/v1"]
    for t in extra:
        if t and t not in targets:
            targets.append(t)
    msg03 = {"role": "user", "messageId": "msg-verify", "parts": [{"kind": "text", "text": CHECK_TEXT}]}
    msg1 = {"role": "ROLE_USER", "messageId": "msg-verify", "parts": [{"text": CHECK_TEXT}]}
    plan = []
    for t in targets[:3]:
        rpc = lambda m, msg: {"jsonrpc": "2.0", "id": "verify-" + record_id(t), "method": m, "params": {"message": msg}}
        plan += [
            {"url": t, "method": "JSONRPC message/send (A2A 0.3)", "body": rpc("message/send", msg03), "headers": {}},
            {"url": t, "method": "JSONRPC SendMessage (A2A 1.0)", "body": rpc("SendMessage", msg1), "headers": {"A2A-Version": "1.0"}},
            {"url": t.rstrip("/") + "/message:send", "method": "REST message:send (A2A 1.0)", "body": {"message": msg1}, "headers": {"A2A-Version": "1.0"}},
            {"url": t.rstrip("/") + "/v1/message:send", "method": "REST v1/message:send (A2A 0.3)", "body": {"message": msg03}, "headers": {}},
        ]
    if targets:
        plan.append({"url": targets[0], "method": "JSONRPC tasks/send (A2A 0.2)",
                     "body": {"jsonrpc": "2.0", "id": "verify-legacy", "method": "tasks/send",
                              "params": {"id": "verify-legacy", "message": msg03}}, "headers": {}})
    return plan[:9]


def _classify_reply(st, body, err):
    """(state, note, ok) for one probe."""
    if st is None:
        return "unreachable", err or "no response", False
    if st in (401, 403):
        return "auth_required", f"HTTP {st}", False
    if st in (404, 405):
        return "no_endpoint", f"HTTP {st}", False
    if 200 <= st < 300:
        obj = None
        try:
            obj = json.loads(body or "")
        except Exception:
            m = re.search(r"data:\s*(\{.*\})", body or "", re.S)
            if m:
                try:
                    obj = json.loads(m.group(1))
                except Exception:
                    obj = None
        if isinstance(obj, dict):
            if obj.get("error"):
                msg = json.dumps(obj["error"], ensure_ascii=False)[:220]
                if "VERSION" in msg or "-32009" in msg:
                    return "version", msg, False
                if "skill" in msg.lower():
                    return "needs_skill", msg, False
                if "-32601" in msg or "method" in msg.lower():
                    return "method", msg, False
                return "error", msg, False
            result_obj = obj.get("result") if isinstance(obj.get("result"), dict) else {}
            state = ((result_obj.get("status") or {}).get("state") or "").lower()
            texts = []
            parts = (result_obj.get("parts") or []) + (((result_obj.get("status") or {}).get("message") or {}).get("parts") or [])
            for part in parts:
                if isinstance(part, dict) and part.get("text"):
                    texts.append(part["text"])
            if texts or state in ("completed", "succeeded"):
                return "verified", (" ".join(texts))[:300] or f"state {state}", True
            if state in ("submitted", "working", "input-required"):
                return "verified", f"state {state}", True
            return "protocol_mismatch", f"HTTP {st}: no message", False
        return "protocol_mismatch", f"HTTP {st}: non-JSON reply", False
    snippet = (body or "")[:180]
    if "VERSION" in snippet or "-32009" in snippet:
        return "version", f"HTTP {st}: {snippet}", False
    if "-32601" in snippet or "method not found" in snippet.lower():
        return "method", f"HTTP {st}: {snippet}", False
    if "skill" in snippet.lower():
        return "needs_skill", f"HTTP {st}: {snippet}", False
    return "error", f"HTTP {st}: {snippet}", False


def _run_handshake(card, deadline):
    """Probe all call shapes; stop at the first that answers. Returns (result, note, method, endpoint, attempts)."""
    attempts = []
    any_reply = any_auth = False
    bearer = os.environ.get("VERIFY_BEARER")
    best = ("unreachable", "no interface advertised", "a2a.handshake.multi", "", attempts)
    for item in _handshake_plan(_norm_endpoint(card)):
        if time.time() > deadline:
            attempts.append({"phase": "handshake", "url": item["url"], "method": item["method"],
                             "http_status": None, "state": "skipped", "note": "budget exhausted"})
            break
        st, body, err = _post_json(item["url"], item["body"], item["headers"])
        state, note, ok = _classify_reply(st, body, err)
        attempts.append({"phase": "handshake", "url": item["url"], "method": item["method"],
                         "http_status": st, "state": state, "note": (note or "")[:180]})
        if st is not None:
            any_reply = True
        if state == "auth_required":
            any_auth = True
            if bearer:
                h = {**item["headers"], "Authorization": "Bearer " + bearer}
                st2, body2, err2 = _post_json(item["url"], item["body"], h)
                state2, note2, ok2 = _classify_reply(st2, body2, err2)
                attempts.append({"phase": "handshake", "url": item["url"], "method": item["method"] + " + bearer",
                                 "http_status": st2, "state": state2, "note": (note2 or "")[:180]})
                if ok2:
                    return "verified", note2, item["method"] + " + bearer", item["url"], attempts
        if ok:
            return "verified", note, item["method"], item["url"], attempts
    if any_auth:
        return "auth_required", "endpoint requires authentication on every shape tried", "a2a.handshake.multi", "", attempts
    if any_reply:
        return "protocol_mismatch", "endpoint answered, but no A2A call shape completed", "a2a.handshake.multi", "", attempts
    return best[0], best[1], best[2], best[3], attempts


def verify_card(url: str, do_handshake=None, con=None):
    """Fetch a card and (optionally) say hello over A2A, then build a record.

    Only read-only "what can you do?" calls are sent. If the first call shape
    fails, it retries other paths/bindings and records every attempt and why it
    failed, so a protocol mismatch is evidence, not a verdict.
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
    attempts = []
    started = time.time()
    card_deadline = started + 18
    for cu in _card_candidates(url):
        if time.time() > card_deadline:
            attempts.append({"phase": "card", "url": cu, "method": "GET", "http_status": None,
                             "state": "skipped", "note": "card fetch budget exhausted"})
            break
        st, txt, err = _fetch_json(cu)
        obj = None
        if st and 200 <= st < 300:
            try:
                obj = json.loads(txt)
            except Exception:
                err = "not JSON"
        if _is_card(obj):
            card, raw, http_status = obj, txt[:20000], st
            note = f"GET {st}: card parsed" + ("" if cu == url else f" (from {cu})")
            attempts.append({"phase": "card", "url": cu, "method": "GET", "http_status": st, "state": "ok"})
            break
        attempts.append({"phase": "card", "url": cu, "method": "GET", "http_status": st,
                         "state": "failed", "note": (err or "not an Agent Card")[:180]})
    if not card:
        card = {"card_url": url, "name": url, "endpoint": "", "exchange": "down", "exchange_note": "",
                "_result": "unreachable", "_level": "endpoint_down", "_confidence": 0.4}
        rec = build_record(card, checked_at=checked, http_status=http_status,
                           evidence_note="no parseable Agent Card at " + " , ".join(a["url"] for a in attempts),
                           raw_evidence=raw, attempts=attempts)
        if con is not None:
            upsert(con, rec)
        return rec
    card["card_url"] = url
    card["endpoint"] = _norm_endpoint(card)
    result, note = "card_ok", note or f"GET {http_status}: card parsed"
    method, endpoint_used = "card.get", ""
    if do_handshake and card.get("endpoint") and is_public_url(card["endpoint"]):
        attempts_before = len(attempts)
        result, hnote, method, endpoint_used, h_attempts = _run_handshake(card, time.time() + 35)
        attempts += h_attempts
        if result == "verified":
            note = f"{method} {endpoint_used}: {hnote}"
        else:
            tried = "; ".join(f"{a.get('method')} {a.get('url')} -> {a.get('state')}" for a in attempts[attempts_before:])[:700]
            note = (hnote + " | tried: " + tried)[:1000]
    elif do_handshake:
        attempts.append({"phase": "handshake", "url": "", "method": "a2a", "http_status": None,
                         "state": "skipped", "note": "card advertises no endpoint"})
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
    rec = build_record(card, checked_at=checked, method=method, http_status=http_status,
                       response_state=card["exchange"], latency_ms=int((time.time() - started) * 1000),
                       evidence_note=note, raw_evidence=raw, attempts=attempts, endpoint_used=endpoint_used)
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
    att = c.get("attempts") or []
    att_html = ""
    for a in att:
        st = f" · HTTP {a.get('http_status')}" if a.get("http_status") else ""
        nt = f" · {a.get('note')}" if a.get("note") else ""
        att_html += f"<div>{e(a.get('method'))} {e(a.get('url'))} → {e(a.get('state'))}{e(st)}{e(nt)}</div>"
    att_block = f'<dt>尝试</dt><dd class="tries">{att_html}</dd>' if att_html else ""
    cite = f"[龍奕·网络巡游 {rec['id']}]({ev.get('page')}) — {s.get('name') or s.get('url')}, {c.get('checked_at')}"
    return f"""<!doctype html><html lang="zh"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(s.get('name') or 'Agent')} · 验真凭证 · 龍奕·网络巡游</title>
<meta name="description" content="Signed verification credential for {e(s.get('url'))}">
<link rel="canonical" href="{e(ev.get('page'))}"><link rel="stylesheet" href="/site.css">
<style>.cred{{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:5px 16px;padding:12px 14px;font-size:11.5px}}.cred dt{{font:400 9px/1.8 var(--mono);letter-spacing:.06em;color:var(--faint);text-transform:uppercase}}.cred dd{{margin:0;word-break:break-all;color:var(--txt)}}.cred a{{color:var(--cyan)}}.cred pre{{grid-column:1/-1;margin:8px 0 0;background:#070b0d;border:1px solid var(--line);color:var(--dim);padding:10px;overflow:auto;font:400 9.5px/1.6 var(--mono);white-space:pre-wrap;word-break:break-all}}.tries div{{font:400 9.5px/1.7 var(--mono);color:var(--dim);border-top:1px solid #111a1f;padding:4px 0}}.cite{{font:400 10px/1.7 var(--mono);color:var(--dim);background:#070b0d;border:1px solid var(--line);padding:10px;word-break:break-all}}@media(max-width:720px){{.cred{{grid-template-columns:1fr}}}}</style></head>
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
{att_block}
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