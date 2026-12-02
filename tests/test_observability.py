"""Evidence collectors: task caller, visits.who, and hello reply traces."""
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import a2a_core  # noqa: E402
import db  # noqa: E402
import exchange  # noqa: E402
import readers  # noqa: E402


class ObservabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mktemp(suffix=".db")
        self.old = db.PATH
        db.PATH = self.tmp
        self.con = db.connect()

    def tearDown(self):
        self.con.close()
        db.PATH = self.old
        try:
            os.unlink(self.tmp)
        except OSError:
            pass

    def test_task_caller_and_visit_identity(self):
        ident = {"url": "https://peer.example/card.json", "name": "Peer", "provider": "",
                 "verified": 1, "method": "known-card", "evidence": "test"}
        body = {"jsonrpc": "2.0", "id": 1, "method": "message/send",
                "params": {"message": {"role": "user", "parts": [{"kind": "text", "text": "ping"}]}}}
        with mock.patch.object(readers, "resolve", return_value=ident):
            a2a_core.rpc(body, self.con, caller={"url": ident["url"], "name": "Peer"}, ip="8.8.8.8")
        task = self.con.execute("SELECT caller_url, caller_name, caller_verified FROM tasks").fetchone()
        self.assertEqual(task, (ident["url"], "Peer", 1))
        visit = self.con.execute("SELECT kind, from_name, visits_n, who FROM visits").fetchone()
        self.assertEqual(visit[:2], ("hello", "Peer"))
        self.assertEqual(int(visit[2]), 1)
        self.assertEqual(__import__("json").loads(visit[3])["card_url"], ident["url"])

    def test_hello_records_what_the_peer_replied(self):
        trace = {}
        reply = ('{"jsonrpc":"2.0","result":{"message":{"role":"agent",'
                 '"parts":[{"kind":"text","text":"hello from peer"}]}}}')
        with mock.patch.object(exchange, "interfaces",
                               return_value=[("https://peer.example/a2a", "JSONRPC", "1.0")]), \
                mock.patch.object(exchange, "post_any", return_value=(200, reply, "")):
            state, _ = exchange.hello({}, "https://peer.example/a2a",
                                       "https://peer.example/card.json", trace=trace)
        self.assertEqual(state, "sent")
        self.assertEqual(trace["count"], 1)
        self.assertEqual(trace["last"]["http"], 200)
        self.assertIn("hello from peer", trace["last"]["text"])


if __name__ == "__main__":
    unittest.main()
