"""Hourly traffic must outlive the 8 MB log rotation, and one IP must not own
an hour of the chart."""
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


class TrafficHoursTests(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")

    def tearDown(self):
        self.con.close()

    def test_saves_and_loads_a_day(self):
        db.save_traffic_hours(self.con, "2026-12-19", {0: 5, 13: 1742})
        self.assertEqual(db.load_traffic_hours(self.con, "2026-12-19"), {0: 5, 13: 1742})

    def test_a_smaller_read_never_shrinks_a_stored_hour(self):
        """After rotation the files only hold the tail; the stored value wins."""
        db.save_traffic_hours(self.con, "2026-12-19", {0: 900, 13: 1742})
        db.save_traffic_hours(self.con, "2026-12-19", {0: 0, 13: 12})
        self.assertEqual(db.load_traffic_hours(self.con, "2026-12-19"), {0: 900, 13: 1742})

    def test_days_are_isolated(self):
        db.save_traffic_hours(self.con, "2026-12-19", {0: 5})
        db.save_traffic_hours(self.con, "2026-12-20", {0: 9})
        self.assertEqual(db.load_traffic_hours(self.con, "2026-12-19"), {0: 5})
        self.assertEqual(db.load_traffic_hours(self.con, "2026-12-20"), {0: 9})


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
