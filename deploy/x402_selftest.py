#!/usr/bin/env python3
"""End-to-end x402 self-test against a running deployment.

Flow: 402 price discovery -> sign an EIP-3009 authorization for exactly 0.01
USDC -> retry with X-PAYMENT -> expect 200 + ledger billing -> replay the same
receipt -> expect 409 and no charge.

The authorization is signed by an ephemeral local test key and addressed to the
published receive-only wallet.  Nothing is broadcast: this service validates
the signed authorization off-chain by design, so there is no on-chain
transaction hash to report.  The printed ``authorization_hash`` is the EIP-712
digest that the receipt commits to.
"""
import argparse
import base64
import json
import secrets
import sys
import time
import urllib.error
import urllib.request

import os

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import payments  # noqa: E402


def _json_request(base, path, body=None, headers=None, method=None):
    url = base.rstrip("/") + path
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method or ("POST" if body is not None else "GET"))
    req.add_header("Accept", "application/json")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            obj = json.loads(raw or "{}")
        except Exception:
            obj = {"raw": raw[:400]}
        return e.code, obj


def _sign(private_int, digest):
    while True:
        k = secrets.randbelow(payments._N - 1) + 1
        point = payments._pt_mul(payments._G, k)
        r = point[0] % payments._N
        if r == 0:
            continue
        z = int.from_bytes(digest, "big")
        s = (pow(k, -1, payments._N) * (z + r * private_int)) % payments._N
        if s == 0:
            continue
        recid = point[1] & 1
        if s > payments._N // 2:
            s = payments._N - s
            recid ^= 1
        raw = r.to_bytes(32, "big") + s.to_bytes(32, "big") + bytes([27 + recid])
        return "0x" + raw.hex()


def main() -> int:
    ap = argparse.ArgumentParser(description="x402 end-to-end self-test")
    ap.add_argument("--base", default="https://longyiagent.online")
    ap.add_argument("--sku", default="stats_snapshot")
    ap.add_argument("--path", default="/api/paid/stats")
    args = ap.parse_args()

    report = {"base": args.base, "sku": args.sku}
    status, pricing = _json_request(args.base, "/api/pricing.json")
    if status != 200 or not pricing.get("pay_to"):
        print("FAIL: /api/pricing.json is missing a pay_to address (status %s)" % status)
        return 1
    pay_to = pricing["pay_to"]
    chain_id = int(pricing.get("chain_id") or 8453)
    asset = pricing.get("asset") or "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
    name = pricing.get("asset_name") or "USD Coin"
    version = pricing.get("asset_version") or "2"
    report["pay_to"] = pay_to

    # 1. Without payment: 402 with an accepts entry and a price.
    status, pa = _json_request(args.base, args.path, {})
    report["unpaid_status"] = status
    accepts = (pa or {}).get("accepts") or []
    if status != 402 or not accepts:
        print("FAIL: expected 402 with accepts, got %s %s" % (status, json.dumps(pa)[:300]))
        return 1
    required = int(accepts[0]["maxAmountRequired"])
    report["price_units"] = required
    report["price_usdc"] = payments.units_to_usdc(required)
    if required != 10000:
        print("WARN: stats price is %s USDC, expected 0.01" % payments.units_to_usdc(required))

    # 2. Sign an authorization for exactly the requested amount (0.01 USDC).
    private_int = secrets.randbelow(payments._N - 1) + 1
    payer = payments.pubkey_to_address(payments._pt_mul(payments._G, private_int))
    nonce = "0x" + secrets.token_hex(32)
    now = int(time.time())
    auth = {
        "from": payer,
        "to": pay_to,
        "value": required,
        "validAfter": now - 300,
        "validBefore": now + 900,
        "nonce": nonce,
    }
    digest = payments.transfer_digest(auth, chain_id, asset, name, version)
    signature = _sign(private_int, digest)
    envelope = {
        "x402Version": 1,
        "scheme": "exact",
        "network": pricing.get("network") or "base",
        "payload": {"signature": signature, "authorization": auth},
    }
    header = base64.b64encode(json.dumps(envelope, separators=(",", ":")).encode()).decode()
    report["payer"] = payer
    report["authorization_hash"] = "0x" + digest.hex()

    # 3. Paid call: must be accepted, billed once and report remaining quota.
    status, paid = _json_request(args.base, args.path, {}, {"X-PAYMENT": header})
    report["paid_status"] = status
    report["paid_billing"] = (paid or {}).get("billing")
    if status != 200 or not (paid or {}).get("billing"):
        print("FAIL: paid call did not succeed: %s %s" % (status, json.dumps(paid)[:500]))
        return 1
    billing = paid["billing"]
    report["ledger_id"] = billing.get("ledger_id")
    report["charged_usdc"] = billing.get("charged_usdc")
    report["remaining_usdc"] = billing.get("remaining_usdc")
    if billing.get("charged_usdc") != payments.units_to_usdc(required):
        print("FAIL: charged %s, expected %s" % (billing.get("charged_usdc"),
                                                payments.units_to_usdc(required)))
        return 1
    if not billing.get("authorization_hash"):
        print("FAIL: billing is missing authorization_hash")
        return 1

    # 4. Replay the exact same receipt: must be rejected and must not bill.
    status, replay = _json_request(args.base, args.path, {}, {"X-PAYMENT": header})
    report["replay_status"] = status
    report["replay_body"] = replay
    if status != 409 or (replay or {}).get("code") != "replay":
        print("FAIL: replay was not rejected: %s %s" % (status, json.dumps(replay)[:300]))
        return 1
    if (replay or {}).get("charged") is not False:
        print("FAIL: replay response does not state charged=false")
        return 1

    report["result"] = "PASS"
    report["settlement_note"] = ("off-chain EIP-3009 authorization verification; "
                                 "no on-chain transaction was broadcast; no funds moved")
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
