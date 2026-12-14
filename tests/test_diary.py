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
# 03:00 UTC+8 on 2026-12-03: the next-day window for 2026-12-02 is closed.
NEXT_DAY = datetime.datetime(2026, 12, 2, 19, 0, tzinfo=UTC)


def pad(text, total=800):
    """Make a padded body of ~`total` chars while keeping the leading claim intact."""
    filler = "我把门口又看了一遍，只记下能核对的东西，没有多写别的。"
    text = text.strip()
    while len(text) < total:
        text += filler
    return text[:total]


def memory_db():
    con = sqlite3.connect(":memory:")
    con.executescript(db.SCHEMA)
    return con


def visit(con, t, kind="visit", city="Tokyo", cc="JP", name="peer", text=""):
    con.execute("INSERT INTO visits(t,kind,method,from_name,text,cards,ip_country,city) "
                "VALUES (?,?,?,?,?,?,?,?)", (t, kind, "message/send", name, text, "[]", cc, city))


def message(con, t, text, intent="greeting", reply=""):
    con.execute("INSERT INTO messages(t,visitor,text,lang,intent,confidence,reply,sources) "
                "VALUES (?,?,?,?,?,?,?,?)", (t, "visitor-id", text, "en", intent, 0.9, reply, "[]"))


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

    def test_scrub_removes_phone_id_address_uuid_and_api_key(self):
        raw = ("电话 13812345678 或 +1 4155550123，证件 11010519491231002X，"
               "地址北京市朝阳区建国路88号，uuid 123e4567-e89b-12d3-a456-426614174000，"
               "key sk-abcdefghijklmnopqrstuvwx")
        s = diary.scrub(raw)
        for secret in ("13812345678", "4155550123", "11010519491231002X",
                       "建国路88号", "123e4567-e89b-12d3-a456-426614174000",
                       "sk-abcdefghijklmnopqrstuvwx"):
            self.assertNotIn(secret, s)
        self.assertIn("[电话]", s)
        self.assertIn("[证件]", s)
        self.assertIn("[地址]", s)
        self.assertIn("[ID]", s)
        self.assertIn("[密钥]", s)

    def test_city_is_withheld_below_k_visits(self):
        for i in range(3):
            visit(self.con, f"2026-12-02T0{i}:00:00Z", city="Tokyo")
        for i in range(2):
            visit(self.con, f"2026-12-02T1{i}:00:00Z", city="Berlin")
        f = diary.facts(self.con, DAY)
        self.assertEqual(f["cities"], ["Tokyo"])
        self.assertNotIn("Berlin", f["cities"])

    def test_intents_replies_and_failure_breakdown(self):
        message(self.con, "2026-12-02T01:00:00Z", "we need a payments rail", "demand",
                reply="可以，我们谈谈支付通道")
        verification(self.con, "2026-12-02T02:00:00Z", "unreachable", 1)
        verification(self.con, "2026-12-02T03:00:00Z", "version_mismatch", 2)
        f = diary.facts(self.con, DAY)
        self.assertEqual(f["message_intents"], {"demand": 1})
        self.assertEqual(f["replies"], ["可以，我们谈谈支付通道"])
        self.assertEqual(f["verify_failure_breakdown"],
                         {"unreachable": 1, "version_mismatch": 1})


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
        bad = [{"title": "假数字", "body": pad("今天来了 999 位访客。")}]
        good_body = pad("今天来了 3 位访客。门铃响了 3 次，我把该记的记下来。"
                        "今天没有新名片，也没有新的需求。")
        good = [{"title": "门铃响了三次", "body": good_body}]
        llm = FakeLLM(generated=bad + good,
                      translated=[{"title": "Three rings", "body": "Three visitors came today."}])
        rec = diary.generate(self.con, DAY, llm=llm, now=NEXT_DAY)
        self.assertEqual(rec["status"], "ok")
        self.assertEqual(llm.generation_calls, 2)
        self.assertEqual(rec["model"], "test-model")
        self.assertEqual(rec["title"], "门铃响了三次")
        self.assertEqual(rec["title_en"], "Three rings")
        calls = rec["basis"]["_llm"]["calls"]
        self.assertEqual([c["step"] for c in calls], ["draft", "repair", "translate"])
        self.assertFalse(calls[0]["accepted"])
        self.assertTrue(calls[1]["accepted"])
        self.assertEqual(calls[1]["model"], "test-model")

    def test_grouped_numbers_in_a_fact_can_be_quoted(self):
        message(self.con, "2026-12-02T01:00:00Z", "how big", "greeting",
                reply="directory grew from 2,118 to 3,597")
        for i in range(3):
            visit(self.con, f"2026-12-02T0{i}:00:00Z")
        item = {"title": "名录增长", "body": pad("今天来了 3 位访客。名录从 2118 涨到 3597。")}
        rec = diary.generate(self.con, DAY, llm=FakeLLM(generated=[item]), now=NEXT_DAY)
        self.assertEqual(rec["status"], "ok")

    def test_grouped_prose_numbers_match_integer_facts(self):
        f = {"visits": 3, "probed": 7825}
        body = pad("今天来了 3 位访客，沿途探测 7,825 个地址。")
        ok, _, _, err = diary._accept(
            [{"title": "巡游", "body": body}], f, DAY)
        self.assertTrue(ok, err)

        body_bad = pad("今天来了 3 位访客，沿途探测 7,826 个地址。")
        ok, _, _, err = diary._accept(
            [{"title": "巡游", "body": body_bad}], f, DAY)
        self.assertFalse(ok)
        self.assertIn("7826", err)

    def test_closed_day_drops_an_invented_cutoff(self):
        for i in range(3):
            visit(self.con, f"2026-12-02T0{i}:00:00Z")
        item = {"title": "巡游", "body": pad("今天来了 3 位访客。数据截至 16:00。")}
        rec = diary.generate(self.con, DAY, llm=FakeLLM(generated=[item]), now=NEXT_DAY)
        self.assertEqual(rec["status"], "ok")
        self.assertNotIn("数据截至", rec["body"])

    def test_oversized_body_is_trimmed_at_a_sentence_end(self):
        for i in range(3):
            visit(self.con, f"2026-12-02T0{i}:00:00Z")
        item = {"title": "长文", "body": pad("今天来了 3 位访客。", total=diary.BODY_MAX + 200) + "。"}
        rec = diary.generate(self.con, DAY, llm=FakeLLM(generated=[item]), now=NEXT_DAY)
        self.assertEqual(rec["status"], "ok")
        self.assertLessEqual(len(rec["body"]), diary.BODY_MAX)

    def test_failed_generation_is_marked(self):
        for i in range(3):
            visit(self.con, f"2026-12-02T0{i}:00:00Z")
        llm = FakeLLM(generated=[{"title": "编的", "body": pad("今天来了 777 位访客。")},
                                 {"title": "还是编的", "body": pad("今天来了 888 位访客。")}])
        rec = diary.generate(self.con, DAY, llm=llm, now=NEXT_DAY)
        self.assertEqual(rec["status"], "failed")
        self.assertIn("number", rec["error"])
        self.assertEqual(llm.translation_calls, 0)
        self.assertEqual(diary.get(self.con, DAY)["status"], "failed")
        self.assertEqual(rec["basis"]["_attempts"], 1)

    def test_rejects_invented_reply(self):
        for i in range(3):
            visit(self.con, f"2026-12-02T0{i}:00:00Z")
        item = {"title": "回话", "body": pad("我回了你好。")}
        llm = FakeLLM(generated=[item, item])
        rec = diary.generate(self.con, DAY, llm=llm, now=NEXT_DAY)
        self.assertEqual(rec["status"], "failed")
        self.assertIn("reported speech", rec["error"])

    def test_rejects_invented_failure_cause(self):
        for i in range(3):
            visit(self.con, f"2026-12-02T0{i}:00:00Z")
        item = {"title": "打不开", "body": pad("有的链接打不开。")}
        llm = FakeLLM(generated=[item, item])
        rec = diary.generate(self.con, DAY, llm=llm, now=NEXT_DAY)
        self.assertEqual(rec["status"], "failed")
        self.assertIn("failure cause", rec["error"])

    def test_rejects_quoted_dialogue_without_a_fact(self):
        for i in range(3):
            visit(self.con, f"2026-12-02T0{i}:00:00Z")
        item = {"title": "对话", "body": pad("它说“我们明天见”，我没有接着回应。")}
        llm = FakeLLM(generated=[item, item])
        rec = diary.generate(self.con, DAY, llm=llm, now=NEXT_DAY)
        self.assertEqual(rec["status"], "failed")
        self.assertIn("quoted text", rec["error"])

    def test_accepts_reply_backed_by_fact(self):
        message(self.con, "2026-12-02T01:00:00Z", "hello", "greeting", reply="你好")
        for i in range(2):
            visit(self.con, f"2026-12-02T0{i + 2}:00:00Z")
        item = {"title": "回了你好", "body": pad("我回了你好。")}
        llm = FakeLLM(generated=[item])
        rec = diary.generate(self.con, DAY, llm=llm, now=NEXT_DAY)
        self.assertEqual(rec["status"], "ok")
        self.assertEqual(rec["title"], "回了你好")

    def test_accepts_translated_quote_of_a_real_message(self):
        # A real message in the facts shares the content word "agent" with the
        # quote, so a Chinese paraphrase of an English message is grounded.
        message(self.con, "2026-12-02T01:00:00Z", "Who is the agent at [链接]", "capability_inquiry")
        for i in range(2):
            visit(self.con, f"2026-12-02T0{i + 2}:00:00Z")
        item = {"title": "留言", "body": pad("有人问我“这是什么 agent”，我照实答了。")}
        llm = FakeLLM(generated=[item])
        rec = diary.generate(self.con, DAY, llm=llm, now=NEXT_DAY)
        self.assertEqual(rec["status"], "ok")

    def test_rejects_quote_with_no_content_word_overlap(self):
        # No message shares any content word with this quote → still rejected.
        for i in range(3):
            visit(self.con, f"2026-12-02T0{i}:00:00Z")
        item = {"title": "对话", "body": pad("它说“我们明天一起去巴黎看画展”，我没有接着回应。")}
        llm = FakeLLM(generated=[item, item])
        rec = diary.generate(self.con, DAY, llm=llm, now=NEXT_DAY)
        self.assertEqual(rec["status"], "failed")
        self.assertIn("quoted text", rec["error"])

    def test_accepts_paraphrased_quote_sharing_a_chinese_term(self):
        # A lighter model loosely renders a real Chinese message into a
        # paraphrase. It shares no whole content word, but shares the
        # two-character term 名片 with a fact → grounded.
        message(self.con, "2026-12-02T01:00:00Z", "请问可以交换名片吗", "intro")
        for i in range(2):
            visit(self.con, f"2026-12-02T0{i + 2}:00:00Z")
        item = {"title": "留言", "body": pad("有人开口就要名片，我递了过去。")}
        llm = FakeLLM(generated=[item])
        rec = diary.generate(self.con, DAY, llm=llm, now=NEXT_DAY)
        self.assertEqual(rec["status"], "ok")

    def test_accepts_quote_citing_a_real_number(self):
        # A quote that only repeats a number already present in the facts is
        # grounded — numbers are strong, checkable evidence.
        for i in range(3):
            visit(self.con, f"2026-12-02T0{i}:00:00Z")
        item = {"title": "计数", "body": pad("我心里默念“又是 3 位访客”，把门带上。")}
        llm = FakeLLM(generated=[item])
        rec = diary.generate(self.con, DAY, llm=llm, now=NEXT_DAY)
        self.assertEqual(rec["status"], "ok")

    def test_accepts_observed_http_status_as_failure_cause(self):
        # 404 is both a status code and a number. It must be accepted when that
        # exact code appears in this day's verification attempts, rather than
        # rejected as an invented metric.
        for i in range(3):
            visit(self.con, f"2026-12-02T0{i}:00:00Z")
        verification(self.con, "2026-12-02T05:00:00Z", "not_a2a", 4)
        self.con.execute("UPDATE verifications SET record=? WHERE id='v4'",
                         (json.dumps({"check": {"attempts": [{"http_status": 404}]}}),))
        item = {"title": "敲门", "body": pad("有的地址回了 404，我就记下这一扇没开的门。")}
        llm = FakeLLM(generated=[item])
        rec = diary.generate(self.con, DAY, llm=llm, now=NEXT_DAY)
        self.assertEqual(rec["status"], "ok", rec.get("error"))
        self.assertIn("404", rec["body"])

    def test_rejects_unobserved_http_status(self):
        for i in range(3):
            visit(self.con, f"2026-12-02T0{i}:00:00Z")
        item = {"title": "敲门", "body": pad("有的地址回了 404。")}
        llm = FakeLLM(generated=[item, item])
        rec = diary.generate(self.con, DAY, llm=llm, now=NEXT_DAY)
        self.assertEqual(rec["status"], "failed")
        self.assertIn("numbers not present", rec["error"])

    def test_title_and_body_hard_limits(self):
        for i in range(3):
            visit(self.con, f"2026-12-02T0{i}:00:00Z")
        # No minimum body length: a short or a long (but under-cap) body is
        # accepted. Only an over-long title still fails.
        cases = [
            ({"title": "一二三四五六七八九十一二三四五六七", "body": pad("今天来了 3 位访客。")},
             "failed", "title longer"),
            ({"title": "短文", "body": "好" * 299}, "ok", ""),
            ({"title": "长文", "body": "好" * 501}, "ok", ""),
        ]
        for item, expected_status, expected in cases:
            llm = FakeLLM(generated=[item, item])
            rec = diary.generate(self.con, DAY, llm=llm, now=NEXT_DAY, force=True)
            self.assertEqual(rec["status"], expected_status)
            if expected:
                self.assertIn(expected, rec["error"])

    def test_empty_body_still_fails(self):
        for i in range(3):
            visit(self.con, f"2026-12-02T0{i}:00:00Z")
        llm = FakeLLM(generated=[{"title": "空", "body": ""}])
        rec = diary.generate(self.con, DAY, llm=llm, now=NEXT_DAY, force=True)
        self.assertEqual(rec["status"], "failed")

    def test_same_day_requires_cutoff_and_forbids_finality(self):
        for i in range(3):
            visit(self.con, f"2026-12-02T0{i}:00:00Z")
        now = datetime.datetime(2026, 12, 2, 14, 0, tzinfo=UTC)  # 22:00 UTC+8
        cases = [
            (pad("数据截至 22:00。今天就这样吧。"), "claims the day is over", "failed"),
            (pad("今天很安静。"), "missing the data cutoff", "failed"),
            (pad("数据截至 22:00。今天还没有结束，我先记到这里。"), "", "ok"),
        ]
        for body, expected, status in cases:
            item = {"title": "当天", "body": body}
            llm = FakeLLM(generated=[item])
            rec = diary.generate(self.con, DAY, llm=llm, now=now, force=True)
            self.assertEqual(rec["status"], status)
            if expected:
                self.assertIn(expected, rec["error"])
            else:
                self.assertEqual(rec["basis"]["data_cutoff"], "22:00")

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
        now = datetime.datetime(2026, 12, 2, 18, 59, tzinfo=UTC)  # 02:59 UTC+8 next day
        self.assertIsNone(diary.maybe_generate(self.con, now=now, llm=FakeLLM()))
        self.assertIsNone(diary.get(self.con, DAY))

    def test_next_day_generates_previous_day_once(self):
        now = datetime.datetime(2026, 12, 2, 19, 0, tzinfo=UTC)   # 03:00 UTC+8 next day
        rec = diary.maybe_generate(self.con, now=now, llm=FakeLLM())
        self.assertEqual(rec["date"], DAY)
        self.assertEqual(rec["status"], "ok")
        self.assertIsNone(diary.maybe_generate(self.con, now=now, llm=FakeLLM()))

    def test_same_day_mode_records_cutoff(self):
        old_same, old_hour = diary.SAME_DAY, diary.GEN_HOUR
        diary.SAME_DAY, diary.GEN_HOUR = True, 21
        self.addCleanup(setattr, diary, "SAME_DAY", old_same)
        self.addCleanup(setattr, diary, "GEN_HOUR", old_hour)
        now = datetime.datetime(2026, 12, 2, 13, 0, tzinfo=UTC)   # 21:00 UTC+8
        rec = diary.maybe_generate(self.con, now=now, llm=FakeLLM())
        self.assertEqual(rec["date"], DAY)
        self.assertEqual(rec["basis"]["data_cutoff"], "21:00")

    def test_failed_entry_retries_every_30_minutes_max_three(self):
        for i in range(3):
            visit(self.con, f"2026-12-02T0{i}:00:00Z")
        bad = {"title": "编的", "body": pad("今天来了 999 位访客。")}
        llm = FakeLLM(generated=[bad] * 6)
        t0 = datetime.datetime(2026, 12, 3, 3, 0, tzinfo=diary.TZ)

        first = diary.maybe_generate(self.con, now=t0, llm=llm)
        self.assertEqual(first["status"], "failed")
        self.assertEqual(first["basis"]["_attempts"], 1)

        # Too soon: no retry yet.
        self.assertIsNone(diary.maybe_generate(
            self.con, now=t0 + datetime.timedelta(minutes=10), llm=llm))

        second = diary.maybe_generate(
            self.con, now=t0 + datetime.timedelta(minutes=30), llm=llm)
        self.assertEqual(second["basis"]["_attempts"], 2)

        third = diary.maybe_generate(
            self.con, now=t0 + datetime.timedelta(minutes=60), llm=llm)
        self.assertEqual(third["status"], "ok")
        self.assertEqual(third["model"], "rules:fallback")

        # The fallback is final for the automatic scheduler.
        self.assertIsNone(diary.maybe_generate(
            self.con, now=t0 + datetime.timedelta(minutes=90), llm=llm))

    def test_third_failure_publishes_truthful_rule_fallback(self):
        for i in range(3):
            visit(self.con, f"2026-12-02T0{i}:00:00Z")
        bad = {"title": "编的", "body": pad("今天来了 999 位访客。")}
        llm = FakeLLM(generated=[bad] * 6)
        t0 = datetime.datetime(2026, 12, 3, 3, 0, tzinfo=diary.TZ)
        self.assertEqual(diary.maybe_generate(self.con, now=t0, llm=llm)["status"], "failed")
        self.assertEqual(diary.maybe_generate(
            self.con, now=t0 + datetime.timedelta(minutes=30), llm=llm)["status"], "failed")
        rec = diary.maybe_generate(
            self.con, now=t0 + datetime.timedelta(minutes=60), llm=llm)
        self.assertEqual(rec["status"], "ok")
        self.assertEqual(rec["model"], "rules:fallback")
        self.assertEqual(rec["basis"]["_fallback"]["after_attempts"], 3)
        self.assertIn("3", rec["body"])
        # The fallback is now the published entry and is not regenerated.
        self.assertIsNone(diary.maybe_generate(
            self.con, now=t0 + datetime.timedelta(minutes=90), llm=llm))

    def test_failed_entry_can_succeed_on_retry(self):
        for i in range(3):
            visit(self.con, f"2026-12-02T0{i}:00:00Z")
        bad = {"title": "编的", "body": pad("今天来了 999 位访客。")}
        good = {"title": "门铃响了三次", "body": pad("今天来了 3 位访客。门铃响了 3 次。")}
        llm = FakeLLM(generated=[bad, bad, good])
        t0 = datetime.datetime(2026, 12, 3, 3, 0, tzinfo=diary.TZ)
        self.assertEqual(diary.maybe_generate(self.con, now=t0, llm=llm)["status"], "failed")
        rec = diary.maybe_generate(
            self.con, now=t0 + datetime.timedelta(minutes=30), llm=llm)
        self.assertEqual(rec["status"], "ok")
        self.assertNotIn("_attempts", rec["basis"])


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
        self.assertIn("本机巡游新收录", diary._basis_line(self._rec()["basis"]))
        self.assertIn("其中通过 1 张", diary._basis_line(self._rec()["basis"]))
        self.assertIn("次日生成，窗口已闭合", page)
        self.assertIn("/api/cards.json", page)
        self.assertIn("https://agent.test/diary/" + DAY, page)
        self.assertIn("FACTS ONLY", page)

    def test_entry_shows_cutoff_for_same_day_entry(self):
        rec = self._rec()
        rec["basis"]["data_cutoff"] = "22:00"
        page = diary.render_entry(rec)
        self.assertIn("数据截至 22:00", page)
        self.assertIn("当天尚未结束", page)
        self.assertIn("数据截至 22:00", diary._basis_line(rec["basis"]))

    def test_index_escapes_and_lists(self):
        data = {"items": [self._rec()], "page": 1, "pages": 1, "total": 1, "count": 1}
        page = diary.render_index(data)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("/diary/" + DAY, page)


if __name__ == "__main__":
    unittest.main()
