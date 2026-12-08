"""Third-party x402 settlement.

This server never holds a spending key and never broadcasts a transaction.  It
forwards the payer's signed EIP-3009 authorization to a facilitator, which pays
gas and submits the transfer on-chain.  We then confirm the transaction receipt
through a public Base RPC and only record the charge afterwards.

Facilitator failures are classified so the HTTP layer can be explicit:

* definitive rejection (bad signature, insufficient funds) -> no charge, 402/422
* facilitator/network error or timeout -> no delivery, no charge, 502/504
* ``settlement_pending`` (broadcast, not yet confirmed) -> the tx hash and
  request are persisted; no data, credit or ledger charge is delivered until
  the required confirmations arrive. The client retries with the same payment
  and identical body, while the background reconciler also checks the chain.
"""
from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request

import config


class SettleError(Exception):
    def __init__(self, code: str, message: str, status: int = 502,
                 pending: bool = False, tx_hash: str = "", retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.pending = pending
        self.tx_hash = tx_hash
        self.retryable = retryable


def _key() -> str:
    path = config.X402_FACILITATOR_KEY_FILE
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8") as f:
            value = f.read().strip()
    except OSError:
        return ""
    if value and config.X402_FACILITATOR_KEY_HEADER.lower() == "authorization" \
            and not value.lower().startswith("bearer "):
        value = "Bearer " + value
    return value


def _post(path: str, body: dict, timeout: int | None = None, extra_headers=None) -> dict:
    url = config.X402_FACILITATOR_URL.rstrip("/") + path
    if not config.X402_FACILITATOR_URL:
        raise SettleError("not_configured", "settlement facilitator is not configured", 503)
    data = json.dumps(body, separators=(",", ":")).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", "longyi-x402/1.0")
    key = _key()
    if key:
        req.add_header(config.X402_FACILITATOR_KEY_HEADER, key)
    for k, v in (extra_headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout or config.X402_FACILITATOR_TIMEOUT) as r:
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            obj = json.loads(raw or "{}")
        except Exception:
            obj = {}
        reason = obj.get("errorReason") or obj.get("invalidReason") or obj.get("title") or ""
        message = obj.get("errorMessage") or obj.get("invalidMessage") or obj.get("detail") or raw[:300]
        if e.code == 429:
            raise SettleError("rate_limited", "facilitator rate limit", 503, retryable=True)
        if e.code >= 500:
            raise SettleError("facilitator_error", message or "facilitator error", 502, retryable=True)
        raise SettleError(reason or "rejected", message or "payment rejected by facilitator",
                          e.code if 400 <= e.code < 500 else 502)
    except (urllib.error.URLError, socket.timeout, TimeoutError) as e:
        raise SettleError("facilitator_timeout", "facilitator did not answer in time", 504,
                          retryable=True) from e
    except ValueError as e:
        raise SettleError("facilitator_bad_json", "facilitator returned invalid JSON", 502,
                          retryable=True) from e


def verify(payment_payload: dict, requirements: dict) -> dict:
    out = _post("/verify", {"x402Version": 1, "paymentPayload": payment_payload,
                            "paymentRequirements": requirements})
    if not out.get("isValid"):
        raise SettleError(out.get("invalidReason") or "invalid_payment",
                          out.get("invalidMessage") or "facilitator rejected the payment",
                          402 if out.get("invalidReason") != "insufficient_funds" else 402)
    return out


def settle(payment_payload: dict, requirements: dict, idempotency_key: str = "") -> dict:
    headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
    out = _post("/settle", {"x402Version": 1, "paymentPayload": payment_payload,
                            "paymentRequirements": requirements}, extra_headers=headers)
    if out.get("success"):
        tx = out.get("transaction") or ""
        if not tx:
            raise SettleError("missing_transaction", "facilitator reported success without a transaction", 502)
        return {"tx_hash": tx, "network": out.get("network") or config.X402_NETWORK,
                "payer": out.get("payer") or "", "amount": out.get("amount")}
    reason = out.get("errorReason") or "settlement_failed"
    message = out.get("errorMessage") or reason
    tx = out.get("transaction") or ""
    if reason == "settlement_pending":
        return {"tx_hash": tx, "network": out.get("network") or config.X402_NETWORK,
                "payer": out.get("payer") or "", "amount": out.get("amount"),
                "pending": True}
    if reason == "duplicate_settlement":
        raise SettleError("duplicate_settlement", message, 409, tx_hash=tx)
    if reason.startswith("free_tier_exhausted"):
        raise SettleError("free_tier_exhausted", message, 503)
    raise SettleError(reason, message, 402, tx_hash=tx)


# --- Base RPC --------------------------------------------------------------
def _rpc(method: str, params: list, timeout: int = 15):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    urls = [config.X402_RPC_URL, "https://base-rpc.publicnode.com"]
    last = None
    for url in dict.fromkeys(u for u in urls if u):
        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("User-Agent", "longyi-x402/1.0")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                out = json.loads(r.read().decode())
            if out.get("error"):
                raise SettleError("rpc_error", str(out["error"])[:300], 502, retryable=True)
            return out.get("result")
        except SettleError:
            raise
        except Exception as e:  # try the next public RPC
            last = e
    raise SettleError("rpc_error", "no Base RPC reachable: %s" % last, 502, retryable=True)


def usdc_balance(address: str, asset: str | None = None, timeout: int = 15) -> int:
    asset = asset or config.X402_ASSET
    data = "0x70a08231" + address.lower().replace("0x", "").rjust(64, "0")
    out = _rpc("eth_call", [{"to": asset, "data": data}, "latest"], timeout)
    return int(out, 16) if out and out != "0x" else 0


def wait_receipt(tx_hash: str, timeout: int | None = None,
                 confirmations: int | None = None) -> dict:
    """Poll until the receipt exists and has the required confirmations."""
    timeout = timeout if timeout is not None else config.X402_RECEIPT_TIMEOUT
    need = confirmations if confirmations is not None else config.X402_CONFIRMATIONS_REQUIRED
    deadline = time.time() + max(1, timeout)
    while time.time() < deadline:
        try:
            receipt = _rpc("eth_getTransactionReceipt", [tx_hash])
            latest = int(_rpc("eth_blockNumber", []) or "0x0", 16)
        except Exception:
            time.sleep(2)
            continue
        if receipt:
            block = int(receipt.get("blockNumber") or "0x0", 16)
            conf = max(0, latest - block + 1)
            if int(receipt.get("status") or "0x0", 16) == 0:
                raise SettleError("reverted", "settlement transaction reverted on-chain", 502,
                                  tx_hash=tx_hash)
            if conf >= need:
                return {"tx_hash": tx_hash, "block_number": block, "confirmations": conf,
                        "network": config.X402_NETWORK, "status": "settled"}
        time.sleep(2)
    return {"tx_hash": tx_hash, "block_number": None, "confirmations": 0,
            "network": config.X402_NETWORK, "status": "pending"}


def supported() -> dict:
    url = config.X402_FACILITATOR_URL.rstrip("/") + "/supported"
    if not config.X402_FACILITATOR_URL:
        raise SettleError("not_configured", "settlement facilitator is not configured", 503)
    req = urllib.request.Request(url)
    req.add_header("User-Agent", "longyi-x402/1.0")
    key = _key()
    if key:
        req.add_header(config.X402_FACILITATOR_KEY_HEADER, key)
    with urllib.request.urlopen(req, timeout=config.X402_FACILITATOR_TIMEOUT) as r:
        return json.loads(r.read().decode())
