"""Hourly traffic must outlive the 8 MB log rotation, and one IP must not own
an hour of the chart."""
import datetime
import os
import sqlite3
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import db  # noqa: E402
import ratelimit  # noqa: E402

sys.path.insert(0, os.path.join(ROOT, "deploy"))
import backfill_traffic_hours as backfill  # noqa: E402


class TrafficHoursTests(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")

    def tearDown(self):
        self.con.close()

    def test_saves_and_loads_a_day(self):
        db.save_traffic_hours(self.con, "2026-12-19", {0: 5, 13: 1742})
        self.assertEqual(db.load_traffic_hours(self.con, "2026-12-19"),
                         {0: (5, False), 13: (1742, False)})

    def test_a_smaller_read_never_shrinks_a_stored_hour(self):
        """After rotation the files only hold the tail; the stored value wins."""
        db.save_traffic_hours(self.con, "2026-12-19", {0: 900, 13: 1742})
        db.save_traffic_hours(self.con, "2026-12-19", {0: 0, 13: 12})
        self.assertEqual(db.load_traffic_hours(self.con, "2026-12-19"),
                         {0: (900, False), 13: (1742, False)})

    def test_an_estimate_is_marked_and_a_real_count_clears_it(self):
        """Backfilled hours come from badge renders, not the access log."""
        db.save_traffic_hours(self.con, "2026-12-19", {3: 8573}, estimated=1)
        self.assertEqual(db.load_traffic_hours(self.con, "2026-12-19"), {3: (8573, True)})
        # A real read of the same hour that is at least as large replaces it.
        db.save_traffic_hours(self.con, "2026-12-19", {3: 9000})
        self.assertEqual(db.load_traffic_hours(self.con, "2026-12-19"), {3: (9000, False)})
        # A smaller real read must not shrink or relabel it.
        db.save_traffic_hours(self.con, "2026-12-19", {3: 10})
        self.assertEqual(db.load_traffic_hours(self.con, "2026-12-19"), {3: (9000, False)})

    def test_days_are_isolated(self):
        db.save_traffic_hours(self.con, "2026-12-19", {0: 5})
        db.save_traffic_hours(self.con, "2026-12-20", {0: 9})
        self.assertEqual(db.load_traffic_hours(self.con, "2026-12-19"), {0: (5, False)})
        self.assertEqual(db.load_traffic_hours(self.con, "2026-12-20"), {0: (9, False)})


class BackfillTests(unittest.TestCase):
    """Badge renders are the only record left once the access log rotates."""

    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.con.execute("CREATE TABLE citation_hits(day TEXT, domain TEXT, card_id TEXT, "
                         "bucket TEXT, first_ts REAL, last_ts REAL, hits INTEGER)")

    def tearDown(self):
        self.con.close()

    def _ts(self, hour, minute):
        dt = datetime.datetime(2026, 12, 19, hour, minute, tzinfo=datetime.timezone(
            datetime.timedelta(hours=8)))
        return dt.timestamp()

    def test_splits_a_row_that_spans_two_hours(self):
        self.con.execute("INSERT INTO citation_hits VALUES(?,?,?,?,?,?,?)",
                         ("2026-12-19", "x.test", "v_1", "offsite",
                          self._ts(3, 10), self._ts(3, 20), 5))
        self.con.execute("INSERT INTO citation_hits VALUES(?,?,?,?,?,?,?)",
                         ("2026-12-19", "x.test", "v_2", "offsite",
                          self._ts(3, 50), self._ts(4, 10), 2))
        self.assertEqual(backfill.hour_counts(self.con, "2026-12-19"), {3: 6, 4: 1})

    def test_before_hour_keeps_only_the_covered_part(self):
        self.con.execute("INSERT INTO citation_hits VALUES(?,?,?,?,?,?,?)",
                         ("2026-12-19", "x.test", "v_2", "offsite",
                          self._ts(3, 50), self._ts(4, 10), 2))
        self.assertEqual(backfill.hour_counts(self.con, "2026-12-19", before_hour=4), {3: 1})


class PageLimitTests(unittest.TestCase):
    def setUp(self):
        ratelimit._BUCKETS.clear()

    def tearDown(self):
        ratelimit._BUCKETS.clear()

    def test_one_ip_is_capped_at_120_a_minute(self):
        for _ in range(120):
            self.assertTrue(ratelimit.allow("page", "35.208.139.245")[0])
        ok, retry = ratelimit.allow("page", "35.208.139.245")
        self.assertFalse(ok)
        self.assertGreaterEqual(retry, 1)

    def test_the_cap_is_per_ip(self):
        for _ in range(120):
            ratelimit.allow("page", "35.208.139.245")
        self.assertFalse(ratelimit.allow("page", "35.208.139.245")[0])
        self.assertTrue(ratelimit.allow("page", "57.141.2.56")[0])


if __name__ == "__main__":
    unittest.main()
