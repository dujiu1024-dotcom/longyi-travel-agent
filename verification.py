"""Citable verification records.

A record is a small, signed JSON document that says: "this agent card/endpoint
was checked at this time, by this method, with this result, and here is the
evidence". Records are stable by subject URL, stored in SQLite, and published at
/v/<id> and /api/verifications/<id>.json.

Signing is Ed25519 only. Production fails closed when `cryptography` or the
configured key is unavailable; explicit test/development mode may generate a
temporary local key. The public key is served at
/.well-known/verification-key.json and old key ids remain in the key ring.
"""
import base64, copy, hashlib, html, json, os, re, sqlite3, subprocess, tempfile, time
import urllib.error, urllib.request
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import config
import db as agentdb
import netguard
import probe_matrix
import status as vstatus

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


def subject_key(record: dict) -> str:
    """Stable DB key even when a private URL was redacted from public payload.

    The record id is derived from the original target before redaction, so it
    keeps distinct invalid/private targets separate without storing that target
    in the public subject field.
    """
    url = str((record.get("subject") or {}).get("url") or "").strip()
    return url or ("withheld:" + str(record.get("id") or ""))


def is_public_url(url: str) -> bool:
    """Reject SSRF targets before the server fetches a user-supplied URL.

    Delegates to netguard so the card fetcher, the probe matrix and the polite
    crawler all share one definition (scheme, port, literal host and every
    resolved address).
    """
    return netguard.is_public_url(url)


def key_id_for(public_raw: bytes) -> str:
    return sha256_hex(public_raw)[:16]


def _decrypt_with_openssl(path: str, pass_file: str) -> bytes:
    """Decrypt the AES-256-CBC/PBKDF2 archive produced by deploy/backup.sh."""
    if not pass_file or not os.path.isfile(pass_file):
        raise RuntimeError("encrypted signing key requires a readable passphrase file")
    cmd = ["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000",
           "-in", path, "-pass", "file:" + pass_file]
    try:
        proc = subprocess.run(cmd, check=True, capture_output=True)
    except FileNotFoundError:
        raise RuntimeError("openssl is required to decrypt the signing key")
    except subprocess.CalledProcessError as e:
        msg = (e.stderr or b"").decode("utf-8", "replace").strip()[:200]
        raise RuntimeError("cannot decrypt signing key: " + msg)
    return proc.stdout


def encrypt_private_pem(pem: bytes, out_path: str, pass_file: str) -> str:
    """Encrypt a PEM key with the same scheme as deploy/backup.sh (no new format)."""
    if not pass_file or not os.path.isfile(pass_file):
        raise RuntimeError("passphrase file not found: %s" % pass_file)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    fd, tmp_in = tempfile.mkstemp(prefix=".key-plain-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(pem)
        os.chmod(tmp_in, 0o600)
        tmp_out = out_path + ".tmp"
        cmd = ["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-salt",
               "-in", tmp_in, "-out", tmp_out, "-pass", "file:" + pass_file]
        subprocess.run(cmd, check=True, capture_output=True)
        os.chmod(tmp_out, 0o600)
        os.replace(tmp_out, out_path)
    finally:
        try:
            os.unlink(tmp_in)
        except OSError:
            pass
    return out_path


def assert_signing_configured():
    """Preflight active signing capability without generating an identity."""
    try:
        from cryptography.hazmat.primitives import serialization  # noqa: F401
    except ImportError as exc:
        raise RuntimeError("cryptography is required for Ed25519 signing; refusing HMAC fallback") from exc
    if config.SIGNING_KEY_ENCRYPTED:
        if not config.SIGNING_KEY_ENC_PATH or not os.path.isfile(config.SIGNING_KEY_ENC_PATH):
            raise RuntimeError("encrypted signing key is missing; set VERIFICATION_KEY_ENC_PATH")
        if not config.SIGNING_KEY_PASSPHRASE_FILE or not os.path.isfile(
                config.SIGNING_KEY_PASSPHRASE_FILE):
            raise RuntimeError("encrypted signing-key passphrase file is missing")
        return
    if not config.SIGNING_KEY_PATH or not os.path.isfile(config.SIGNING_KEY_PATH):
        if config.production_mode():
            raise RuntimeError(
                "signing key is missing in production; restore it or configure the encrypted "
                "key before starting. Refusing to generate a new identity silently")
        return
    with open(config.SIGNING_KEY_PATH, "rb") as f:
        serialization.load_pem_private_key(f.read(), password=None)


def _load_private_key():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    if config.SIGNING_KEY_ENCRYPTED:
        path = config.SIGNING_KEY_ENC_PATH
        if not path or not os.path.isfile(path):
            raise RuntimeError("encrypted signing key not found: %s" % (path or "<unset>"))
        pem = _decrypt_with_openssl(path, config.SIGNING_KEY_PASSPHRASE_FILE)
        return serialization.load_pem_private_key(pem, password=None)

    path = config.SIGNING_KEY_PATH
    if os.path.exists(path):
        with open(path, "rb") as f:
            return serialization.load_pem_private_key(f.read(), password=None)
    if config.production_mode():
        raise RuntimeError("refusing to generate a new production signing key; restore the existing key")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    private = Ed25519PrivateKey.generate()
    pem = private.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(pem)
    return private


def _load_key():
    """Return the configured Ed25519 key; never silently fall back to HMAC."""
    if "key" in _KEY_CACHE:
        return _KEY_CACHE["key"]
    try:
        from cryptography.hazmat.primitives import serialization  # noqa: F401
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: F401
    except ImportError as exc:
        raise RuntimeError("cryptography is required; silent HMAC fallback is disabled") from exc

    private = _load_private_key()
    public_raw = private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )
    key = (private, public_raw, "Ed25519", key_id_for(public_raw))
    _KEY_CACHE["key"] = key
    return key


def read_keyring(path=None) -> dict:
    """Read the public-key ring: every key id ever used to sign a record."""
    path = path or config.SIGNING_KEYRING_PATH
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except Exception:
        return {}
    keys = doc.get("keys")
    out = {}
    if isinstance(keys, list):
        for entry in keys:
            if isinstance(entry, dict) and entry.get("key_id") and entry.get("public_key_b64"):
                out[str(entry["key_id"])] = entry
    elif isinstance(keys, dict):
        for kid, entry in keys.items():
            if isinstance(entry, dict) and entry.get("public_key_b64"):
                entry = dict(entry)
                entry.setdefault("key_id", str(kid))
                out[str(kid)] = entry
    return out


def write_keyring(keys: dict, path=None) -> str:
    path = path or config.SIGNING_KEYRING_PATH
    entries = [e for e in keys.values() if isinstance(e, dict) and e.get("key_id")]
    entries.sort(key=lambda e: (e.get("status") != "active", e.get("created_at") or ""))
    doc = {"schema": "longyi.verification-keyring/v1", "keys": entries}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    return path


def all_public_keys(public_raw: bytes = None) -> dict:
    """Keyring plus the currently active key, so retired records still verify."""
    keys = read_keyring()
    if public_raw is None:
        try:
            _, public_raw, alg, _ = _load_key()
        except Exception:
            return keys
        if alg != "Ed25519" or not public_raw:
            return keys
    entry = dict(keys.get(key_id_for(public_raw)) or {})
    entry.update({
        "alg": "Ed25519",
        "key_id": key_id_for(public_raw),
        "public_key_b64": base64.b64encode(public_raw).decode(),
        "public_key_hex": public_raw.hex(),
        "status": "active",
    })
    entry.setdefault("created_at", "")
    keys[entry["key_id"]] = entry
    return keys


def verify_record(record: dict, keys: dict = None) -> dict:
    """Verify one record against the key id it names, not just the active key."""
    sig = record.get("signature") or {}
    kid = str(sig.get("key_id") or "")
    if sig.get("alg") != "Ed25519":
        return {"ok": False, "key_id": kid, "reason": "unsupported algorithm: %s" % sig.get("alg")}
    keys = all_public_keys() if keys is None else keys
    entry = keys.get(kid)
    if not entry:
        return {"ok": False, "key_id": kid, "reason": "unknown key_id"}
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        public = Ed25519PublicKey.from_public_bytes(base64.b64decode(entry["public_key_b64"]))
        signed = copy.deepcopy(record)
        signed.pop("signature", None)
        # citation and snapshot are response-time presentation metadata, attached
        # after signing (snapshot says how old the published copy is).
        signed.pop("citation", None)
        signed.pop("snapshot", None)
        if isinstance(signed.get("evidence"), dict):
            signed["evidence"].pop("raw", None)  # raw is attached after signing
        hashed = copy.deepcopy(signed)
        if isinstance(hashed.get("evidence"), dict):
            hashed["evidence"].pop("sha256", None)
        want = sha256_hex(canonical(hashed))
        got = (record.get("evidence") or {}).get("sha256")
        if want != got:
            return {"ok": False, "key_id": kid, "reason": "evidence sha256 mismatch"}
        public.verify(base64.b64decode(sig.get("value") or ""), canonical(signed))
    except Exception as e:
        return {"ok": False, "key_id": kid, "reason": "%s: %s" % (type(e).__name__, str(e)[:120])}
    return {"ok": True, "key_id": kid, "status": entry.get("status") or "active"}


def sign(unsigned: dict) -> dict:
    private, _public_raw, alg, key_id = _load_key()
    if alg != "Ed25519":
        raise RuntimeError("unsupported signing algorithm: %s" % alg)
    sig = private.sign(canonical(unsigned))
    value = base64.b64encode(sig).decode()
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
        keys = all_public_keys(public_raw)
        doc["keys"] = [
            {k: e.get(k) for k in ("key_id", "alg", "public_key_b64", "public_key_hex",
                                   "status", "created_at", "retired_at")}
            for e in keys.values()
        ]
        doc["retired_key_ids"] = [e["key_id"] for e in keys.values()
                                  if e.get("status") == "retired"]
    else:
        doc["note"] = "Ed25519 public key unavailable; configure the signing key and cryptography."
    return doc


def _parse_http(note: str):
    m = re.search(r"HTTP (\d{3})", note or "")
    return int(m.group(1)) if m else None


def _result_of(exchange: str):
    st = (exchange or "pending").strip()
    if st in ("sent", "verified"):
        return "verified", "endpoint_answered", 0.75
    if st == "pending":
        return "self_described", "card_ok", 0.2
    if st in ("needs_auth", "auth_required"):
        return "auth_required", "endpoint_auth", 0.65
    if st == "denied":
        return "denied", "probe_denied", 0.9
    if st in ("version", "version_mismatch"):
        return "version_mismatch", "endpoint_answered", 0.6
    if st in ("method", "method_mismatch"):
        return "method_mismatch", "endpoint_answered", 0.6
    if st in ("needs_skill",):
        return "needs_skill", "endpoint_answered", 0.6
    if st in ("proto", "protocol_mismatch"):
        return "protocol_mismatch", "endpoint_answered", 0.6
    if st == "not_a2a":
        return "not_a2a", "endpoint_answered", 0.55
    if st == "no_endpoint":
        return "no_endpoint", "endpoint_answered", 0.6
    if st == "invalid_endpoint":
        return "invalid_endpoint", "card_invalid", 0.9
    if st == "payment_required":
        return "payment_required", "endpoint_answered", 0.6
    if st == "rate_limited":
        return "rate_limited", "endpoint_answered", 0.55
    if st == "transient":
        return "transient", "endpoint_error", 0.5
    if st in ("error", "failed"):
        return "failed", "endpoint_error", 0.55
    return "unreachable", "endpoint_down", 0.5


# The canonical status owns the record's result.  `_result` from an older probe
# must never override a newer exchange/status (that produced 178 contradictions).
STATUS_RESULT = {
    "verified": ("verified", "endpoint_answered", 0.75),
    "self_described": ("self_described", "card_ok", 0.2),
    "non_a2a": ("not_a2a", "endpoint_answered", 0.55),
    "no_endpoint": ("no_endpoint", "endpoint_answered", 0.6),
    "protocol_mismatch": ("protocol_mismatch", "endpoint_answered", 0.6),
    "version_mismatch": ("version_mismatch", "endpoint_answered", 0.6),
    "method_mismatch": ("method_mismatch", "endpoint_answered", 0.6),
    "input_shape_mismatch": ("input_shape_mismatch", "endpoint_answered", 0.6),
    "needs_skill": ("needs_skill", "endpoint_answered", 0.6),
    "invalid_endpoint": ("invalid_endpoint", "card_invalid", 0.9),
    "auth_required": ("auth_required", "endpoint_auth", 0.65),
    "denied": ("denied", "probe_denied", 0.9),
    "payment_required": ("payment_required", "endpoint_answered", 0.6),
    "rate_limited": ("rate_limited", "endpoint_answered", 0.55),
    "transient": ("transient", "endpoint_error", 0.5),
    "unreachable": ("unreachable", "endpoint_down", 0.5),
    "dormant": ("self_described", "card_ok", 0.2),
    "self_node": ("self_described", "card_ok", 0.2),
}


CLAIMS = {
    "verified": ("对方在 A2A message/send 上回了话；未验证其任务输出质量。", "It answered an A2A message/send; output quality was not assessed."),
    "self_described": ("只有名片自述，尚无通话证据。", "Card self-description only; no handshake evidence."),
    "auth_required": ("端点存在，但要求认证；本次未带凭据。", "The endpoint exists but requires authentication; no credentials were sent."),
    "protocol_mismatch": ("对方有正常应答，只是这次调用没按它的入口或格式对上；责任在我们这边，不代表对方不可用。只有「验真通过」表示握手成功。", "The target answered normally; our call did not match its entry or format. The gap is on our side and does not mean the target is unusable. Only Verified means a completed handshake."),
    "version_mismatch": ("对方是活的 A2A，只接受另一个 A2A 版本；我们没敲对门，不代表对方坏了。", "The target is a live A2A agent that only accepts another A2A version; our call missed its door, not that it is broken."),
    "method_mismatch": ("对方是活的 A2A，只是方法名属于另一种方言；我们没敲对门。", "The target is a live A2A agent whose method name is another dialect; our call missed its door."),
    "input_shape_mismatch": ("对方是活的 A2A，只要求按它声明的字段/负载调用；我们没敲对门。", "The target is a live A2A agent that requires the fields/payload it declares; our call missed its door."),
    "needs_skill": ("对方是活的 A2A，只是要求先指定技能 id；接口本身正常。", "The target is a live A2A agent that only asks for a skill id; the endpoint itself is healthy."),
    "not_a2a": ("端点是一个非 A2A 的 agent 协议（如 MCP JSON-RPC）；不是协议不符。", "The endpoint speaks a non-A2A agent protocol (e.g. MCP JSON-RPC); not a protocol mismatch."),
    "no_endpoint": ("名片存在，但 404/405/410 或应答不是可用的 A2A 形状。", "The card exists, but 404/405/410 or the answer is not a usable A2A shape."),
    "payment_required": ("端点返回 HTTP 402 / x402 付费墙；未证明它是可用的 A2A 端点。", "The endpoint returned an HTTP 402 / x402 paywall; it is not shown to be a working A2A endpoint."),
    "rate_limited": ("对方返回 429；按 Retry-After 和退避稍后再试。", "It returned 429; retry later using Retry-After and backoff."),
    "transient": ("5xx、超时或连接中断；先按临时故障退避重试。", "5xx, timeout or connection reset; retry with backoff."),
    "failed": ("调用返回错误；具体原因见证据。", "The call returned an error; see the evidence for details."),
    "unreachable": ("当前网络不可达，未取得可用响应。", "Unreachable from the current network; no usable response."),
    "invalid_card": ("目标地址没有返回可解析的 Agent Card。", "The target did not return a parseable Agent Card."),
    "invalid_endpoint": ("名片给出的地址不是绝对的 http(s) URL，无法探测；终态，不再重试。", "The card's address is not an absolute http(s) URL and cannot be probed; terminal, no retry."),
    "card_ok": ("名片可解析，但本次没有发起通话；能力仍属自述。", "The card parsed, but no handshake was made; capabilities remain self-described."),
}


def build_record(card: dict, *, checked_at=None, method="a2a.message/send", http_status=None,
                 response_state=None, latency_ms=None, evidence_note=None, raw_evidence=None,
                 attempts=None, endpoint_used=None, protocol=None, blocked_step=None) -> dict:
    url = (card.get("card_url") or card.get("url") or "").strip()
    rid = record_id(url)
    if card.get("status"):
        result, level, confidence = STATUS_RESULT.get(vstatus.key(card["status"]),
                                                      _result_of(card.get("exchange")))
    else:
        result, level, confidence = _result_of(card.get("exchange"))
    checked_at = checked_at or card.get("exchanged_at") or card.get("last_seen") or card.get("first_seen") or now_iso()
    # Redact before hashing/signing. Rewriting a stored record at read time
    # would make every later evidence/signature check fail.
    note = redact_text(evidence_note if evidence_note is not None
                       else (card.get("exchange_note") or ""))
    claim_zh, claim_en = CLAIMS.get(result, CLAIMS["self_described"])
    tier = str(card.get("verify_tier") or "unknown")
    skill = str(card.get("skill_checked") or "")
    if tier == "L2" and skill:
        claim_zh += " 并按其声明的只读技能「%s」真实调用一次，拿到结果；只读、无副作用。" % skill
        claim_en += " It also made one real call to its declared read-only skill \"%s\" and got a result; read-only, no side effect." % skill
    elif tier == "L3" and skill:
        claim_zh += " 只用不完整参数触发了技能「%s」的参数校验（未执行，无副作用）。" % skill
        claim_en += " Only an incomplete request was sent to skill \"%s\" to trigger parameter validation (not executed, no side effect)." % skill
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
            "url": redact_url(url),
            "name": redact_text(card.get("name")),
            "endpoint": redact_url(card.get("endpoint") or card.get("url")),
        },
        "check": {
            "checked_at": checked_at,
            "method": method,
            "http_status": http_status if http_status is not None else _parse_http(note),
            "response_state": response_state or card.get("exchange") or "pending",
            "latency_ms": latency_ms,
            "result": result,
            "level": level,
            "status": card.get("status") or vstatus.classify_card(card),
            "network": vstatus.network_name(),
        },
        "claim": {"zh": claim_zh, "en": claim_en},
        "confidence": round(float(confidence), 2),
        "ttl_hours": ttl,
        "next_check_at": next_check,
        "evidence": {
            "url": redact_url(config.absolute(f"/api/verifications/{rid}.json")),
            "page": redact_url(config.absolute(f"/v/{rid}")),
            "sha256": "",
            "excerpt": (note or "")[:1200],
        },
        "source": {
            "card_url": redact_url(url),
            "card_sha256": sha256_hex(canonical(card.get("doc") or card)),
            "discovered_via": redact_text(card.get("source")),
        },
    }
    if endpoint_used:
        unsigned["check"]["endpoint_used"] = redact_url(endpoint_used)
    if protocol:
        unsigned["check"]["protocol"] = protocol
    if card.get("retry_after_seconds"):
        unsigned["check"]["retry_after"] = int(card["retry_after_seconds"])
    if blocked_step:
        unsigned["check"]["blocked_step"] = redact_text(blocked_step)
    if attempts:
        unsigned["check"]["attempts"] = _redact_walk(attempts)
    if tier:
        unsigned["check"]["tier"] = tier
    if skill:
        unsigned["check"]["skill"] = redact_text(skill)
        unsigned["check"]["skill_executed"] = bool(card.get("skill_executed"))
    if card.get("skill_summary"):
        unsigned["check"]["skill_summary"] = redact_text(
            str(card["skill_summary"])[:400])
    auth = str(card.get("probe_authorization") or "")
    if auth:
        unsigned["check"]["authorization"] = auth
    # Hash the record with the hash field blanked, then sign the record containing it.
    unsigned["evidence"]["sha256"] = ""
    hash_base = json.loads(json.dumps(unsigned, ensure_ascii=False))
    hash_base["evidence"].pop("sha256", None)
    unsigned["evidence"]["sha256"] = sha256_hex(canonical(hash_base))
    unsigned["signature"] = sign(unsigned)
    if raw_evidence is not None:
        unsigned["evidence"]["raw"] = raw_evidence
    return unsigned


def sync_card_from_record(con, record, *, old_card_at="", old_card_raw=None, commit=True):
    """Mirror a fresh probe into the card row used by public pages.

    The signed verification table and the directory card document have separate
    writers. Updating only the former leaves /a pages and /api/cards showing the
    old status even after a successful re-probe. This function updates only
    probe-owned fields and refuses to overwrite evidence another writer added
    during the network probe. Historical records are never changed.
    """
    chk = record.get("check") or {}
    checked_at = str(chk.get("checked_at") or "")
    url = subject_key(record)
    row = con.execute("SELECT doc FROM cards WHERE card_url=?", (url,)).fetchone()
    if not row:
        return "missing_card"
    try:
        card = json.loads(row[0])
    except (TypeError, ValueError):
        return "missing_card"
    current_at = str(card.get("exchanged_at") or card.get("last_checked") or "")
    if old_card_raw is not None and row[0] != old_card_raw:
        return "skipped_newer"
    if old_card_raw is None and current_at != old_card_at and current_at != checked_at:
        return "skipped_newer"
    st = chk.get("status") or chk.get("result")
    if not st:
        return "missing_status"
    attempts = chk.get("attempts") or []
    card.update({
        "status": st,
        "exchange": chk.get("response_state") or card.get("exchange"),
        "exchanged_at": checked_at or current_at,
        "exchange_note": ((record.get("evidence") or {}).get("excerpt") or "")[:1200],
        "protocol_actual": chk.get("protocol") or None,
        "blocked_step": chk.get("blocked_step") or "",
        "rechecked_at": checked_at,
        "recheck_method": chk.get("method"),
        "probe": {
            "result": chk.get("result"),
            "protocol": chk.get("protocol"),
            "blocked_step": chk.get("blocked_step") or "",
            "tries": len(attempts),
            "endpoint_used": chk.get("endpoint_used"),
            "attempts": attempts[-14:],
        },
    })
    if chk.get("retry_after"):
        card["retry_after_seconds"] = int(chk["retry_after"])
    else:
        card.pop("retry_after_seconds", None)
    card["next_retry"] = vstatus.next_retry_from(card)
    for attempt in range(3):
        try:
            con.execute("UPDATE cards SET exchange=?,endpoint=?,name=?,doc=? WHERE card_url=?",
                        (card.get("exchange"), card.get("endpoint"), card.get("name"),
                         json.dumps(card, ensure_ascii=False), url))
            if commit:
                con.commit()
            return "updated"
        except sqlite3.OperationalError as exc:
            if commit:
                con.rollback()
            if "locked" not in str(exc).lower() or attempt == 2:
                raise
            time.sleep(1.5 * (attempt + 1))
    return "skipped_newer"


def _record_check(con, record):
    """Append to the probe trail; repeated failures are what make a card unreachable."""
    if con is None:
        return
    try:
        chk = record.get("check") or {}
        url = subject_key(record)
        row = con.execute("SELECT checked_at FROM probe_history WHERE subject_url=? "
                          "ORDER BY checked_at DESC, id DESC LIMIT 1", (url,)).fetchone()
        if row and row[0] and str(row[0]) > str(chk.get("checked_at") or ""):
            return  # a newer check is already recorded
        agentdb.add_probe_history(con, url,
                                  chk.get("checked_at"), chk.get("status"),
                                  network=chk.get("network"), http_status=chk.get("http_status"),
                                  note=(record.get("evidence") or {}).get("excerpt"),
                                  retry_after=chk.get("retry_after"))
    except Exception:
        pass


def upsert(con: sqlite3.Connection, record: dict, force=False):
    """Append an immutable version, then atomically update the latest projection.

    ``force`` now means "allow an equal checked_at payload to be considered"; it
    never overwrites an old version.  Older evidence still cannot replace the
    current alias.  Identical payloads are idempotent and return False because
    the latest projection did not change.
    """
    import credential_versions
    record = copy.deepcopy(record)
    record.pop("citation", None)  # response-time metadata is not signed/stored
    at = str((record.get("check") or {}).get("checked_at") or "")
    subject_url = subject_key(record)
    raw = json.dumps(record, ensure_ascii=False)
    now = now_iso()
    insert_sql = """INSERT INTO verifications
           (id, subject_url, subject_name, result, level, confidence, checked_at,
            record, signature, signature_alg, key_id, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"""
    update_sql = """UPDATE verifications SET
            id=?, subject_name=?, result=?, level=?, confidence=?, checked_at=?,
            record=?, signature=?, signature_alg=?, key_id=?, created_at=?
            WHERE rowid=?"""
    args = (record["id"], record["subject"].get("name"),
            record["check"]["result"], record["check"]["level"], record["confidence"],
            at, raw, record["signature"]["value"], record["signature"]["alg"],
            record["signature"]["key_id"], now)
    insert_args = (record["id"], subject_url) + args[1:]
    for i in range(4):
        try:
            credential_versions.ensure_schema(con)
            # Serialize the read/decide/write sequence across processes. Unlike
            # ON CONFLICT(subject_url), this also works on older/test schemas
            # where subject_url is not declared UNIQUE. credential_versions
            # .ensure_schema() is called before this and must not implicitly
            # commit after the write lock is acquired.
            if con.in_transaction:
                # Already inside a caller transaction; participate in it and do
                # not commit their unrelated work on an early return.
                con.execute("SAVEPOINT verification_upsert")
                own_transaction = False
            else:
                con.execute("BEGIN IMMEDIATE")
                own_transaction = True
            row = con.execute(
                "SELECT rowid, checked_at, record, subject_url FROM verifications "
                "WHERE subject_url=? OR id=? ORDER BY checked_at DESC, rowid DESC LIMIT 1",
                (subject_url, record["id"])).fetchone()
            if row and row[3] != subject_url and not (row[3] or "").startswith("withheld:"):
                # One-time key migration for a legacy private target whose
                # stored record has an empty public subject URL. Do not alter
                # the signed payload; only the internal lookup key changes.
                con.execute("UPDATE verifications SET subject_url=? WHERE rowid=?",
                            (subject_url, row[0]))
                row = (row[0], row[1], row[2], subject_url)
            # Append even when this is older evidence; immutable history is not
            # conditional on winning the latest-projection compare-and-swap.
            credential_versions.append(con, record)
            if row:
                old_at = str(row[1] or "")
                if old_at > at or (old_at == at and not force):
                    if own_transaction:
                        con.commit()
                    else:
                        con.execute("RELEASE SAVEPOINT verification_upsert")
                    return False
                if row[2] == raw and not force:
                    if own_transaction:
                        con.commit()
                    else:
                        con.execute("RELEASE SAVEPOINT verification_upsert")
                    return False
                con.execute(update_sql, args + (row[0],))
            else:
                con.execute(insert_sql, insert_args)
            if own_transaction:
                con.commit()
            else:
                con.execute("RELEASE SAVEPOINT verification_upsert")
            return True
        except sqlite3.OperationalError as e:
            con.rollback()
            if "locked" not in str(e).lower() or i == 3:
                raise
            time.sleep(1.5)
    return False


def get(con, rid: str):
    """Resolve a latest alias (v_<subject>) or an immutable version id."""
    row = con.execute("SELECT record FROM verifications WHERE id=?", (rid,)).fetchone()
    if row:
        return json.loads(row[0])
    if str(rid or "").startswith("v_"):
        import credential_versions
        return credential_versions.get_version(con, rid)
    return None


def public_lag_days() -> int:
    """Days the free surface lags behind the latest signed record (0 = off)."""
    try:
        return max(0, int(getattr(config, "PUBLIC_SNAPSHOT_LAG_DAYS", 0) or 0))
    except (TypeError, ValueError):
        return 0


def _published_row(con, subject_id, cutoff):
    """Newest archived version at least `cutoff`-old, else the oldest archived one."""
    try:
        return con.execute(
            "SELECT checked_at, record, version_id FROM ("
            " SELECT checked_at, record, version_id, ROW_NUMBER() OVER ("
            "  PARTITION BY subject_id ORDER BY"
            "  CASE WHEN checked_at <= ? THEN 0 ELSE 1 END,"
            "  CASE WHEN checked_at <= ? THEN checked_at END DESC,"
            "  checked_at ASC) rn"
            " FROM verification_versions WHERE subject_id=?) WHERE rn=1",
            (cutoff, cutoff, subject_id)).fetchone()
    except sqlite3.Error:
        return None


def _plus_days(stamp, days):
    try:
        dt = datetime.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    return _iso(dt + timedelta(days=days))


def published(con, rid: str, lag_days: int = None):
    """Resolve one record for the free surface, never fresher than `lag_days`.

    A permanent version id is immutable history already, so it is published as
    is.  A latest alias (v_<subject>) resolves to the newest archived version at
    least `lag_days` old.  While the archive is still warming up, the oldest
    archived version is published instead so pages never go dark; the snapshot
    block says so and names the date the fresher copy becomes free.

    Returns (record, snapshot) or (None, None).  snapshot is None when the lag is
    disabled.
    """
    lag = public_lag_days() if lag_days is None else max(0, int(lag_days))
    rec = get(con, rid)
    if not rec:
        return None, None
    if lag <= 0:
        return rec, None
    checked_at = (rec.get("check") or {}).get("checked_at")
    if not con.execute("SELECT 1 FROM verifications WHERE id=?", (rid,)).fetchone():
        return rec, {"state": "immutable", "lag_days": lag,
                     "published_checked_at": checked_at,
                     "available_at": checked_at}
    cutoff = _iso(datetime.now(timezone.utc) - timedelta(days=lag))
    row = _published_row(con, rid, cutoff)
    if not row:
        return rec, {"state": "unarchived", "lag_days": lag,
                     "published_checked_at": checked_at,
                     "available_at": _plus_days(checked_at, lag),
                     "note": "no archived version yet; the delay starts once this "
                             "record has an immutable version"}
    old_at, doc, version_id = row
    try:
        old = json.loads(doc)
    except (TypeError, ValueError):
        return rec, {"state": "unarchived", "lag_days": lag,
                     "published_checked_at": checked_at,
                     "available_at": _plus_days(checked_at, lag)}
    delayed = str(old_at or "") <= cutoff
    snap = {"state": "delayed" if delayed else "warming", "lag_days": lag,
            "published_checked_at": old_at, "version_id": version_id,
            "available_at": _plus_days(old_at, lag)}
    if not delayed:
        snap["note"] = ("archive still warming up: publishing the oldest archived "
                        "version until a %d-day-old one exists" % lag)
    return old, snap


def published_records(con, lag_days: int = None):
    """Every record as the free surface may publish it (bulk view)."""
    lag = public_lag_days() if lag_days is None else max(0, int(lag_days))
    if lag <= 0:
        return list_records(con)
    cutoff = _iso(datetime.now(timezone.utc) - timedelta(days=lag))
    docs = {}
    try:
        for sid, doc in con.execute(
                "SELECT subject_id, record FROM ("
                " SELECT subject_id, record, ROW_NUMBER() OVER ("
                "  PARTITION BY subject_id ORDER BY"
                "  CASE WHEN checked_at <= ? THEN 0 ELSE 1 END,"
                "  CASE WHEN checked_at <= ? THEN checked_at END DESC,"
                "  checked_at ASC) rn"
                " FROM verification_versions) WHERE rn=1", (cutoff, cutoff)):
            docs[sid] = doc
    except sqlite3.Error:
        docs = {}
    for sid, doc in con.execute("SELECT id, record FROM verifications"):
        docs.setdefault(sid, doc)
    recs = []
    for doc in docs.values():
        try:
            recs.append(json.loads(doc))
        except (TypeError, ValueError):
            continue
    recs.sort(key=lambda r: str((r.get("check") or {}).get("checked_at") or ""), reverse=True)
    return recs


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
    # Read-only by contract. Use `python3 -c 'import verification; ...'` or the
    # explicit seed/backfill command when missing initial records are intended.
    q = "SELECT record FROM verifications ORDER BY checked_at DESC"
    if limit:
        q += f" LIMIT {int(limit)}"
    return [json.loads(r[0]) for r in con.execute(q)]


def _internal_host(host: str) -> bool:
    host = (host or "").strip().strip("[]").lower()
    if not host:
        return False
    if host in ("localhost", "0.0.0.0", "::1") or host.endswith(".local") or host.endswith(".internal"):
        return True
    try:
        import ipaddress
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
    except Exception:
        return False


PRIVATE_RX = re.compile(
    r"(?:127(?:\.\d{1,3}){3}|localhost|0\.0\.0\.0|\[::1\]|"
    r"10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|"
    r"172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})", re.I)


def redact_text(text) -> str:
    """Remove private hosts embedded anywhere (names, notes, query strings)."""
    return PRIVATE_RX.sub("[internal]", str(text or ""))


def redact_url(u: str) -> str:
    """Never publish an internal host in a public evidence URL."""
    u = str(u or "")
    if not u:
        return u
    try:
        p = urlparse(u)
    except Exception:
        return ""
    if not p.scheme:
        return u if u.startswith("/") else ""
    if p.scheme not in ("http", "https") or _internal_host(p.hostname):
        return ""
    return u


def _redact_walk(o):
    if isinstance(o, dict):
        return {k: _redact_walk(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_redact_walk(v) for v in o]
    if isinstance(o, str):
        return redact_text(o)
    return o


def contains_private_evidence(record: dict) -> bool:
    """Check signed fields only; citation/raw are explicitly post-signature."""
    try:
        signed = copy.deepcopy(record)
        signed.pop("citation", None)
        signed.pop("snapshot", None)
        if isinstance(signed.get("evidence"), dict):
            signed["evidence"].pop("raw", None)
        return _redact_walk(signed) != signed
    except Exception:
        return True


def public_record(record: dict) -> dict:
    """Return the stored public payload, or a non-verifiable withheld marker.

    Redaction happens in build_record *before* hashing/signing. Rewriting an
    old signed record here would make its published evidence hash and signature
    false. Legacy records that still contain private hosts must therefore be
    withheld rather than returned in a modified but seemingly signed form.
    """
    import copy
    rec = copy.deepcopy(record or {})
    if contains_private_evidence(rec):
        return {
            "schema": rec.get("schema") or SCHEMA,
            "id": rec.get("id") or "",
            "withheld": True,
            "reason": "legacy record contains private internal evidence; "
                      "the original signed payload is not published",
        }
    if isinstance(rec.get("evidence"), dict) and "raw" in rec["evidence"]:
        # evidence.raw is attached after signing and never covered by the hash.
        rec["evidence"]["raw"] = _redact_walk(rec["evidence"]["raw"])
    if isinstance(rec.get("citation"), dict):
        rec["citation"] = _redact_walk(rec["citation"])
    return rec


def summary(record: dict) -> dict:
    if record.get("withheld"):
        return {"id": record.get("id") or "", "withheld": True,
                "result": "withheld", "level": "withheld",
                "name": "", "url": "", "endpoint": "",
                "checked_at": "", "confidence": 0.0,
                "protocol": "", "blocked_step": "", "tries": 0,
                "claim": {}, "evidence_url": "", "page": "",
                "signature": record.get("signature") or {}}
    return {
        "id": record["id"],
        "name": redact_text(record["subject"].get("name")),
        "url": redact_url(record["subject"].get("url")),
        "endpoint": redact_url(record["subject"].get("endpoint")),
        "result": record["check"]["result"],
        "status": record["check"].get("status") or vstatus.key(record["check"]["result"]),
        "level": record["check"]["level"],
        "checked_at": record["check"]["checked_at"],
        "confidence": record["confidence"],
        "protocol": record["check"].get("protocol"),
        "blocked_step": record["check"].get("blocked_step"),
        "tries": len(record["check"].get("attempts") or []),
        "claim": record.get("claim"),
        "evidence_url": redact_url(record["evidence"].get("url")),
        "page": redact_url(record["evidence"].get("page")),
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
# The matrix lives in probe_matrix.py so the crawler, the API and the CLI all
# try the same A2A shapes and record the same evidence.
CARD_PATHS = probe_matrix.CARD_PATHS
CHECK_TEXT = probe_matrix.CHECK_TEXT


def _card_candidates(url):
    """The given URL first, then common well-known locations on the same origin."""
    return probe_matrix.card_candidates(url)


def _handshake_plan(endpoint):
    """The shared matrix: A2A 1.0/0.3/0.2 JSON-RPC and REST, plus path siblings."""
    return probe_matrix.build_plan(endpoint)


def _classify_reply(st, body, err):
    """Backwards-compatible (state, note, ok) wrapper around the shape classifier."""
    c = probe_matrix.classify(st, body, err=err)
    return c["state"], c["detail"], c["ok"]


def _run_handshake(card, deadline):
    """Run the probe matrix; returns (result, note, method, endpoint, attempts, protocol, blocked, state)."""
    ep = _norm_endpoint(card)
    if not ep:
        return ("unreachable", "no interface advertised", "a2a.probe.matrix", "", [],
                "unknown (no endpoint)", "no interface advertised", "unreachable")
    # Pass the card's own read-only skills so the matrix also tries the data-part
    # envelopes (skillId + the card's example payload). Many live agents reject a
    # plain text probe with -32602 "skill id required" / "DataPart required" even
    # though they would answer a well-formed skill call. safe_skills() filters out
    # mutating skills and reuses the card's declared payload, so this stays a
    # read-only "what can you do?" probe.
    skills = probe_matrix.safe_skills(card, limit=2)
    out = probe_matrix.probe_endpoint(ep, deadline=deadline, skills=skills or None)
    note = out.get("detail") if out["result"] == "verified" else out.get("blocked_step")
    return (out["result"], note or "", out.get("method") or "a2a.probe.matrix",
            out.get("endpoint_used") or "", out.get("attempts") or [],
            out.get("protocol") or "unknown", out.get("blocked_step") or "", out.get("state") or "")


def verify_card(url: str, do_handshake=None, con=None, deadline=None):
    """Fetch a card and (optionally) say hello over A2A, then build a record.

    Only read-only "what can you do?" calls are sent. If the first call shape
    fails, it retries other paths/bindings and records every attempt and why it
    failed, so a protocol mismatch is evidence, not a verdict.
    """
    if do_handshake is None:
        do_handshake = config.VERIFY_HANDSHAKE
    checked = now_iso()
    old_card_raw = None
    if con is not None:
        try:
            old_row = con.execute("SELECT doc FROM cards WHERE card_url=?", (url,)).fetchone()
            old_card_raw = old_row[0] if old_row else None
        except sqlite3.Error:
            old_card_raw = None
    if con is not None and agentdb.card_probe_blocked(con, url):
        card = {"card_url": url, "name": url, "endpoint": "", "exchange": "denied",
                "status": "denied", "probe_authorization": "denied", "auth_paused": True}
        rec = build_record(card, checked_at=checked,
                           evidence_note="probe skipped: active card/domain authorization stop")
        upsert(con, rec)
        con.commit()
        rec["card_sync"] = sync_card_from_record(con, rec, old_card_raw=old_card_raw)
        return rec
    if not is_public_url(url):
        # A relative path, mailto: or private target can never be probed: record
        # a terminal state instead of retrying it every hour.
        card = {"card_url": url, "name": url, "endpoint": "", "exchange": "invalid_endpoint",
                "status": "invalid_endpoint"}
        rec = build_record(card, checked_at=checked, evidence_note="blocked: not a public HTTP(S) target")
        if con is not None:
            upsert(con, rec)
            con.commit()
            rec["card_sync"] = sync_card_from_record(con, rec, old_card_raw=old_card_raw)
        return rec
    started = time.time()
    if deadline is None:
        deadline = started + probe_matrix.CARD_DEADLINE + 30
    # One absolute budget covers discovery and handshake for this request.
    card_deadline = min(deadline, started + probe_matrix.CARD_DEADLINE)
    card, attempts, raw, http_status, fetched_from = probe_matrix.discover_card(
        url, timeout=probe_matrix.CARD_READ_TIMEOUT, retries=probe_matrix.CARD_RETRIES,
        deadline=card_deadline)
    note = ""
    if not card:
        codes = {a.get("http_status") for a in attempts if isinstance(a.get("http_status"), int)}
        net_fail = any(a.get("http_status") is None and a.get("state") != "skipped" for a in attempts)
        if net_fail or any(c >= 500 for c in codes):
            result, exchange = "transient", "transient"
        else:
            result, exchange = "no_endpoint", "no_endpoint"
        card = {"card_url": url, "name": url, "endpoint": "", "exchange": exchange,
                "exchange_note": "no parseable Agent Card at " + " , ".join(a["url"] for a in attempts)}
        card["status"] = vstatus.classify_card(card)
        rec = build_record(card, checked_at=checked, http_status=http_status,
                           evidence_note=card["exchange_note"],
                           raw_evidence=raw, attempts=attempts)
        if con is not None:
            upsert(con, rec)
            _record_check(con, rec)
            con.commit()
            if do_handshake:
                sync_card_from_record(con, rec, old_card_raw=old_card_raw)
        return rec
    note = f"GET {http_status}: card parsed" + ("" if fetched_from == url else f" (from {fetched_from})")
    card["card_url"] = url
    card["endpoint"] = _norm_endpoint(card)
    result, note = "card_ok", note or f"GET {http_status}: card parsed"
    method, endpoint_used, protocol, blocked_step, probe_state = "card.get", "", None, "", ""
    if do_handshake and card.get("endpoint") and is_public_url(card["endpoint"]):
        if time.time() >= deadline:
            result, hnote, method, endpoint_used, h_attempts, protocol, blocked_step, probe_state = (
                "transient", "verification deadline exhausted before handshake", "a2a.deadline",
                "", [], "", "deadline", "transient")
        else:
            result, hnote, method, endpoint_used, h_attempts, protocol, blocked_step, probe_state = _run_handshake(
                card, deadline)
        attempts += h_attempts
        note = f"{method} {endpoint_used}: {hnote}" if result == "verified" else hnote
    elif do_handshake:
        attempts.append({"phase": "handshake", "url": "", "method": "a2a", "http_status": None,
                         "state": "skipped", "note": "card advertises no endpoint"})
        blocked_step = "discovery: card advertises no endpoint"
    card["exchange"] = {
        "verified": "sent", "card_ok": "pending", "auth_required": "needs_auth",
        "protocol_mismatch": "version", "not_a2a": "not_a2a", "no_endpoint": "no_endpoint",
        "payment_required": "payment_required", "rate_limited": "rate_limited",
        "transient": "transient", "failed": "transient", "unreachable": "unreachable",
        "invalid_card": "no_endpoint",
    }.get(result, "transient")
    if result == "protocol_mismatch" and probe_state in ("version", "method", "needs_skill"):
        card["exchange"] = probe_state  # keep why it did not complete
    card["exchange_note"] = note
    card["exchanged_at"] = checked
    card["protocol_actual"] = protocol or None
    card["blocked_step"] = blocked_step
    card["_result"], card["_level"], card["_confidence"] = result, {
        "verified": "endpoint_answered", "card_ok": "card_ok", "auth_required": "endpoint_auth",
        "protocol_mismatch": "endpoint_answered", "not_a2a": "endpoint_answered",
        "no_endpoint": "endpoint_answered", "payment_required": "endpoint_answered",
        "rate_limited": "endpoint_answered", "transient": "endpoint_error",
        "failed": "endpoint_error", "unreachable": "endpoint_down",
        "invalid_card": "card_invalid"}.get(result, "card_ok"), {
        "verified": 0.8, "card_ok": 0.4, "auth_required": 0.6, "protocol_mismatch": 0.6,
        "not_a2a": 0.55, "no_endpoint": 0.6, "payment_required": 0.6, "rate_limited": 0.55,
        "transient": 0.5, "failed": 0.55, "unreachable": 0.5, "invalid_card": 0.4}.get(result, 0.3)
    prev = agentdb.probe_history(con, url) if con is not None else []
    card["status"] = vstatus.classify_card(card, prev)
    trail = [{"checked_at": checked, "network": vstatus.network_name(), "status": card["status"]}] + prev
    card["status"] = vstatus.classify_card(card, trail)
    card["next_retry"] = vstatus.next_retry_from(card, trail)
    rec = build_record(card, checked_at=checked, method=method, http_status=http_status,
                       response_state=card["exchange"], latency_ms=int((time.time() - started) * 1000),
                       evidence_note=note, raw_evidence=raw, attempts=attempts, endpoint_used=endpoint_used,
                       protocol=protocol, blocked_step=blocked_step)
    if con is not None:
        upsert(con, rec)
        _record_check(con, rec)
        con.commit()
        if do_handshake:
            rec["card_sync"] = sync_card_from_record(con, rec, old_card_raw=old_card_raw)
    return rec


def verification_jsonld(rec: dict, *, page_url: str = "",
                        evidence_json_url: str = "") -> dict:
    """Schema.org metadata for the public credential HTML page.

    This is deliberately separate from the signed record: adding metadata to
    the page must never change evidence hashes or invalidates signatures.
    """
    subject = rec.get("subject") or {}
    check = rec.get("check") or {}
    evidence = rec.get("evidence") or {}
    signature = rec.get("signature") or {}
    page = page_url or evidence.get("page") or ""
    name = subject.get("name") or subject.get("url") or rec.get("id")
    claim = rec.get("claim") or {}
    description = claim.get("en") or claim.get("zh") or "Signed agent verification record"
    doc = {
        "@context": "https://schema.org",
        "@type": "CreativeWork",
        "@id": page,
        "identifier": rec.get("id"),
        "name": "Verification record: %s" % name,
        "description": description,
        "url": page,
        "dateCreated": check.get("checked_at"),
        "about": {
            "@type": "SoftwareAgent",
            "name": name,
            "url": subject.get("url"),
        },
        "additionalProperty": [
            {"@type": "PropertyValue", "name": "verificationResult",
             "value": check.get("result")},
            {"@type": "PropertyValue", "name": "verificationStatus",
             "value": check.get("status")},
            {"@type": "PropertyValue", "name": "verificationTier",
             "value": check.get("tier") or "unknown"},
            {"@type": "PropertyValue", "name": "evidenceSha256",
             "value": evidence.get("sha256")},
            {"@type": "PropertyValue", "name": "signatureAlgorithm",
             "value": signature.get("alg")},
            {"@type": "PropertyValue", "name": "signatureKeyId",
             "value": signature.get("key_id")},
            {"@type": "PropertyValue", "name": "evidenceJson",
             "value": evidence_json_url or evidence.get("url")},
        ],
    }
    return {k: v for k, v in doc.items() if v is not None}


def render_page(rec: dict, version_meta: dict | None = None,
                latest_alias: bool = False, snapshot: dict | None = None) -> str:
    e = lambda x: html.escape(str(x if x is not None else ""), quote=True)
    snap = snapshot or {}
    snapshot_html = ""
    if snap.get("state") in ("delayed", "warming", "unarchived"):
        published_at = str(snap.get("published_checked_at") or "")[:10]
        available_at = str(snap.get("available_at") or "")[:10]
        note = {"delayed": ("这是免费面发布的延迟快照；更新的记录在付费接口。",
                            "Free surface: a delayed snapshot. Fresher records are paid."),
                "warming": ("免费面暂发最老归档版本；归档满 %d 天后自动改为延迟发布。" % int(snap.get("lag_days") or 0),
                            "Free surface is publishing the oldest archived version until the "
                            "archive is %d days old." % int(snap.get("lag_days") or 0)),
                "unarchived": ("该记录还没有不可变版本归档，暂按现有记录发布。",
                               "No immutable version yet; the current record is published as is."),
                }[snap["state"]]
        snapshot_html = (
            '<p class="lede" style="font-size:11.5px;color:var(--dim)">'
            '<span class="zh">%s 发布：%s · 完整记录免费开放：%s</span>'
            '<span class="en">%s Published: %s · free in full: %s</span></p>'
            % (e(note[0]), e(published_at), e(available_at or "—"),
               e(note[1]), e(published_at), e(available_at or "—")))
    c = rec["check"]; s = rec["subject"]; sig = rec.get("signature") or {}
    status = vstatus.key(c.get("status") or c["result"])
    smeta = vstatus.meta(status)
    claim = rec.get("claim") or {}
    ev = rec.get("evidence") or {}
    emb = rec.get("citation") or {}
    tier = str(c.get("tier") or "unknown")
    tier_html = ('<span data-en="Tier not recorded">层级未记录</span>'
                 if tier == "unknown" else e(tier))
    product_version = config.agent_card_version()
    version_html = ("v" + e(product_version)) if product_version else "—"
    emb_html = ""
    if emb.get("html"):
        emb_html = (
            '<div style="margin-top:12px;padding-top:10px;border-top:1px solid #111a1f">'
            '<div class="lbl">嵌入验真徽章 / Embed badge</div>'
            '<p style="margin:8px 0"><a href="%s" rel="noopener"><img src="%s" '
            'alt="Verified by longyiagent.online" height="20"></a></p>'
            '<pre style="margin:0">%s</pre>'
            '<p style="margin:8px 0 0;font-size:10.5px;color:var(--faint)">JSON：'
            '<a href="%s">%s</a> · <span data-en="Do not use referrerpolicy=no-referrer.">'
            '不要设置 referrerpolicy=no-referrer。</span></p></div>'
            % (e(emb.get("page")), e(emb.get("badge")), e(emb.get("html")),
               e(emb.get("json")), e(emb.get("json"))))
    body = json.dumps(rec, ensure_ascii=False, indent=2)
    canonical_url = ev.get("page")
    evidence_json_url = ev.get("url")
    version_row = ""
    if version_meta and version_meta.get("version_id"):
        vid = version_meta["version_id"]
        if latest_alias:
            # The subject alias is stable and indexable; its target may move.
            canonical_url = ev.get("page") or (
                config.site_base().rstrip("/") + "/v/" + rec.get("id", ""))
            evidence_json_url = (config.site_base().rstrip("/")
                                 + "/api/verifications/" + rec.get("id", "") + ".json")
            version_row = (
                '<dt><span data-en="Current version">当前版本</span></dt><dd>'
                '<span data-en="Latest alias; may advance to a new signed version.">'
                '最新别名，可能随新验真版本移动。</span> '
                '<a href="/v/%s">%s</a> · #%s · SHA-256 %s · '
                '<a href="/v/%s"><span data-en="Permanent URL">永久版本 URL</span></a></dd>'
                % (e(vid), e(vid), e(version_meta.get("version_no")),
                   e(version_meta.get("record_sha256")), e(vid)))
        else:
            canonical_url = config.site_base().rstrip("/") + "/v/" + vid
            evidence_json_url = config.site_base().rstrip("/") + "/api/verifications/" + vid + ".json"
            version_row = ('<dt><span data-en="Immutable version">不可变版本</span></dt><dd>'
                            '<a href="/v/%s">%s</a> · #%s · SHA-256 %s · '
                            '<span data-en="This URL is permanently addressable and excluded from indexing.">'
                            '此 URL 永久可寻址且不参与索引。</span></dd>'
                            % (e(vid), e(vid), e(version_meta.get("version_no")),
                               e(version_meta.get("record_sha256"))))
    att = c.get("attempts") or []
    att_html = ""
    for a in att:
        st = f" · HTTP {a.get('http_status')}" if a.get("http_status") else ""
        nt = f" · {a.get('note')}" if a.get("note") else ""
        pr = f" · {a.get('protocol')}" if a.get("protocol") else ""
        att_html += f"<div>{e(a.get('method'))} {e(a.get('url'))} → {e(a.get('state'))}{e(st)}{e(pr)}{e(nt)}</div>"
    att_block = f'<dt>尝试</dt><dd class="tries">{att_html}</dd>' if att_html else ""
    cite = f"[龍奕·网络巡游 {rec['id']}]({canonical_url or ev.get('page')}) — {s.get('name') or s.get('url')}, {c.get('checked_at')}"
    jsonld = json.dumps(verification_jsonld(
        rec, page_url=canonical_url or "", evidence_json_url=evidence_json_url or ""),
        ensure_ascii=False, sort_keys=True, separators=(",", ":")).replace("<", "\\u003c")
    return f"""<!doctype html><html lang="zh" data-l="zh"><head><meta charset="utf-8"><script>try{{var l=localStorage.getItem("lang");if(l!=="zh"&&l!=="en"){{var b=String((navigator.languages&&navigator.languages[0])||navigator.language||"").toLowerCase();l=/^zh\\b/.test(b)?"zh":"en"}}document.documentElement.dataset.l=l;document.documentElement.lang=l==="zh"?"zh-CN":"en"}}catch(_){{}}</script><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(s.get('name') or 'Agent')} · 验真凭证 · 龍奕·网络巡游</title>
<meta name="description" content="Signed verification credential for {e(s.get('url'))}">
<link rel="canonical" href="{e(canonical_url)}">{('<meta name="robots" content="noindex,follow">' if version_meta and not latest_alias else '')}<meta property="og:url" content="{e(canonical_url)}"><meta property="og:title" content="{e(s.get('name') or 'Agent')} · 验真凭证"><meta property="og:description" content="{e(claim.get('zh') or claim.get('en') or 'Signed verification credential')}"><meta property="og:type" content="article"><link rel="stylesheet" href="/site.css">
<style>.cred{{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:5px 16px;padding:12px 14px;font-size:11.5px}}.cred dt{{font:400 9px/1.8 var(--mono);letter-spacing:.06em;color:var(--faint);text-transform:uppercase}}.cred dd{{margin:0;word-break:break-all;color:var(--txt)}}.cred a{{color:var(--cyan)}}.cred pre{{grid-column:1/-1;margin:8px 0 0;background:#070b0d;border:1px solid var(--line);color:var(--dim);padding:10px;overflow:auto;font:400 9.5px/1.6 var(--mono);white-space:pre-wrap;word-break:break-all}}.tries div{{font:400 9.5px/1.7 var(--mono);color:var(--dim);border-top:1px solid #111a1f;padding:4px 0}}.cite{{font:400 10px/1.7 var(--mono);color:var(--dim);background:#070b0d;border:1px solid var(--line);padding:10px;word-break:break-all}}@media(max-width:720px){{.cred{{grid-template-columns:1fr}}}}</style>
<script type="application/ld+json">{jsonld}</script></head>
<body>
<aside class="rail"><a class="mark" href="/">龍<i>LONGYI</i></a><nav aria-label="主导航">
<a href="/"><b>01</b><span data-en="Journey">巡游</span></a><a href="/verify.html" aria-current="page"><b>02</b><span data-en="Verification">验真</span></a><a href="/demand.html"><b>03</b><span data-en="Demand wall">需求墙</span></a><a href="/cards.html"><b>04</b><span data-en="Index">名片夹</span></a><a href="/visits.html"><b>05</b><span data-en="Encounters">相遇</span></a><a href="/api.html"><b>06</b><span data-en="API">接口</span></a><a href="/stats.html"><b>07</b><span data-en="Traffic">统计</span></a><a href="/diary"><b>08</b><span data-en="Diary">日记</span></a></nav>
<div class="foot"><span class="dot"></span>SIGNED<br>ED25519<br><span data-site-version>{version_html}</span></div></aside>
<header class="top"><div class="id">NOMAD//OPS <em>SIGNED CREDENTIAL</em></div><div class="sp"></div><div class="m">UTC+8</div><div class="m">EVIDENCE + SIGNATURE</div><div class="live"><span class="pulse"></span>LIVE</div><button id="lang" class="lang">中 / EN</button></header>
<main class="wrap">
<section class="page-head"><div class="eyebrow"><span class="tag">CITABLE CREDENTIAL</span><span class="tag hot">● {e(sig.get('alg') or 'SIGNED')}</span><span class="line"></span><span class="lbl">{e(rec['id'])}</span></div>
<h1>{e(s.get('name') or 'Agent')}</h1>
<p class="lede"><span class="zh">{e(claim.get('zh') or '')}</span><span class="en">{e(claim.get('en') or '')}</span></p></section>

<div class="stats"><div class="stat"><b>{e(smeta['zh'])}</b><span data-en="{e(smeta['key'])}">{e(smeta['key'])}</span></div><div class="stat"><b>{e((c.get('checked_at') or '')[:10])}</b><span data-en="Last check">最近检测</span></div><div class="stat"><b>{e(c.get('next_retry') or vstatus.next_retry_at(status, c.get('checked_at')))}</b><span data-en="Next retry">下次重试</span></div><div class="stat"><b>{e(c.get('latency_ms') if c.get('latency_ms') is not None else '—')}</b><span data-en="Latency ms">延迟 ms</span></div></div>
<p class="lede" style="font-size:12px"><span class="zh">{e(smeta['explain_zh'])}</span><span class="en">{e(smeta['explain_en'])}</span></p>
{snapshot_html}

<h2><span data-en="Credential">凭证</span></h2><div class="panel"><dl class="cred">
<dt><span data-en="Subject">主体</span></dt><dd><a href="{e(s.get('url'))}" rel="nofollow noopener">{e(s.get('url'))}</a></dd>
<dt><span data-en="Endpoint">端点</span></dt><dd>{e(s.get('endpoint') or '—')}</dd>
<dt><span data-en="Check">检查</span></dt><dd>{e(c.get('method'))} · HTTP {e(c.get('http_status') or '—')} · {e(c.get('response_state') or '—')} · {e(c.get('level'))}</dd>
<dt><span data-en="Actual protocol">实际协议</span></dt><dd>{e(c.get('protocol') or '—')}</dd>
<dt><span data-en="Verification tier">验真层级</span></dt><dd>{tier_html}{(' · ' + e(c.get('skill') or '—') + (' · executed=' + e(c.get('skill_executed')) if c.get('tier') and c.get('tier') != 'unknown' else '')) if tier != 'unknown' else ''}</dd>
<dt><span data-en="Skill result">技能结果</span></dt><dd>{e(c.get('skill_summary') or '—')}</dd>
<dt><span data-en="Probe authorization">验真授权</span></dt><dd>{e(c.get('authorization') or 'not_requested')}</dd>
<dt><span data-en="Blocked at">卡在哪一步</span></dt><dd>{e(c.get('blocked_step') or '—')}</dd>
{att_block}
<dt><span data-en="Evidence SHA-256">证据 SHA-256</span></dt><dd>{e(ev.get('sha256'))}</dd>
<dt><span data-en="Evidence JSON">证据 JSON</span></dt><dd><a href="{e(evidence_json_url)}">{e(evidence_json_url)}</a></dd>
{version_row}
<dt><span data-en="Signature">签名</span></dt><dd>{e(sig.get('alg'))} · key {e(sig.get('key_id'))}</dd>
<dt><span data-en="Signature value">签名值</span></dt><dd>{e(sig.get('value'))}</dd>
<dt><span data-en="Public key">公钥</span></dt><dd><a href="/.well-known/verification-key.json">/.well-known/verification-key.json</a></dd>
</dl></div>

<h2><span data-en="How to verify">如何验签</span></h2><div class="panel"><div class="cred" style="grid-template-columns:1fr">
<p class="zh" style="margin:0">Ed25519。取本页或 <code>/api/verifications/{e(rec['id'])}.json</code> 的完整记录（含 <code>citation</code>）。① 删除 <code>signature</code>、<code>citation</code>、<code>snapshot</code>、<code>evidence.sha256</code> 与 <code>evidence.raw</code>，按规范化 JSON（键排序、紧凑分隔符、UTF-8）计算 SHA-256，应等于 <code>evidence.sha256</code>；② 另删除 <code>signature</code>、<code>citation</code>、<code>snapshot</code> 与 <code>evidence.raw</code>（保留 <code>evidence.sha256</code>），规范化后即签名载荷；③ 按 <code>signature.key_id</code> 从 <code>/.well-known/verification-key.json</code> 的 <code>keys</code> 取公钥验证 <code>signature.value</code>。旧 key_id 仍可验。可运行片段见 <a href="/for-ai.md#verify-signature">for-ai.md</a>。历史版本只读。</p>
<p class="en" style="margin:0">Ed25519. Take the full record from this page or <code>/api/verifications/{e(rec['id'])}.json</code> (including <code>citation</code>). ① Remove <code>signature</code>, <code>citation</code>, <code>snapshot</code>, <code>evidence.sha256</code> and <code>evidence.raw</code>; canonicalise (sorted keys, compact separators, UTF-8) and SHA-256 it: it must equal <code>evidence.sha256</code>. ② Separately remove <code>signature</code>, <code>citation</code>, <code>snapshot</code> and <code>evidence.raw</code> (keeping <code>evidence.sha256</code>); that is the signed payload. ③ Pick the key matching <code>signature.key_id</code> from <code>keys</code> at <code>/.well-known/verification-key.json</code> and verify <code>signature.value</code>. Retired key ids remain verifiable. Runnable recipe: <a href="/for-ai.md#verify-signature">for-ai.md</a>. Historical versions are read-only.</p>
<pre>{e(body)}</pre></div></div>

<h2><span data-en="How to cite">如何引用</span></h2><div class="panel"><div class="cred" style="grid-template-columns:1fr"><div class="cite">{e(cite)}</div>
<p style="margin:0;font-size:11.5px;color:var(--dim)"><span data-en="Stable page:">稳定页面：</span><a href="{e(canonical_url)}">{e(canonical_url)}</a> · JSON：<a href="{e(evidence_json_url)}">{e(evidence_json_url)}</a></p>{emb_html}</div></div>

<p style="margin:18px 0 0"><a href="/verify.html">← <span data-en="Back to all verification records">回到验真列表</span></a></p>
</main><script src="/site.js"></script><script>initLang()</script></body></html>"""