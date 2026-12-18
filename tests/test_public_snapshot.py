"""Free surface publishes delayed snapshots; the paid surface sells freshness.

The free surface is what mirrors copy, so it must never hand out the current
record.  These tests pin the three states the resolver can return:

  delayed     a version at least `lag` days old exists -> publish that one
  warming     the archive is younger than `lag`       -> publish the oldest one
  unarchived  no immutable version exists yet         -> publish the only copy

and that `PUBLIC_SNAPSHOT_LAG_DAYS=0` restores the old latest-version behaviour.
"""
import json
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

import config  # noqa: E402
import credential_versions as versions  # noqa: E402
import verification  # noqa: E402


def stamp(days_ago):
    dt = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def signed_record(status="verified", checked_at=None):
    card = {"card_url": "https://agent.example/card.json", "name": "Agent",
            "endpoint": "https://agent.example/a2a", "exchange": "sent", "status": status}
    rec = verification.build_record(card, checked_at=checked_at or stamp(0), method="test")
    rec["evidence"]["raw"] = {"attached": "after signing"}
    return rec


class PublicSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.con.execute(
            "CREATE TABLE verifications (id TEXT PRIMARY KEY, subject_url TEXT UNIQUE, "
            "subject_name TEXT, result TEXT, level TEXT, confidence REAL, checked_at TEXT, "
            "record TEXT NOT NULL, signature TEXT, signature_alg TEXT, key_id TEXT, "
            "created_at TEXT NOT NULL)")
        versions.ensure_schema(self.con)
        self._lag = config.PUBLIC_SNAPSHOT_LAG_DAYS

    def tearDown(self):
        config.PUBLIC_SNAPSHOT_LAG_DAYS = self._lag
        self.con.close()

    def _two_versions(self):
        old = signed_record(status="verified", checked_at=stamp(10))
        verification.upsert(self.con, old)
        old_meta = versions.latest_meta(self.con, old["id"])
        new = signed_record(status="no_endpoint", checked_at=stamp(1))
        verification.upsert(self.con, new, force=True)
        return old, new, old_meta["version_id"]

    def test_alias_publishes_a_delayed_snapshot(self):
        old, new, _ = self._two_versions()
        rec, snap = verification.published(self.con, old["id"])
        self.assertEqual(rec["evidence"]["sha256"], old["evidence"]["sha256"])
        self.assertEqual(snap["state"], "delayed")
        self.assertEqual(snap["lag_days"], 7)
        self.assertEqual(snap["published_checked_at"], old["check"]["checked_at"])
        self.assertEqual(snap["available_at"],
                         verification._plus_days(old["check"]["checked_at"], 7))
        self.assertNotEqual(rec["evidence"]["sha256"], new["evidence"]["sha256"])

    def test_warming_publishes_the_oldest_archived_version(self):
        rec = signed_record(checked_at=stamp(1))
        verification.upsert(self.con, rec)
        got, snap = verification.published(self.con, rec["id"])
        self.assertEqual(got["evidence"]["sha256"], rec["evidence"]["sha256"])
        self.assertEqual(snap["state"], "warming")
        self.assertIn("warming up", snap["note"])

    def test_unarchived_falls_back_to_the_only_copy(self):
        rec = signed_record(checked_at=stamp(0))
        self.con.execute(
            "INSERT INTO verifications (id, subject_url, subject_name, result, level, "
            "confidence, checked_at, record, signature, signature_alg, key_id, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (rec["id"], rec["subject"]["url"], rec["subject"].get("name"),
             rec["check"]["result"], rec["check"].get("level"),
             rec["check"].get("confidence"), rec["check"]["checked_at"],
             json.dumps(rec), rec["signature"]["value"], rec["signature"]["alg"],
             rec["signature"]["key_id"], rec["check"]["checked_at"]))
        got, snap = verification.published(self.con, rec["id"])
        self.assertEqual(snap["state"], "unarchived")
        self.assertIsNotNone(snap["available_at"])

    def test_lag_zero_restores_latest(self):
        old, new, _ = self._two_versions()
        rec, snap = verification.published(self.con, old["id"], lag_days=0)
        self.assertIsNone(snap)
        self.assertEqual(rec["evidence"]["sha256"], new["evidence"]["sha256"])

    def test_permanent_version_id_is_immutable_history(self):
        old, _, version_id = self._two_versions()
        rec, snap = verification.published(self.con, version_id)
        self.assertEqual(snap["state"], "immutable")
        self.assertEqual(rec["evidence"]["sha256"], old["evidence"]["sha256"])

    def test_bulk_view_never_includes_the_fresh_payload(self):
        old, new, _ = self._two_versions()
        recs = verification.published_records(self.con)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["evidence"]["sha256"], old["evidence"]["sha256"])
        self.assertNotEqual(recs[0]["evidence"]["sha256"], new["evidence"]["sha256"])


if __name__ == "__main__":
    unittest.main()
