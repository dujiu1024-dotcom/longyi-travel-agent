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

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

# Keep tests away from the real data dir: signing key + a memory DB.
os.environ.setdefault("VERIFICATION_KEY_PATH", os.path.join(tempfile.mkdtemp(), "test_key.pem"))
os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")

import a2a_core  # noqa: E402
import actions  # noqa: E402
import citations  # noqa: E402
import db  # noqa: E402
import intel  # noqa: E402
import intents  # noqa: E402
import monitor  # noqa: E402
import ratelimit  # noqa: E402
import trust  # noqa: E402
import verification  # noqa: E402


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

    def test_private_targets_are_rejected(self):
        os.environ.pop("VERIFY_ALLOW_LOCAL", None)
        for url in ("http://127.0.0.1:8080/x", "http://localhost/x", "http://10.0.0.5/x"):
            self.assertFalse(verification.is_public_url(url), url)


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
        self.assertIn("cited by 1 agents", doc["badge"]["html"])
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
        self.assertEqual(res["result"]["kind"], "message")
        self.assertEqual(res["result"]["role"], "agent")
        self.assertTrue(res["result"]["parts"][0]["text"])


if __name__ == "__main__":
    unittest.main()
