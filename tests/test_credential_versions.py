import copy
import json
import os
import sqlite3
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
os.environ.setdefault("VERIFICATION_KEY_PATH", os.path.join(tempfile.mkdtemp(), "test.pem"))
os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")

import citation_track  # noqa: E402
import credential_versions as versions  # noqa: E402
import verification  # noqa: E402


def signed_record(url="https://agent.example/card.json", status="verified", checked_at=None):
    card = {"card_url": url, "name": "Agent", "endpoint": "https://agent.example/a2a",
            "exchange": "sent", "status": status}
    rec = verification.build_record(card, checked_at=checked_at or "2026-12-24T00:00:00Z",
                                    method="test")
    rec["evidence"]["raw"] = {"attached": "after signing"}
    return rec


class VersionStoreTests(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.con.execute("CREATE TABLE verifications (id TEXT PRIMARY KEY, subject_url TEXT UNIQUE, "
                         "subject_name TEXT, result TEXT, level TEXT, confidence REAL, "
                         "checked_at TEXT, record TEXT NOT NULL, signature TEXT, "
                         "signature_alg TEXT, key_id TEXT, created_at TEXT NOT NULL)")
        versions.ensure_schema(self.con)

    def tearDown(self):
        self.con.close()

    def test_distinct_payloads_append_and_identical_payload_is_idempotent(self):
        first = signed_record(checked_at="2026-12-24T00:00:00Z")
        second = signed_record(status="no_endpoint", checked_at="2026-12-25T00:00:00Z")
        a = versions.append(self.con, first)
        b = versions.append(self.con, second)
        again = versions.append(self.con, copy.deepcopy(first))
        self.assertTrue(a["inserted"])
        self.assertTrue(b["inserted"])
        self.assertFalse(again["inserted"])
        self.assertEqual(a["version_no"], 1)
        self.assertEqual(b["version_no"], 2)
        self.assertEqual(again["version_id"], a["version_id"])
        self.assertEqual(versions.get_version(self.con, a["version_id"]), first)
        self.assertEqual(versions.get_version(self.con, b["version_id"]), second)
        self.assertEqual(versions.latest_meta(self.con, a["subject_id"])["version_no"], 2)

    def test_update_and_delete_are_blocked(self):
        rec = signed_record()
        meta = versions.append(self.con, rec)
        self.con.commit()
        for sql, args in (
            ("UPDATE verification_versions SET record='{}' WHERE version_id=?", (meta["version_id"],)),
            ("DELETE FROM verification_versions WHERE version_id=?", (meta["version_id"],)),
            ("INSERT OR REPLACE INTO verification_versions "
             "(subject_id,version_no,version_id,subject_url,record_sha256,created_at,record) "
             "VALUES (?,?,?,?,?,?,?)",
             (meta["subject_id"], meta["version_no"], meta["version_id"],
              "https://agent.example/card.json", meta["record_sha256"],
              "2026-12-24T00:00:00Z", "{}")),
        ):
            with self.assertRaises(sqlite3.IntegrityError):
                self.con.execute(sql, args)
            # A failed statement does not invalidate the transaction; roll back
            # only that statement's potential changes before the next assertion.
            self.con.rollback()
            self.assertIsNotNone(versions.get_version(self.con, meta["version_id"]))
            versions.append(self.con, rec)

    def test_migration_preserves_rows_and_is_rerunnable(self):
        rec = signed_record()
        raw = json.dumps(rec)
        self.con.execute("INSERT INTO verifications "
                         "(id,subject_url,record,created_at) VALUES (?,?,?,?)",
                         (rec["id"], rec["subject"]["url"], raw, "2026-12-24T00:00:00Z"))
        self.con.commit()
        out = versions.migrate_current(self.con, strict=True)
        self.assertEqual(out["inserted"], 1)
        self.assertEqual(out["evidence_failed"], 0)
        self.assertEqual(out["signature_failed"], 0)
        out2 = versions.migrate_current(self.con, strict=True)
        self.assertEqual(out2["inserted"], 0)
        self.assertEqual(out2["existing"], 1)
        after = self.con.execute("SELECT record FROM verifications").fetchone()[0]
        self.assertEqual(after, raw)

    def test_tampered_evidence_fails_strict_migration_without_commit(self):
        rec = signed_record()
        rec["evidence"]["excerpt"] = "changed after signing"
        self.con.execute("INSERT INTO verifications "
                         "(id,subject_url,record,created_at) VALUES (?,?,?,?)",
                         (rec["id"], rec["subject"]["url"], json.dumps(rec),
                          "2026-12-24T00:00:00Z"))
        with self.assertRaises(ValueError):
            versions.migrate_current(self.con, strict=True, verify_signatures=False)
        self.con.rollback()
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM verification_versions").fetchone()[0], 0)

    def test_upsert_keeps_old_version_and_resolves_permanent_id(self):
        first = signed_record(checked_at="2026-12-24T00:00:00Z")
        verification.upsert(self.con, first)
        first_meta = versions.latest_meta(self.con, first["id"])
        second = signed_record(status="no_endpoint", checked_at="2026-12-25T00:00:00Z")
        verification.upsert(self.con, second, force=True)
        self.assertEqual(verification.get(self.con, first["id"]), second)
        self.assertEqual(verification.get(self.con, first_meta["version_id"]), first)
        old_embed = citation_track.embed_for_record(first, first_meta["version_id"])
        self.assertIn("/v/" + first_meta["version_id"], old_embed["page"])
        self.assertIn("/badge.svg?id=" + first_meta["version_id"], old_embed["html"])
        self.assertEqual(versions.latest_meta(self.con, first["id"])["version_no"], 2)
        page_old = verification.render_page(
            verification.public_record(first), version_meta=first_meta)
        self.assertIn('name="robots" content="noindex,follow"', page_old)
        old_jsonld = verification.verification_jsonld(
            verification.public_record(first),
            page_url="https://agent.test/v/" + first_meta["version_id"],
            evidence_json_url="https://agent.test/api/verifications/" +
                              first_meta["version_id"] + ".json")
        self.assertEqual(old_jsonld["@id"],
                         "https://agent.test/v/" + first_meta["version_id"])
        self.assertEqual(old_jsonld["url"], old_jsonld["@id"])
        evidence_prop = next(p for p in old_jsonld["additionalProperty"]
                             if p["name"] == "evidenceJson")
        self.assertIn(first_meta["version_id"], evidence_prop["value"])
        page_latest = verification.render_page(verification.public_record(second))
        self.assertNotIn('name="robots"', page_latest)
        self.assertIn('property="og:title"', page_latest)
        alias_meta = versions.latest_meta(self.con, first["id"])
        page_alias = verification.render_page(
            verification.public_record(second), version_meta=alias_meta, latest_alias=True)
        self.assertNotIn('name="robots"', page_alias)
        self.assertIn("最新别名，可能随新验真版本移动", page_alias)
        self.assertIn('/v/' + alias_meta["version_id"], page_alias)
        self.assertIn('rel="canonical" href="https://agent.test/v/' + first["id"] + '"',
                      page_alias)

    def test_older_first_write_cannot_replace_newer_latest_alias(self):
        newer = signed_record(checked_at="2026-12-25T00:00:00Z")
        older = signed_record(status="no_endpoint", checked_at="2026-12-24T00:00:00Z")
        # Simulate the race: both writers evaluated "no current row", then the
        # newer writer commits first and the older writer reaches its UPSERT.
        self.assertTrue(verification.upsert(self.con, newer))
        self.assertFalse(verification.upsert(self.con, older))
        current = json.loads(self.con.execute(
            "SELECT record FROM verifications WHERE subject_url=?",
            (newer["subject"]["url"],)).fetchone()[0])
        self.assertEqual(current["check"]["checked_at"], newer["check"]["checked_at"])
        self.assertEqual(current["check"]["status"], "verified")
        self.assertEqual(self.con.execute(
            "SELECT COUNT(*) FROM verification_versions").fetchone()[0], 2)

    def test_ensure_schema_does_not_commit_an_outer_transaction(self):
        self.con.execute("CREATE TABLE outer_work(x)")
        self.con.execute("DROP TRIGGER verification_versions_no_update")
        self.con.commit()
        self.con.execute("BEGIN IMMEDIATE")
        self.con.execute("INSERT INTO outer_work VALUES (1)")
        versions.ensure_schema(self.con)
        self.assertTrue(self.con.in_transaction)
        self.con.rollback()
        # Both DML and the recreated trigger were rolled back: no implicit COMMIT.
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM outer_work").fetchone()[0], 0)
        self.assertFalse(self.con.execute(
            "SELECT 1 FROM sqlite_master WHERE name='verification_versions_no_update'").fetchone())

    def test_legacy_private_subject_key_migrates_by_record_id(self):
        rec = signed_record(checked_at="2026-12-24T00:00:00Z")
        rec["subject"]["url"] = ""  # new redacted payload
        self.con.execute(
            "INSERT INTO verifications (id,subject_url,checked_at,record,created_at) "
            "VALUES (?,?,?,?,?)",
            (rec["id"], "http://127.0.0.1:2019/private", rec["check"]["checked_at"],
             json.dumps(rec), "old"))
        self.assertFalse(verification.upsert(self.con, rec))
        key = self.con.execute("SELECT subject_url FROM verifications WHERE id=?",
                               (rec["id"],)).fetchone()[0]
        self.assertEqual(key, "withheld:" + rec["id"])
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM verifications").fetchone()[0], 1)

    def test_withheld_summary_does_not_require_subject(self):
        out = verification.summary({"id": "v_old", "withheld": True})
        self.assertTrue(out["withheld"])
        self.assertEqual(out["id"], "v_old")

    def test_list_records_does_not_seed(self):
        self.con.execute("CREATE TABLE cards(doc TEXT)")
        before = self.con.execute("SELECT COUNT(*) FROM verifications").fetchone()[0]
        self.assertEqual(verification.list_records(self.con), [])
        after = self.con.execute("SELECT COUNT(*) FROM verifications").fetchone()[0]
        self.assertEqual(before, after)

    def test_archive_import_appends_without_changing_latest(self):
        sys.path.insert(0, os.path.join(ROOT, "deploy"))
        import migrate_verification_versions as migration
        old = signed_record(checked_at="2026-12-24T00:00:00Z")
        latest = signed_record(status="no_endpoint", checked_at="2026-12-25T00:00:00Z")
        verification.upsert(self.con, latest)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "old.jsonl")
            with open(path, "w", encoding="utf-8") as f:
                f.write(json.dumps({"record": json.dumps(old)}) + "\n")
            out = migration.import_archive(self.con, [path], strict=True)
        self.assertEqual(out["inserted"], 1)
        current = json.loads(self.con.execute("SELECT record FROM verifications").fetchone()[0])
        self.assertEqual(current["check"]["checked_at"], latest["check"]["checked_at"])
        meta = versions.latest_meta(self.con, old["id"])
        self.assertEqual(meta["version_no"], 1)  # current pointer remains the newer payload
        self.assertEqual(meta["record_sha256"], versions.payload_hash(latest))
        old_meta = self.con.execute(
            "SELECT version_id FROM verification_versions WHERE record_sha256=?",
            (versions.payload_hash(old),)).fetchone()[0]
        self.assertEqual(verification.get(self.con, old_meta), old)

    def test_snapshot_integrity_check(self):
        with tempfile.TemporaryDirectory() as d:
            source = os.path.join(d, "source.db")
            dest = os.path.join(d, "snapshot.db")
            con = sqlite3.connect(source)
            con.execute("CREATE TABLE t(x)")
            con.execute("INSERT INTO t VALUES (1)")
            con.commit()
            con.close()
            out = versions.snapshot_sqlite(source, dest)
            self.assertEqual(out["integrity"], "ok")
            check = sqlite3.connect(dest)
            self.assertEqual(check.execute("SELECT * FROM t").fetchone(), (1,))
            check.close()
            with self.assertRaises(FileExistsError):
                versions.snapshot_sqlite(source, dest)


class VersionRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import threading
        from unittest import mock
        import server
        cls.server_module = server
        cls.hit = mock.patch.object(server, "_record_hit")
        cls.hit.start()
        cls.httpd = server.BoundedThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=3)
        cls.hit.stop()

    def test_permanent_json_and_html_routes(self):
        import urllib.request
        import db
        with tempfile.TemporaryDirectory() as d:
            old_path = db.PATH
            db.PATH = os.path.join(d, "agent.db")
            try:
                con = db.connect()
                first = signed_record(checked_at="2026-12-24T00:00:00Z")
                verification.upsert(con, first)
                meta = versions.latest_meta(con, first["id"])
                second = signed_record(status="no_endpoint", checked_at="2026-12-25T00:00:00Z")
                verification.upsert(con, second, force=True)
                con.close()
                base = "http://127.0.0.1:%d" % self.port
                with urllib.request.urlopen(base + "/api/verifications/%s.json" %
                                             meta["version_id"], timeout=5) as r:
                    body = json.load(r)
                self.assertEqual(body["evidence"]["sha256"], first["evidence"]["sha256"])
                self.assertTrue(body["citation"]["version"]["immutable"])
                self.assertIn("/v/" + meta["version_id"], body["citation"]["page"])
                self.assertTrue(verification.verify_record(body)["ok"])
                with urllib.request.urlopen(base + "/v/" + meta["version_id"], timeout=5) as r:
                    html = r.read().decode("utf-8")
                self.assertIn('name="robots" content="noindex,follow"', html)
                with urllib.request.urlopen(base + "/api/verifications/%s.json" % first["id"],
                                             timeout=5) as r:
                    latest = json.load(r)
                # The free surface is delayed: while the archive is warming up it
                # publishes the oldest archived version, never the freshest one.
                self.assertEqual(latest["evidence"]["sha256"], first["evidence"]["sha256"])
                self.assertEqual(latest["snapshot"]["state"], "warming")
                self.assertEqual(latest["snapshot"]["lag_days"], 7)
                self.assertEqual(latest["citation"]["version"]["alias"], "latest")
                self.assertFalse(latest["citation"]["version"]["immutable"])
                self.assertTrue(latest["citation"]["version"]["version_immutable"])
                with urllib.request.urlopen(base + "/v/" + first["id"], timeout=5) as r:
                    alias_html = r.read().decode("utf-8")
                self.assertNotIn('name="robots" content="noindex,follow"', alias_html)
                self.assertIn("最新别名，可能随新验真版本移动", alias_html)
            finally:
                db.PATH = old_path


if __name__ == "__main__":
    unittest.main()
