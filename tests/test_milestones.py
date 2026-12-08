"""Milestone nodes: anchor day, crossing day, pending dedup, generation."""
import datetime
import json
import os
import sqlite3
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

os.environ.setdefault("VERIFICATION_KEY_PATH", os.path.join(tempfile.mkdtemp(), "test_key.pem"))
os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")

import db  # noqa: E402
import diary  # noqa: E402
import milestones  # noqa: E402

UTC = datetime.timezone.utc
sys.path.insert(0, HERE)
from test_diary import FakeLLM, card, message, visit  # noqa: E402


def memory_db():
    con = sqlite3.connect(":memory:")
    con.executescript(db.SCHEMA)
    return con


def pad(text, total=800):
    filler = "我把门口又看了一遍，只记下能核对的东西，没有多写别的。"
    text = text.strip()
    while len(text) < total:
        text += filler
    return text[:total]


class AnchorTests(unittest.TestCase):
    def setUp(self):
        self.con = memory_db()

    def tearDown(self):
        self.con.close()

    def test_anchor_is_utc8_day_of_first_event(self):
        # 14:41 UTC on the 30th is 22:41 UTC+8 on the 30th.
        card(self.con, "2026-11-30T14:41:11Z", "first-ever")
        self.assertEqual(milestones.anchor_day(self.con), "2026-11-30")

    def test_anchor_falls_back_to_verifications(self):
        self.con.execute("INSERT INTO verifications(id,subject_url,subject_name,result,level,"
                         "confidence,checked_at,record,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                         ("v0", "https://x.test/c.json", "x", "verified", "card_ok",
                          0.9, "2026-11-30T14:43:34Z", "{}", "2026-11-30T14:43:34Z"))
        self.assertEqual(milestones.anchor_day(self.con), "2026-11-30")

    def test_series_is_time_sorted(self):
        # Insert out of order; series must still be monotonic in time.
        card(self.con, "2026-12-02T16:00:00Z", "late")
        card(self.con, "2026-11-30T14:41:11Z", "early")
        s = milestones.series(self.con, "cards")
        self.assertEqual([r[0] for r in s], ["2026-11-30T14:41:11Z", "2026-12-02T16:00:00Z"])
        self.assertEqual([r[1] for r in s], [1, 2])


class CrossingTests(unittest.TestCase):
    def setUp(self):
        self.con = memory_db()

    def tearDown(self):
        self.con.close()

    def test_crossing_day_finds_first_day_threshold_met(self):
        for i in range(3):
            card(self.con, f"2026-11-30T15:0{i}:00Z", "c%d" % i)
        self.assertEqual(milestones.crossing_day(self.con, "cards", 2), "2026-11-30")
        self.assertEqual(milestones.crossing_day(self.con, "cards", 3), "2026-11-30")
        self.assertIsNone(milestones.crossing_day(self.con, "cards", 99))

    def test_unavailable_metric_never_crosses(self):
        # mutual has SQL=None
        self.assertEqual(milestones.series(self.con, "mutual"), [])
        self.assertIsNone(milestones.crossing_day(self.con, "mutual", 1))

    def test_missing_table_returns_empty(self):
        # mcp_servers table absent on a fresh db -> empty, not a crash.
        self.assertEqual(milestones.series(self.con, "mcp_servers"), [])

    def test_pending_includes_first_node(self):
        for i in range(3):
            card(self.con, f"2026-11-30T15:0{i}:00Z", "c%d" % i)
        pend = milestones.pending(self.con)
        first = [m for m in pend if m["key"] == milestones.FIRST_KEY]
        self.assertTrue(first)
        self.assertEqual(first[0]["day"], "2026-11-30")
        self.assertTrue(first[0]["is_first"])


class FiredTests(unittest.TestCase):
    def setUp(self):
        self.con = memory_db()
        self.con.execute("INSERT INTO diary(date,title,body,basis,status) VALUES(?,?,?,?,?)",
                         ("2026-11-30", "t", "b", "{}", "ok"))

    def tearDown(self):
        self.con.close()

    def test_fired_roundtrip(self):
        self.assertEqual(milestones.fired(self.con, "2026-11-30"), set())
        # insert a milestone row -> fired sees the node key
        self.con.execute(
            "INSERT INTO diary_milestones(date,node_key,title,body,basis,status) VALUES(?,?,?,?,?,?)",
            ("2026-11-30", milestones.FIRST_KEY, "t", "b", "{}", "ok"))
        self.assertEqual(milestones.fired(self.con, "2026-11-30"), {milestones.FIRST_KEY})
        # idempotent
        self.assertEqual(milestones.fired(self.con, "2026-11-30"), {milestones.FIRST_KEY})

    def test_fired_empty_on_no_row(self):
        self.assertEqual(milestones.fired(self.con, "2026-12-01"), set())


class GenerateTests(unittest.TestCase):
    def setUp(self):
        self.con = memory_db()
        for i in range(3):
            card(self.con, f"2026-11-30T15:0{i}:00Z", "c%d" % i)
        visit(self.con, "2026-11-30T16:00:00Z", city="London", cc="GB")

    def tearDown(self):
        self.con.close()

    def test_milestone_entry_lands_on_crossing_day(self):
        node = {"key": milestones.FIRST_KEY, "group": "起点", "label": "刚接触这个世界",
                "threshold": 1, "day": "2026-11-30", "value": 3, "is_first": True}
        body = pad("我在公网上晃，名片夹头一回攒到了 3 张，落脚过 London。")
        llm = FakeLLM(generated=[[{"title": "头一回有名片", "body": body}]],
                      translated=[{"title": "First cards", "body": "First cards today."}])
        rec = diary.generate_milestone(self.con, node, llm=llm)
        self.assertEqual(rec["status"], "ok")
        self.assertEqual(rec["date"], "2026-11-30")
        self.assertEqual(rec["title"], "头一回有名片")
        self.assertEqual(rec["basis"]["milestone"]["key"], milestones.FIRST_KEY)
        self.assertEqual(milestones.fired(self.con, "2026-11-30"), {milestones.FIRST_KEY})

    def test_milestone_threshold_is_whitelisted(self):
        # The snapshot value 3 and threshold 1 may be quoted without rejection.
        node = {"key": milestones.FIRST_KEY, "group": "起点", "label": "刚接触这个世界",
                "threshold": 1, "day": "2026-11-30", "value": 3, "is_first": True}
        body = pad("名片夹攒到 3 张，这是越过 1 这条线的头一回，落脚过 London。")
        llm = FakeLLM(generated=[[{"title": "越线", "body": body}]],
                      translated=[{"title": "Crossing", "body": "Crossed."}])
        rec = diary.generate_milestone(self.con, node, llm=llm)
        self.assertEqual(rec["status"], "ok")
        self.assertIn("3", rec["body"])

    def test_milestone_rejects_invented_numbers(self):
        node = {"key": milestones.FIRST_KEY, "group": "起点", "label": "刚接触这个世界",
                "threshold": 1, "day": "2026-11-30", "value": 3, "is_first": True}
        bad_body = pad("名片夹攒到 3 张，路上还有 999 个端点在等我。")
        good_body = pad("名片夹攒到 3 张，落脚过 London，这是头一回越线。")
        llm = FakeLLM(generated=[[{"title": "假", "body": bad_body}],
                                 [{"title": "真", "body": good_body}]],
                      translated=[{"title": "x", "body": "x."}])
        rec = diary.generate_milestone(self.con, node, llm=llm)
        self.assertEqual(rec["status"], "ok")
        self.assertEqual(rec["title"], "真")
        self.assertEqual(llm.generation_calls, 2)

    def test_maybe_milestone_writes_pending(self):
        llm = FakeLLM(translated=[{"title": "x", "body": "x."}])
        llm.generated = [[{"title": "越线", "body": pad("名片夹攒到 3 张，落脚过 London。")}]]
        rec = diary.maybe_milestone(self.con, llm=llm)
        self.assertIsNotNone(rec)
        self.assertEqual(rec["status"], "ok")
        # fired now -> second run is a no-op
        again = diary.maybe_milestone(self.con, llm=llm)
        # remaining pending nodes have no data source -> returns None
        self.assertIsNone(again)

    def test_list_entries_merges_log_and_milestones(self):
        # A day that has both a street log and a milestone shows both in the
        # merged list, each linking to its own permalink.
        self.con.execute("INSERT INTO diary(date,title,body,basis,status) VALUES(?,?,?,?,?)",
                         ("2026-12-02", "街溜子", pad("今天我在济南敲门。"), "{}", "ok"))
        self.con.execute("INSERT INTO diary_milestones(date,node_key,title,body,basis,status) "
                         "VALUES(?,?,?,?,?,?)",
                         ("2026-12-02", "probed", "跨线", pad("探测破两万。"),
                          json.dumps({"milestone": {"key": "probed", "label": "探测端点",
                                                    "threshold": 20000, "value": 37004}}), "ok"))
        data = diary.list_entries(self.con)
        urls = [it["url"] for it in data["items"]]
        self.assertIn("/diary/2026-12-02", urls)          # street log
        self.assertIn("/diary/milestone/2026-12-02/probed", urls)  # milestone
        self.assertEqual(data["total"], 2)
        # street log leads, milestone follows on the same day
        self.assertEqual(urls[0], "/diary/2026-12-02")
        self.assertEqual(urls[1], "/diary/milestone/2026-12-02/probed")

    def test_failed_row_stays_pending_for_retry(self):
        # A failed milestone row must NOT count as fired: the node stays
        # pending so the worker can retry it. The model returns a bare string
        # (never a one-item array), so every attempt fails validation.
        node = {"key": milestones.FIRST_KEY, "group": "起点", "label": "刚接触这个世界",
                "threshold": 1, "day": "2026-11-30", "value": 3, "is_first": True}

        class BadLLM:
            def __call__(self, prompt, n=1, meta=None):
                if "Translate this Chinese diary entry" in prompt:
                    return [{"title": "x", "body": "x."}]
                return "not a one-item array"

        rec = diary.generate_milestone(self.con, node, llm=BadLLM())
        self.assertEqual(rec["status"], "failed")
        self.assertEqual(milestones.fired(self.con, "2026-11-30"), set())
        pend = milestones.pending(self.con)
        self.assertIn(milestones.FIRST_KEY, {m["key"] for m in pend})

    def test_third_failed_milestone_uses_truthful_rule_fallback(self):
        node = {"key": milestones.FIRST_KEY, "group": "起点", "label": "刚接触这个世界",
                "threshold": 1, "day": "2026-11-30", "value": 3, "is_first": True}

        class BadLLM:
            def __call__(self, prompt, n=1, meta=None):
                if "Translate this Chinese diary entry" in prompt:
                    return [{"title": "x", "body": "x."}]
                return "not a one-item array"

        llm = BadLLM()
        now = datetime.datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
        rec = diary.generate_milestone(self.con, node, llm=llm, now=now)
        self.assertEqual(rec["status"], "failed")
        self.assertEqual(rec["basis"]["_attempts"], 1)
        for minutes in (30, 60):
            rec = diary.maybe_milestone(
                self.con, llm=llm, now=now + datetime.timedelta(minutes=minutes))
        self.assertEqual(rec["status"], "ok")
        self.assertEqual(rec["model"], "rules:fallback")
        self.assertIn("3", rec["body"])
        self.assertEqual(rec["basis"]["milestone"]["threshold"], 1)
        self.assertIn(milestones.FIRST_KEY, milestones.fired(self.con, "2026-11-30"))

    def test_milestone_is_independent_of_the_narrative_diary(self):
        # The crossing day already has a curated narrative entry. The milestone
        # still gets its OWN row in a separate table; the narrative is untouched.
        keep_title = "在济南的雾里敲门"
        keep_body = pad("今天我在济南的雾里挨个敲门，落脚过 London。")
        self.con.execute("INSERT INTO diary(date,title,body,basis,status) VALUES(?,?,?,?,?)",
                         ("2026-11-30", keep_title, keep_body, "{}", "ok"))
        ms_title = "越线"
        ms_body = pad("名片夹攒到 3 张，落脚过 London。")
        llm = FakeLLM(generated=[[{"title": ms_title, "body": ms_body}]],
                      translated=[{"title": "x", "body": "x."}])
        rec = diary.maybe_milestone(self.con, llm=llm)
        # narrative diary unchanged
        row = self.con.execute("SELECT title,body FROM diary WHERE date='2026-11-30'").fetchone()
        self.assertEqual(row[0], keep_title)
        self.assertEqual(row[1], keep_body)
        # milestone written to its own table, its own permalink
        self.assertEqual(rec["status"], "ok")
        self.assertEqual(rec["title"], ms_title)
        stored = diary.get_milestone(self.con, "2026-11-30", milestones.FIRST_KEY)
        self.assertEqual(stored["url"], "/diary/milestone/2026-11-30/first")
        self.assertEqual(milestones.fired(self.con, "2026-11-30"), {milestones.FIRST_KEY})
        # idempotent: second run writes nothing new
        llm.generated = []
        self.assertIsNone(diary.maybe_milestone(self.con, llm=llm))


if __name__ == "__main__":
    unittest.main()
