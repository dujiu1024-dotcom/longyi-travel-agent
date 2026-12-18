"""The paid card_verify SKU must hand back the current record plus a freshness
statement: that block is what separates it from the delayed free surface."""
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
os.environ.setdefault("VERIFICATION_KEY_PATH", os.path.join(tempfile.mkdtemp(), "test.pem"))
os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")

import credential_versions as versions  # noqa: E402
import server  # noqa: E402
import verification  # noqa: E402


def stamp(days_ago):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class PaidFreshnessTests(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.con.execute(
            "CREATE TABLE verifications (id TEXT PRIMARY KEY, subject_url TEXT UNIQUE, "
            "subject_name TEXT, result TEXT, level TEXT, confidence REAL, checked_at TEXT, "
            "record TEXT NOT NULL, signature TEXT, signature_alg TEXT, key_id TEXT, "
            "created_at TEXT NOT NULL)")
        versions.ensure_schema(self.con)
        card = {"card_url": "https://agent.example/card.json", "name": "Agent",
                "endpoint": "https://agent.example/a2a", "exchange": "sent",
                "status": "verified"}
        self.rec = verification.build_record(card, checked_at=stamp(0), method="test")
        verification.upsert(self.con, self.rec)

    def tearDown(self):
        self.con.close()

    def test_paid_verify_returns_current_record_with_freshness(self):
        handler = server.Handler.__new__(server.Handler)  # no socket needed
        out = handler._paid_verify({"id": self.rec["id"]}, self.con)
        self.assertEqual(out["evidence"]["sha256"], self.rec["evidence"]["sha256"])
        fresh = out["freshness"]
        self.assertTrue(fresh["guaranteed"])
        self.assertEqual(fresh["lag_days"], 0)
        self.assertEqual(fresh["checked_at"], self.rec["check"]["checked_at"])
        self.assertIsInstance(fresh["age_seconds"], int)
        self.assertGreaterEqual(fresh["age_seconds"], 0)


if __name__ == "__main__":
    unittest.main()
