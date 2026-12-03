#!/usr/bin/env python3
"""End-to-end x402 settlement self-test.

402 discovery -> sign an EIP-3009 authorization for exactly 0.01 USDC -> send
X-PAYMENT -> the server forwards it to the facilitator -> the facilitator
submits the transfer on-chain -> we confirm the receipt -> replay the same
receipt and require a 409.

The payer key must live in a 0600 file and is never printed.  Use
``--generate-payer`` once to create it, fund the printed address with >= 0.01
USDC on Base, then run the test.  No gas is needed in the payer wallet because
the facilitator sponsors gas.
"""
import argparse
import base64
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import payments  # noqa: E402
import settlement  # noqa: E402


def _request(base, path, body=None, headers=None):
    url = base.rstrip("/") + path
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method="POST" if body is not None else "GET")
    req.add_header("Accept", "application/json")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            obj = json.loads(raw or "{}")
        except Exception:
            obj = {"raw": raw[:500]}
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


def _generate(path):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    key = secrets.randbelow(payments._N - 1) + 1
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("%064x\n" % key)
    return key, payments.pubkey_to_address(payments._pt_mul(payments._G, key))


def main() -> int:
    ap = argparse.ArgumentParser(description="x402 on-chain settlement self-test")
    ap.add_argument("--base", default="https://longyiagent.online")
    ap.add_argument("--path", default="/api/paid/stats")
    ap.add_argument("--payer-key-file", default="/etc/longyi/x402-test-payer.key")
    ap.add_argument("--generate-payer", action="store_true",
                    help="create the payer key if missing and print its address")
    ap.add_argument("--funding-only", action="store_true",
                    help="print the payer address and balance, then stop")
    args = ap.parse_args()

    if args.generate_payer and not os.path.exists(args.payer_key_file):
        key, address = _generate(args.payer_key_file)
        print(json.dumps({"generated": args.payer_key_file, "payer": address,
                          "mode": oct(os.stat(args.payer_key_file).st_mode & 0o777),
                          "fund_with_usdc_on_base": "0.01"}, indent=2))
        if args.funding_only:
            return 0
    if not os.path.exists(args.payer_key_file):
        print("missing payer key; run with --generate-payer first", file=sys.stderr)
        return 2
    private_int = int(open(args.payer_key_file).read().strip(), 16)
    payer = payments.pubkey_to_address(payments._pt_mul(payments._G, private_int))

    status, pricing = _request(args.base, "/api/pricing.json")
    if status != 200 or not pricing.get("pay_to"):
        print("FAIL: /api/pricing.json has no pay_to (status %s)" % status)
        return 1
    pay_to = pricing["pay_to"]
    balance_before = settlement.usdc_balance(pay_to)
    payer_balance = settlement.usdc_balance(payer)
    report = {"base": args.base, "payer": payer, "pay_to": pay_to,
              "payer_balance_before": payments.units_to_usdc(payer_balance),
              "payee_balance_before": payments.units_to_usdc(balance_before)}
    if args.funding_only:
        print(json.dumps(report, indent=2))
        return 0
    if payer_balance < 10000:
        print(json.dumps({**report, "result": "FUNDING_REQUIRED",
                          "fund_address": payer, "fund_amount_usdc": "0.01",
                          "network": "base"}, indent=2))
        return 42

    status, pa = _request(args.base, args.path, {})
    accepts = (pa or {}).get("accepts") or []
    if status != 402 or not accepts:
        print("FAIL: expected 402 with accepts, got %s" % status)
        return 1
    required = int(accepts[0]["maxAmountRequired"])
    report["price_usdc"] = payments.units_to_usdc(required)

    nonce = "0x" + secrets.token_hex(32)
    now = int(time.time())
    auth = {"from": payer, "to": pay_to, "value": required,
            "validAfter": now - 300, "validBefore": now + 900, "nonce": nonce}
    digest = payments.transfer_digest(auth, int(pricing.get("chain_id") or 8453),
                                      pricing.get("asset") or payments.config.X402_ASSET,
                                      pricing.get("asset_name") or "USD Coin",
                                      pricing.get("asset_version") or "2")
    envelope = {"x402Version": 1, "scheme": "exact", "network": "base",
                "payload": {"signature": _sign(private_int, digest), "authorization": auth}}
    header = base64.b64encode(json.dumps(envelope, separators=(",", ":")).encode()).decode()
    report["authorization_hash"] = "0x" + digest.hex()

    status, paid = _request(args.base, args.path, {}, {"X-PAYMENT": header})
    report["paid_status"] = status
    if status != 200:
        report["result"] = "FAIL"
        report["response"] = paid
        print(json.dumps(report, indent=2, sort_keys=True))
        return 1
    billing = paid.get("billing") or {}
    report["ledger_id"] = billing.get("ledger_id")
    report["tx_hash"] = billing.get("tx_hash")
    report["block_number"] = billing.get("block_number")
    report["confirmations"] = billing.get("confirmations")
    report["charged_usdc"] = billing.get("charged_usdc")
    report["remaining_usdc"] = billing.get("remaining_usdc")

    if report["tx_hash"]:
        receipt = settlement.wait_receipt(report["tx_hash"], timeout=60)
        report["receipt"] = receipt
        report["block_number"] = receipt.get("block_number") or report["block_number"]
        report["confirmations"] = receipt.get("confirmations") or report["confirmations"]
    balance_after = settlement.usdc_balance(pay_to)
    report["payee_balance_after"] = payments.units_to_usdc(balance_after)
    report["payee_balance_delta"] = payments.units_to_usdc(balance_after - balance_before)

    status, replay = _request(args.base, args.path, {}, {"X-PAYMENT": header})
    report["replay_status"] = status
    report["replay_body"] = replay
    if status != 409 or (replay or {}).get("code") != "replay":
        report["result"] = "FAIL"
        print(json.dumps(report, indent=2, sort_keys=True))
        return 1
    report["result"] = "PASS"
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
