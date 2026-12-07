"""Facilitator client and facilitator-backed ledger flow."""
import json
import os
import tempfile
import threading
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import config
import payments
import settlement

NONCE = "0x" + "22" * 32
TX = "0x" + "ab" * 32


def verified(value=10000):
    return {
        "payer": "0x" + "11" * 20, "payee": "0x" + "22" * 20,
        "value": value, "valid_after": 0, "valid_before": 1893456000,
        "nonce": NONCE, "authorization_hash": "0x" + "33" * 32,
        "signature": "0x" + "44" * 65, "asset": config.X402_ASSET.lower(),
        "chain_id": 8453,
    }


class FakeFacilitator(BaseHTTPRequestHandler):
    mode = "ok"

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        if self.path == "/settle" and self.mode == "ok":
            body = {"success": True, "transaction": TX, "network": "base",
                    "payer": "0x" + "11" * 20}
        elif self.path == "/settle" and self.mode == "reject":
            body = {"success": False, "errorReason": "insufficient_funds",
                    "errorMessage": "payer has no USDC", "transaction": "", "network": "base"}
        elif self.path == "/settle" and self.mode == "pending":
            body = {"success": False, "errorReason": "settlement_pending",
                    "errorMessage": "broadcast, waiting", "transaction": TX, "network": "base"}
        else:
            body = {"isValid": False, "invalidReason": "invalid_signature",
                    "invalidMessage": "bad signature"}
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class FacilitatorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeFacilitator)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.old = config.X402_FACILITATOR_URL
        config.X402_FACILITATOR_URL = "http://127.0.0.1:%d" % cls.httpd.server_address[1]
        cls.old_key = config.X402_FACILITATOR_KEY_FILE
        config.X402_FACILITATOR_KEY_FILE = ""

    @classmethod
    def tearDownClass(cls):
        config.X402_FACILITATOR_URL = cls.old
        config.X402_FACILITATOR_KEY_FILE = cls.old_key
        cls.httpd.shutdown()

    def test_settle_success(self):
        FakeFacilitator.mode = "ok"
        out = settlement.settle({"x402Version": 1}, {}, idempotency_key=NONCE)
        self.assertEqual(out["tx_hash"], TX)

    def test_settle_rejection_is_not_charged(self):
        FakeFacilitator.mode = "reject"
        with self.assertRaises(settlement.SettleError) as cm:
            settlement.settle({"x402Version": 1}, {})
        self.assertEqual(cm.exception.code, "insufficient_funds")

    def test_settlement_pending_keeps_tx_hash(self):
        FakeFacilitator.mode = "pending"
        out = settlement.settle({"x402Version": 1}, {})
        self.assertTrue(out.get("pending"))
        self.assertEqual(out["tx_hash"], TX)

    def test_verify_rejects(self):
        with self.assertRaises(settlement.SettleError):
            settlement.verify({"x402Version": 1}, {})


class ReservationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.con = payments.connect(os.path.join(self.tmp.name, "p.db"))
        self.v = verified()

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def test_reserve_is_one_shot(self):
        self.assertTrue(payments.reserve_payment(self.con, self.v, "stats_snapshot", 10000))
        self.assertFalse(payments.reserve_payment(self.con, self.v, "stats_snapshot", 10000))

    def test_finalize_writes_one_ledger_row_with_tx(self):
        payments.reserve_payment(self.con, self.v, "stats_snapshot", 10000)
        rec = payments.finalize_payment(self.con, self.v, "stats_snapshot", 10000,
                                        {"tx_hash": TX, "block_number": 123,
                                         "confirmations": 3, "status": "settled",
                                         "facilitator": "fake"})
        self.assertEqual(rec["tx_hash"], TX)
        self.assertEqual(rec["block_number"], 123)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM ledger").fetchone()[0], 1)
        row = self.con.execute("SELECT status,tx_hash,confirmations FROM payments").fetchone()
        self.assertEqual(row, ("settled", TX, 3))

    def test_pending_is_persisted_without_ledger_then_finalized_once(self):
        request_hash = payments.request_fingerprint("stats_snapshot", 10000, {"limit": 1})
        payments.reserve_payment(self.con, self.v, "stats_snapshot", 10000, request_hash)
        payments.mark_payment_pending(self.con, NONCE, TX)
        state = payments.payment_state(self.con, NONCE)
        self.assertEqual(state["status"], "pending")
        self.assertEqual(state["tx_hash"], TX)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM ledger").fetchone()[0], 0)
        info = {"tx_hash": TX, "block_number": 123, "confirmations": 1, "status": "settled"}
        rec = payments.finalize_payment(self.con, self.v, "stats_snapshot", 10000, info)
        self.assertEqual(rec["settlement_status"], "settled")
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM ledger").fetchone()[0], 1)
        # A racing retry sees the existing ledger row, never a second charge.
        again = payments.finalize_payment(self.con, self.v, "stats_snapshot", 10000,
                                           info, recover=True)
        self.assertEqual(again["ledger_id"], rec["ledger_id"])
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM ledger").fetchone()[0], 1)

    def test_reconcile_confirmed_transaction_finalizes_without_redelivery(self):
        import payment_reconcile
        payments.reserve_payment(self.con, self.v, "stats_snapshot", 10000)
        payments.mark_payment_pending(self.con, NONCE, TX)
        with mock.patch.object(payment_reconcile.settlement, "wait_receipt", return_value={
                "tx_hash": TX, "block_number": 123, "confirmations": 1, "status": "settled"}):
            stats = payment_reconcile.reconcile_once(self.con, timeout=1)
        self.assertEqual(stats["settled"], 1)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM ledger").fetchone()[0], 1)
        self.assertEqual(payments.payment_state(self.con, NONCE)["status"], "settled")

    def test_failure_releases_nothing_and_does_not_bill(self):
        payments.reserve_payment(self.con, self.v, "stats_snapshot", 10000)
        payments.fail_payment(self.con, NONCE, "reverted", "on-chain revert")
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM ledger").fetchone()[0], 0)
        self.assertEqual(self.con.execute("SELECT status FROM payments").fetchone()[0], "reverted")
        self.assertFalse(payments.reserve_payment(self.con, self.v, "stats_snapshot", 10000))

    def test_local_query_failure_can_release_reservation(self):
        payments.reserve_payment(self.con, self.v, "stats_snapshot", 10000)
        payments.release_payment(self.con, NONCE)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM payments").fetchone()[0], 0)
        self.assertTrue(payments.reserve_payment(self.con, self.v, "stats_snapshot", 10000))


class PricingSettlementTest(unittest.TestCase):
    def test_pricing_documents_facilitator(self):
        doc = payments.pricing_doc()
        self.assertIn("facilitator", doc["settlement"])
        self.assertIn("transaction hash", doc["settlement"]["finality"])


if __name__ == "__main__":
    unittest.main()
