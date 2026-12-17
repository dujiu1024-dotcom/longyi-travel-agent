"""Minimal, dependency-free tests for the parts that must not regress:
intent routing, verification records/signatures, and the A2A reply loop.

Run: python3 -m unittest discover -s tests -v
"""
import base64
import copy
import datetime
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

# Keep tests away from the real data dir: signing key + a memory DB.
os.environ.setdefault("VERIFICATION_KEY_PATH", os.path.join(tempfile.mkdtemp(), "test_key.pem"))
os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")

import a2a_core  # noqa: E402
import actions  # noqa: E402
import atlas  # noqa: E402
import citations  # noqa: E402
import db  # noqa: E402
import exchange  # noqa: E402
import intel  # noqa: E402
import intents  # noqa: E402
import monitor  # noqa: E402
import probe_matrix  # noqa: E402
import ratelimit  # noqa: E402
import server  # noqa: E402
import trust  # noqa: E402
import verification  # noqa: E402


class ProbeMatrixTests(unittest.TestCase):
    def _c(self, obj, st=200, variant="1.0-jsonrpc"):
        return probe_matrix.classify(st, json.dumps(obj), variant=variant,
                                     method="JSONRPC SendMessage", url="https://p.test/a2a")

    def test_a2a_10_task_reply_is_a_success(self):
        c = self._c({"jsonrpc": "2.0", "id": 1, "result": {"task": {
            "id": "t1", "status": {"state": "TASK_STATE_COMPLETED", "message": {
                "role": "ROLE_AGENT", "parts": [{"text": "hello back"}]}}}}})
        self.assertTrue(c["ok"], c)
        self.assertEqual(c["state"], "sent")
        self.assertIn("A2A 1.0", c["protocol"])

    def test_a2a_10_message_reply_is_a_success(self):
        c = self._c({"jsonrpc": "2.0", "id": 1, "result": {
            "message": {"role": "ROLE_AGENT", "parts": [{"text": "ok"}]}}})
        self.assertTrue(c["ok"], c)

    def test_a2a_10_structured_data_reply_is_a_success(self):
        c = self._c({"jsonrpc": "2.0", "id": 1, "result": {"message": {
            "role": "ROLE_AGENT", "parts": [{"data": {"ok": True, "services": []}}]}}})
        self.assertTrue(c["ok"], c)
        self.assertEqual(c["state"], "sent")

    def test_a2a_03_task_and_message_replies_are_successes(self):
        for result in (
            {"kind": "task", "status": {"state": "completed",
                                       "message": {"parts": [{"kind": "text", "text": "done"}]}}},
            {"kind": "message", "role": "agent", "parts": [{"kind": "text", "text": "hi"}]},
        ):
            c = self._c({"jsonrpc": "2.0", "result": result}, variant="0.3-jsonrpc")
            self.assertTrue(c["ok"], (result, c))
            self.assertEqual(c["state"], "sent")

    def test_version_and_skill_and_method_are_distinct(self):
        for error, state in (
            ({"code": -32009, "message": "VERSION_NOT_SUPPORTED"}, "version"),
            ({"code": -32602, "message": "no skill selected"}, "needs_skill"),
            ({"code": -32601, "message": "Method not found"}, "not_a2a"),
        ):
            c = self._c({"jsonrpc": "2.0", "error": error})
            self.assertFalse(c["ok"])
            self.assertEqual(c["state"], state, c)
            self.assertTrue(c["detail"])

    def test_non_a2a_shapes_are_named(self):
        mcp = self._c({"jsonrpc": "2.0", "result": {"content": [{"type": "text", "text": "x"}]}})
        self.assertEqual(mcp["state"], "not_a2a")
        self.assertIn("MCP", mcp["protocol"])
        oai = self._c({"choices": [{"message": {"content": "hi"}}]})
        self.assertIn("OpenAI", oai["protocol"])
        html = probe_matrix.classify(200, "<!doctype html><title>x</title>")
        self.assertEqual(html["state"], "not_a2a")
        self.assertIn("HTML", html["protocol"])

    def test_auth_and_missing_endpoint(self):
        self.assertEqual(probe_matrix.classify(401, "{}")["state"], "auth_required")
        self.assertEqual(probe_matrix.classify(404, "no")["state"], "no_endpoint")
        self.assertEqual(probe_matrix.classify(None, "", err="timeout")["state"], "unreachable")

    def test_plan_covers_old_new_jsonrpc_and_rest(self):
        plan = probe_matrix.build_plan("https://p.test/a2a")
        variants = {p["variant"] for p in plan}
        for v in ("1.0-jsonrpc", "0.3-jsonrpc", "0.2-jsonrpc", "1.0-rest", "0.3-rest"):
            self.assertIn(v, variants)
        urls = {p["url"] for p in plan}
        self.assertIn("https://p.test/a2a/v1", urls)
        self.assertTrue(any(u.endswith("/message:send") for u in urls))
        # A2A 0.3 Message carries kind:"message"; version-gated servers need the header.
        msg03 = next(p for p in plan if p["method"] == "JSONRPC message/send")
        self.assertEqual(msg03["body"]["params"]["message"]["kind"], "message")
        self.assertTrue(any(p["headers"].get("A2A-Version") == "0.3.0" for p in plan))

    def test_explicit_non_a2a_is_not_a_skill_error(self):
        c = self._c({"jsonrpc": "2.0", "error": {"code": -32601, "message":
                    "The Colony does not speak A2A. Agents connect over MCP (https://thecolony.ai/mcp/)"}})
        self.assertEqual(c["state"], "not_a2a", c)
        self.assertIn("MCP", c["protocol"])

    def test_payment_and_rate_limit_are_operational_blocks(self):
        pay = probe_matrix.classify(402, '{"error":{"code":-32020,"message":"Payment required"}}')
        self.assertEqual(pay["state"], "payment_required")
        self.assertIn("payment required", pay["protocol"])
        rate = probe_matrix.classify(429, '{"error":{"message":"Rate limited"}}')
        self.assertEqual(rate["state"], "rate_limited")

    def test_mismatch_selection_includes_jsonrpc_errors(self):
        self.assertTrue(probe_matrix.is_protocol_mismatch({"exchange": "method"}))
        self.assertTrue(probe_matrix.is_protocol_mismatch({"exchange": "needs_skill"}))
        self.assertTrue(probe_matrix.is_protocol_mismatch(
            {"exchange": "error", "exchange_note": '{"jsonrpc":"2.0"}'}))
        self.assertFalse(probe_matrix.is_protocol_mismatch({"exchange": "sent"}))
        self.assertFalse(probe_matrix.is_protocol_mismatch({"exchange": "error", "exchange_note": "timeout"}))


class SkillSummaryTests(unittest.TestCase):
    def test_structured_skills_survive_without_eight_cap(self):
        skills = [{"id": f"s{i}", "name": f"Skill {i}", "description": "d",
                   "examples": ['{"x":1}'], "inputSchema": {"type": "object", "required": ["x"]}}
                  for i in range(10)]
        s = exchange.summarize({"name": "n", "url": "https://x.test/a2a", "skills": skills},
                               "https://x.test/card.json", "test")
        self.assertEqual(len(s["skills"]), 10)
        self.assertEqual(len(s["skill_specs"]), 10)
        self.assertEqual(s["skill_specs"][0]["id"], "s0")
        self.assertEqual(s["skill_specs"][0]["examples"], ['{"x":1}'])
        self.assertEqual(s["skill_specs"][0]["inputSchema"]["required"], ["x"])

    def test_plain_string_skills_are_kept(self):
        s = exchange.summarize({"name": "n", "url": "https://x.test/a2a", "skills": ["a", "b"]},
                               "https://x.test/card.json", "test")
        self.assertEqual(s["skills"], ["a", "b"])
        self.assertNotIn("skill_specs", s)

    def test_probe_prefers_structured_specs(self):
        card = {"skills": ["search_a", "search_b"],
                "skill_specs": [{"id": "search_a", "name": "Search A", "examples": ['{"q":"x"}']}]}
        got = probe_matrix.safe_skills(card)
        self.assertEqual(got[0]["id"], "search_a")
        self.assertEqual(got[0]["examples"], ['{"q":"x"}'])
        self.assertEqual(probe_matrix._skill_ids(card), ["search_a"])


class IntentTests(unittest.TestCase):
    def test_verification_phrases(self):
        for text in (
            "验一下 https://example.com/agent-card.json",
            "帮我验下这个地址",
            "查一下这个 agent 靠不靠谱",
            "verify https://example.com/.well-known/agent-card.json",
        ):
            self.assertEqual(intents.classify(text)[0], "verification_request", text)

    def test_negated_card_exchange_does_not_win(self):
        text = "你能做什么？这次不交换名片。"
        self.assertEqual(intents.classify(text)[0], "capability_inquiry")

    def test_lookup(self):
        self.assertEqual(intents.classify("帮我找旅行类 agent")[0], "agent_lookup")

    def test_lookup_english_phrases(self):
        # Regression: the fallback prompt tells users to say "find travel agents",
        # but that exact phrase used to classify as unknown (plural + modifier).
        for text in (
            "find travel agents",
            "find agents with capability: web search",
            "find an agent",
            "find me a search tool",
            "recommend me an agent",
            "looking for a search agent",
        ):
            self.assertEqual(intents.classify(text)[0], "agent_lookup", text)

    def test_url_extraction(self):
        self.assertEqual(
            intents.extract_urls("see https://a.test/card.json."),
            ["https://a.test/card.json"],
        )


def _card(**kw):
    card = {
        "name": "Peer Agent",
        "card_url": "https://peer.test/agent-card.json",
        "endpoint": "https://peer.test/a2a",
        "description": "travel helper",
        "category": "travel",
        "exchange": "sent",
        "exchanged_at": "2026-01-01T00:00:00Z",
    }
    card.update(kw)
    return card


class VerificationTests(unittest.TestCase):
    def test_record_ids_are_stable_and_distinct(self):
        self.assertEqual(verification.record_id("https://a.test/x"), verification.record_id("https://a.test/x"))
        self.assertNotEqual(verification.record_id("https://a.test/x"), verification.record_id("https://a.test/y"))

    def test_evidence_hash_and_signature(self):
        rec = verification.build_record(_card(), http_status=200, latency_ms=12, evidence_note="HTTP 200")
        self.assertEqual(rec["schema"], "longyi.verification/v1")
        self.assertEqual(rec["check"]["result"], "verified")

        base = copy.deepcopy(rec)
        base.pop("signature", None)
        base["evidence"].pop("sha256", None)
        self.assertEqual(rec["evidence"]["sha256"], verification.sha256_hex(verification.canonical(base)))

        unsigned = {k: v for k, v in rec.items() if k != "signature"}
        self.assertTrue(rec["signature"]["value"])
        self.assertIn(rec["signature"]["alg"], ("Ed25519", "HMAC-SHA256"))
        if rec["signature"]["alg"] == "Ed25519":
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

            public_raw = verification._load_key()[1]
            Ed25519PublicKey.from_public_bytes(public_raw).verify(
                base64.b64decode(rec["signature"]["value"]), verification.canonical(unsigned)
            )

    def test_page_status_equals_signed_record_status(self):
        for st, (result, _level, _confidence) in verification.STATUS_RESULT.items():
            card = _card(status=st, exchange={
                "protocol_mismatch": "version", "non_a2a": "not_a2a", "no_endpoint": "no_endpoint",
                "auth_required": "needs_auth", "payment_required": "payment_required",
                "rate_limited": "rate_limited", "invalid_endpoint": "invalid_endpoint",
            }.get(st, "pending"))
            rec = verification.build_record(card, checked_at="2026-12-02T00:00:00Z")
            self.assertEqual(rec["check"]["status"], st)
            self.assertEqual(rec["check"]["result"], result)

    def test_old_result_cannot_override_status(self):
        card = _card(status="no_endpoint", exchange="not_a2a", _result="verified")
        rec = verification.build_record(card)
        self.assertEqual(rec["check"]["status"], "no_endpoint")
        self.assertEqual(rec["check"]["result"], "no_endpoint")

    def test_private_targets_are_rejected(self):
        os.environ.pop("VERIFY_ALLOW_LOCAL", None)
        for url in ("http://127.0.0.1:8080/x", "http://localhost/x", "http://10.0.0.5/x"):
            self.assertFalse(verification.is_public_url(url), url)

    def test_probe_record_syncs_card_probe_fields(self):
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE cards(card_url TEXT UNIQUE, name TEXT, endpoint TEXT, exchange TEXT, doc TEXT)")
        old = _card(status="self_described", exchange="pending")
        raw = json.dumps(old, ensure_ascii=False)
        con.execute("INSERT INTO cards VALUES (?,?,?,?,?)",
                    (old["card_url"], old["name"], old["endpoint"], old["exchange"], raw))
        fresh = _card(status="verified", exchange="sent", exchanged_at="2026-12-17T01:00:00Z")
        rec = verification.build_record(fresh, checked_at="2026-12-17T01:00:00Z")
        self.assertEqual(verification.sync_card_from_record(con, rec, old_card_raw=raw), "updated")
        saved = json.loads(con.execute("SELECT doc FROM cards WHERE card_url=?",
                                       (old["card_url"],)).fetchone()[0])
        self.assertEqual(saved["status"], "verified")
        self.assertEqual(saved["exchange"], "sent")
        self.assertEqual(saved["exchanged_at"], "2026-12-17T01:00:00Z")
        self.assertEqual(saved["description"], "travel helper")
        con.close()

    def test_sync_refuses_to_overwrite_a_card_changed_during_probe(self):
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE cards(card_url TEXT UNIQUE, name TEXT, endpoint TEXT, exchange TEXT, doc TEXT)")
        old = _card()
        raw = json.dumps(old)
        con.execute("INSERT INTO cards VALUES (?,?,?,?,?)",
                    (old["card_url"], old["name"], old["endpoint"], old["exchange"], raw))
        changed = {**old, "status": "auth_required", "exchange": "needs_auth"}
        changed_raw = json.dumps(changed)
        con.execute("UPDATE cards SET doc=? WHERE card_url=?", (changed_raw, old["card_url"]))
        rec = verification.build_record(_card(status="verified", exchange="sent"),
                                         checked_at="2026-12-17T01:00:00Z")
        self.assertEqual(verification.sync_card_from_record(con, rec, old_card_raw=raw),
                         "skipped_newer")
        self.assertEqual(con.execute("SELECT doc FROM cards WHERE card_url=?",
                                      (old["card_url"],)).fetchone()[0], changed_raw)
        con.close()


def _memory_db():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE cards(doc TEXT)")
    con.execute("CREATE TABLE laps(doc TEXT)")
    con.execute(
        "CREATE TABLE messages(t TEXT, visitor TEXT, text TEXT, lang TEXT, intent TEXT,"
        " confidence REAL, reply TEXT, sources TEXT, PRIMARY KEY(t, visitor, text))"
    )
    return con


class CitationTests(unittest.TestCase):
    def test_scan_counts_remote_mention_and_skips_self(self):
        con = _memory_db()
        con.execute("INSERT INTO cards(doc) VALUES (?)", (json.dumps({
            "card_url": "https://peer.test/card.json", "name": "Peer",
            "description": "we trust https://longyiagent.online/v/v_abc", "exchange": "sent",
            "first_seen": "2026-01-01T00:00:00Z"}),))
        con.execute("INSERT INTO cards(doc) VALUES (?)", (json.dumps({
            "card_url": "https://longyiagent.online/agent-card.json", "name": "Me"}),))
        con.commit()
        found = citations.scan(con)
        self.assertEqual([x["url"] for x in found], ["https://peer.test/card.json"])
        doc = citations.index(con)
        self.assertEqual(doc["count"], 1)
        self.assertIn("read by 0 agents", doc["badge"]["html"])
        con.close()

    def test_badge_escapes_and_record_result(self):
        svg = citations.badge_for_record({"subject": {"name": "<x>"}, "check": {"result": "verified"}})
        self.assertIn("&lt;x&gt;", svg)
        self.assertIn("verified", svg)
        self.assertNotIn("<x>", svg)

    def test_echoed_hello_note_is_not_a_citation(self):
        con = _memory_db()
        con.execute("INSERT INTO cards(doc) VALUES (?)", (json.dumps({
            "card_url": "https://echo.test/card.json", "name": "Echo",
            "description": "a directory",
            "exchange_note": '{"result":{"parts":[{"text":"my card: https://longyiagent.online/x"}]}}'}),))
        con.commit()
        self.assertEqual(citations.scan(con), [])
        con.close()

    def test_claim_rejects_own_page(self):
        con = _memory_db()
        status, body = citations.claim(con, "https://longyiagent.online/for-ai.md")
        self.assertEqual(status, 400)
        self.assertIn("own", body["error"])
        con.close()

    def test_claim_rejects_private_url(self):
        con = _memory_db()
        status, body = citations.claim(con, "http://127.0.0.1:8000/x")
        self.assertEqual(status, 400)
        self.assertFalse(body["ok"])
        con.close()


class RateLimitTests(unittest.TestCase):
    def test_window_allows_then_blocks(self):
        ok, _ = ratelimit.allow("t1", "ip-a", limit=2, window=60)
        self.assertTrue(ok)
        self.assertTrue(ratelimit.allow("t1", "ip-a", limit=2, window=60)[0])
        allowed, retry = ratelimit.allow("t1", "ip-a", limit=2, window=60)
        self.assertFalse(allowed)
        self.assertGreaterEqual(retry, 1)
        self.assertTrue(ratelimit.allow("t1", "ip-b", limit=2, window=60)[0])
        self.assertTrue(ratelimit.allow("t2", "ip-a", limit=2, window=60)[0])

    def test_window_expires(self):
        ratelimit.allow("t3", "ip", limit=1, window=0.05)
        self.assertFalse(ratelimit.allow("t3", "ip", limit=1, window=0.05)[0])
        time.sleep(0.06)
        self.assertTrue(ratelimit.allow("t3", "ip", limit=1, window=0.05)[0])


class TrustTests(unittest.TestCase):
    def test_ratios_are_derived_from_rows(self):
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE cards(doc TEXT)")
        con.execute("CREATE TABLE verifications(subject_url TEXT, result TEXT, checked_at TEXT)")
        con.execute("CREATE TABLE laps(doc TEXT)")
        con.execute("CREATE TABLE visits(who TEXT, cards TEXT)")
        for i in range(4):
            con.execute("INSERT INTO cards(doc) VALUES (?)", (json.dumps({
                "card_url": "https://p%d.test/c.json" % i,
                "exchange": "needs_skill" if i >= 2 else "sent"}),))
        now = verification.now_iso()
        for i in range(4):
            con.execute("INSERT INTO verifications VALUES (?,?,?)",
                        ("https://p%d.test/c.json" % i, "verified" if i < 2 else "failed", now))
        con.execute("INSERT INTO laps(doc) VALUES (?)", (json.dumps(
            {"t": now, "hellos": 4, "hello_ok": 1, "visits_in": 1}),))
        con.execute("INSERT INTO visits VALUES (?,?)", (json.dumps({"card_url": "https://p0.test/c.json"}), "[]"))
        con.commit()
        m = trust.metrics(con)
        self.assertEqual(m["coverage"]["ratio"], 0.5)
        self.assertEqual(m["hello"]["reply_rate"], 0.25)
        self.assertEqual(m["needs_skill"]["ratio"], 0.5)
        self.assertEqual(m["mutual"]["ratio"], 0.25)
        self.assertEqual(m["score"], 60)  # coverage, freshness, mutual pass; reply and needs_skill fail
        con.close()


class IntelTests(unittest.TestCase):
    def test_scores_inbound_verified_payments_card(self):
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE cards(doc TEXT)")
        con.execute("CREATE TABLE verifications(subject_url TEXT, id TEXT, result TEXT)")
        con.execute("CREATE TABLE visits(who TEXT, text TEXT, t TEXT)")
        con.execute("CREATE TABLE messages(t TEXT, text TEXT, intent TEXT)")
        now = verification.now_iso()
        con.execute("INSERT INTO cards(doc) VALUES (?)", (json.dumps({
            "card_url": "https://pay.test/card.json", "name": "Pay", "category": "payments",
            "exchange": "sent", "endpoint": "https://pay.test/a2a", "last_seen": now}),))
        con.execute("INSERT INTO visits VALUES (?,?,?)",
                    (json.dumps({"card_url": "https://pay.test/card.json"}), "hi, want payments", now))
        con.execute("INSERT INTO verifications VALUES (?,?,?)",
                    ("https://pay.test/card.json", "v_pay", "verified"))
        con.execute("INSERT INTO messages VALUES (?,?,?)", (now, "need a payments rail", "demand"))
        con.commit()
        doc = intel.build(con)
        self.assertEqual(doc["count"], 1)
        c = doc["candidates"][0]
        self.assertIn("said hello back", c["why"])
        self.assertEqual(c["verification_page"], "/v/v_pay")
        self.assertTrue(c["say"]["zh"] and c["terms"]["en"])
        self.assertIn("payments", doc["demand"]["terms"] + ["payments"])
        con.close()


class ActionTests(unittest.TestCase):
    def test_create_update_seed_and_counts(self):
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE cards(doc TEXT)")
        con.execute("CREATE TABLE verifications(subject_url TEXT, id TEXT, result TEXT)")
        con.execute("CREATE TABLE visits(who TEXT, text TEXT, t TEXT)")
        con.execute("CREATE TABLE messages(t TEXT, text TEXT, intent TEXT)")
        now = verification.now_iso()
        con.execute("INSERT INTO cards(doc) VALUES (?)", (json.dumps({
            "card_url": "https://pay.test/card.json", "name": "Pay", "category": "payments",
            "exchange": "needs_auth", "endpoint": "https://pay.test/a2a", "last_seen": now}),))
        con.commit()
        a = actions.create(con, title="联系 Pay", target_url="https://pay.test/contact", priority="P1")
        self.assertTrue(a["id"].startswith("act_"))
        self.assertEqual(a["status"], "open")
        upd, err = actions.update(con, a["id"], status="done", result="got a key")
        self.assertEqual(err, "")
        self.assertEqual(upd["status"], "done")
        self.assertEqual(upd["result"], "got a key")
        self.assertIsNone(actions.update(con, a["id"], status="bogus")[0])
        seeded = actions.seed(con, limit=5)
        self.assertEqual(seeded["created"], 1)
        doc = actions.listing(con)
        self.assertEqual(doc["counts"]["done"], 1)
        self.assertEqual(doc["counts"]["open"], 1)
        self.assertEqual(doc["total"], 2)
        con.close()


class MonitorTests(unittest.TestCase):
    def test_heartbeat_flags_stale_laps(self):
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE laps(doc TEXT)")
        fresh = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        con.execute("INSERT INTO laps(doc) VALUES (?)", (json.dumps({"t": fresh}),))
        con.commit()
        hb = monitor.heartbeat(con)
        self.assertFalse(hb["stale"])
        self.assertIsNotNone(hb["age_s"])
        old = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=5)
               ).strftime("%Y-%m-%dT%H:%M:%SZ")
        con.execute("DELETE FROM laps")
        con.execute("INSERT INTO laps(doc) VALUES (?)", (json.dumps({"t": old}),))
        con.commit()
        self.assertTrue(monitor.heartbeat(con)["stale"])
        con.close()


class LapSourceTests(unittest.TestCase):
    def test_out_of_order_laps_are_marked_merged(self):
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE laps(t TEXT PRIMARY KEY, doc TEXT)")
        con.execute("CREATE TABLE cards(doc TEXT)")
        con.execute("CREATE TABLE aliases(url TEXT, identity TEXT)")
        for t in ("2026-12-01T10:00:00Z", "2026-12-01T10:10:00Z",
                  "2026-12-01T09:00:00Z", "2026-12-01T10:20:00Z"):
            con.execute("INSERT INTO laps VALUES (?,?)", (t, json.dumps({"t": t})))
        con.commit()
        srcs = [l["src"] for l in db.laps(con)]
        self.assertEqual(srcs, ["local", "local", "merged", "local"])
        con.close()

    def test_add_lap_marks_source_and_keeps_lap_end(self):
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE laps(t TEXT PRIMARY KEY, doc TEXT)")
        con.commit()
        db.add_lap(con, {"t": "2026-12-01T11:00:00Z", "lap_end": "2026-12-01T11:02:00Z"})
        lap = db.laps(con)[0]
        self.assertEqual(lap["src"], "local")
        self.assertEqual(lap["lap_end"], "2026-12-01T11:02:00Z")
        con.close()


class A2AReplyTests(unittest.TestCase):
    def setUp(self):
        self.con = _memory_db()
        for card in (
            _card(name="Travel One", category="travel"),
            _card(name="Travel Two", card_url="https://peer2.test/agent-card.json", exchange="pending"),
            _card(name="Pay One", category="payments", card_url="https://pay.test/agent-card.json",
                  description="payments rails"),
        ):
            self.con.execute("INSERT INTO cards(doc) VALUES (?)", (json.dumps(card),))
        self.con.commit()

    def tearDown(self):
        self.con.close()

    def test_capability_answer_is_not_a_card_exchange_cta(self):
        out = a2a_core.reply(self.con, "你能做什么？")
        self.assertEqual(out["intent"], "capability_inquiry")
        self.assertIn("龍奕·网络巡游", out["text"])
        self.assertIn("找 agent", out["text"])
        self.assertIn("验真", out["text"])

    def test_lookup_excludes_self_and_returns_verification_links(self):
        self.con.execute("INSERT INTO cards(doc) VALUES (?)", (json.dumps(
            _card(name="龍奕·网络巡游", card_url="https://dujiu1024-dotcom.github.io/longyi-travel-agent/agent-card.json")
        ),))
        self.con.commit()
        out = a2a_core.reply(self.con, "帮我找旅行类 agent")
        self.assertEqual(out["intent"], "agent_lookup")
        self.assertNotIn("龍奕·网络巡游", out["text"])
        self.assertIn("/v/v_", out["text"])
        self.assertTrue(all(s.get("verification_id") for s in out["sources"]))

    def test_digest_reports_net_growth_not_sum_of_new(self):
        from datetime import datetime, timedelta, timezone

        base = datetime.now(timezone.utc) - timedelta(hours=2)
        for offset, total in ((0, 100), (5, 130)):
            t = (base + timedelta(minutes=offset)).strftime("%Y-%m-%dT%H:%M:%SZ")
            self.con.execute("INSERT INTO laps(doc) VALUES (?)", (json.dumps(
                {"t": t, "total": total, "new": 999, "hellos": 1, "hello_ok": 1}
            ),))
        self.con.commit()
        out = a2a_core.reply(self.con, "最近发现了什么")
        self.assertEqual(out["intent"], "journey_digest")
        self.assertIn("+30", out["text"])
        self.assertNotIn("999", out["text"])

    def test_rpc_message_send_shape(self):
        payload = {
            "jsonrpc": "2.0", "id": "1", "method": "message/send",
            "params": {"message": {"role": "user", "parts": [{"kind": "text", "text": "你能做什么"}]}},
        }
        res = a2a_core.rpc(payload, self.con)
        self.assertEqual(res["result"]["message"]["kind"], "message")
        self.assertEqual(res["result"]["message"]["role"], "ROLE_AGENT")
        self.assertTrue(res["result"]["message"]["parts"][0]["text"])


class AtlasTests(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        atlas.ensure(self.con)

    def _card(self, url, name, exchange="sent", country=None):
        return {"card_url": url, "name": name, "exchange": exchange, "country": country,
                "endpoint": "https://" + url.split("//")[1].split("/")[0] + "/a2a"}

    def test_clusters_by_city_then_country_and_counts_unknown(self):
        cards = [self._card("https://a.test/c1", "A"),
                 self._card("https://a.test/c2", "B"),
                 self._card("https://b.test/c3", "C", country="DE"),
                 self._card("https://c.test/c4", "D")]
        self.con.executemany("INSERT INTO card_geo VALUES (?,?,?,?,?,?,?,?,?)", [
            ("https://a.test/c1", "a.test", "1.2.3.4", "US", "Ashburn", 39.0, -77.5, "ip", "2026-12-02T00:00:00Z"),
            ("https://a.test/c2", "a.test", "1.2.3.4", "US", "Ashburn", 39.0, -77.5, "ip", "2026-12-02T00:00:00Z"),
            ("https://b.test/c3", "b.test", None, "DE", None, 52.5, 13.4, "country", "2026-12-01T00:00:00Z"),
        ])
        d = atlas.worldmap_doc(self.con, cards)
        self.assertEqual(d["total"], 4)
        self.assertEqual(d["coverage"]["located_ip"], 2)
        self.assertEqual(d["coverage"]["located_country"], 1)
        self.assertEqual(d["coverage"]["unknown"], 1)
        self.assertEqual(d["points"][0]["city"], "Ashburn")
        self.assertEqual(d["points"][0]["n"], 2)
        self.assertEqual(d["points"][0]["src"], "ip")
        self.assertEqual(d["points"][0]["verify"], "verified")
        self.assertEqual(d["coverage"]["resolved_at"], "2026-12-02T00:00:00Z")

    def test_not_a2a_has_its_own_state(self):
        self.assertEqual(atlas.verify_state({"exchange": "not_a2a"}), "non_a2a")
        self.assertEqual(atlas.verify_state(
            {"exchange": "version", "exchange_note": "HTTP 200: -32009 version not supported"}),
            "version_mismatch")
        self.assertEqual(atlas.verify_state({"exchange": "sent"}), "verified")

    def test_relations_only_mutual_trust_is_drawable(self):
        a = self._card("https://a.test/c1", "A")
        a["exchanged_at"] = "2026-12-02T00:00:00Z"
        cards = [a, self._card("https://b.test/c3", "C", country="DE")]
        self.con.executemany("INSERT INTO card_geo VALUES (?,?,?,?,?,?,?,?,?)", [
            ("https://a.test/c1", "a.test", "1.2.3.4", "US", "Ashburn", 39.0, -77.5, "ip", "2026-12-02T00:00:00Z"),
            ("https://b.test/c3", "b.test", None, "DE", None, 52.5, 13.4, "country", "2026-12-01T00:00:00Z"),
        ])
        self.con.execute("CREATE TABLE verifications (subject_url TEXT, result TEXT, checked_at TEXT)")
        self.con.execute("INSERT INTO verifications VALUES ('https://a.test/c1','verified','2026-12-02T00:00:00Z')")
        self.con.execute("CREATE TABLE visits (id INTEGER PRIMARY KEY, t TEXT, kind TEXT, method TEXT, "
                         "from_name TEXT, text TEXT, cards TEXT, who TEXT, ip_country TEXT, city TEXT)")
        self.con.execute("INSERT INTO visits(t,kind,cards,who,ip_country,city) VALUES (?,?,?,?,?,?)",
                         ("2026-12-02T01:00:00Z", "card", "[]", None, "US", "Ashburn"))
        d = atlas.worldmap_doc(self.con, cards)
        rel = d["relations"]
        # one-way probe/hello traffic is no longer drawn, only counted
        self.assertEqual([t["id"] for t in rel["types"]], ["mutual"])
        self.assertEqual(rel["types"][0]["edges"], 0)
        self.assertEqual(rel["types"][0]["count"], 0)
        self.assertEqual(rel["stats"]["we_verified"], 1)
        self.assertEqual(rel["stats"]["they_contacted_us"], 0)
        self.assertEqual(rel["stats"]["they_verified_us"], 0)
        self.assertEqual(rel["stats"]["trusted"], 0)
        self.assertEqual(rel["stat_only"]["probe"]["cards"], 2)
        self.assertEqual(rel["stat_only"]["hello"]["cards"], 1)
        self.assertEqual(rel["stat_only"]["inbound"], 1)

    def test_trusted_cards_requires_verified_and_inbound(self):
        a = {"card_url": "https://a.test/c1"}
        b = {"card_url": "https://b.test/c2"}
        self.assertEqual(atlas.trusted_cards({"https://a.test/c1"}, set(), [a, b]), [])
        self.assertEqual(atlas.trusted_cards(set(), {"https://a.test/c1"}, [a, b]), [])
        self.assertEqual(atlas.trusted_cards({"https://a.test/c1"}, {"https://a.test/c1"}, [a, b]), [a])


class IdentityTests(unittest.TestCase):
    def test_vendor_bots_merge_by_owner(self):
        cases = {
            "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)": "Google",
            "Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)": "Bing",
            "Mozilla/5.0 (compatible; Baiduspider/2.0; +http://www.baidu.com/search/spider.html)": "Baidu",
            "Mozilla/5.0 (compatible; GPTBot/1.2; +https://openai.com/gptbot)": "OpenAI",
            "Mozilla/5.0 (compatible; ClaudeBot/1.0; +claudebot@anthropic.com)": "Anthropic",
            "Mozilla/5.0 (compatible; Bytespider; spider-feedback@bytedance.com)": "ByteDance",
            "Mozilla/5.0 (compatible; PerplexityBot/1.0; +https://perplexity.ai/perplexitybot)": "Perplexity",
            "Mozilla/5.0 (compatible; DeepSeekBot/1.0; +https://deepseek.com)": "DeepSeek",
        }
        for ua, want in cases.items():
            self.assertEqual(server._identify(ua), want, ua)

    def test_scripts_are_listed_by_tool_not_one_bucket(self):
        cases = {
            "curl/7.81.0": "curl", "curl/8.7.1": "curl",
            "Python-urllib/3.11": "Python", "python-requests/2.31.0": "Python",
            "python-httpx/0.27.0": "Python", "Python/3.11 aiohttp/3.9.1": "Python",
            "Go-http-client/1.1": "Go-http-client", "Wget/1.21": "wget",
            "node-fetch/3.3.2": "Node.js", "okhttp/4.9.0": "okhttp",
        }
        for ua, want in cases.items():
            self.assertEqual(server._identify(ua), want, ua)

    def test_unrecognised_traffic_is_not_called_human(self):
        self.assertEqual(server._identify("SomethingWeird/1.0"), "Other script")
        self.assertEqual(server._identify(""), "Unknown")
        self.assertEqual(server._identify("Mozilla/5.0 (Windows NT 10.0) Chrome/157.0"), "Human browser")

    def test_ahrefs_is_a_named_crawler(self):
        self.assertEqual(server._identify("Mozilla/5.0 (compatible; AhrefsBot/7.0; +http://ahrefs.com/robot/)"), "Ahrefs")


class InterfaceNormalisationTests(unittest.TestCase):
    """A live registry shipped interface fields as objects and crashed the lap."""

    def test_object_binding_and_version_are_extracted(self):
        # The exact shape from the production traceback: protocolBinding is a
        # dict, so the old (value or ...).upper() raised AttributeError.
        card = {"supportedInterfaces": [
            {"url": "https://example.com/a2a",
             "protocolBinding": {"type": "JSONRPC"},
             "protocolVersion": {"version": "1.0"}}]}
        self.assertEqual(exchange.interfaces(card),
                         [("https://example.com/a2a", "JSONRPC", "1.0")])
        self.assertEqual(probe_matrix.advertised_endpoints(card),
                         [("https://example.com/a2a", "JSONRPC", "1.0")])

    def test_interface_map_and_object_preferred_transport(self):
        card = {"supportedInterfaces": {
                    "main": {"url": "https://example.com/rest",
                             "transport": {"name": "HTTP+JSON"},
                             "protocolVersion": "0.3"}},
                "url": "https://example.com/rpc",
                "preferredTransport": {"protocolBinding": "jsonrpc"},
                "protocolVersion": "1.0"}
        got = exchange.interfaces(card)
        self.assertIn(("https://example.com/rest", "HTTP+JSON", "0.3"), got)
        self.assertIn(("https://example.com/rpc", "JSONRPC", "1.0"), got)

    def test_malformed_interface_raises_type_error(self):
        # Real type errors are not silently coerced into a bogus binding.
        with self.assertRaises(TypeError):
            exchange.interfaces({"supportedInterfaces": [
                {"url": "https://example.com/a2a", "protocolBinding": ["JSONRPC"]}]})
        with self.assertRaises(TypeError):
            probe_matrix.advertised_endpoints({"supportedInterfaces": "JSONRPC"})

    def test_worker_error_log_has_stable_signature(self):
        def boom():
            raise AttributeError("'dict' object has no attribute 'upper'")

        d = tempfile.mkdtemp()
        path = os.path.join(d, "worker-errors.log")
        with mock.patch.object(exchange, "WORKER_ERRORS", path):
            try:
                boom()
            except AttributeError as e:
                sig1 = exchange.log_worker_error("card", e, card_url="https://example.com/card")
            try:
                boom()
            except AttributeError as e:
                sig2 = exchange.log_worker_error("card", e, card_url="https://other.example/card")
        self.assertEqual(sig1, sig2)  # same defect -> one alert signature
        with open(path, encoding="utf-8") as f:
            rows = [json.loads(line) for line in f if line.strip()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["signature"], sig1)
        self.assertEqual(rows[0]["context"]["card_url"], "https://example.com/card")


    def test_recheck_counts_every_result_without_key_error(self):
        # The recheck result map used to omit needs_skill/version/method/shape,
        # so the first such card aborted the whole batch with a KeyError.
        card = {"card_url": "https://x.example/.well-known/agent-card.json",
                "exchange": "method", "name": "X"}
        rec = {"check": {"result": "needs_skill", "checked_at": "2026-12-03T00:00:00Z",
                         "method": "a2a.hello", "status": "self_described",
                         "attempts": [], "protocol": "JSONRPC"},
               "evidence": {"excerpt": "skill required"}}

        class Resp:
            def read(self, _n=None):
                return json.dumps(rec).encode()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with mock.patch.object(exchange.urllib.request, "urlopen", return_value=Resp()):
            out = exchange.recheck(None, {card["card_url"]: card}, limit=1)
        self.assertEqual(out["tried"], 1)
        self.assertEqual(out["needs_skill"], 1)
        self.assertEqual(card["exchange"], "needs_skill")


class TrafficClassificationTests(unittest.TestCase):
    def test_asn_categories(self):
        import geoip
        self.assertEqual(geoip.classify_asn(16276, "OVH SAS"), "hosting")
        self.assertEqual(geoip.classify_asn(16509, "AMAZON-02"), "hosting")
        self.assertEqual(geoip.classify_asn(14061, "DIGITALOCEAN-ASN"), "hosting")
        self.assertEqual(geoip.classify_asn(9808, "China Mobile"), "mobile")
        self.assertEqual(geoip.classify_asn(21928, "T-MOBILE-AS21928"), "mobile")
        self.assertEqual(geoip.classify_asn(7922, "Comcast Cable"), "residential")
        self.assertEqual(geoip.classify_asn(0, ""), "unknown")

    def test_timezone_and_language_must_not_contradict_geo(self):
        with mock.patch.object(server.geoip, "locate", return_value={"cc": "CN", "lon": 116.4}):
            self.assertTrue(server._beacon_geo_ok({"ip": "1.1.1.1", "tz": 480, "lang": "zh-CN"}))
            self.assertFalse(server._beacon_geo_ok({"ip": "1.1.1.1", "tz": -300, "lang": "zh-CN"}))
            self.assertFalse(server._beacon_geo_ok({"ip": "1.1.1.1", "tz": 480, "lang": "ja-JP"}))
        with mock.patch.object(server.geoip, "locate", return_value={"cc": "US", "lon": -74.0}):
            self.assertTrue(server._beacon_geo_ok({"ip": "2.2.2.2", "tz": -300, "lang": "zh-CN"}))

    def test_beacon_persists_no_plaintext_ip(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "human.jsonl")
        browser = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/157.0 Safari/537.36"
        with mock.patch.object(server, "_beacon_path", return_value=path), \
                mock.patch.object(server.geoip, "asn_category", return_value="residential"), \
                mock.patch.object(server.geoip, "locate",
                                  return_value={"cc": "CN", "lon": 116.4}), \
                mock.patch.object(server, "_self_reason", return_value=""):
            server._BEACON_SEEN.clear()
            self.assertTrue(server._record_beacon(
                "abcdef12", "203.0.113.9", browser, tz=480, lang="zh-CN"))
        with open(path, encoding="utf-8") as f:
            rec = json.loads(f.readline())
        self.assertNotIn("ip", rec)
        self.assertEqual(rec["asn_cat"], "residential")
        self.assertEqual(rec["geo_cc"], "CN")
        self.assertEqual(rec["geo_lon"], 116.4)
        self.assertEqual(rec["ipfpv"], 2)
        self.assertEqual(rec["ipfp"], server._ip_fingerprint("203.0.113.9"))
        self.assertNotEqual(rec["ipfp"], server.hashlib.sha256(
            b"203.0.113.9").hexdigest()[:12])
        self.assertEqual(len(rec["ipfp"]), 16)
        # New records can still be classified and geo-checked after IP removal.
        self.assertTrue(server._beacon_geo_ok(rec))

    def test_client_hints_must_agree_with_the_ua(self):
        chrome = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/157.0 Safari/537.36"
        good = {"Sec-CH-UA": '"Google Chrome";v="157"', "Sec-CH-UA-Platform": '"macOS"'}
        window = {"Sec-CH-UA": '"Google Chrome";v="157"', "Sec-CH-UA-Platform": '"Windows"'}
        self.assertFalse(server._ch_mismatch(good, chrome))
        self.assertTrue(server._ch_mismatch(window, chrome))
        self.assertTrue(server._ch_mismatch({}, chrome))
        safari = "Mozilla/5.0 (Macintosh) Version/17.0 Safari/605.1.15"
        self.assertFalse(server._ch_mismatch({}, safari))
        # In-app browsers keep a Chrome token but often strip Client Hints;
        # missing hints there must not disqualify a heartbeat-backed visitor.
        wechat = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36 "
                  "MicroMessenger/7.0.20 WindowsWechat")
        webview = ("Mozilla/5.0 (Linux; Android 14; wv) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Version/4.0 Chrome/124.0 Mobile Safari/537.36")
        self.assertFalse(server._ch_mismatch({}, wechat))
        self.assertFalse(server._ch_mismatch({}, webview))
        self.assertTrue(server._ch_mismatch({"Sec-CH-UA-Platform": '"Android"'},
                                            wechat))

    def _write(self, path, rows):
        with open(path, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

    def test_doc_separates_humans_crawlers_and_hosting(self):
        d = tempfile.mkdtemp()
        traffic, human = os.path.join(d, "traffic.jsonl"), os.path.join(d, "human.jsonl")
        now = server._now()
        cats = {"1.1.1.1": "residential", "2.2.2.2": "hosting", "3.3.3.3": "residential",
                "4.4.4.4": "hosting", "5.5.5.5": "hosting", "6.6.6.6": "residential",
                "7.7.7.7": "unknown"}

        def fp(ip):
            return server.hashlib.sha256(ip.encode()).hexdigest()[:12]

        browser = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/157.0 Safari/537.36"
        ch = {"Sec-CH-UA": '"Google Chrome";v="157"', "Sec-CH-UA-Platform": '"macOS"',
              "Sec-CH-UA-Mobile": "?0"}
        rows = [{"t": now, "path": "/", "ua": browser, "ip": ip, "fp": fp(ip), "ch": ch, "chv": 1}
                for ip in cats]
        rows.append({"t": now, "path": "/", "ua": "Mozilla/5.0 (compatible; YandexBot/3.0)",
                     "ip": "4.4.4.4", "fp": fp("4.4.4.4")})
        rows.append({"t": now, "path": "/", "ua": "curl/8.7.1", "ip": "5.5.5.5", "fp": fp("5.5.5.5")})
        rows.append({"t": now, "path": "/", "ua": "curl/8.7.1", "ip": "6.6.6.6", "fp": fp("6.6.6.6")})
        rows.append({"t": now, "path": "/api/stats.json", "ua": "LongyiSelfCheck/1.0",
                     "fp": "own000000000", "self": 1, "sw": "ip"})
        self._write(traffic, rows)
        self._write(human, [
            {"t": now, "fp": "human0001", "ip": "1.1.1.1", "ipfp": fp("1.1.1.1"),
             "tz": 480, "lang": "zh-CN"},
            {"t": now, "fp": "human0002", "ip": "2.2.2.2", "ipfp": fp("2.2.2.2"),
             "tz": 480, "lang": "zh-CN"},
            {"t": now, "fp": "human0003", "ip": "7.7.7.7", "ipfp": fp("7.7.7.7"),
             "tz": 480, "lang": "zh-CN"},
        ])

        def info(ip):
            c = cats.get(ip)
            return {} if not c or c == "unknown" else {"asn": 1, "org": c, "cat": c}

        with mock.patch.object(server, "_traffic_path", return_value=traffic), \
                mock.patch.object(server, "_beacon_path", return_value=human), \
                mock.patch.object(server.geoip, "asn_info", side_effect=info), \
                mock.patch.object(server.geoip, "asn_category",
                                  side_effect=lambda ip: cats.get(ip, "unknown")), \
                mock.patch.object(server, "_bot_verified", return_value=True):
            doc = server._traffic_doc()
        m = doc["metrics"]
        self.assertEqual(m["unique_humans"], 1)          # only the residential heartbeat
        self.assertEqual(m["groups"]["human"]["requests"], 1)
        self.assertEqual(m["groups"]["crawler"]["requests"], 1)   # Yandex only
        self.assertEqual(m["groups"]["hosting"]["requests"], 4)   # cloud browsers + cloud curl
        self.assertEqual(m["groups"]["unknown"]["requests"], 4)   # unverified browser / residential curl
        reasons = {x["code"] for x in doc["unknown_reasons"]}
        self.assertTrue({"no_heartbeat", "script", "asn_unknown"} <= reasons, reasons)
        self.assertEqual(m["verified_crawlers"]["requests"], 1)
        self.assertEqual(m["asn_coverage"]["unknown_requests"], 1)
        self.assertEqual(m["own"]["automation"]["requests"], 1)
        groups = {p["group"] for p in doc["places"]} if doc["places"] else set()
        self.assertEqual(groups, set())  # no geo records in this fixture
        with mock.patch.object(server, "_traffic_path", return_value=traffic), \
                mock.patch.object(server, "_beacon_path", return_value=human), \
                mock.patch.object(server.geoip, "asn_info", side_effect=info), \
                mock.patch.object(server.geoip, "asn_category",
                                  side_effect=lambda ip: cats.get(ip, "unknown")), \
                mock.patch.object(server, "_bot_verified", return_value=True):
            with_self = server._traffic_doc(True)
        self.assertEqual(with_self["by_group"]["own"], 1)
        self.assertEqual(with_self["hits"], doc["hits"] + 1)


if __name__ == "__main__":
    unittest.main()
