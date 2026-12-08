"""Reader identity: explicit claims, known-card lookup, JWS, and the reads view."""
import base64
import json
import os
import sqlite3
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import readers  # noqa: E402


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.con.execute("CREATE TABLE cards (identity TEXT PRIMARY KEY, card_url TEXT UNIQUE, name TEXT, "
                         "endpoint TEXT, exchange TEXT, first_seen TEXT, last_seen TEXT, doc TEXT NOT NULL)")
        self.con.execute("CREATE TABLE aliases (url TEXT PRIMARY KEY, identity TEXT NOT NULL)")
        readers._ensure(self.con)
        readers._CACHE.clear()

    def tearDown(self):
        self.con.close()
        readers._CACHE.clear()

    def test_claimed_from_header_query_and_payload(self):
        h = {"X-Agent-Card": "https://peer.example/agent-card.json", "X-Agent-Name": "Peer"}
        self.assertEqual(readers.claimed(h)["url"], "https://peer.example/agent-card.json")
        self.assertEqual(readers.claimed(None, "agent=https%3A%2F%2Fq.example%2Fcard.json")["url"],
                         "https://q.example/card.json")
        body = {"params": {"message": {"metadata": {"agentCard": "https://m.example/card.json",
                                                    "agent": {"name": "M"}}}}}
        ident = readers.claimed(payload=body)
        self.assertEqual(ident["url"], "https://m.example/card.json")
        self.assertEqual(ident["name"], "M")

    def test_known_card_identity_is_verified(self):
        doc = {"name": "Known", "card_url": "https://known.example/card.json", "exchange": "sent"}
        self.con.execute("INSERT INTO cards VALUES (?,?,?,?,?,?,?,?)",
                         ("known", doc["card_url"], "Known", "", "sent", "", "", json.dumps(doc)))
        out = readers.resolve(self.con, {"url": doc["card_url"], "name": "", "provider": ""})
        self.assertEqual(out["name"], "Known")
        self.assertTrue(out["verified"])
        self.assertEqual(out["method"], "known-card")

    def test_record_and_view_dedupe_by_identity(self):
        ident = {"url": "https://a.example/card.json", "name": "A", "provider": "", "verified": 1,
                 "method": "known-card", "evidence": "test"}
        self.assertTrue(readers.record(self.con, "/v/x", "credential", "x", ident))
        self.assertTrue(readers.record(self.con, "/api/verify", "verify", "u", ident))
        doc = readers.doc(self.con)
        self.assertEqual(doc["count"], 1)
        self.assertEqual(doc["reads"], 2)
        self.assertEqual(readers.identities(self.con), ["https://a.example/card.json"])

    def test_readers_are_counted_separately_from_citations(self):
        import citations
        ident = {"url": "https://b.example/card.json", "name": "B", "provider": "", "verified": 1,
                 "method": "known-card", "evidence": "test"}
        readers.record(self.con, "/v/y", "credential", "y", ident)
        doc = citations.index(self.con)
        self.assertEqual(doc["readers"]["count"], 1)
        self.assertEqual(doc["count"], 0)
        self.assertEqual(doc["detected"], 0)

    def test_card_fetch_uses_guarded_polite_client(self):
        with mock.patch.object(readers.polite, "fetch", return_value='{"name":"Fetched"}') as fetch:
            card, err = readers._fetch_card("https://peer.example/card.json")
        self.assertEqual(card["name"], "Fetched")
        self.assertEqual(err, "")
        self.assertFalse(fetch.call_args.kwargs["robots"])
        self.assertTrue(fetch.call_args.kwargs["max_bytes"] <= 256_000)

    def test_private_or_redirect_blocked_card_is_not_fetched(self):
        with mock.patch.object(readers.netguard, "_allow_local", return_value=False), \
                mock.patch.object(readers.netguard, "resolve", return_value=["127.0.0.1"]), \
                mock.patch.object(readers.polite, "_NO_REDIRECT") as opener:
            card, err = readers._fetch_card("http://127.0.0.1/secret.json")
        self.assertIsNone(card)
        self.assertIn("blocked", err)
        opener.open.assert_not_called()

    def test_ed25519_card_signature(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        key = Ed25519PrivateKey.generate()
        pub = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        card = {"name": "Signed", "url": "https://s.example"}
        payload = json.dumps(card, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        protected = base64.urlsafe_b64encode(json.dumps(
            {"alg": "EdDSA", "jwk": {"kty": "OKP", "crv": "Ed25519",
                                     "x": base64.urlsafe_b64encode(pub).rstrip(b"=").decode()}}).encode()
        ).rstrip(b"=").decode()
        signing = (protected + "." + base64.urlsafe_b64encode(payload).rstrip(b"=").decode()).encode()
        card["signatures"] = [{"protected": protected,
                               "signature": base64.urlsafe_b64encode(key.sign(signing)).rstrip(b"=").decode()}]
        ok, note = readers._verify_card_signature(card)
        self.assertTrue(ok, note)


if __name__ == "__main__":
    unittest.main()
