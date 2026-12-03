"""Unit tests for reciprocal.py (selection, read-only skills, quotas, attribution)."""
import datetime
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

os.environ.setdefault("VERIFICATION_KEY_PATH", os.path.join(tempfile.mkdtemp(), "test_key.pem"))
os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")

import db  # noqa: E402
import reciprocal  # noqa: E402


def _iso(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ReciprocalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = db.PATH
        db.PATH = os.path.join(self.tmp.name, "agent.db")
        self.con = db.connect()
        reciprocal._ensure(self.con)
        self.now = time.time()

    def tearDown(self):
        self.con.close()
        db.PATH = self.old_path
        self.tmp.cleanup()

    def add_card(self, url, *, status="verified", exchange="sent", days_ago=1,
                 skills=None, description=None, name=None, endpoint=None):
        ts = _iso(self.now - days_ago * 86400)
        doc = {
            "card_url": url, "name": name or url.split("//")[-1].split("/")[0],
            "description": description or "A public agent card",
            "endpoint": endpoint or url.rstrip("/") + "/a2a",
            "exchange": exchange, "status": status,
            "last_success_at": ts, "exchanged_at": ts,
            "skills": skills or ["Find agents"],
        }
        self.con.execute("INSERT OR REPLACE INTO cards VALUES (?,?,?,?,?,?,?,?)",
                         (url, url, doc["name"], doc["endpoint"], exchange, ts, ts,
                          json.dumps(doc)))
        self.con.commit()
        return doc

    def test_selection_skips_stopped_refused_stale_and_non_verified(self):
        self.add_card("https://good.example/card.json")
        self.add_card("https://side.example/card.json", skills=["Buy a ticket"])
        self.add_card("https://auth.example/card.json", status="auth_required")
        self.add_card("https://stale.example/card.json", days_ago=40)
        self.add_card("https://stopped.example/card.json")
        self.add_card("https://refused.example/card.json")
        self.con.execute("INSERT INTO authorization_stops(subject_type,subject,active) "
                         "VALUES ('domain','stopped.example',1)")
        self.con.execute("INSERT INTO reciprocal_refusals(card_url,domain,at,reason) "
                         "VALUES ('https://refused.example/card.json','refused.example',?, 'no')",
                         (_iso(self.now),))
        self.con.commit()

        chosen, skipped = reciprocal.select_candidates(self.con, self.now)
        self.assertEqual([c["domain"] for c in chosen], ["good.example"])
        self.assertGreaterEqual(skipped.get("stopped", 0), 1)
        self.assertGreaterEqual(skipped.get("refused", 0), 1)
        self.assertGreaterEqual(skipped.get("stale", 0), 1)
        self.assertGreaterEqual(skipped.get("no_readonly_directory_skill", 0), 1)

    def test_only_read_only_directory_skills_are_picked(self):
        card = {"skills": [
            {"id": "hire", "name": "Hire an agent", "description": "pay to hire"},
            {"id": "search", "name": "Search directory listings",
             "description": "read-only directory search",
             "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}},
                             "required": ["query"]}},
        ]}
        skill = reciprocal.pick_skill(card)
        self.assertIsNotNone(skill)
        self.assertEqual(reciprocal.skill_id(skill), "search")
        self.assertFalse(reciprocal.pick_skill({"skills": ["Buy a ticket", "Hire an agent"]}))

    def test_domain_cooldown_and_one_card_per_domain(self):
        a = self.add_card("https://a.example/card.json")
        self.add_card("https://b.example/card.json")
        self.add_card("https://c.example/card.json")
        chosen, _ = reciprocal.select_candidates(self.con, self.now)
        self.assertEqual(len(chosen), 3)
        # A recent invite to a.example blocks both a.example cards.
        self.con.execute("INSERT INTO reciprocal_invites(id,round_id,card_url,domain,sent_at,outcome) "
                         "VALUES ('x','old',?,?,?,'sent')",
                         (a["card_url"], "a.example", _iso(self.now - 86400)))
        self.con.commit()
        chosen, skipped = reciprocal.select_candidates(self.con, self.now)
        self.assertEqual([c["domain"] for c in chosen], ["b.example", "c.example"])
        self.assertGreaterEqual(skipped.get("domain_cooldown", 0), 1)

    def test_message_is_card_specific_and_carries_both_links(self):
        card = self.add_card(
            "https://travel.example/card.json", name="Travel Desk",
            description="Finds travel agents and itineraries",
            skills=["Search directory listings"])
        skill = reciprocal.pick_skill(card)
        text_part, full = reciprocal.build_message(
            card, skill, "https://me.test/c/abc/agent-card.json",
            "https://me.test/v/v_123", "ri-1", "rv-1")
        # text_part sent to the peer is a short, directory-friendly query
        self.assertEqual(text_part, reciprocal.SHORT_QUERY)
        self.assertLessEqual(len(text_part), 20)
        # full message is what we persist and check for card specifics
        self.assertIn("Travel Desk", full)
        self.assertIn("travel agents and itineraries", full)
        self.assertIn("Search directory listings", full)
        self.assertIn("https://me.test/c/abc/agent-card.json", full)
        self.assertIn("https://me.test/v/v_123", full)
        self.assertIn("intent=reciprocal_visit", full)

    def test_skill_call_is_read_only_and_has_metadata(self):
        skill = {"id": "find", "name": "Find agents",
                 "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}},
                                 "required": ["query"]}}
        calls = reciprocal.build_invite_calls("https://x.example/a2a", skill, "hello",
                                              {"intent": reciprocal.INTENT, "invite_id": "ri-1"})
        self.assertEqual(len(calls), 2)
        msg = calls[0]["body"]["params"]["message"]
        self.assertEqual(msg["metadata"]["intent"], reciprocal.INTENT)
        data = [p for p in msg["parts"] if p.get("kind") == "data"][0]["data"]
        self.assertEqual(data["skillId"], "find")
        self.assertEqual(data["arguments"].get("query"), "travel agents that accept A2A")

    def test_attribution_only_counts_events_after_the_watermark(self):
        card = self.add_card("https://back.example/card.json")
        started = _iso(self.now - 60)
        self.con.execute(
            "INSERT INTO reciprocal_rounds(id,started_at,baseline_visit_id,baseline_read_id) "
            "VALUES ('r1',?,2,0)", (started,))
        self.con.execute(
            "INSERT INTO reciprocal_invites(id,round_id,card_url,domain,sent_at,outcome) "
            "VALUES ('i1','r1',?,?,?,'sent')",
            (card["card_url"], "back.example", _iso(self.now - 50)))
        # Two old events below the watermark must not count.
        self.con.execute("INSERT INTO visits(id,t,kind,who,cards) VALUES (1,?, 'message','{}','[]')",
                         (_iso(self.now - 100),))
        self.con.execute("INSERT INTO visits(id,t,kind,who,cards) VALUES (2,?, 'message','{}','[]')",
                         (_iso(self.now - 90),))
        # New exact visit and a new same-host read after the round started.
        self.con.execute(
            "INSERT INTO visits(id,t,kind,who,cards) VALUES (3,?, 'hello',?,'[]')",
            (_iso(self.now - 10), json.dumps({"card_url": card["card_url"]})))
        self.con.execute(
            "INSERT INTO reads(id,t,path,kind,agent_url) VALUES (1,?, '/api/cards.json','card',?)",
            (_iso(self.now - 5), "https://back.example/other-card.json"))
        self.con.commit()

        out = reciprocal.attribute_round(self.con, "r1")
        self.assertEqual(out["inbound_events"], 2)
        self.assertEqual(out["inbound_cards"], 1)
        self.assertEqual(out["by_domain"][0]["confidence"], "exact")

    def test_resume_round_keeps_watermark_and_skips_already_invited(self):
        a = self.add_card("https://a.example/card.json")
        self.add_card("https://b.example/card.json")
        self.add_card("https://c.example/card.json")
        started = _iso(self.now - 60)
        self.con.execute(
            "INSERT INTO reciprocal_rounds(id,started_at,baseline_visit_id,baseline_read_id) "
            "VALUES ('r3',?,31,9)", (started,))
        self.con.execute(
            "INSERT INTO reciprocal_invites(id,round_id,card_url,domain,sent_at,outcome) "
            "VALUES ('ia','r3',?,?,?,'sent')",
            (a["card_url"], "a.example", _iso(self.now - 50)))
        self.con.commit()

        with mock.patch.object(reciprocal, "send_invite",
                               return_value=("sent", 200, "ok", [], "text")) as send:
            out = reciprocal.run_round(self.con, limit=2, round_id="r3")

        self.assertEqual(out["new_selected"], 1)
        self.assertEqual(out["selected"], 2)
        self.assertEqual(send.call_count, 1)
        urls = [r[0] for r in self.con.execute(
            "SELECT card_url FROM reciprocal_invites WHERE round_id='r3'")]
        self.assertEqual(urls.count(a["card_url"]), 1)
        self.assertEqual(len(urls), 2)
        row = self.con.execute("SELECT baseline_visit_id, baseline_read_id FROM reciprocal_rounds "
                               "WHERE id='r3'").fetchone()
        self.assertEqual(tuple(row), (31, 9))

    def test_dry_run_writes_nothing(self):
        self.add_card("https://dry.example/card.json")
        out = reciprocal.run_round(self.con, limit=5, dry_run=True)
        self.assertTrue(out["dry_run"])
        self.assertEqual(out["selected"], 1)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM reciprocal_invites").fetchone()[0], 0)
        self.assertIn("intent=reciprocal_visit", out["previews"][0]["text"])

    def test_site_domain_groups_subdomains_for_the_quota(self):
        self.assertEqual(reciprocal.site_domain("mcp.moneytools.dev"),
                         reciprocal.site_domain("pay.moneytools.dev"))
        self.assertEqual(reciprocal.site_domain("a.example.co.uk"),
                         reciprocal.site_domain("b.example.co.uk"))

    def test_inbound_refusal_is_recorded_and_stops_future_rounds(self):
        card = self.add_card("https://nope.example/card.json")
        self.con.execute(
            "INSERT INTO reciprocal_rounds(id,started_at,baseline_visit_id,baseline_read_id) "
            "VALUES ('r2',?,0,0)", (_iso(self.now - 60),))
        self.con.execute(
            "INSERT INTO reciprocal_invites(id,round_id,card_url,domain,sent_at,outcome) "
            "VALUES ('i2','r2',?,?,?,'sent')",
            (card["card_url"], "nope.example", _iso(self.now - 50)))
        self.con.execute(
            "INSERT INTO visits(id,t,kind,text,who,cards) VALUES (5,?, 'message',?,?,'[]')",
            (_iso(self.now - 5), "Please stop contacting us.",
             json.dumps({"card_url": card["card_url"]})))
        self.con.commit()
        self.assertIn("nope.example", reciprocal.attribute_round(self.con, "r2")["refused"])
        chosen, skipped = reciprocal.select_candidates(self.con, self.now)
        self.assertNotIn("nope.example", [c["domain"] for c in chosen])
        self.assertGreaterEqual(skipped.get("refused", 0), 1)

    def test_refusal_detection(self):
        self.assertTrue(reciprocal.is_refusal("Please stop contacting us."))
        self.assertTrue(reciprocal.is_refusal("不要再发消息了"))
        self.assertTrue(reciprocal.is_refusal("stop"))
        self.assertFalse(reciprocal.is_refusal("I stopped by your directory"))
        menu = ("RSS-A Agent Network: a free directory. Commands: find <text> · "
                "join <your card URL> · optout <card URL>.")
        self.assertFalse(reciprocal.is_refusal(menu))


if __name__ == "__main__":
    unittest.main()
