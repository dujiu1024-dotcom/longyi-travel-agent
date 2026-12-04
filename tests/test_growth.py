"""Tests for growth fixes: ghost-card recovery, terminal pending cards, crawl budget."""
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
sys.path.insert(0, os.path.join(ROOT, "deploy"))

os.environ.setdefault("VERIFICATION_KEY_PATH", os.path.join(tempfile.mkdtemp(), "test_key.pem"))
os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")

import db  # noqa: E402
import explore  # noqa: E402
import recover_ghost_cards as recover  # noqa: E402
import sources  # noqa: E402


def memory_db():
    con = sqlite3.connect(":memory:")
    con.executescript(db.SCHEMA)
    return con


def put_card(con, card):
    con.execute("INSERT INTO cards(identity,card_url,name,endpoint,exchange,first_seen,last_seen,doc) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (card["card_url"], card["card_url"], card.get("name"), card.get("endpoint"),
                 card.get("exchange"), "2026-12-02T00:00:00Z", "2026-12-02T00:00:00Z",
                 json.dumps(card, ensure_ascii=False)))


class PendingTerminalTests(unittest.TestCase):
    def setUp(self):
        self.con = memory_db()

    def tearDown(self):
        self.con.close()

    def test_only_unusable_pending_cards_become_terminal(self):
        put_card(self.con, {"card_url": "https://a.test/card.json", "name": "empty", "exchange": "pending"})
        put_card(self.con, {"card_url": "https://b.test/card.json", "name": "relative",
                            "endpoint": "/a2a", "exchange": "pending"})
        put_card(self.con, {"card_url": "https://c.test/card.json", "name": "good",
                            "endpoint": "https://c.test/a2a", "exchange": "pending"})
        put_card(self.con, {"card_url": "https://d.test/card.json", "name": "done",
                            "endpoint": "https://d.test/a2a", "exchange": "sent"})
        self.assertEqual(db.terminalize_pending(self.con), 2)
        docs = {c["card_url"]: c for c in db.load_cards(self.con).values()}
        self.assertEqual(docs["https://a.test/card.json"]["exchange"], "no_endpoint")
        self.assertTrue(docs["https://a.test/card.json"]["terminal"])
        self.assertEqual(docs["https://b.test/card.json"]["exchange"], "no_endpoint")
        self.assertEqual(docs["https://c.test/card.json"]["exchange"], "pending")
        self.assertFalse(docs["https://c.test/card.json"].get("terminal"))
        self.assertEqual(docs["https://d.test/card.json"]["exchange"], "sent")
        self.assertEqual(db.terminalize_pending(self.con), 0)  # idempotent


class GhostRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.con = memory_db()
        self.con.execute("INSERT INTO cards(identity,card_url,name,endpoint,exchange,first_seen,last_seen,doc) "
                         "VALUES (?,?,?,?,?,?,?,?)",
                         ("https://have.test/card.json", "https://have.test/card.json", "have",
                          "https://have.test/a2a", "sent", "t", "t", "{}"))

    def tearDown(self):
        self.con.close()

    def test_replays_card_events_without_duplicates(self):
        now = time.time()
        def event(card, typ="card"):
            self.con.execute("INSERT INTO events(t,type,doc) VALUES (?,?,?)",
                             (now - 60, typ, json.dumps({"card": card})))
        event({"card_url": "https://ghost.test/.well-known/agent-card.json", "name": "Ghost",
               "endpoint": "https://ghost.test/a2a"})
        event({"card_url": "https://ghost.test/.well-known/agent-card.json", "name": "Ghost",
               "endpoint": "https://ghost.test/a2a"})  # duplicate event
        event({"card_url": "https://have.test/card.json", "name": "have"})  # already stored
        event({"card_url": "https://longyiagent.online/card.json", "name": "self"})
        event({"card_url": "https://nameless.test/card.json"})
        event({"card_url": "https://other.test/card.json", "name": "other"}, typ="hello")
        out = recover.recover(self.con, hours=1, now=now)
        self.assertEqual(out["distinct_restored"], 1)
        self.assertEqual(out["cards_before"], 1)
        self.assertEqual(out["cards_after"], 2)
        self.assertEqual(out["delta"], 1)


class CrawlBudgetTests(unittest.TestCase):
    def test_pick_pages_caps_peer_and_hosts(self):
        rows = [
            ("https://a.test/visits", 1, "peer"),
            ("https://a.test/llms.txt", 1, "peer"),
            ("https://b.test/.well-known/agent-card.json", 0, "link"),
            ("https://b.test/agents.md", 1, "link"),
            ("https://c.test/llms.txt", 1, "peer"),
            ("https://c.test/agents.md", 1, "peer"),
            ("https://c.test/.well-known/agents.json", 1, "peer"),
            ("https://d.test/llms.txt", 1, "peer"),
        ]
        picked = explore.pick_pages(rows, max_pages=10, per_host=1, peer_cap=2)
        self.assertLessEqual(len(picked), 4)
        self.assertEqual(picked[0][0], "https://b.test/.well-known/agent-card.json")
        self.assertNotIn("https://a.test/visits", [u for u, _ in picked])
        hosts = [u.split("/")[2] for u, _ in picked]
        self.assertTrue(all(hosts.count(h) <= 1 for h in set(hosts)))
        peer_urls = {"https://a.test/visits", "https://a.test/llms.txt", "https://c.test/llms.txt",
                     "https://c.test/agents.md", "https://c.test/.well-known/agents.json",
                     "https://d.test/llms.txt"}
        self.assertLessEqual(sum(1 for u, _ in picked if u in peer_urls), 2)

    def test_pick_pages_prefers_real_links_over_peer_social(self):
        rows = [
            ("https://peer.test/llms.txt", 1, "peer"),
            ("https://peer.test/agents.md", 1, "peer"),
            ("https://real.test/blog/agent-list", 1, "link"),
        ]
        picked = explore.pick_pages(rows, max_pages=2, per_host=2, peer_cap=10)
        self.assertEqual(len(picked), 2)
        self.assertEqual(picked[0][0], "https://real.test/blog/agent-list")
        self.assertTrue(picked[1][0].startswith("https://peer.test/"))

    def test_prune_removes_stale_untried_pages_only(self):
        con = memory_db()
        explore.init(con)
        now = time.time()
        old, new = now - 60 * 3600, now - 3600
        rows = [
            ("https://old.test/page", "page", old, None, None),
            ("https://new.test/page", "page", new, None, None),
            ("https://old.test/card.json", "card", old, None, None),
            ("https://old.test/gone", "page", old, old, 0),  # permanent negative cache
        ]
        for u, kind, added, tried, ok in rows:
            con.execute("INSERT INTO frontier(url,kind,source,depth,added_at,tried_at,ok) VALUES (?,?,?,?,?,?,?)",
                        (u, kind, "test", 1, added, tried, ok))
        con.execute("INSERT INTO pages(url,depth,fetched_at,yielded,directory) VALUES (?,?,?,?,?)",
                    ("https://zero.test/page", 1, now - 8 * 86400, 0, 0))
        con.execute("INSERT INTO pages(url,depth,fetched_at,yielded,directory) VALUES (?,?,?,?,?)",
                    ("https://dir.test/page", 1, now - 8 * 86400, 0, 1))
        con.execute("INSERT INTO pages(url,depth,fetched_at,yielded,directory) VALUES (?,?,?,?,?)",
                    ("https://yield.test/page", 1, now - 8 * 86400, 5, 0))
        out = explore.prune(con, now=now)
        self.assertEqual(out["removed_pages"], 1)
        self.assertEqual(out["removed_zero_pages"], 1)
        urls = {u for (u,) in con.execute("SELECT url FROM frontier")}
        self.assertNotIn("https://old.test/page", urls)
        self.assertIn("https://new.test/page", urls)
        self.assertIn("https://old.test/card.json", urls)
        self.assertIn("https://old.test/gone", urls)
        con.close()

    def test_prune_trims_negative_host_probes_events_and_history(self):
        con = memory_db()
        explore.init(con)
        now = time.time()
        stale = now - explore.HOST_NEG_RETENTION_DAYS * 86400 - 3600

        def hprobe(host, state, last, activated=None):
            con.execute("INSERT INTO host_probe(host,domain,state,reason,http_status,first_seen,"
                        "last_probe,retry_at,sources,card_url,activated_by,activated_at,activation_reason) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (host, host, state, state, None, stale, last, None, "[]", None,
                         "op" if activated else None, activated, "x" if activated else None))

        # Stale negatives are trimmed; a stale positive verdict and a manually
        # activated host are kept.
        hprobe("neg.test", "no_card", stale)
        hprobe("trans.test", "transient", stale)
        hprobe("pending.test", "pending", stale)
        hprobe("valid.test", "valid", stale)          # trusted verdict -> keep
        hprobe("robots.test", "robots", stale)         # robots obeyed -> keep
        hprobe("active.test", "no_card", stale, activated=stale)  # manual -> keep
        # Old events (seconds) trimmed, recent kept. events retention is 30d, so
        # the stale sample must be older than that (not just the 14d host window).
        ev_stale = now - explore.EVENTS_RETENTION_DAYS * 86400 - 3600
        con.execute("INSERT INTO events(t,type,doc) VALUES (?,?,?)",
                    (ev_stale, "status", "{}"))
        con.execute("INSERT INTO events(t,type,doc) VALUES (?,?,?)",
                    (now - 3600, "status", "{}"))
        # Old / recent probe_history.
        old_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stale))
        new_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3600))
        con.execute("INSERT INTO probe_history(subject_url,checked_at) VALUES (?,?)",
                    ("https://old.test/x", old_iso))
        con.execute("INSERT INTO probe_history(subject_url,checked_at) VALUES (?,?)",
                    ("https://new.test/x", new_iso))

        out = explore.prune(con, now=now)

        self.assertEqual(out["removed_host_neg"], 3)   # neg, trans, pending
        self.assertEqual(out["removed_events"], 1)
        self.assertEqual(out["removed_probe_history"], 1)
        kept_hosts = {h for (h,) in con.execute("SELECT host FROM host_probe")}
        self.assertEqual(kept_hosts, {"valid.test", "robots.test", "active.test"})
        self.assertEqual(con.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM probe_history").fetchone()[0], 1)
        con.close()


class SourceKeyGateTests(unittest.TestCase):
    def test_search_without_keys_does_not_advance_state(self):
        con = memory_db()
        sources.init(con)
        old = sources.SEARCH_PROVIDERS
        sources.SEARCH_PROVIDERS = {"fake": {"env": "DEFINITELY_NOT_SET_XYZ", "limit": 1,
                                             "period": "day", "label": "Fake"}}
        try:
            out = sources.search(con, now=time.time())
            self.assertEqual(out["queries"], 0)
            self.assertEqual(sources._state(con, "search")["last_run"], 0)
        finally:
            sources.SEARCH_PROVIDERS = old
            con.close()


if __name__ == "__main__":
    unittest.main()
