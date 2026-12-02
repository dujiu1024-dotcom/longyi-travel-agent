"""Signed control links and the five authorization states.

Run: python3 -m unittest tests.test_authorization -v
"""
import base64
import hashlib
import hmac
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

os.environ.setdefault("VERIFICATION_KEY_PATH", os.path.join(tempfile.mkdtemp(), "test_key.pem"))
os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")
os.environ.setdefault("PROBE_AUTH_SECRET", "unit-test-secret")

import authorization as authz  # noqa: E402
import capability  # noqa: E402
import db  # noqa: E402


def memory_db():
    con = sqlite3.connect(":memory:")
    con.executescript(db.SCHEMA)
    con.execute("CREATE TABLE IF NOT EXISTS probe_requests ("
                "subject_url TEXT PRIMARY KEY, status TEXT, requested_at TEXT, channel TEXT, "
                "contact TEXT, reply TEXT, note TEXT, updated_at TEXT)")
    return con


def put_card(con, url, **fields):
    doc = {"card_url": url, "name": url.split("//")[-1], "exchange": "sent",
           "first_seen": "2026-12-02T00:00:00Z", "last_seen": "2026-12-02T00:00:00Z", **fields}
    con.execute("INSERT OR REPLACE INTO cards(identity,card_url,name,endpoint,exchange,first_seen,last_seen,doc) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (url, url, doc.get("name"), doc.get("endpoint"), doc.get("exchange"),
                 doc["first_seen"], doc["last_seen"], json.dumps(doc)))
    con.commit()
    return doc


def card_doc(con, url):
    return json.loads(con.execute("SELECT doc FROM cards WHERE card_url=?", (url,)).fetchone()[0])


class TokenContractTest(unittest.TestCase):
    def _b64(self, raw):
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    def test_signature_follows_the_published_formula(self):
        payload = {"v": 1, "a": "stop", "card": "https://a.test/card.json", "domain": "a.test",
                   "exp": int(time.time()) + 60,
                   "nonce": "0123456789abcdef0123456789abcdef"}
        body = self._b64(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        sig = self._b64(hmac.new(b"unit-test-secret", body.encode("ascii"), hashlib.sha256).digest())
        token = body + "." + sig
        self.assertEqual(authz.verify(token, action="stop"), payload)

    def test_signature_over_raw_json_is_rejected(self):
        payload = {"v": 1, "a": "stop", "card": "", "domain": "a.test",
                   "exp": int(time.time()) + 60,
                   "nonce": "0123456789abcdef0123456789abcdef"}
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        body = self._b64(raw)
        wrong = self._b64(hmac.new(b"unit-test-secret", raw, hashlib.sha256).digest())
        with self.assertRaises(authz.TokenError) as e:
            authz.verify(body + "." + wrong, action="stop")
        self.assertEqual(e.exception.code, "bad_signature")

    def test_payload_has_exact_contract_fields(self):
        token = authz.mint("authorize", card="https://a.test/card.json", domain="a.test")
        payload = authz.verify(token, action="authorize")
        self.assertEqual(set(payload), {"v", "a", "card", "domain", "exp", "nonce"})
        self.assertEqual(payload["a"], "authorize")
        self.assertEqual(payload["card"], "https://a.test/card.json")
        self.assertEqual(payload["domain"], "a.test")
        self.assertGreater(payload["exp"], time.time())

    def test_tamper_and_scope_are_rejected(self):
        token = authz.mint("authorize", card="https://a.test/card.json", domain="a.test")
        with self.assertRaises(authz.TokenError):
            authz.verify(token + "x", action="authorize")
        with self.assertRaises(authz.TokenError):
            authz.verify(token, action="deny")
        with self.assertRaises(authz.TokenError):
            authz.verify(token, card="https://b.test/card.json")

    def test_expired_token_is_rejected(self):
        token = authz.mint("stop", card="", domain="a.test", ttl=-1)
        with self.assertRaises(authz.TokenError) as e:
            authz.verify(token, action="stop")
        self.assertEqual(e.exception.code, "expired")

    def test_nonce_is_one_shot(self):
        con = memory_db()
        try:
            token = authz.mint("deny", card="https://a.test/card.json", domain="a.test")
            payload = authz.verify(token, action="deny")
            self.assertTrue(db.consume_authorization_nonce(con, payload["nonce"]))
            self.assertFalse(db.consume_authorization_nonce(con, payload["nonce"]))
        finally:
            con.close()


class CardStateTest(unittest.TestCase):
    def setUp(self):
        self.con = memory_db()
        self.url = "https://a.test/card.json"
        put_card(self.con, self.url)

    def tearDown(self):
        self.con.close()

    def test_deny_stops_handshake_and_authorize_clears_it(self):
        authz.apply_card_action(self.con, "deny", self.url, actor="owner", ip="203.0.113.9",
                                user_agent="test", token="tok")
        doc = card_doc(self.con, self.url)
        self.assertEqual(doc["probe_authorization"], "denied")
        self.assertTrue(doc["terminal"])
        events = db.list_authorization_events(self.con, self.url)
        self.assertEqual(events[0]["action"], "deny")
        self.assertEqual(events[0]["actor"], "owner")
        authz.apply_card_action(self.con, "authorize", self.url, actor="owner", ip="203.0.113.9",
                                user_agent="test", token="tok2")
        doc = card_doc(self.con, self.url)
        self.assertEqual(doc["probe_authorization"], "authorized")
        self.assertFalse(doc.get("terminal"))
        self.assertEqual(len(db.list_authorization_events(self.con, self.url)), 2)

    def test_stop_domain_covers_existing_and_new_cards_then_restores(self):
        b = "https://api.a.test/card.json"
        other = "https://other.test/card.json"
        put_card(self.con, b)
        put_card(self.con, other)
        result = authz.stop_domain(self.con, "a.test", actor="owner", ip="203.0.113.9",
                                   user_agent="test", token="tok")
        self.assertEqual(result["count"], 2)
        self.assertEqual(card_doc(self.con, self.url)["probe_authorization"], "denied")
        self.assertEqual(card_doc(self.con, b)["probe_authorization"], "denied")
        self.assertEqual(card_doc(self.con, other).get("probe_authorization", ""), "")
        # A card discovered later on the stopped domain is stamped by save_cards.
        new = "https://new.a.test/card.json"
        db.save_cards(self.con, {new: {"card_url": new, "name": "new", "exchange": "pending",
                                       "first_seen": "2026-12-03T00:00:00Z",
                                       "last_seen": "2026-12-03T00:00:00Z"}},
                      lambda c: c["card_url"])
        self.con.commit()
        self.assertEqual(card_doc(self.con, new)["probe_authorization"], "denied")
        self.assertTrue(card_doc(self.con, new)["terminal"])
        authz.resume_domain(self.con, "a.test", actor="owner", ip="203.0.113.9",
                            user_agent="test", token="tok2")
        self.assertEqual(card_doc(self.con, self.url)["probe_authorization"], "not_requested")
        self.assertEqual(card_doc(self.con, b)["probe_authorization"], "not_requested")
        self.assertFalse(card_doc(self.con, self.url).get("terminal"))

    def test_public_status_endpoint_payload(self):
        out = authz.status_payload(self.con, card=self.url)
        self.assertEqual(out["card"], self.url)
        self.assertIn(out["authorization"], capability.AUTH_STATUSES)
        self.assertIn("authorization", authz.status_payload(self.con, domain="a.test"))


class PageTest(unittest.TestCase):
    def test_policy_page_is_bilingual_and_actionable(self):
        page = authz.policy_html()
        for text in ("not_requested", "requested", "authorized", "denied", "sandbox",
                     "L1", "L2", "L3", "order", "payment", "webhook", "/control"):
            self.assertIn(text, page)
        self.assertIn('class="zh"', page)
        self.assertIn('class="en"', page)
        self.assertIn('rel="icon"', page)
        self.assertIn('rel="manifest"', page)

    def test_receipt_is_english_first_and_shows_revoke(self):
        page = authz.receipt_html(
            {"action": "authorize", "subject_type": "card", "subject": "https://a.test/card.json",
             "status_before": "not_requested", "status_after": "authorized"},
            ip="203.0.113.9", actor="owner", events=[7], expires=int(time.time()) + 3600,
            revoke_url="https://agent.test/deny?token=x")
        self.assertIn('data-l="en"', page)
        self.assertIn("Authorized calls", page)
        self.assertIn("Revoke", page)
        self.assertIn("#7", page)


if __name__ == "__main__":
    unittest.main()
