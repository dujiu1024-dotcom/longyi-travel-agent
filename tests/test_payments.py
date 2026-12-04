"""x402 payment verification, metering and replay protection."""
import os
import tempfile
import unittest

import payments

# Canonical EIP-712 vector generated with eth-account:
# key=1 -> 0x7E5F4552091A69125d5DfCb7b8C2659029395Bdf
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
PAYER = "0x7E5F4552091A69125d5DfCb7b8C2659029395Bdf"
PAYEE = "0x000000000000000000000000000000000000dEaD"
SIG = ("0xb20407e4b1b1684f169bd3016c0186c59cc64dac78f836f1e9218abf861cf932"
       "1c58ac05b4717a1acdabd38388e441f8885ba6122feca24ba1d33ab357ea6bc31c")
DIGEST = "1c186b052c0278fd3f8956137f92c548b6114a42ec6481290d5b8fd9b1d70edc"
NONCE = "0x" + "11" * 32


def canonical():
    return {
        "x402Version": 1,
        "scheme": "exact",
        "network": "base",
        "payload": {
            "signature": SIG,
            "authorization": {
                "from": PAYER,
                "to": PAYEE,
                "value": "10000",
                "validAfter": "0",
                "validBefore": "1893456000",
                "nonce": NONCE,
            },
        },
    }


class CryptoTest(unittest.TestCase):
    def test_keccak_vectors(self):
        self.assertEqual(payments.keccak256(b"").hex(),
                         "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470")
        self.assertEqual(payments.keccak256(b"abc").hex(),
                         "4e03657aea45a94fc7d47ba826c8d667c0d1e6e33a64a036ec44f58fa12d6c45")

    def test_eip712_digest_and_recovery(self):
        auth = canonical()["payload"]["authorization"]
        digest = payments.transfer_digest(auth, 8453, USDC)
        self.assertEqual(digest.hex(), DIGEST)
        self.assertEqual(payments.recover_address(digest, SIG).lower(), PAYER.lower())


class VerifyTest(unittest.TestCase):
    def test_accepts_exact_payment(self):
        out = payments.verify_payment(canonical(), 10000, payee=PAYEE, now=1700000000)
        self.assertEqual(out["payer"], PAYER.lower())
        self.assertEqual(out["value"], 10000)
        self.assertEqual(out["authorization_hash"], "0x" + DIGEST)

    def test_rejects_wrong_payee(self):
        with self.assertRaises(payments.PaymentError) as cm:
            payments.verify_payment(canonical(), 10000, payee="0x" + "22" * 20, now=1700000000)
        self.assertEqual(cm.exception.code, "wrong_payee")

    def test_rejects_underpayment(self):
        with self.assertRaises(payments.PaymentError) as cm:
            payments.verify_payment(canonical(), 20000, payee=PAYEE, now=1700000000)
        self.assertEqual(cm.exception.code, "insufficient_payment")

    def test_rejects_expired(self):
        with self.assertRaises(payments.PaymentError) as cm:
            payments.verify_payment(canonical(), 10000, payee=PAYEE, now=1900000000)
        self.assertEqual(cm.exception.code, "expired")

    def test_rejects_tampered_amount(self):
        doc = canonical()
        doc["payload"]["authorization"]["value"] = "99999999"
        with self.assertRaises(payments.PaymentError) as cm:
            payments.verify_payment(doc, 10000, payee=PAYEE, now=1700000000)
        self.assertEqual(cm.exception.code, "bad_signature")


class WellKnownTest(unittest.TestCase):
    def test_manifest_lists_every_paid_route(self):
        doc = payments.well_known_doc()
        self.assertEqual(doc["x402Version"], 2)
        self.assertEqual(doc["kind"], "resource-server")
        names = {r["url"].rsplit("/api/paid/", 1)[-1] for r in doc["resources"]}
        self.assertEqual(names, {"lookup", "verify", "stats", "batch-status", "x402-check",
                                 "pricing-intel"})
        self.assertTrue(all(r["method"] == "POST" for r in doc["resources"]))
        self.assertNotIn("contact", doc)


class MeterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "payments.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_replay_is_rejected_and_ledger_has_one_row(self):
        verified = payments.verify_payment(canonical(), 10000, payee=PAYEE, now=1700000000)
        con = payments.connect(self.path)
        try:
            rec = payments.record_payment(con, verified, "stats_snapshot", 10000, credit_ttl=3600)
            self.assertEqual(rec["remaining"], 0)
            with self.assertRaises(payments.PaymentError) as cm:
                payments.record_payment(con, verified, "stats_snapshot", 10000, credit_ttl=3600)
            self.assertEqual(cm.exception.code, "replay")
            rows = con.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
            self.assertEqual(rows, 1)
        finally:
            con.close()

    def test_overpayment_becomes_credit(self):
        verified = payments.verify_payment(canonical(), 5000, payee=PAYEE, now=1700000000)
        con = payments.connect(self.path)
        try:
            rec = payments.record_payment(con, verified, "stats_snapshot", 5000, credit_ttl=3600)
            self.assertEqual(rec["remaining"], 5000)
            charged = payments.charge_credit(con, verified["payer"], "stats_snapshot", 5000)
            self.assertIsNotNone(charged)
            self.assertEqual(charged["remaining"], 0)
            self.assertIsNone(payments.charge_credit(con, verified["payer"], "stats_snapshot", 1))
            self.assertEqual(con.execute("SELECT COUNT(*) FROM ledger").fetchone()[0], 2)
        finally:
            con.close()


class PricingTest(unittest.TestCase):
    def test_batch_tiers_are_cumulative(self):
        self.assertEqual(payments.batch_units(1), 10000)
        self.assertEqual(payments.batch_units(100), 1_000_000)
        self.assertEqual(payments.batch_units(101), 1_007_000)
        self.assertEqual(payments.batch_units(2000), 12_300_000)
        with self.assertRaises(ValueError):
            payments.batch_units(2001)

    def test_sku_prices(self):
        self.assertEqual(payments.quote("card_lookup")["amount_usdc"], "0.020000")
        self.assertEqual(payments.quote("card_verify")["amount_usdc"], "0.030000")
        self.assertEqual(payments.quote("stats_snapshot")["amount_usdc"], "0.010000")

    def test_pricing_doc_is_machine_readable(self):
        doc = payments.pricing_doc()
        self.assertEqual({s["id"] for s in doc["skus"]},
                         {"card_lookup", "card_verify", "stats_snapshot", "batch_status",
                          "x402_check", "pricing_intel"})
        self.assertEqual(doc["settlement"]["scheme"], "exact")
        self.assertEqual(doc["chain_id"], 8453)
        for sku in doc["skus"]:
            self.assertIn("price_usdc", sku)
            self.assertIn("unit", sku)


class SessionTest(unittest.TestCase):
    def test_round_trip_and_tamper(self):
        token = payments.issue_session(PAYER, secret="s" * 64, ttl=600)
        self.assertEqual(payments.verify_session(token, secret="s" * 64), PAYER.lower())
        self.assertIsNone(payments.verify_session(token, secret="x" * 64))
        self.assertIsNone(payments.verify_session(token, secret="s" * 64, now=4102444800))


if __name__ == "__main__":
    unittest.main()
