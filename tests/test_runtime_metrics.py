import json
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

import runtime_metrics


class RuntimeMetricsTest(unittest.TestCase):
    def setUp(self):
        self.counters = dict(runtime_metrics._COUNTERS)

    def tearDown(self):
        with runtime_metrics._LOCK:
            runtime_metrics._COUNTERS.clear()
            runtime_metrics._COUNTERS.update(self.counters)

    def test_lock_error_is_counted_without_recording_sql(self):
        before = runtime_metrics._COUNTERS["sqlite_lock_errors_total"]
        busy_before = runtime_metrics._COUNTERS["sqlite_busy_timeouts_total"]
        runtime_metrics.observe_sqlite_error(
            sqlite3.OperationalError("database is locked"))
        self.assertEqual(runtime_metrics._COUNTERS["sqlite_lock_errors_total"], before + 1)
        self.assertEqual(runtime_metrics._COUNTERS["sqlite_busy_timeouts_total"], busy_before)
        runtime_metrics.observe_sqlite_error(
            sqlite3.OperationalError("duplicate column name: x"))
        self.assertEqual(runtime_metrics._COUNTERS["sqlite_lock_errors_total"], before + 1)

    def test_managed_connection_preserves_rows_and_counts_errors(self):
        con = runtime_metrics.connect(":memory:")
        self.addCleanup(con.close)
        con.execute("CREATE TABLE t(x INTEGER)")
        con.execute("INSERT INTO t VALUES (?)", (1,))
        self.assertEqual(con.execute("SELECT x FROM t").fetchone(), (1,))
        with self.assertRaises(sqlite3.OperationalError):
            con.execute("SELECT * FROM missing_table")
        # Missing-table is operational but not a lock error.
        self.assertEqual(runtime_metrics._COUNTERS["sqlite_lock_errors_total"], 0)

    def test_slow_statement_opt_in(self):
        with mock.patch.dict(os.environ, {"SQLITE_SLOW_STATEMENT_SECONDS": "0.0001"}):
            with mock.patch.object(runtime_metrics, "_SLOW_SECONDS", 0.0001):
                runtime_metrics.observe_statement(0.01)
                self.assertGreaterEqual(
                    runtime_metrics._COUNTERS["sqlite_slow_statements_total"], 1)

    def test_backup_status_round_trip_and_missing_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "backup-status.json")
            self.assertIsNone(runtime_metrics.backup_status(path)["last_success_at"])
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"ok": True, "last_success_at": "2026-12-15T00:00:00Z",
                           "last_push_success_at": "2026-12-15T00:01:00Z",
                           "retention_days": 0}, f)
            doc = runtime_metrics.backup_status(path)
            self.assertTrue(doc["ok"])
            self.assertEqual(doc["last_push_success_at"], "2026-12-15T00:01:00Z")
            self.assertEqual(doc["retention_days"], 0)

    def test_process_snapshot_has_rss_and_lock_definition(self):
        doc = runtime_metrics.process_snapshot()
        self.assertIsInstance(doc["pid"], int)
        self.assertGreaterEqual(doc["rss_bytes"] or 0, 0)
        self.assertIn("not successful C-level busy waits", doc["sqlite"]["definition"])


if __name__ == "__main__":
    unittest.main()
