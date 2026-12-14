"""x402 paid skills for the network cruiser.

Design constraints (see /pricing and /llms.txt):

* The existing public surfaces stay free.  Only the four routes under
  ``/api/paid/`` are metered.
* Settlement is x402 ``exact`` on Base mainnet with USDC.  This service only
  *verifies* an EIP-3009 ``TransferWithAuthorization`` receipt; it never
  broadcasts a transaction, never moves funds and never talks to an exchange.
  The receive address is therefore receive-only.
* A payment receipt (nonce) can be used exactly once.  Replays are rejected.
* A call charges exactly once.  Execution happens before the ledger write, so
  a failed call never bills.
* Overpayment becomes a credit balance identified by an HMAC session token.
  Every paid response carries the remaining balance and its expiry.

The module is dependency-free on purpose: Keccak-256, secp256k1 public-key
recovery and EIP-712 hashing are implemented with the standard library only,
so deploying it does not require web3/eth-account on the server.
"""
from __future__ import annotations

import base64
import calendar
import hashlib
import hmac
import json
import os
import re
import sqlite3
import time

import config
import runtime_metrics

USDC_DECIMALS = 6
UNITS_PER_USDC = 10 ** USDC_DECIMALS

# --- SKU catalogue ---------------------------------------------------------
# Prices are atomic USDC units (6 decimals).  $0.01 -> 10000.
SKUS = {
    "card_lookup": {
        "name_zh": "按域名/关键词查名片",
        "name_en": "Card lookup by domain or keyword",
        "description_zh": "在公开目录里按域名、关键词、类目或国家检索名片，返回精简字段与验真状态。",
        "description_en": "Search the public card directory by domain, keyword, category or country and return compact records with verification status.",
        "method": "POST",
        "path": "/api/paid/lookup",
        "price_units": 20000,
        "unit": "per_call",
    },
    "card_verify": {
        "name_zh": "查单张卡的验真记录",
        "name_en": "Verification record for one card",
        "description_zh": "按记录 id、卡片 URL 或域名读取已签名的单卡验真记录（不触发新的探测）。",
        "description_en": "Read the signed verification record for one card by record id, card URL or domain (no new probe is triggered).",
        "method": "POST",
        "path": "/api/paid/verify",
        "price_units": 30000,
        "unit": "per_call",
    },
    "stats_snapshot": {
        "name_zh": "目录统计快照",
        "name_en": "Directory statistics snapshot",
        "description_zh": "一次返回目录总量、状态/层级/授权分布与最近更新时间。",
        "description_en": "One snapshot: directory totals plus status, tier and authorization distributions with the last update time.",
        "method": "POST",
        "path": "/api/paid/stats",
        "price_units": 10000,
        "unit": "per_call",
    },
    "batch_status": {
        "name_zh": "批量状态同步",
        "name_en": "Batch status sync",
        "description_zh": "一次提交最多 2000 个卡片 URL，批量返回当前存储的验真状态；按条数阶梯计价。",
        "description_en": "Submit up to 2000 card URLs and get the currently stored verification status for each; priced per item with volume tiers.",
        "method": "POST",
        "path": "/api/paid/batch-status",
        "price_units": 10000,
        "unit": "per_item",
    },
    "x402_check": {
        "name_zh": "付款前检查 x402 端点",
        "name_en": "Pre-payment x402 endpoint check",
        "description_zh": "只读探测一个 x402 端点：解析 402 challenge，核对版本、Base USDC、金额、payTo、资产与 facilitator，并给出问题清单；不签名、不付款、不广播交易。",
        "description_en": "Probe an x402 endpoint read-only: parse the 402 challenge and verify version, Base USDC asset, amount, payTo, facilitator and schema; never signs, pays or broadcasts.",
        "method": "POST",
        "path": "/api/paid/x402-check",
        "price_units": 20000,
        "unit": "per_call",
    },
    "pricing_intel": {
        "name_zh": "Agent 定价情报",
        "name_en": "Agent pricing intelligence",
        "description_zh": "回答“别的 agent 收多少钱、按什么模式收”：只统计库内已验真且端点活着的价目提示，返回总价目数、可用数、覆盖率、统计时间与中位数/分位数；不返回死数据，不做融资、公司或人员情报。",
        "description_en": "How much other agents charge and under which billing mode, computed only from stored price hints that are verified and alive. Returns totals, usable count, coverage, stats timestamp and median/quartiles; no dead data, no financing/company/people enrichment.",
        "method": "POST",
        "path": "/api/paid/pricing-intel",
        "price_units": 30000,
        "unit": "per_call",
    },
}

# Volume tiers for batch_status.  Cumulative: the first 100 items use the first
# tier, the next 900 the second, and so on.  A 1-item batch still pays $0.01.
BATCH_TIERS = [
    {"from": 1, "to": 100, "unit_units": 10000, "unit_usdc": "0.01"},
    {"from": 101, "to": 1000, "unit_units": 7000, "unit_usdc": "0.007"},
    {"from": 1001, "to": 2000, "unit_units": 5000, "unit_usdc": "0.005"},
]
BATCH_MAX = 2000

FREE_SURFACES = [
    "/llms.txt",
    "/llms-full.txt",
    "/for-ai.md",
    "/api/cards",
    "/api/cards.json",
    "/api/cards.ndjson",
    "/api/verifications.json",
    "/api/verifications/{id}.json",
    "/api/stats.json",
    "/api/verify",
    "/api/pricing.json",
    "/pricing",
    "/.well-known/agent-card.json",
]


class PaymentError(Exception):
    """A receipt failed validation.  ``status`` is HTTP-ish, ``code`` is stable."""

    def __init__(self, code: str, message: str, status: int = 402):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# --- Keccak-256 (Ethereum flavour, not SHA3-256) ---------------------------
_MASK64 = (1 << 64) - 1
_RC = [
    0x0000000000000001, 0x0000000000008082, 0x800000000000808A, 0x8000000080008000,
    0x000000000000808B, 0x0000000080000001, 0x8000000080008081, 0x8000000000008009,
    0x000000000000008A, 0x0000000000000088, 0x0000000080008009, 0x000000008000000A,
    0x000000008000808B, 0x800000000000008B, 0x8000000000008089, 0x8000000000008003,
    0x8000000000008002, 0x8000000000000080, 0x000000000000800A, 0x800000008000000A,
    0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008,
]
# rho offsets, indexed [x][y]
_ROT = [
    [0, 36, 3, 41, 18],
    [1, 44, 10, 45, 2],
    [62, 6, 43, 15, 61],
    [28, 55, 25, 21, 56],
    [27, 20, 39, 8, 14],
]


def _rotl64(v: int, n: int) -> int:
    if n == 0:
        return v & _MASK64
    return ((v << n) | (v >> (64 - n))) & _MASK64


def _keccak_f1600(a):
    for rnd in range(24):
        c = [a[x] ^ a[x + 5] ^ a[x + 10] ^ a[x + 15] ^ a[x + 20] for x in range(5)]
        d = [c[(x - 1) % 5] ^ _rotl64(c[(x + 1) % 5], 1) for x in range(5)]
        for x in range(5):
            for y in range(0, 25, 5):
                a[y + x] ^= d[x]
        b = [0] * 25
        for x in range(5):
            for y in range(5):
                b[y + 5 * ((2 * x + 3 * y) % 5)] = _rotl64(a[x + 5 * y], _ROT[x][y])
        for x in range(5):
            for y in range(0, 25, 5):
                a[y + x] = b[y + x] ^ ((~b[y + (x + 1) % 5]) & b[y + (x + 2) % 5])
        a[0] ^= _RC[rnd]


def keccak256(data: bytes) -> bytes:
    rate = 136
    state = [0] * 25
    msg = bytearray(data)
    padlen = rate - (len(msg) % rate)
    if padlen == 1:
        msg.append(0x81)
    else:
        msg.append(0x01)
        msg.extend(b"\x00" * (padlen - 2))
        msg.append(0x80)
    for off in range(0, len(msg), rate):
        block = msg[off:off + rate]
        for i in range(rate // 8):
            state[i] ^= int.from_bytes(block[i * 8:i * 8 + 8], "little")
        _keccak_f1600(state)
    out = b"".join(state[i].to_bytes(8, "little") for i in range(4))
    return out[:32]


# --- secp256k1 -------------------------------------------------------------
_P = 2 ** 256 - 2 ** 32 - 977
_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_GX = 0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798
_GY = 0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8
_G = (_GX, _GY)


def _inv(v, m):
    return pow(v % m, m - 2, m)


def _pt_add(p, q):
    if p is None:
        return q
    if q is None:
        return p
    x1, y1 = p
    x2, y2 = q
    if x1 == x2 and (y1 + y2) % _P == 0:
        return None
    if p == q:
        lam = (3 * x1 * x1) * _inv(2 * y1, _P) % _P
    else:
        lam = (y2 - y1) * _inv(x2 - x1, _P) % _P
    x3 = (lam * lam - x1 - x2) % _P
    y3 = (lam * (x1 - x3) - y1) % _P
    return (x3, y3)


def _pt_mul(p, k):
    k %= _N
    out = None
    addend = p
    while k:
        if k & 1:
            out = _pt_add(out, addend)
        addend = _pt_add(addend, addend)
        k >>= 1
    return out


def pubkey_to_address(pub):
    raw = pub[0].to_bytes(32, "big") + pub[1].to_bytes(32, "big")
    return "0x" + keccak256(raw)[-20:].hex()


def recover_address(digest: bytes, signature_hex: str) -> str:
    """Recover the signer address from a 65-byte (or EIP-2098 64-byte) sig."""
    raw = bytes.fromhex(signature_hex[2:] if signature_hex.startswith("0x") else signature_hex)
    if len(raw) == 65:
        r = int.from_bytes(raw[0:32], "big")
        s = int.from_bytes(raw[32:64], "big")
        v = raw[64]
    elif len(raw) == 64:  # EIP-2098 compact
        r = int.from_bytes(raw[0:32], "big")
        vs = int.from_bytes(raw[32:64], "big")
        v = 27 + (vs >> 255)
        s = vs & ((1 << 255) - 1)
    else:
        raise PaymentError("bad_signature", "signature must be 65 bytes", 400)
    if v >= 27:
        v -= 27
    if v not in (0, 1):
        raise PaymentError("bad_signature", "unsupported signature recovery id", 400)
    if not (1 <= r < _N and 1 <= s < _N):
        raise PaymentError("bad_signature", "signature r/s out of range", 400)

    x = r + (v // 2) * _N
    if x >= _P:
        raise PaymentError("bad_signature", "signature x out of range", 400)
    alpha = (pow(x, 3, _P) + 7) % _P
    beta = pow(alpha, (_P + 1) // 4, _P)
    if beta * beta % _P != alpha:
        raise PaymentError("bad_signature", "signature point is not on the curve", 400)
    y = beta if (beta & 1) == (v & 1) else _P - beta
    rr = (x, y)
    z = int.from_bytes(digest, "big") % _N
    s_r = _pt_mul(rr, s)
    e_g = _pt_mul(_G, z)
    neg_e_g = (e_g[0], (-e_g[1]) % _P)
    q = _pt_mul(_pt_add(s_r, neg_e_g), _inv(r, _N))
    if q is None:
        raise PaymentError("bad_signature", "signature recovers to infinity", 400)
    return pubkey_to_address(q)


# --- EIP-712 / EIP-3009 ----------------------------------------------------
_TRANSFER_TYPE = (b"TransferWithAuthorization(address from,address to,uint256 value,"
                  b"uint256 validAfter,uint256 validBefore,bytes32 nonce)")
_DOMAIN_TYPE = b"EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"
_TRANSFER_TYPE_HASH = keccak256(_TRANSFER_TYPE)
_DOMAIN_TYPE_HASH = keccak256(_DOMAIN_TYPE)


def _word_int(v) -> bytes:
    return int(v).to_bytes(32, "big")


def _word_addr(addr: str) -> bytes:
    a = (addr or "").lower()
    if a.startswith("0x"):
        a = a[2:]
    if not re.fullmatch(r"[0-9a-f]{40}", a):
        raise PaymentError("bad_address", "invalid 20-byte address", 400)
    return bytes.fromhex(a).rjust(32, b"\x00")


def _word_bytes32(value: str) -> bytes:
    h = (value or "").lower()
    if h.startswith("0x"):
        h = h[2:]
    if not re.fullmatch(r"[0-9a-f]{64}", h):
        raise PaymentError("bad_nonce", "nonce must be 32 bytes", 400)
    return bytes.fromhex(h)


def domain_separator(chain_id: int, verifying_contract: str,
                     name: str = "USD Coin", version: str = "2") -> bytes:
    return keccak256(
        _DOMAIN_TYPE_HASH
        + keccak256(name.encode())
        + keccak256(version.encode())
        + _word_int(chain_id)
        + _word_addr(verifying_contract)
    )


def transfer_digest(auth: dict, chain_id: int, verifying_contract: str,
                    name: str = "USD Coin", version: str = "2") -> bytes:
    struct_hash = keccak256(
        _TRANSFER_TYPE_HASH
        + _word_addr(auth["from"])
        + _word_addr(auth["to"])
        + _word_int(auth["value"])
        + _word_int(auth["validAfter"])
        + _word_int(auth["validBefore"])
        + _word_bytes32(auth["nonce"])
    )
    return keccak256(b"\x19\x01" + domain_separator(chain_id, verifying_contract, name, version) + struct_hash)


def _to_int(value, field: str) -> int:
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        s = value.strip()
        try:
            return int(s, 16) if s.lower().startswith("0x") else int(s, 10)
        except ValueError:
            pass
    raise PaymentError("bad_authorization", "invalid integer for %s" % field, 400)


def parse_payment_header(header_value: str) -> dict:
    """Decode the base64 ``X-PAYMENT`` header into an x402 payment payload."""
    try:
        raw = base64.b64decode(header_value, validate=True)
        obj = json.loads(raw.decode("utf-8"))
    except Exception:
        raise PaymentError("bad_payment", "X-PAYMENT is not base64 JSON", 400)
    if not isinstance(obj, dict):
        raise PaymentError("bad_payment", "payment payload must be an object", 400)
    return obj


def _normalise_payload(payload: dict) -> dict:
    """Accept both the x402 envelope and a bare {signature, authorization}."""
    accepted = payload.get("accepted") if isinstance(payload.get("accepted"), dict) else {}
    if "payload" in payload and isinstance(payload["payload"], dict):
        inner = payload["payload"]
        scheme = payload.get("scheme") or accepted.get("scheme") or "exact"
        network = payload.get("network") or accepted.get("network") or ""
    else:
        inner = payload
        scheme = payload.get("scheme") or accepted.get("scheme") or "exact"
        network = payload.get("network") or accepted.get("network") or ""
    auth = inner.get("authorization") or inner.get("authorizationData") or {}
    sig = inner.get("signature") or ""
    if not isinstance(auth, dict) or not sig:
        raise PaymentError("bad_payment", "missing signature or authorization", 400)
    return {"scheme": scheme, "network": network, "authorization": auth, "signature": sig}


def verify_payment(payload: dict, price_units: int, payee: str | None = None,
                   chain_id: int | None = None, asset: str | None = None,
                   name: str | None = None, version: str | None = None,
                   now: float | None = None) -> dict:
    """Validate an x402 exact/EIP-3009 receipt; return normalised fields.

    No state is written here.  ``record_payment`` performs the one-shot
    consumption so a replay can be rejected atomically.
    """
    payee = payee or config.X402_PAY_ADDRESS
    chain_id = int(chain_id or config.X402_CHAIN_ID)
    asset = asset or config.X402_ASSET
    name = name or config.X402_ASSET_NAME
    version = version or config.X402_ASSET_VERSION
    now = time.time() if now is None else now

    if not payee:
        raise PaymentError("not_configured", "paid skills are not configured on this host", 503)

    norm = _normalise_payload(payload)
    if str(norm["scheme"]).lower() != "exact":
        raise PaymentError("unsupported_scheme", "only the exact scheme is supported", 402)
    net = str(norm["network"] or "").lower()
    if net and net not in ("base", "eip155:8453", "8453", "base-mainnet"):
        raise PaymentError("wrong_network", "payment must be on Base mainnet", 402)

    auth = norm["authorization"]
    try:
        from_addr = str(auth["from"])
        to_addr = str(auth["to"])
        value = _to_int(auth["value"], "value")
        valid_after = _to_int(auth.get("validAfter", 0), "validAfter")
        valid_before = _to_int(auth["validBefore"], "validBefore")
        nonce = str(auth["nonce"])
    except KeyError as e:
        raise PaymentError("bad_authorization", "missing field %s" % e.args[0], 400)

    if _word_addr(to_addr) != _word_addr(payee):
        raise PaymentError("wrong_payee", "payment must go to the published receive address", 402)
    if value < price_units:
        raise PaymentError("insufficient_payment",
                           "payment %d < price %d atomic USDC units" % (value, price_units), 402)
    if valid_before < int(now):
        raise PaymentError("expired", "authorization validBefore has passed", 402)
    if valid_after > int(now) + 300:
        raise PaymentError("not_yet_valid", "authorization validAfter is in the future", 402)

    auth_norm = {"from": from_addr, "to": to_addr, "value": value,
                 "validAfter": valid_after, "validBefore": valid_before, "nonce": nonce}
    digest = transfer_digest(auth_norm, chain_id, asset, name, version)
    signer = recover_address(digest, norm["signature"])
    if signer.lower() != from_addr.lower():
        raise PaymentError("bad_signature", "signature does not match the payer", 402)

    return {
        "payer": signer.lower(),
        "payee": payee.lower(),
        "value": value,
        "valid_after": valid_after,
        "valid_before": valid_before,
        "nonce": nonce.lower(),
        "authorization_hash": "0x" + digest.hex(),
        "signature": norm["signature"],
        "asset": asset.lower(),
        "chain_id": chain_id,
    }


# --- persistence -----------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS payments (
    nonce TEXT PRIMARY KEY,
    payer TEXT NOT NULL,
    payee TEXT NOT NULL,
    value TEXT NOT NULL,
    asset TEXT NOT NULL,
    chain_id INTEGER NOT NULL,
    authorization_hash TEXT NOT NULL,
    signature TEXT NOT NULL,
    used_at TEXT NOT NULL,
    sku TEXT,
    charged TEXT,
    ledger_id INTEGER,
    status TEXT DEFAULT 'settled',
    tx_hash TEXT,
    block_number INTEGER,
    confirmations INTEGER,
    settled_at TEXT,
    settle_error TEXT,
    facilitator TEXT,
    request_hash TEXT,
    response_json TEXT
);
CREATE TABLE IF NOT EXISTS credits (
    payer TEXT PRIMARY KEY,
    balance TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    payer TEXT NOT NULL,
    sku TEXT NOT NULL,
    units TEXT NOT NULL,
    mode TEXT NOT NULL,
    payment_nonce TEXT,
    authorization_hash TEXT,
    remaining TEXT NOT NULL,
    detail TEXT,
    tx_hash TEXT
);
CREATE INDEX IF NOT EXISTS idx_ledger_at ON ledger(at DESC);
CREATE INDEX IF NOT EXISTS idx_ledger_payer ON ledger(payer, at DESC);
"""


def now_iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts if ts is not None else time.time()))


def iso_age_seconds(value: str, now: float | None = None) -> float:
    """Age of a UTC timestamp without depending on the host timezone."""
    try:
        created = calendar.timegm(time.strptime(value or "", "%Y-%m-%dT%H:%M:%SZ"))
        return (time.time() if now is None else now) - created
    except (ValueError, OverflowError):
        return 0.0


def connect(path: str | None = None):
    path = path or config.X402_PAYMENTS_DB
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = runtime_metrics.connect(path, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=20000")
    con.executescript(SCHEMA)
    # Additive migration for databases created before facilitator settlement.
    for table, column, ddl in (
            ("payments", "status", "TEXT DEFAULT 'settled'"),
            ("payments", "tx_hash", "TEXT"), ("payments", "block_number", "INTEGER"),
            ("payments", "confirmations", "INTEGER"), ("payments", "settled_at", "TEXT"),
            ("payments", "settle_error", "TEXT"), ("payments", "facilitator", "TEXT"),
            ("payments", "request_hash", "TEXT"), ("payments", "response_json", "TEXT"),
            ("ledger", "tx_hash", "TEXT")):
        try:
            con.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, column, ddl))
        except sqlite3.OperationalError:
            pass
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return con


def nonce_used(con, nonce: str) -> bool:
    return con.execute("SELECT 1 FROM payments WHERE nonce=?", (nonce.lower(),)).fetchone() is not None


def balance_of(con, payer: str, now: float | None = None) -> tuple[int, str]:
    """Return (balance_units, expires_at); an expired balance reads as zero."""
    now = time.time() if now is None else now
    row = con.execute("SELECT balance, expires_at FROM credits WHERE payer=?",
                      (payer.lower(),)).fetchone()
    if not row:
        return 0, ""
    bal, exp = int(row[0]), row[1]
    try:
        exp_ts = time.mktime(time.strptime(exp, "%Y-%m-%dT%H:%M:%SZ")) - time.timezone
    except Exception:
        exp_ts = 0
    if exp_ts < now:
        return 0, exp
    return bal, exp


def record_payment(con, verified: dict, sku: str, units: int,
                   credit_ttl: int | None = None) -> dict:
    """Atomically consume a receipt and write the charge ledger row.

    Raises ``PaymentError('replay')`` when the nonce was already used.  The
    caller must execute the data query *before* calling this so a failure does
    not bill.
    """
    credit_ttl = int(credit_ttl if credit_ttl is not None else config.X402_CREDIT_TTL)
    now = time.time()
    over = max(0, int(verified["value"]) - int(units))
    nonce = verified["nonce"]
    con.execute("BEGIN IMMEDIATE")
    try:
        cur = con.execute(
            "INSERT OR IGNORE INTO payments "
            "(nonce,payer,payee,value,asset,chain_id,authorization_hash,signature,used_at,sku,charged) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (nonce, verified["payer"], verified["payee"], str(verified["value"]),
             verified["asset"], int(verified["chain_id"]), verified["authorization_hash"],
             verified["signature"], now_iso(now), sku, str(units)))
        if cur.rowcount == 0:
            con.rollback()
            raise PaymentError("replay", "this payment receipt was already used", 409)
        remaining, expires = 0, ""
        if over > 0:
            row = con.execute("SELECT balance, expires_at FROM credits WHERE payer=?",
                              (verified["payer"],)).fetchone()
            base = 0
            if row:
                try:
                    exp_ts = time.mktime(time.strptime(row[1], "%Y-%m-%dT%H:%M:%SZ")) - time.timezone
                except Exception:
                    exp_ts = 0
                if exp_ts >= now:
                    base = int(row[0])
            remaining = base + over
            expires = now_iso(now + credit_ttl)
            con.execute(
                "INSERT INTO credits (payer,balance,expires_at,updated_at) VALUES (?,?,?,?) "
                "ON CONFLICT(payer) DO UPDATE SET balance=excluded.balance,"
                "expires_at=excluded.expires_at,updated_at=excluded.updated_at",
                (verified["payer"], str(remaining), expires, now_iso(now)))
        cur = con.execute(
            "INSERT INTO ledger (at,payer,sku,units,mode,payment_nonce,authorization_hash,remaining,detail) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (now_iso(now), verified["payer"], sku, str(units), "x402", nonce,
             verified["authorization_hash"], str(remaining),
             json.dumps({"value": verified["value"], "overpayment": over}, sort_keys=True)))
        ledger_id = cur.lastrowid
        con.execute("UPDATE payments SET ledger_id=? WHERE nonce=?", (ledger_id, nonce))
        con.commit()
    except PaymentError:
        raise
    except Exception:
        con.rollback()
        raise
    return {"ledger_id": ledger_id, "remaining": remaining,
            "credit_expires_at": expires, "overpayment": over, "mode": "x402"}


def request_fingerprint(sku: str, units: int, payload: dict) -> str:
    """Bind a receipt to one exact paid request, excluding payment/session fields."""
    body = {k: v for k, v in payload.items() if k not in ("payment", "session")}
    raw = json.dumps({"sku": sku, "units": int(units), "payload": body},
                     sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def payment_state(con, nonce: str) -> dict | None:
    row = con.execute(
        "SELECT nonce,status,tx_hash,block_number,confirmations,sku,charged,ledger_id,"
        "request_hash,response_json,settle_error,used_at FROM payments WHERE nonce=?",
        (nonce.lower(),)).fetchone()
    if not row:
        return None
    keys = ("nonce", "status", "tx_hash", "block_number", "confirmations", "sku", "charged",
            "ledger_id", "request_hash", "response_json", "settle_error", "used_at")
    return dict(zip(keys, row))


def reserve_payment(con, verified: dict, sku: str, units: int, request_hash: str = "") -> bool:
    """Claim a receipt before calling the facilitator.

    The nonce is the primary key, so a concurrent or repeated request loses the
    insert.  Reserving before settlement makes exactly-once forwarding safe.
    Retry/recovery uses payment_state for rows that already exist.
    """
    con.execute("BEGIN IMMEDIATE")
    try:
        cur = con.execute(
            "INSERT OR IGNORE INTO payments "
            "(nonce,payer,payee,value,asset,chain_id,authorization_hash,signature,used_at,"
            "sku,charged,status,request_hash) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,'settling',?)",
            (verified["nonce"], verified["payer"], verified["payee"], str(verified["value"]),
             verified["asset"], int(verified["chain_id"]), verified["authorization_hash"],
             verified["signature"], now_iso(), sku, str(units), request_hash))
        con.commit()
        return cur.rowcount == 1
    except Exception:
        con.rollback()
        raise


def mark_payment_pending(con, nonce: str, tx_hash: str, status: str = "pending",
                         detail: str = "") -> None:
    """Persist a broadcast transaction before waiting for its receipt."""
    con.execute("UPDATE payments SET status=?, tx_hash=?, settle_error=? "
                "WHERE nonce=? AND ledger_id IS NULL",
                (status, tx_hash, str(detail)[:500], nonce.lower()))
    con.commit()


def save_payment_response(con, nonce: str, response: dict) -> None:
    con.execute("UPDATE payments SET response_json=? WHERE nonce=?",
                (json.dumps(response, ensure_ascii=False, separators=(",", ":")), nonce.lower()))
    con.commit()


def release_payment(con, nonce: str) -> None:
    """Undo a reservation when the local data query failed before settlement."""
    con.execute("DELETE FROM payments WHERE nonce=? AND status='settling' AND tx_hash IS NULL",
                (nonce,))
    con.commit()


def fail_payment(con, nonce: str, status: str, reason: str) -> None:
    con.execute("UPDATE payments SET status=?, settle_error=?, settled_at=? "
                "WHERE nonce=? AND status IN ('settling','pending') AND ledger_id IS NULL",
                (status, str(reason)[:500], now_iso(), nonce))
    con.commit()


def finalize_payment(con, verified: dict, sku: str, units: int, settlement: dict,
                     credit_ttl: int | None = None, recover: bool = False) -> dict:
    """Record the on-chain outcome and the one charge for this call."""
    credit_ttl = int(credit_ttl if credit_ttl is not None else config.X402_CREDIT_TTL)
    now = time.time()
    nonce = verified["nonce"]
    over = max(0, int(verified["value"]) - int(units))
    con.execute("BEGIN IMMEDIATE")
    try:
        cur = con.execute(
            "UPDATE payments SET status=?, tx_hash=?, block_number=?, confirmations=?, "
            "settled_at=?, facilitator=? WHERE nonce=? AND status IN ('settling','pending') "
            "AND ledger_id IS NULL",
            (settlement.get("status") or "settled", settlement.get("tx_hash"),
             settlement.get("block_number"), settlement.get("confirmations"),
             now_iso(now), settlement.get("facilitator"), nonce))
        if cur.rowcount != 1 and not (recover and cur.rowcount == 0):
            con.rollback()
            raise PaymentError("state", "payment is not reserved or was already settled", 409)
        if recover and cur.rowcount == 0:
            row = con.execute(
                "SELECT ledger_id,payer,sku,charged FROM payments WHERE nonce=?", (nonce,)).fetchone()
            if not row or not row[0]:
                con.rollback()
                raise PaymentError("state", "payment has no completed ledger entry", 409)
            ledger = con.execute(
                "SELECT remaining FROM ledger WHERE id=?", (row[0],)).fetchone()
            con.commit()
            return {"ledger_id": row[0], "remaining": int(ledger[0]) if ledger else 0,
                    "credit_expires_at": "", "overpayment": 0, "mode": "x402",
                    "tx_hash": settlement.get("tx_hash"),
                    "block_number": settlement.get("block_number"),
                    "confirmations": settlement.get("confirmations"),
                    "settlement_status": "settled"}
        remaining, expires = 0, ""
        if over > 0:
            row = con.execute("SELECT balance, expires_at FROM credits WHERE payer=?",
                              (verified["payer"],)).fetchone()
            base = 0
            if row:
                try:
                    exp_ts = time.mktime(time.strptime(row[1], "%Y-%m-%dT%H:%M:%SZ")) - time.timezone
                except Exception:
                    exp_ts = 0
                if exp_ts >= now:
                    base = int(row[0])
            remaining = base + over
            expires = now_iso(now + credit_ttl)
            con.execute(
                "INSERT INTO credits (payer,balance,expires_at,updated_at) VALUES (?,?,?,?) "
                "ON CONFLICT(payer) DO UPDATE SET balance=excluded.balance,"
                "expires_at=excluded.expires_at,updated_at=excluded.updated_at",
                (verified["payer"], str(remaining), expires, now_iso(now)))
        cur = con.execute(
            "INSERT INTO ledger (at,payer,sku,units,mode,payment_nonce,authorization_hash,"
            "remaining,detail,tx_hash) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (now_iso(now), verified["payer"], sku, str(units), "x402", nonce,
             verified["authorization_hash"], str(remaining),
             json.dumps({"value": verified["value"], "overpayment": over,
                         "settlement": settlement}, sort_keys=True),
             settlement.get("tx_hash")))
        ledger_id = cur.lastrowid
        con.execute("UPDATE payments SET ledger_id=? WHERE nonce=?", (ledger_id, nonce))
        con.commit()
    except PaymentError:
        raise
    except Exception:
        con.rollback()
        raise
    return {"ledger_id": ledger_id, "remaining": remaining,
            "credit_expires_at": expires, "overpayment": over, "mode": "x402",
            "tx_hash": settlement.get("tx_hash"),
            "block_number": settlement.get("block_number"),
            "confirmations": settlement.get("confirmations"),
            "settlement_status": settlement.get("status") or "settled"}


def charge_credit(con, payer: str, sku: str, units: int) -> dict | None:
    """Deduct a prepaid balance.  Returns None when the balance is insufficient."""
    now = time.time()
    con.execute("BEGIN IMMEDIATE")
    try:
        bal, expires = balance_of(con, payer, now)
        if bal < units:
            con.rollback()
            return None
        remaining = bal - units
        con.execute("UPDATE credits SET balance=?, updated_at=? WHERE payer=?",
                    (str(remaining), now_iso(now), payer.lower()))
        cur = con.execute(
            "INSERT INTO ledger (at,payer,sku,units,mode,payment_nonce,authorization_hash,remaining,detail) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (now_iso(now), payer.lower(), sku, str(units), "credit", None, None,
             str(remaining), json.dumps({"balance_before": bal}, sort_keys=True)))
        ledger_id = cur.lastrowid
        con.commit()
    except Exception:
        con.rollback()
        raise
    return {"ledger_id": ledger_id, "remaining": remaining,
            "credit_expires_at": expires, "mode": "credit"}


def recent_ledger(con, payer: str | None = None, limit: int = 20) -> list[dict]:
    if payer:
        rows = con.execute(
            "SELECT id,at,payer,sku,units,mode,remaining,authorization_hash,tx_hash FROM ledger "
            "WHERE payer=? ORDER BY id DESC LIMIT ?", (payer.lower(), int(limit))).fetchall()
    else:
        rows = con.execute(
            "SELECT id,at,payer,sku,units,mode,remaining,authorization_hash,tx_hash FROM ledger "
            "ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
    return [{"id": r[0], "at": r[1], "payer": r[2], "sku": r[3], "units": int(r[4]),
             "amount_usdc": units_to_usdc(r[4]), "mode": r[5],
             "remaining_usdc": units_to_usdc(r[6]), "authorization_hash": r[7],
             "tx_hash": r[8]}
            for r in rows]


# --- pricing ---------------------------------------------------------------
def units_to_usdc(units) -> str:
    return "%.6f" % (int(units) / UNITS_PER_USDC)


def batch_units(count: int) -> int:
    if count <= 0:
        return 0
    if count > BATCH_MAX:
        raise ValueError("batch exceeds %d items" % BATCH_MAX)
    total = 0
    for tier in BATCH_TIERS:
        lo, hi = tier["from"], tier["to"]
        if count < lo:
            break
        n = min(count, hi) - lo + 1
        if n > 0:
            total += n * tier["unit_units"]
    return total


def quote(sku: str, count: int = 1) -> dict:
    if sku not in SKUS:
        raise KeyError(sku)
    spec = SKUS[sku]
    if sku == "batch_status":
        n = max(1, int(count))
        units = batch_units(n)
        return {"sku": sku, "items": n, "units": units, "amount_usdc": units_to_usdc(units),
                "unit": "per_item", "tiers": BATCH_TIERS}
    units = int(spec["price_units"])
    return {"sku": sku, "items": 1, "units": units, "amount_usdc": units_to_usdc(units),
            "unit": spec["unit"]}


def pricing_doc() -> dict:
    skus = []
    for key, spec in SKUS.items():
        skus.append({
            "id": key,
            "name": {"zh": spec["name_zh"], "en": spec["name_en"]},
            "description": {"zh": spec["description_zh"], "en": spec["description_en"]},
            "endpoint": spec["path"],
            "method": spec["method"],
            "price_usdc": units_to_usdc(spec["price_units"]),
            "unit": spec["unit"],
            "currency": "USDC",
            "network": config.X402_NETWORK,
        })
    return {
        "version": "1.0.0",
        "updated": now_iso(),
        "currency": "USDC",
        "network": config.X402_NETWORK,
        "chain_id": int(config.X402_CHAIN_ID),
        "asset": config.X402_ASSET,
        "asset_name": config.X402_ASSET_NAME,
        "asset_version": config.X402_ASSET_VERSION,
        "pay_to": config.X402_PAY_ADDRESS,
        "decimals": USDC_DECIMALS,
        "settlement": {
            "protocol": "x402",
            "x402_version": 2,
            "scheme": "exact",
            "mechanism": "EIP-3009 TransferWithAuthorization",
            "payment_header": "PAYMENT-SIGNATURE",
            "response_header": "PAYMENT-RESPONSE",
            "session_header": "X-PAYMENT-SESSION",
            "legacy_payment_header": "X-PAYMENT",
            "legacy_response_header": "X-PAYMENT-RESPONSE",
            "facilitator": config.X402_FACILITATOR_URL,
            "finality": "the payer signs an EIP-3009 authorization; a third-party facilitator "
                        "submits it on-chain. This service never signs or broadcasts a transfer. "
                        "Success responses carry the transaction hash, block number and confirmations.",
            "fee": "charged by the facilitator to the merchant, never deducted from the payer amount",
        },
        "skus": skus,
        "batch_tiers": BATCH_TIERS,
        "free": FREE_SURFACES,
        "notes": {
            "zh": "免费入口保持不变；付费技能仅限 /api/paid/*。失败调用不扣费，同一笔支付只能使用一次。",
            "en": "Free surfaces are unchanged; only /api/paid/* is metered. Failed calls are not billed and a payment receipt can be used once.",
        },
    }


def well_known_doc() -> dict:
    """Resource-server capability manifest for /.well-known/x402.

    Follows draft-hawkins-x402-dns-discovery: the manifest only advertises
    resources on this host and a contact-free description; payment terms stay
    in each resource's own 402 challenge.
    """
    base = config.site_base().rstrip("/")
    resources = [{
        "url": base + spec["path"],
        "method": spec["method"],
        "description": spec["description_en"],
    } for spec in SKUS.values()]
    return {
        "x402Version": 2,
        "kind": "resource-server",
        "name": "Longyi Network Cruiser",
        "description": "Agent-card directory and signed verification API; paid routes are metered in USDC on Base over x402.",
        "resources": resources,
        "attestation": {"type": "none"},
        "docs": base + "/pricing",
        "updated": now_iso(),
    }


def accepts_for(sku: str, resource: str, units: int) -> dict:
    spec = SKUS.get(sku) or {}
    return {
        "x402Version": 1,
        "scheme": "exact",
        "network": config.X402_NETWORK,
        "maxAmountRequired": str(units),
        "resource": resource,
        "description": spec.get("description_en") or "Paid skill",
        "mimeType": "application/json",
        "payTo": config.X402_PAY_ADDRESS,
        "maxTimeoutSeconds": 60,
        "asset": config.X402_ASSET,
        "extra": {"name": config.X402_ASSET_NAME, "version": config.X402_ASSET_VERSION},
    }


def _caip2_network() -> str:
    chain = str(config.X402_CHAIN_ID or "").strip()
    return "eip155:%s" % chain if chain else config.X402_NETWORK


def _output_schema(sku: str) -> dict:
    """Minimal input/output JSON Schema carried in the v2 402 for discovery."""
    schemas = {
        "card_lookup": {
            "input": {"type": "object", "properties": {
                "query": {"type": "string"}, "category": {"type": "string"},
                "country": {"type": "string"}, "limit": {"type": "integer"}}},
            "output": {"type": "object", "properties": {
                "total": {"type": "integer"},
                "items": {"type": "array", "items": {"type": "object"}}}},
        },
        "card_verify": {
            "input": {"type": "object", "properties": {
                "id": {"type": "string"}, "url": {"type": "string"},
                "domain": {"type": "string"}}},
            "output": {"type": "object"},
        },
        "stats_snapshot": {
            "input": {"type": "object", "properties": {}},
            "output": {"type": "object"},
        },
        "batch_status": {
            "input": {"type": "object", "properties": {
                "urls": {"type": "array", "items": {"type": "string"}}}},
            "output": {"type": "object", "properties": {
                "found": {"type": "integer"},
                "items": {"type": "array", "items": {"type": "object"}}}},
        },
        "x402_check": {
            "input": {"type": "object", "properties": {
                "url": {"type": "string"},
                "method": {"type": "string", "enum": ["GET", "HEAD"]},
                "settlements": {"type": "boolean"}}},
            "output": {"type": "object", "properties": {
                "compliant": {"type": "boolean"},
                "score": {"type": "integer"},
                "checks": {"type": "array", "items": {"type": "object"}},
                "challenge": {"type": "object"},
                "suspicious": {"type": "array", "items": {"type": "object"}}}},
        },
        "pricing_intel": {
            "input": {"type": "object", "properties": {
                "category": {"type": "string"},
                "limit": {"type": "integer"}}},
            "output": {"type": "object", "properties": {
                "coverage": {"type": "object"},
                "summary": {"type": "object"},
                "by_category": {"type": "object"},
                "items": {"type": "array", "items": {"type": "object"}}}},
        },
    }
    return schemas.get(sku, {"input": {"type": "object"}, "output": {"type": "object"}})


def accepts_for_v2(sku: str, resource: str, units: int) -> dict:
    spec = SKUS.get(sku) or {}
    return {
        "scheme": "exact",
        "network": _caip2_network(),
        "amount": str(units),
        "asset": config.X402_ASSET,
        "payTo": config.X402_PAY_ADDRESS,
        "maxTimeoutSeconds": 60,
        "extra": {"name": config.X402_ASSET_NAME, "version": config.X402_ASSET_VERSION},
        "outputSchema": _output_schema(sku),
        # Legacy fields kept for v1 clients that still read a v2 body.
        "maxAmountRequired": str(units),
        "resource": resource,
        "description": spec.get("description_en") or "Paid skill",
        "mimeType": "application/json",
    }


def _bazaar_extension(sku: str) -> dict:
    """x402 v2 Bazaar discovery extension for a POST JSON skill."""
    bodies = {
        "card_lookup": {"query": "travel agent", "limit": 5},
        "card_verify": {"url": "https://longyiagent.online/agent-card.json"},
        "stats_snapshot": {},
        "batch_status": {"urls": ["https://longyiagent.online/agent-card.json"]},
        "x402_check": {"url": "https://longyiagent.online/api/paid/lookup", "settlements": False},
        "pricing_intel": {"category": "payments", "limit": 5},
    }
    outputs = {
        "card_lookup": {"total": 1, "items": [{"name": "Example", "verify": "verified"}]},
        "card_verify": {"url": "https://longyiagent.online/agent-card.json", "status": "verified"},
        "stats_snapshot": {"total_cards": 1, "total_verifications": 1},
        "batch_status": {"found": 1, "items": [{"url": "https://longyiagent.online/agent-card.json"}]},
        "x402_check": {"url": "https://longyiagent.online/api/paid/lookup", "compliant": True,
                       "score": 100, "price_usdc": 0.02, "pay_to": config.X402_PAY_ADDRESS},
        "pricing_intel": {"coverage": {"total_cards": 1, "usable": 1, "stats_at": "2026-12-04T00:00:00Z"},
                          "summary": {"count": 1, "median": 0.02}, "items": []},
    }
    return {
        "info": {
            "input": {"type": "http", "method": "POST", "bodyType": "json",
                      "body": bodies.get(sku, {})},
            "output": {"type": "json", "example": outputs.get(sku, {})},
        },
        "schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "input": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string", "const": "http"},
                        "method": {"type": "string", "enum": ["POST", "PUT", "PATCH"]},
                        "bodyType": {"type": "string", "enum": ["json", "form-data", "text"]},
                        "body": {"type": "object"},
                    },
                    "required": ["type", "method", "bodyType", "body"],
                    "additionalProperties": False,
                },
                "output": {
                    "type": "object",
                    "properties": {"type": {"type": "string"}, "example": {}},
                    "required": ["type"],
                },
            },
            "required": ["input"],
        },
    }


def payment_required(sku: str, resource: str, units: int, reason: str = "payment required") -> dict:
    doc = pricing_doc()
    spec = SKUS.get(sku) or {}
    return {
        "error": reason,
        "code": "payment_required",
        "x402Version": 2,
        "resource": {
            "url": resource,
            "description": spec.get("description_en") or "Paid skill",
            "mimeType": "application/json",
            "serviceName": "Longyi Network Cruiser",
            "tags": ["agent-directory", "verification", "x402", "a2a"],
            "iconUrl": "https://longyiagent.online/icon-192.png",
        },
        "accepts": [accepts_for_v2(sku, resource, units)],
        "extensions": {"bazaar": _bazaar_extension(sku)},
        "pricing": {
            "currency": "USDC",
            "network": config.X402_NETWORK,
            "chain_id": int(config.X402_CHAIN_ID),
            "pay_to": config.X402_PAY_ADDRESS,
            "asset": config.X402_ASSET,
            "sku": sku,
            "amount_units": str(units),
            "amount_usdc": units_to_usdc(units),
            "skus": doc["skus"],
            "batch_tiers": doc["batch_tiers"],
            "settlement": doc["settlement"],
        },
    }


# --- session tokens --------------------------------------------------------
def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def issue_session(payer: str, secret: str | None = None, ttl: int | None = None,
                  now: float | None = None) -> str:
    secret = secret or config.X402_SESSION_SECRET
    if not secret:
        raise PaymentError("not_configured", "session secret is not configured", 503)
    now = time.time() if now is None else now
    ttl = int(ttl if ttl is not None else config.X402_SESSION_TTL)
    body = {"p": payer.lower(), "iat": int(now), "exp": int(now + ttl)}
    raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
    sig = hmac.new(secret.encode(), raw, hashlib.sha256).digest()
    return _b64url(raw) + "." + _b64url(sig)


def verify_session(token: str, secret: str | None = None,
                   now: float | None = None) -> str | None:
    secret = secret or config.X402_SESSION_SECRET
    if not token or not secret:
        return None
    try:
        raw_b64, sig_b64 = token.split(".", 1)
        raw = _unb64url(raw_b64)
        sig = _unb64url(sig_b64)
        expect = hmac.new(secret.encode(), raw, hashlib.sha256).digest()
        if not hmac.compare_digest(sig, expect):
            return None
        body = json.loads(raw.decode())
        if int(body.get("exp") or 0) < int(time.time() if now is None else now):
            return None
        payer = str(body.get("p") or "")
        return payer if re.fullmatch(r"0x[0-9a-f]{40}", payer) else None
    except Exception:
        return None


def session_expiry(token: str) -> str:
    try:
        raw = _unb64url(token.split(".", 1)[0])
        body = json.loads(raw.decode())
        return now_iso(int(body.get("exp") or 0))
    except Exception:
        return ""
