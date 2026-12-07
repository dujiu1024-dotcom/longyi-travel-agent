"""HTTP contract for pending x402 settlement and idempotent retries."""
import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
os.environ.setdefault("VERIFICATION_KEY_PATH", os.path.join(tempfile.mkdtemp(), "test_key.pem"))
os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")

import config  # noqa: E402
import payments  # noqa: E402
import server  # noqa: E402
import settlement  # noqa: E402

NONCE = "0x" + "55" * 32
TX = "0x" + "ab" * 32


def verified():
    return {
        "payer": "0x" + "11" * 20, "payee": config.X402_PAY_ADDRESS or ("0x" + "22" * 20),
        "value": 10000, "valid_after": 0, "valid_before": 1893456000,
        "nonce": NONCE, "authorization_hash": "0x" + "33" * 32,
        "signature": "0x" + "44" * 65, "asset": config.X402_ASSET.lower(),
        "chain_id": 8453,
    }


class PaidRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.old_db = db_path = None
        import db
        cls.old_db = db.PATH
        db.PATH = os.path.join(cls.tmp.name, "agent.db")
        cls.pay_db = os.path.join(cls.tmp.name, "payments.db")
        cls.old_pay_path = config.X402_PAYMENTS_DB
        config.X402_PAYMENTS_DB = cls.pay_db
        cls.old_facilitator = config.X402_FACILITATOR_URL
        config.X402_FACILITATOR_URL = "https://facilitator.test"
        cls._hit = mock.patch.object(server, "_record_hit")
        cls._hit.start()
        cls.httpd = server.BoundedThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        cls._hit.stop()
        config.X402_PAYMENTS_DB = cls.old_pay_path
        config.X402_FACILITATOR_URL = cls.old_facilitator
        import db
        db.PATH = cls.old_db
        cls.tmp.cleanup()

    def request(self, payload):
        con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            con.request("POST", "/api/paid/stats", body=json.dumps(payload),
                        headers={"Content-Type": "application/json"})
            resp = con.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw)
        finally:
            con.close()

    def test_pending_does_not_deliver_and_retry_completes_once(self):
        payment = {"x402Version": 1, "payload": {"authorization": {"nonce": NONCE}}}
        body = {"payment": payment}
        with mock.patch.object(payments, "verify_payment", return_value=verified()), \
                mock.patch.object(settlement, "settle", return_value={"tx_hash": TX}), \
                mock.patch.object(settlement, "wait_receipt", return_value={
                    "tx_hash": TX, "status": "pending", "confirmations": 0}):
            status, doc = self.request(body)
        self.assertEqual(status, 202)
        self.assertNotIn("data", doc)
        self.assertFalse(doc["charged"])
        self.assertTrue(doc["retry_with_same_payment"])

        con = payments.connect(self.pay_db)
        try:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM ledger").fetchone()[0], 0)
        finally:
            con.close()

        with mock.patch.object(payments, "verify_payment", return_value=verified()), \
                mock.patch.object(settlement, "settle") as settle_again, \
                mock.patch.object(settlement, "wait_receipt", return_value={
                    "tx_hash": TX, "block_number": 123, "confirmations": 1,
                    "status": "settled"}):
            status, doc = self.request(body)
        self.assertEqual(status, 200)
        self.assertTrue(doc["ok"])
        self.assertIn("data", doc)
        settle_again.assert_not_called()

        with mock.patch.object(payments, "verify_payment", return_value=verified()):
            status, retry = self.request(body)
        self.assertEqual(status, 200)
        self.assertEqual(retry, doc)
        con = payments.connect(self.pay_db)
        try:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM ledger").fetchone()[0], 1)
        finally:
            con.close()

        changed = {"payment": payment, "limit": 99}
        with mock.patch.object(payments, "verify_payment", return_value=verified()):
            status, mismatch = self.request(changed)
        self.assertEqual(status, 409)
        self.assertEqual(mismatch["code"], "payment_request_mismatch")


if __name__ == "__main__":
    unittest.main()
