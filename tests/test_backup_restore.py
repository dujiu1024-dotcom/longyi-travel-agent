"""Round-trip the text backup: export a temp DB, rebuild it, and verify the
restored row counts plus a signed verification record.

Run: python3 -m unittest discover -s tests -v
"""
import base64
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

os.environ.setdefault("VERIFICATION_KEY_PATH", os.path.join(tempfile.mkdtemp(), "test_key.pem"))
os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")

import db  # noqa: E402
import verification  # noqa: E402

CARD = {
    "name": "Peer Agent",
    "card_url": "https://peer.test/agent-card.json",
    "endpoint": "https://peer.test/a2a",
    "description": "travel helper",
    "category": "travel",
    "exchange": "sent",
    "exchanged_at": "2026-01-01T00:00:00Z",
    "first_seen": "2026-01-01T00:00:00Z",
    "last_seen": "2026-01-02T00:00:00Z",
}


class BackupRestoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.work = self._tmp.name
        self.key = os.path.join(self.work, "verification_key.pem")
        # Sign with this test's key even if another test module loaded first.
        verification.config.SIGNING_KEY_PATH = self.key
        verification._KEY_CACHE.clear()

    def tearDown(self):
        self._tmp.cleanup()

    def test_export_restore_roundtrip(self):
        src = os.path.join(self.work, "agent.db")
        con = sqlite3.connect(src)
        con.executescript(db.SCHEMA)
        con.execute(
            "INSERT INTO cards (identity, card_url, name, endpoint, exchange, first_seen, last_seen, doc)"
            " VALUES (?,?,?,?,?,?,?,?)",
            ("peer", CARD["card_url"], CARD["name"], CARD["endpoint"], CARD["exchange"],
             CARD["first_seen"], CARD["last_seen"], json.dumps(CARD)),
        )
        record = verification.build_record(CARD, http_status=200, latency_ms=5, evidence_note="HTTP 200")
        verification.upsert(con, record)
        con.commit()
        con.close()

        export = os.path.join(self.work, "export")
        subprocess.run(
            [sys.executable, os.path.join(ROOT, "deploy", "backup_export.py"), export],
            env=dict(os.environ, BACKUP_DB=src),
            check=True,
            capture_output=True,
        )
        with open(os.path.join(export, "_tables.json"), encoding="utf-8") as f:
            counts = json.load(f)
        self.assertEqual(counts["cards"], 1)
        self.assertEqual(counts["verifications"], 1)

        public_raw = verification._load_key()[1]
        keyring = os.path.join(self.work, "public-keys.json")
        with open(keyring, "w", encoding="utf-8") as f:
            json.dump({"keys": [{
                "key_id": record["signature"]["key_id"], "alg": "Ed25519",
                "public_key_b64": base64.b64encode(public_raw).decode(),
                "status": "active",
            }]}, f)
        restored = os.path.join(self.work, "restored.db")
        proc = subprocess.run(
            [sys.executable, os.path.join(ROOT, "deploy", "backup_restore.py"),
             export, restored, "--keyring", keyring, "--require-signatures"],
            check=True,
            capture_output=True,
            text=True,
        )
        doc = json.loads(proc.stdout)
        self.assertTrue(doc["ok"], doc)
        self.assertEqual(doc["tables"]["cards"], 1)
        self.assertEqual(doc["verifications"]["total"], 1)
        self.assertEqual(doc["verifications"]["signatures_ok"], 1)
        self.assertEqual(doc["verifications"]["invalid"], [])

        con = sqlite3.connect(restored)
        try:
            restored_record = json.loads(con.execute("SELECT record FROM verifications").fetchone()[0])
        finally:
            con.close()
        self.assertEqual(restored_record["id"], record["id"])

        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        unsigned = {k: v for k, v in restored_record.items() if k != "signature"}
        unsigned.get("evidence", {}).pop("raw", None)
        public_raw = verification._load_key()[1]
        Ed25519PublicKey.from_public_bytes(public_raw).verify(
            base64.b64decode(restored_record["signature"]["value"]),
            verification.canonical(unsigned),
        )


    def test_payments_export_restore_roundtrip(self):
        import payments

        src = os.path.join(self.work, "payments.db")
        con = sqlite3.connect(src)
        con.executescript(payments.SCHEMA)
        con.execute("INSERT INTO credits (payer,balance,expires_at,updated_at) VALUES (?,?,?,?)",
                    ("0xabc", "12", "2027-01-01T00:00:00Z", "2026-12-07T00:00:00Z"))
        con.execute("INSERT INTO ledger (at,payer,sku,units,mode,remaining) VALUES (?,?,?,?,?,?)",
                    ("2026-12-07T00:00:00Z", "0xabc", "cards", "1", "credit", "12"))
        con.commit()
        con.close()
        agent_src = os.path.join(self.work, "agent.db")
        con = sqlite3.connect(agent_src)
        con.executescript(db.SCHEMA)
        con.commit()
        con.close()

        export = os.path.join(self.work, "export-payments")
        env = dict(os.environ, BACKUP_DB=agent_src, BACKUP_PAYMENTS_DB=src)
        subprocess.run([sys.executable, os.path.join(ROOT, "deploy", "backup_export.py"), export],
                       env=env, check=True, capture_output=True)
        restored_agent = os.path.join(self.work, "restored-empty.db")
        restored_pay = os.path.join(self.work, "restored-payments.db")
        proc = subprocess.run(
            [sys.executable, os.path.join(ROOT, "deploy", "backup_restore.py"),
             export, restored_agent, "--allow-empty", "--payments-db", restored_pay],
            check=True, capture_output=True, text=True)
        doc = json.loads(proc.stdout)
        self.assertTrue(doc["ok"], doc)
        self.assertEqual(doc["payments"]["tables"]["credits"], 1)
        self.assertEqual(doc["payments"]["tables"]["ledger"], 1)
        self.assertEqual(doc["payments"]["quick_check"], "ok")
        self.assertEqual(doc["payments"]["foreign_key_violations"], [])
        con = sqlite3.connect(restored_pay)
        try:
            self.assertEqual(con.execute("SELECT balance FROM credits").fetchone()[0], "12")
            self.assertEqual(con.execute("SELECT COUNT(*) FROM ledger").fetchone()[0], 1)
        finally:
            con.close()

    def test_restore_without_key_is_allowed(self):
        src = os.path.join(self.work, "agent.db")
        con = sqlite3.connect(src)
        con.executescript(db.SCHEMA)
        record = verification.build_record(CARD, http_status=200, evidence_note="HTTP 200")
        con.execute("INSERT INTO verifications (id,subject_url,subject_name,result,level,confidence,"
                    "checked_at,record,signature,signature_alg,key_id,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (record["id"], CARD["card_url"], CARD["name"], record["check"]["result"],
                     record["check"]["level"], record["confidence"], record["check"]["checked_at"],
                     json.dumps(record), record["signature"]["value"], record["signature"]["alg"],
                     record["signature"]["key_id"], record["check"]["checked_at"]))
        con.commit()
        con.close()
        export = os.path.join(self.work, "export-nokey")
        subprocess.run([sys.executable, os.path.join(ROOT, "deploy", "backup_export.py"), export],
                       env=dict(os.environ, BACKUP_DB=src), check=True, capture_output=True)
        restored = os.path.join(self.work, "restored-nokey.db")
        proc = subprocess.run([sys.executable, os.path.join(ROOT, "deploy", "backup_restore.py"),
                               export, restored], check=True, capture_output=True, text=True)
        doc = json.loads(proc.stdout)
        self.assertTrue(doc["ok"], doc)
        self.assertEqual(doc["verifications"]["total"], 1)
        self.assertEqual(doc["verifications"]["signatures_ok"], 0)
        self.assertEqual(doc["verifications"]["unverified"], 1)
        self.assertEqual(doc["verifications"]["invalid"], [])


if __name__ == "__main__":
    unittest.main()
