"""Tests for the reciprocal-discovery greeting-hook recall measurement.

hook_recall_stats() splits sent peers into a hook cohort (card stamped with
hook_at) and a pre-hook cohort, then measures how many of each have a visit row
whose who.card_url matches — i.e. the peer called back or read our personal card
copy. This makes the hook's effect measurable instead of assumed.
"""

import json
import sqlite3
import unittest

import exchange


def _seed(con, url, hook_at=""):
    doc = json.dumps({"card_url": url, "name": url, "hook_at": hook_at,
                      "exchanged_at": "2026-12-06T00:00:00Z"})
    con.execute("INSERT INTO cards VALUES (?,?,?)", (url, "sent", doc))


def _visit(con, url):
    con.execute("INSERT INTO visits VALUES (?)",
                (json.dumps({"card_url": url}),))


class HookRecallTests(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.con.execute("CREATE TABLE cards (card_url TEXT, exchange TEXT, doc TEXT)")
        self.con.execute("CREATE TABLE visits (who TEXT)")

    def test_splits_hook_and_pre_cohorts(self):
        _seed(self.con, "https://a.test/c.json", hook_at="2026-12-06T10:00:00Z")
        _seed(self.con, "https://b.test/c.json", hook_at="2026-12-06T10:00:00Z")
        _seed(self.con, "https://c.test/c.json")
        s = exchange.hook_recall_stats(self.con)
        self.assertEqual(s["hook"]["sent"], 2)
        self.assertEqual(s["pre"]["sent"], 1)

    def test_counts_responses_per_cohort(self):
        _seed(self.con, "https://a.test/c.json", hook_at="2026-12-06T10:00:00Z")
        _seed(self.con, "https://b.test/c.json", hook_at="2026-12-06T10:00:00Z")
        _seed(self.con, "https://c.test/c.json")
        _visit(self.con, "https://a.test/c.json")   # hook cohort responded
        _visit(self.con, "https://c.test/c.json")   # pre cohort responded
        s = exchange.hook_recall_stats(self.con)
        self.assertEqual(s["hook"]["responded"], 1)
        self.assertEqual(s["pre"]["responded"], 1)
        self.assertAlmostEqual(s["hook"]["response_rate"], 0.5, places=4)
        self.assertEqual(s["pre"]["response_rate"], 1.0)

    def test_ignores_visits_from_non_peers(self):
        _seed(self.con, "https://a.test/c.json", hook_at="2026-12-06T10:00:00Z")
        _visit(self.con, "https://stranger.test/c.json")  # not a sent peer
        s = exchange.hook_recall_stats(self.con)
        self.assertEqual(s["hook"]["responded"], 0)

    def test_malformed_rows_do_not_crash(self):
        self.con.execute("INSERT INTO cards VALUES (?,?,?)",
                         ("https://x.test/c.json", "sent", "{not json"))
        self.con.execute("INSERT INTO visits VALUES (?)", ("{broken",))
        s = exchange.hook_recall_stats(self.con)
        self.assertEqual(s["sent"], 0)
        self.assertEqual(s["hook"]["sent"], 0)

    def test_empty_db_returns_zeroed(self):
        s = exchange.hook_recall_stats(self.con)
        self.assertEqual(s["sent"], 0)
        self.assertEqual(s["hook"], {"sent": 0, "responded": 0, "response_rate": 0})


if __name__ == "__main__":
    unittest.main()
