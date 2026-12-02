"""Tests for the facts-only street diary: window, privacy, fallbacks, retry."""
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

DAY = "2026-12-02"
UTC = datetime.timezone.utc


def memory_db():
    con = sqlite3.connect(":memory:")
    con.executescript(db.SCHEMA)
    return con


def visit(con, t, kind="visit", city="Tokyo", cc="JP", name="peer", text=""):
    con.execute("INSERT INTO visits(t,kind,method,from_name,text,cards,ip_country,city) "
                "VALUES (?,?,?,?,?,?,?,?)", (t, kind, "message/send", name, text, "[]", cc, city))


def message(con, t, text, intent="greeting"):
    con.execute("INSERT INTO messages(t,visitor,text,lang,intent,confidence,reply,sources) "
                "VALUES (?,?,?,?,?,?,?,?)", (t, "visitor-id", text, "en", intent, 0.9, "", "[]"))


def card(con, t, name):
    con.execute("INSERT INTO cards(identity,card_url,name,endpoint,exchange,first_seen,last_seen,doc) "
                "VALUES (?,?,?,?,?,?,?,?)", ("id-" + name, "https://" + name + ".test/card.json",
                                              name, "https://" + name + ".test/a2a", "sent", t, t, "{}"))


def verification(con, t, result="verified", n=0):
    con.execute("INSERT INTO verifications(id,subject_url,subject_name,result,level,confidence,checked_at,"
                "record,signature,signature_alg,key_id,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"v{n}", f"https://v{n}.test/card.json", "p", result, "endpoint", 0.9, t, "{}", "", "", "", t))


def lap(con, t, hellos=0, hello_ok=0, src="local"):
    con.execute("INSERT INTO laps VALUES (?,?)",
                (t, json.dumps({"t": t, "hellos": hellos, "hello_ok": hello_ok, "src": src})))


class FakeLLM:
    """One fake for both prompts; records how often each kind was called."""

    def __init__(self, generated=None, translated=None):
        self.generated = list(generated or [])
        self.translated = translated or [{"title": "A quiet day",
                                          "body": "Nobody came today. I walked one loop."}]
        self.generation_calls = 0
        self.translation_calls = 0
        self.meta = {}

    def __call__(self, prompt, n=1, meta=None):
        if "Translate this Chinese diary entry" in prompt:
            self.translation_calls += 1
            return self.translated
        self.generation_calls += 1
        if meta is not None:
            meta.update({"provider": "TEST", "model": "test-model"})
        if not self.generated:
            return [{"title": "短文", "body": "今天来了 3 位访客，认识 1 张新名片。" * 6}]
        item = self.generated.pop(0)
        return item if isinstance(item, list) else [item]


class DiaryFactsTests(unittest.TestCase):
    def setUp(self):
        self.con = memory_db()

    def tearDown(self):
        self.con.close()

    def test_window_is_utc_plus_8_day(self):
        visit(self.con, "2026-12-01T15:59:59Z")   # previous day
        visit(self.con, "2026-12-01T16:00:00Z")   # start of day
        visit(self.con, "2026-12-02T15:59:59Z")   # last second of day
        visit(self.con, "2026-12-02T16:00:00Z")   # next day
        f = diary.facts(self.con, DAY)
        self.assertEqual(f["visits"], 2)
        self.assertEqual(f["window_start"], "2026-12-01T16:00:00Z")
        self.assertEqual(f["window_end"], "2026-12-02T16:00:00Z")

    def test_counts_and_privacy(self):
        visit(self.con, "2026-12-02T01:00:00Z", kind="visit", city="Tokyo", cc="JP", name="peer-1")
        visit(self.con, "2026-12-02T02:00:00Z", kind="message", city="Berlin", cc="DE", name="peer-2")
        message(self.con, "2026-12-02T02:00:00Z",
                "hi from https://evil.example/x 1.2.3.4 a@b.com deadbeefdeadbeefdeadbeef", "greeting")
        message(self.con, "2026-12-02T03:00:00Z", "we need a payments rail", "demand")
        card(self.con, "2026-12-02T04:00:00Z", "peer-one")
        verification(self.con, "2026-12-02T05:00:00Z", "verified", 1)
        verification(self.con, "2026-12-02T06:00:00Z", "unreachable", 2)
        lap(self.con, "2026-12-02T07:00:00Z", hellos=3, hello_ok=1)

        f = diary.facts(self.con, DAY)
        self.assertEqual(f["visits"], 2)
        self.assertEqual(f["messages"], 2)
        self.assertEqual(f["demands"], 1)
        self.assertEqual(f["new_cards"], 1)
        self.assertEqual(f["verifications"], 2)
        self.assertEqual(f["verified"], 1)
        self.assertEqual(f["laps"], 1)
        self.assertEqual(f["hellos"], 3)
        self.assertEqual(f["hello_ok"], 1)

        blob = json.dumps(f, ensure_ascii=False)
        for secret in ("https://evil.example", "1.2.3.4", "a@b.com", "deadbeefdeadbeefdeadbeef", "peer-1", "visitor-id"):
            self.assertNotIn(secret, blob)
        self.assertEqual(f["message_samples"][0]["intent"], "demand")

    def test_message_snippets_are_scrubbed(self):
        message(self.con, "2026-12-02T01:00:00Z", "reach me at x@y.com or 10.0.0.1", "greeting")
        f = diary.facts(self.con, DAY)
        text = f["message_samples"][0]["text"]
        self.assertNotIn("x@y.com", text)
        self.assertNotIn("10.0.0.1", text)


class DiaryGenerateTests(unittest.TestCase):
    def setUp(self):
        self.con = memory_db()

    def tearDown(self):
        self.con.close()

    def test_quiet_day_is_rules_not_model(self):
        lap(self.con, "2026-12-02T07:00:00Z", hellos=2, hello_ok=1)
        llm = FakeLLM(translated=[{"title": "A quiet day", "body": "Nobody came. One loop."}])
        rec = diary.generate(self.con, DAY, llm=llm)
        self.assertEqual(rec["status"], "ok")
        self.assertEqual(rec["model"], "rules:quiet")
        self.assertIn("没人来", rec["body"])
        self.assertIn("巡了 1 圈", rec["body"])
        self.assertIn("敲了 2 扇门", rec["body"])
        self.assertEqual(llm.generation_calls, 0)
        self.assertEqual(rec["title_en"], "A quiet day")
        self.assertTrue(rec["generated_at"])
        self.assertEqual(rec["basis"]["mode"], "quiet")

    def test_short_day_states_real_counts(self):
        visit(self.con, "2026-12-02T01:00:00Z", kind="message")
        card(self.con, "2026-12-02T02:00:00Z", "new-face")
        llm = FakeLLM()
        rec = diary.generate(self.con, DAY, llm=llm)
        self.assertEqual(rec["model"], "rules:short")
        self.assertIn("1 位访客", rec["body"])
        self.assertIn("1 张新名片", rec["body"])
        self.assertEqual(llm.generation_calls, 0)

    def test_full_entry_retries_when_model_invents_a_number(self):
        for i in range(3):
            visit(self.con, f"2026-12-02T0{i}:00:00Z")
        bad = [{"title": "假数字", "body": "今天来了 999 位访客。" * 8}]
        good_body = ("今天来了 3 位访客，他们从不同的地方敲门。我把门口扫了一遍，"
                     "又沿着旧路线走了一圈，顺手把几张名片重新看了一遍。没有急着说话，"
                     "只是把该记的记下来。今天没有新名片，也没有人留下新的需求，"
                     "但门铃响了 3 次，这就够我写一篇了。")
        good = [{"title": "门铃响了三次", "body": good_body}]
        llm = FakeLLM(generated=bad + good,
                      translated=[{"title": "Three rings", "body": "Three visitors came today."}])
        rec = diary.generate(self.con, DAY, llm=llm)
        self.assertEqual(rec["status"], "ok")
        self.assertEqual(llm.generation_calls, 2)
        self.assertEqual(rec["model"], "test-model")
        self.assertEqual(rec["title"], "门铃响了三次")
        self.assertEqual(rec["title_en"], "Three rings")

    def test_failed_generation_is_marked(self):
        for i in range(3):
            visit(self.con, f"2026-12-02T0{i}:00:00Z")
        llm = FakeLLM(generated=[{"title": "编的", "body": "今天来了 777 位访客。" * 8},
                                 {"title": "还是编的", "body": "今天来了 888 位访客。" * 8}])
        rec = diary.generate(self.con, DAY, llm=llm)
        self.assertEqual(rec["status"], "failed")
        self.assertIn("number", rec["error"])
        self.assertEqual(llm.translation_calls, 0)
        self.assertEqual(diary.get(self.con, DAY)["status"], "failed")

    def test_force_regenerates(self):
        llm = FakeLLM()
        first = diary.generate(self.con, DAY, llm=llm)
        second = diary.generate(self.con, DAY, llm=llm, force=True)
        self.assertEqual(first["status"], "ok")
        self.assertEqual(second["status"], "ok")


class DiaryScheduleTests(unittest.TestCase):
    def setUp(self):
        self.con = memory_db()

    def tearDown(self):
        self.con.close()

    def test_before_hour_does_nothing(self):
        now = datetime.datetime(2026, 12, 2, 12, 59, tzinfo=UTC)  # 20:59 UTC+8
        self.assertIsNone(diary.maybe_generate(self.con, now=now, llm=FakeLLM()))
        self.assertIsNone(diary.get(self.con, DAY))

    def test_after_hour_generates_once(self):
        now = datetime.datetime(2026, 12, 2, 13, 0, tzinfo=UTC)   # 21:00 UTC+8
        rec = diary.maybe_generate(self.con, now=now, llm=FakeLLM())
        self.assertEqual(rec["date"], DAY)
        self.assertEqual(rec["status"], "ok")
        self.assertIsNone(diary.maybe_generate(self.con, now=now, llm=FakeLLM()))


class DiaryListTests(unittest.TestCase):
    def setUp(self):
        self.con = memory_db()
        for i, day in enumerate(("2026-12-01", "2026-12-02", "2026-12-03")):
            self.con.execute("INSERT INTO diary(date,title,body,basis,model,generated_at,status) "
                             "VALUES (?,?,?,?,?,?,?)",
                             (day, "t" + day[-2:], "body", json.dumps({"visits": i}), "m",
                              "2026-12-0%dT13:00:00Z" % (i + 1), "ok"))
        self.con.commit()

    def tearDown(self):
        self.con.close()

    def test_reverse_chronological_and_paged(self):
        d = diary.list_entries(self.con, page=1, per=2)
        self.assertEqual([x["date"] for x in d["items"]], ["2026-12-03", "2026-12-02"])
        self.assertEqual(d["pages"], 2)
        self.assertEqual(d["total"], 3)
        self.assertEqual(d["count"], 3)
        d2 = diary.list_entries(self.con, page=2, per=2)
        self.assertEqual([x["date"] for x in d2["items"]], ["2026-12-01"])

    def test_month_and_date_filter(self):
        self.assertEqual(diary.list_entries(self.con, month="2026-12")["total"], 3)
        self.assertEqual(diary.list_entries(self.con, month="2026-11")["total"], 0)
        d = diary.list_entries(self.con, date="2026-12-02")
        self.assertEqual([x["date"] for x in d["items"]], ["2026-12-02"])

    def test_invalid_filters_are_ignored(self):
        self.assertEqual(diary.list_entries(self.con, month="nope")["total"], 3)
        self.assertEqual(diary.list_entries(self.con, date="../../etc")["total"], 3)


class DiaryRenderTests(unittest.TestCase):
    def _rec(self):
        return {"date": DAY, "title": "<script>alert(1)</script>", "body": "第一段\n第二段",
                "basis": {"visits": 3, "new_cards": 1, "verifications": 2, "verified": 1,
                          "messages": 1, "demands": 0, "laps": 4, "hellos": 2, "hello_ok": 1,
                          "cities": ["Tokyo"], "countries": ["JP"], "mode": "full"},
                "model": "test-model", "generated_at": "2026-12-02T13:00:00Z", "status": "ok",
                "error": None, "title_en": "A <title>", "body_en": "One\nTwo", "translated_at": None,
                "url": "/diary/" + DAY}

    def test_entry_escapes_content_and_shows_evidence(self):
        page = diary.render_entry(self._rec())
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("当天依据", page)
        self.assertIn("条来访", diary._basis_line(self._rec()["basis"]))
        self.assertIn("https://agent.test/diary/" + DAY, page)
        self.assertIn("FACTS ONLY", page)

    def test_index_escapes_and_lists(self):
        data = {"items": [self._rec()], "page": 1, "pages": 1, "total": 1, "count": 1}
        page = diary.render_index(data)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("/diary/" + DAY, page)


if __name__ == "__main__":
    unittest.main()
