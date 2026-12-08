"""Recover broadcast x402 payments whose HTTP request ended before receipt.

This job never re-signs or re-broadcasts a payment. It only checks existing
transaction hashes through the configured RPC and finalizes the local ledger
after the required confirmations. Run from the web process or a systemd timer.
"""
from __future__ import annotations

import json
import time

import config
import payments
import settlement


def pending_rows(con, limit=50):
    rows = con.execute(
        "SELECT nonce,payer,payee,value,asset,chain_id,authorization_hash,signature,"
        "sku,charged,tx_hash FROM payments "
        "WHERE tx_hash IS NOT NULL AND tx_hash != '' AND ledger_id IS NULL "
        "AND status IN ('settling','pending') ORDER BY used_at LIMIT ?", (int(limit),)).fetchall()
    keys = ("nonce", "payer", "payee", "value", "asset", "chain_id",
            "authorization_hash", "signature", "sku", "charged", "tx_hash")
    return [dict(zip(keys, row)) for row in rows]


def reconcile_once(con, *, timeout=8, limit=20):
    stats = {"checked": 0, "settled": 0, "pending": 0, "reverted": 0, "rpc_error": 0}
    for row in pending_rows(con, limit=limit):
        stats["checked"] += 1
        try:
            receipt = settlement.wait_receipt(row["tx_hash"], timeout=timeout)
        except settlement.SettleError as exc:
            if exc.code == "reverted":
                payments.fail_payment(con, row["nonce"], "reverted", exc.message)
                stats["reverted"] += 1
            else:
                stats["rpc_error"] += 1
            continue
        if receipt.get("status") != "settled":
            payments.mark_payment_pending(
                con, row["nonce"], row["tx_hash"], "pending",
                "waiting for required confirmations")
            stats["pending"] += 1
            continue
        verified = {
            "nonce": row["nonce"], "payer": row["payer"], "payee": row["payee"],
            "value": int(row["value"]), "asset": row["asset"],
            "chain_id": int(row["chain_id"]),
            "authorization_hash": row["authorization_hash"], "signature": row["signature"],
        }
        info = {"tx_hash": row["tx_hash"], "block_number": receipt.get("block_number"),
                "confirmations": receipt.get("confirmations"), "status": "settled",
                "facilitator": config.X402_FACILITATOR_URL, "network": config.X402_NETWORK}
        try:
            payments.finalize_payment(con, verified, row["sku"], int(row["charged"] or 0),
                                      info, recover=True)
            stats["settled"] += 1
        except payments.PaymentError:
            # A concurrent request may have committed the ledger first.
            state = payments.payment_state(con, row["nonce"]) or {}
            if state.get("ledger_id"):
                stats["settled"] += 1
            else:
                raise
    return stats


def run_forever(interval=60):
    while True:
        con = None
        try:
            con = payments.connect()
            stats = reconcile_once(con)
            if stats["checked"]:
                print(json.dumps(stats, sort_keys=True), flush=True)
        except Exception as exc:
            print("payment reconciliation error: %s: %s" % (type(exc).__name__, str(exc)[:200]),
                  flush=True)
        finally:
            if con is not None:
                con.close()
        time.sleep(max(15, int(interval)))


if __name__ == "__main__":
    run_forever()
