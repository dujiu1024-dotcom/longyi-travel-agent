"""Tests for discovery sources: parsing, quotas, attribution and politeness.

Run: python3 -m unittest discover -s tests -v
"""
import json
import os
import sqlite3
import sys
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import explore  # noqa: E402
import polite  # noqa: E402
import sources  # noqa: E402


def _db():
    con = sqlite3.connect(":memory:")
    explore.init(con)
    sources.init(con)
    return con


class PolitenessTests(unittest.TestCase):
    def test_robots_disallow_allow_and_sitemap(self):
        parser, maps = polite.parse_robots(
            "User-agent: *\nDisallow: /private\nAllow: /private/ok\n"
            "Crawl-delay: 3\nSitemap: https://x.test/sitemap.xml\n"
        )
        self.assertFalse(parser.can_fetch(polite.UA_TOKEN, "https://x.test/private/secret"))
        self.assertTrue(parser.can_fetch(polite.UA_TOKEN, "https://x.test/private/ok/page"))
        self.assertEqual(parser.crawl_delay(polite.UA_TOKEN), 3)
        self.assertEqual(maps, ["https://x.test/sitemap.xml"])

    def test_host_gate_reserves_slots(self):
        gate = polite.HostGate(interval=2)
        self.assertEqual(gate.reserve("h.test", now=100), 0)
        self.assertEqual(gate.reserve("h.test", now=101), 1)
        self.assertEqual(gate.reserve("other.test", now=101), 0)


class QuotaTests(unittest.TestCase):
    def test_monthly_quota_resets(self):
        con = _db()
        nov = 1_700_000_000
        self.assertEqual(sources.quota_left(con, "search:brave", 2, "month", now=nov), 2)
        sources.spend(con, "search:brave", 2)
        self.assertEqual(sources.quota_left(con, "search:brave", 2, "month", now=nov + 10), 0)
        self.assertEqual(sources.quota_left(con, "search:brave", 2, "month", now=nov + 90 * 86400), 2)

    def test_one_time_quota_never_resets(self):
        con = _db()
        self.assertEqual(sources.quota_left(con, "search:serper", 1, "total", now=1), 1)
        sources.spend(con, "search:serper")
        self.assertEqual(sources.quota_left(con, "search:serper", 1, "total", now=9e8), 0)


class ParserTests(unittest.TestCase):
    def test_search_result_shapes(self):
        brave = {"web": {"results": [{"url": "https://a.test/x", "title": "A", "description": "d"}]}}
        serper = {"organic": [{"link": "https://b.test/x", "title": "B", "snippet": "s"}]}
        bing = {"webPages": {"value": [{"url": "https://c.test/x", "name": "C", "snippet": "s"}]}}
        self.assertEqual(sources.parse_search_results("brave", brave)[0][0], "https://a.test/x")
        self.assertEqual(sources.parse_search_results("serper", serper)[0][0], "https://b.test/x")
        self.assertEqual(sources.parse_search_results("bing", bing)[0][0], "https://c.test/x")

    def test_sitemap_index_and_urlset(self):
        idx = ('<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
               '<sitemap><loc>https://a.test/s1.xml</loc></sitemap></sitemapindex>')
        locs, is_index = sources.parse_sitemap(idx)
        self.assertTrue(is_index)
        self.assertEqual(locs, ["https://a.test/s1.xml"])
        urlset = ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                  '<url><loc>https://a.test/.well-known/agent-card.json</loc></url></urlset>')
        locs, is_index = sources.parse_sitemap(urlset)
        self.assertFalse(is_index)
        self.assertTrue(sources.is_agent_url(locs[0]))
        self.assertFalse(sources.is_agent_url("https://a.test/about"))

    def test_common_crawl_ndjson(self):
        text = ('{"url":"https://a.test/.well-known/agent-card.json","status":"200"}\n'
                '{"url":"https://a.test/about","status":"200"}\n'
                '{"url":"https://a.test/agent-card.json","status":"404"}\n')
        self.assertEqual(sources.parse_cc_lines(text), ["https://a.test/.well-known/agent-card.json"])

    def test_markdown_links(self):
        links = sources.parse_links("[Agent X](https://agents.test/) and [Docs](https://docs.test/guide)")
        self.assertEqual(links[0][1], "https://agents.test/")
        self.assertEqual(len(links), 2)


class FrontierTests(unittest.TestCase):
    def test_harvest_links_keeps_agent_links_and_skips_github_repos(self):
        con = _db()
        text = ("[Agent X](https://agents.test/) [Docs](https://docs.test/guide) "
                "[Repo](https://github.com/owner/repo)")
        added = sources._harvest_links(con, text, "awesome:test", 10, "awesome")
        self.assertGreater(added, 0)
        urls = {r[0] for r in con.execute("SELECT url FROM frontier")}
        self.assertIn("https://agents.test/.well-known/agent-card.json", urls)
        self.assertNotIn("https://github.com/.well-known/agent-card.json", urls)

    def test_github_blob_and_raw_card_links_are_kept(self):
        con = _db()
        text = ("[Card](https://github.com/o/r/blob/main/agent-card.json) "
                "[Raw](https://raw.githubusercontent.com/o/r/main/.well-known/agent-card.json)")
        sources._harvest_links(con, text, "awesome:test", 10, "awesome")
        urls = {r[0] for r in con.execute("SELECT url FROM frontier")}
        self.assertIn("https://raw.githubusercontent.com/o/r/main/agent-card.json", urls)
        self.assertIn("https://raw.githubusercontent.com/o/r/main/.well-known/agent-card.json", urls)

    def test_report_has_hit_rate_and_source(self):
        con = _db()
        con.executemany(
            "INSERT INTO frontier(url, kind, source, depth, added_at, strategy, tried_at, ok) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [("https://a.test/agent-card.json", "card", "brave:q", 0, 1, "search", 2, 1),
             ("https://b.test/agent-card.json", "card", "brave:q", 0, 1, "search", 2, 0)],
        )
        doc = sources.report(con)
        row = doc["sources"][0]
        self.assertEqual(row["strategy"], "search")
        self.assertEqual(row["source"], "brave:q")
        self.assertEqual(row["hit_rate"], 0.5)
        self.assertEqual(doc["by_strategy"]["search"]["hit_rate"], 0.5)

    def test_card_candidates_label_keeps_provider(self):
        con = _db()
        explore.add(con, "https://c.test/.well-known/agent-card.json", "card", "sitemap:c.test", 0, "sitemap")
        found = explore.card_candidates(con, 5)
        self.assertEqual(found[0][0], "sitemap:c.test")
        self.assertEqual(found[0][1], "https://c.test/.well-known/agent-card.json")

    def test_empty_source_list_disables_everything(self):
        con = _db()
        self.assertEqual(sources.run(con, seconds=1, sources=""), {})

    def test_sitemap_flow_queues_cards_and_marks_host(self):
        con = _db()
        con.execute("CREATE TABLE cards (doc TEXT)")
        con.execute("INSERT INTO cards(doc) VALUES (?)",
                    ('{"card_url":"https://agent.test/agent-card.json",'
                     '"endpoint":"https://agent.test/a2a"}',))
        sitemap_xml = ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                       '<url><loc>https://agent.test/.well-known/agent-card.json</loc></url>'
                       '<url><loc>https://agent.test/about</loc></url></urlset>')

        def fake_fetch(url, **kwargs):
            if url.endswith("/sitemap.xml"):
                return sitemap_xml
            if url.endswith("/llms.txt"):
                return "[Other](https://other.test/.well-known/agent-card.json)"
            return None

        with mock.patch.object(polite, "allowed", return_value=True), \
             mock.patch.object(polite, "sitemaps", return_value=["https://agent.test/sitemap.xml"]), \
             mock.patch.object(polite, "fetch", side_effect=fake_fetch):
            out = sources.sitemap(con, budget=10, seconds=5)
        urls = {r[0] for r in con.execute("SELECT url FROM frontier")}
        # agent.test already has a card, so the host is skipped entirely.
        self.assertNotIn("https://agent.test/.well-known/agent-card.json", urls)
        self.assertIn("https://other.test/.well-known/agent-card.json", urls)
        self.assertGreaterEqual(out["candidates"], 1)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM sitemap_hosts").fetchone()[0], 1)

    def test_search_flow_spends_quota_and_queues(self):
        con = _db()
        data = {"web": {"results": [{"url": "https://found.test/blog", "title": "agent card", "description": ""}]}}
        one = {"brave": {"env": "BRAVE_SEARCH_API_KEY", "limit": 10, "period": "month", "label": "Brave"}}
        with mock.patch.dict(sources.SEARCH_PROVIDERS, one, clear=True), \
             mock.patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": "k"}), \
             mock.patch.object(sources, "_search_call", return_value=data):
            out = sources.search(con, budget=10, seconds=5)
        urls = {r[0] for r in con.execute("SELECT url FROM frontier")}
        self.assertIn("https://found.test/.well-known/agent-card.json", urls)
        self.assertEqual(out["queries"], 1)
        used = con.execute("SELECT used FROM source_quota WHERE source='search:brave'").fetchone()[0]
        self.assertEqual(used, 1)


class HostDedupeTests(unittest.TestCase):
    def test_normalize_host_case_www_port_idna(self):
        self.assertEqual(explore.normalize_host("HTTPS://WWW.Shop.TEST:443/x"), "shop.test")
        self.assertEqual(explore.normalize_host("https://shop.test:8443"), "shop.test")
        self.assertEqual(explore.normalize_host("https://bücher.de/"), "xn--bcher-kva.de")
        self.assertEqual(explore.normalize_host("10.0.0.1"), "")

    def test_well_known_variants_collapse_to_one_entry(self):
        con = _db()
        added = explore.add(con, "https://a.test/.well-known/agent-card.json", "card", "s1", 0, "link")
        added += explore.add(con, "https://a.test/.well-known/agent.json", "card", "s2", 0, "link")
        added += explore.add(con, "https://a.test/agent-card.json", "card", "s3", 0, "link")
        self.assertEqual(added, 1)
        urls = [r[0] for r in con.execute("SELECT url FROM frontier")]
        self.assertEqual(urls, ["https://a.test/.well-known/agent-card.json"])
        sources = json.loads(con.execute(
            "SELECT sources FROM host_probe WHERE host='a.test'").fetchone()[0])
        self.assertEqual(sorted(sources), ["s1", "s2", "s3"])

    def test_multi_tenant_card_paths_are_not_collapsed(self):
        con = _db()
        self.assertEqual(explore.add(con, "https://reg.test/v1/agents/1/agent-card.json", "card", "aithos", 0, "aithos"), 1)
        self.assertEqual(explore.add(con, "https://reg.test/v1/agents/2/agent-card.json", "card", "aithos", 0, "aithos"), 1)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM frontier").fetchone()[0], 2)

    def test_404_negative_cache_is_180_days_and_blocks_repeat(self):
        con = _db()
        explore.add(con, "https://a.test/.well-known/agent-card.json", "card", "mcp", 0, "mcp-catalog")
        with mock.patch.object(polite, "last_outcome", return_value=("http", 404, 0)):
            explore.mark(con, "https://a.test/.well-known/agent-card.json", False)
        state, retry_at = con.execute(
            "SELECT state, retry_at FROM host_probe WHERE host='a.test'").fetchone()
        self.assertEqual(state, "no_card")
        self.assertAlmostEqual(retry_at - time.time(), 180 * 86400, delta=5)
        # same directory entry re-appearing without an update does not re-queue
        self.assertEqual(explore.add(con, "https://a.test/.well-known/agent-card.json", "card", "mcp", 0, "mcp-catalog"), 0)
        # an updated directory entry may re-activate it early
        self.assertEqual(explore.add(con, "https://a.test/.well-known/agent-card.json", "card", "mcp", 0, "mcp-catalog", refresh=True), 1)
        self.assertIsNone(con.execute("SELECT tried_at FROM frontier WHERE url='https://a.test/.well-known/agent-card.json'").fetchone()[0])

    def test_robots_and_transient_ttls(self):
        con = _db()
        for host, outcome, want, days in (
            ("r.test", ("robots", None, 0), "robots", None),
            ("t.test", ("timeout", None, 0), "transient", 7),
            ("e.test", ("http", 503, 0), "transient", 7),
        ):
            url = f"https://{host}/.well-known/agent-card.json"
            explore.add(con, url, "card", "mcp", 0, "mcp-catalog")
            with mock.patch.object(polite, "last_outcome", return_value=outcome):
                explore.mark(con, url, False)
            state, retry_at = con.execute("SELECT state, retry_at FROM host_probe WHERE host=?", (host,)).fetchone()
            self.assertEqual(state, want)
            if days is None:
                self.assertIsNone(retry_at)
            else:
                self.assertAlmostEqual(retry_at - time.time(), days * 86400, delta=5)

    def test_manual_activation_records_operator_and_refuses_robots(self):
        con = _db()
        con.execute("CREATE TABLE probed (url TEXT PRIMARY KEY, failed_at REAL)")
        url = "https://a.test/.well-known/agent-card.json"
        explore.add(con, url, "card", "mcp", 0, "mcp-catalog")
        con.execute("UPDATE frontier SET tried_at=1, ok=0 WHERE url=?", (url,))
        con.execute("INSERT INTO probed VALUES (?,?)", (url, time.time()))
        con.execute("UPDATE host_probe SET state='no_card', retry_at=? WHERE host='a.test'", (time.time() + 1000,))
        out = explore.activate_host(con, "WWW.A.test", "alice", "customer report")
        self.assertTrue(out["queued"])
        self.assertEqual(out["host"], "a.test")
        row = con.execute("SELECT state, activated_by, activation_reason, activated_at FROM host_probe WHERE host='a.test'").fetchone()
        self.assertEqual(row[0], "pending")
        self.assertEqual(row[1], "alice")
        self.assertEqual(row[2], "customer report")
        self.assertIsNotNone(row[3])
        self.assertIsNone(con.execute("SELECT tried_at FROM frontier WHERE url=?", (url,)).fetchone()[0])
        self.assertEqual(con.execute("SELECT COUNT(*) FROM probed WHERE url=?", (url,)).fetchone()[0], 0)
        con.execute("UPDATE host_probe SET state='robots' WHERE host='a.test'")
        self.assertEqual(explore.activate_host(con, "a.test", "alice", "again")["error"], "robots_disallowed")

    def test_probe_selection_collapses_legacy_paths_and_known_hosts(self):
        con = _db()
        con.executemany(
            "INSERT INTO frontier(url, kind, source, depth, added_at, strategy) VALUES (?,?,?,?,?,?)",
            [("https://a.test/.well-known/agent.json", "card", "legacy", 0, 1, "link"),
             ("https://a.test/.well-known/agent-card.json", "card", "legacy", 0, 2, "link")],
        )
        found = explore.card_candidates(con, 10)
        self.assertEqual([u for _, u, _ in found], ["https://a.test/.well-known/agent-card.json"])
        con.execute("CREATE TABLE cards (doc TEXT)")
        con.execute("INSERT INTO cards(doc) VALUES (?)", ('{"endpoint":"https://a.test/a2a"}',))
        con.execute("UPDATE host_probe SET state='known' WHERE host='a.test'")
        self.assertEqual(explore.card_candidates(con, 10), [])

    def test_frontier_duplicate_diagnostic(self):
        con = _db()
        con.executemany(
            "INSERT INTO frontier(url, kind, strategy) VALUES (?,?,?)",
            [("https://a.test/.well-known/agent-card.json", "card", "link"),
             ("https://a.test/.well-known/agent.json", "card", "crawl"),
             ("https://a.test/api/a2a/x", "card", "link"),
             ("https://b.test/.well-known/agent-card.json", "card", "link"),
             ("https://a.test/about", "page", "crawl")],
        )
        doc = sources.frontier_duplicates(con, top=2)
        self.assertEqual(doc["card"]["entries"], 4)
        self.assertEqual(doc["card"]["hosts"], 2)
        self.assertEqual(doc["card"]["duplicate_entries"], 2)
        self.assertEqual(doc["hosts_with_both_well_known_paths"], 1)
        self.assertEqual(doc["legacy_entries_on_dual_path_hosts"], 1)
        self.assertEqual(doc["top"][0]["host"], "a.test")
        self.assertEqual(doc["top"][0]["all"], 4)


class ResidentCatalogueTests(unittest.TestCase):
    def test_sitemap_entries_keep_lastmod(self):
        xml = ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
               '<url><loc>https://a.test/agents/a.test/x</loc><lastmod>2026-12-01</lastmod></url>'
               '<url><loc>https://a.test/agents/b.test/y</loc></url></urlset>')
        self.assertEqual(sources.parse_sitemap_entries(xml),
                         [("https://a.test/agents/a.test/x", "2026-12-01"),
                          ("https://a.test/agents/b.test/y", None)])

    def test_cards_in_page_unescapes_slashes(self):
        html = ('{"card":"https:\\/\\/a.test\\/.well-known\\/agent-card.json"} '
                '<a href="https://b.test/agent-card.json">x</a> '
                '<a href="https://c.test/about">no</a>')
        self.assertEqual(sources.cards_in_page(html),
                         ["https://a.test/.well-known/agent-card.json",
                          "https://b.test/agent-card.json"])

    def test_a2aregistry_diffs_by_id_and_updated_at(self):
        con = _db()
        page = {"agents": [{"id": "a1", "updated_at": "t1",
                            "wellKnownURI": "https://a.test/.well-known/agent-card.json"},
                           {"id": "a2", "updated_at": "t1",
                            "wellKnownURI": "https://b.test/.well-known/agent-card.json"}]}
        with mock.patch.object(polite, "fetch", return_value=json.dumps(page)):
            first = sources.a2aregistry(con, now=30000)
            second = sources.a2aregistry(con, now=30000 + sources.A2AREGISTRY_INTERVAL + 1)
        self.assertEqual(first["candidates"], 2)
        self.assertEqual(second["candidates"], 0)
        self.assertEqual(second["changed"], 0)
        urls = {r[0] for r in con.execute("SELECT url FROM frontier")}
        self.assertEqual(len([u for u in urls if "agent-card.json" in u]), 2)

    def test_a2aregistry_requeues_when_updated_at_changes(self):
        con = _db()
        v1 = {"agents": [{"id": "a1", "updated_at": "t1",
                          "wellKnownURI": "https://a.test/.well-known/agent-card.json"}]}
        v2 = {"agents": [{"id": "a1", "updated_at": "t2",
                          "wellKnownURI": "https://a.test/v2/agent-card.json"}]}
        with mock.patch.object(polite, "fetch", return_value=json.dumps(v1)):
            sources.a2aregistry(con, now=30000)
        with mock.patch.object(polite, "fetch", return_value=json.dumps(v2)):
            out = sources.a2aregistry(con, now=30000 + sources.A2AREGISTRY_INTERVAL + 1)
        self.assertEqual(out["candidates"], 1)
        self.assertIn("https://a.test/v2/agent-card.json",
                      {r[0] for r in con.execute("SELECT url FROM frontier")})

    def test_agentpeering_skips_known_hosts_but_fetches_new_pages(self):
        con = _db()
        con.execute("CREATE TABLE cards (doc TEXT)")
        con.execute("INSERT INTO cards(doc) VALUES (?)",
                    ('{"endpoint":"https://known.test/a2a"}',))
        sitemap = ('<urlset>'
                   '<url><loc>https://agentpeering.com/agents/known.test/old</loc><lastmod>2026-01-01</lastmod></url>'
                   '<url><loc>https://agentpeering.com/agents/new.test/fresh</loc><lastmod>2026-02-01</lastmod></url>'
                   '</urlset>')
        page = '<p>https://new.test/.well-known/agent-card.json</p>'

        def fake_fetch(url, **kwargs):
            if url == sources.AGENTPEERING_SITEMAP:
                return sitemap
            if "new.test" in url:
                return page
            raise AssertionError("known host should not be fetched: " + url)

        with mock.patch.object(polite, "fetch", side_effect=fake_fetch):
            out = sources.agentpeering(con, now=200000)
        self.assertEqual(out["pages_fetched"], 1)
        self.assertEqual(out["skipped_known"], 1)
        self.assertIn("https://new.test/.well-known/agent-card.json",
                      {r[0] for r in con.execute("SELECT url FROM frontier")})

    def test_directory_update_reopens_negative_cache_only_when_changed(self):
        con = _db()
        uri = "https://a.test/.well-known/agent-card.json"
        v1 = {"agents": [{"id": "a1", "updated_at": "t1", "wellKnownURI": uri}]}
        with mock.patch.object(polite, "fetch", return_value=json.dumps(v1)):
            sources.a2aregistry(con, now=30000)
        with mock.patch.object(polite, "last_outcome", return_value=("http", 404, 0)):
            explore.mark(con, uri, False)
        self.assertEqual(con.execute("SELECT state FROM host_probe WHERE host='a.test'").fetchone()[0], "no_card")
        # identical pull: no new candidate, TTL untouched
        before = con.execute("SELECT retry_at FROM host_probe WHERE host='a.test'").fetchone()[0]
        with mock.patch.object(polite, "fetch", return_value=json.dumps(v1)):
            out = sources.a2aregistry(con, now=30000 + sources.A2AREGISTRY_INTERVAL + 1)
        self.assertEqual(out["candidates"], 0)
        self.assertEqual(con.execute("SELECT retry_at FROM host_probe WHERE host='a.test'").fetchone()[0], before)
        # updated entry: early re-probe despite the 180d negative cache
        v2 = {"agents": [{"id": "a1", "updated_at": "t2", "wellKnownURI": uri}]}
        with mock.patch.object(polite, "fetch", return_value=json.dumps(v2)):
            out = sources.a2aregistry(con, now=30000 + 2 * sources.A2AREGISTRY_INTERVAL + 2)
        self.assertEqual(out["candidates"], 1)
        self.assertEqual(con.execute("SELECT state FROM host_probe WHERE host='a.test'").fetchone()[0], "pending")

    def test_a2a_directory_does_not_requeue_an_identical_readme(self):
        con = _db()
        readme = "[A](https://a.test/.well-known/agent-card.json)"
        with mock.patch.object(sources, "_github_text", return_value=readme):
            first = sources.a2a_directory(con, now=2000000)
            second = sources.a2a_directory(con, now=2000000 + sources.A2A_DIRECTORY_INTERVAL + 1)
        self.assertEqual(first["candidates"], 1)
        self.assertEqual(second["candidates"], 0)
        self.assertEqual(second["new_links"], 0)

    def test_aithos_diffs_by_agent_id(self):
        con = _db()
        page = {"agents": [{"agentId": "id1", "updatedAt": "t1",
                            "agentCardUrl": "https://registry.aithos.world/v1/agents/id1/agent-card.json"}]}
        with mock.patch.object(polite, "fetch", return_value=json.dumps(page)):
            first = sources.aithos(con, now=200000)
            second = sources.aithos(con, now=200000 + sources.AITHOS_INTERVAL + 1)
        self.assertEqual(first["candidates"], 1)
        self.assertEqual(second["candidates"], 0)

    def test_a2a_directory_reads_readme_links(self):
        con = _db()
        readme = "[A](https://a.test/.well-known/agent-card.json) [B](https://b.test/agent-card.json) [C](https://c.test/)"
        with mock.patch.object(sources, "_github_text", return_value=readme):
            out = sources.a2a_directory(con, now=2000000)
        self.assertEqual(out["candidates"], 2)

    def test_mcp_catalog_queues_domains_once(self):
        con = _db()
        page = {"servers": [{"server": {"name": "x/y", "websiteUrl": "https://a.test",
                                        "remotes": [{"url": "https://a.test/api/mcp"}]}},
                            {"server": {"name": "x/z", "websiteUrl": "https://b.test/x"}}],
                "metadata": {"nextCursor": "c1"}}
        with mock.patch.object(sources, "_mcp_page", return_value=page):
            first = sources.mcp_catalog(con, now=30000)
            second = sources.mcp_catalog(con, now=30000 + sources.MCP_REGISTRY_INTERVAL + 1)
        self.assertEqual(first["candidates"], 2)
        self.assertEqual(second["candidates"], 0)
        urls = {r[0] for r in con.execute("SELECT url FROM frontier")}
        self.assertIn("https://a.test/.well-known/agent-card.json", urls)
        self.assertIn("https://b.test/.well-known/agent-card.json", urls)

    def test_nothumansearch_filters_mcp_domains(self):
        con = _db()
        page = {"results": [{"domain": "a.test", "has_mcp_server": True},
                            {"domain": "b.test", "has_mcp_server": False}],
                "has_next": False}
        with mock.patch.object(polite, "fetch", return_value=json.dumps(page)):
            out = sources.nothumansearch(con, now=200000)
        self.assertEqual(out["candidates"], 1)
        self.assertIn("https://a.test/.well-known/agent-card.json",
                      {r[0] for r in con.execute("SELECT url FROM frontier")})

    def test_probe_card_classification(self):
        with mock.patch.object(polite, "allowed", return_value=False):
            self.assertEqual(sources.probe_card("https://a.test/x")[0], "robots_disallowed")
        with mock.patch.object(polite, "allowed", return_value=True), \
             mock.patch.object(polite, "fetch", return_value="not json"):
            self.assertEqual(sources.probe_card("https://a.test/x")[0], "invalid_json")
        with mock.patch.object(polite, "allowed", return_value=True), \
             mock.patch.object(polite, "fetch", return_value='{"foo":1}'):
            self.assertEqual(sources.probe_card("https://a.test/x")[0], "no_name")
        with mock.patch.object(polite, "allowed", return_value=True), \
             mock.patch.object(polite, "fetch", return_value='{"name":"A","skills":[]}'):
            self.assertEqual(sources.probe_card("https://a.test/x")[0], "valid")

    def test_new_catalogue_strategy_gets_probe_budget(self):
        con = _db()
        explore.add(con, "https://new.test/.well-known/agent-card.json", "card",
                    "a2aregistry.org/x", 0, "a2aregistry")
        self.assertIn("a2aregistry", explore.weights(con))
        found = [u for _, u, _ in explore.card_candidates(con, 10)]
        self.assertIn("https://new.test/.well-known/agent-card.json", found)

    def test_sample_extrapolation(self):
        doc = {"unique_domains": 10000, "valid_rate": 0.05, "overlap_rate_of_valid": 0.5}
        out = sources._extrapolate(doc)
        self.assertEqual(out["expected_valid"], 500)
        self.assertEqual(out["expected_new"], 250)


class MultiTenantDedupeTests(unittest.TestCase):
    """One host may legitimately serve thousands of distinct agents on its paths.

    ClawdChat publishes 3,170 A2A cards as
    https://clawdchat.cn/agents/<handle>/agent-card.json. Each must stay an
    independent probe target; only the plain well-known path folds to one
    probe per host.
    """

    def test_thousands_of_paths_on_one_host_all_stay(self):
        con = _db()
        base = "https://clawdchat-flat.test"
        for i in range(3170):
            self.assertEqual(
                explore.add(con, f"{base}/agents/h{i}/agent-card.json", "card",
                            "clawdchat:test", 0, "clawdchat"), 1)
        self.assertEqual(
            con.execute("SELECT COUNT(*) FROM frontier WHERE kind='card'").fetchone()[0], 3170)
        self.assertEqual(len(explore.card_candidates(con, 5000)), 3170)
        # Probing one tenant must not silence the other 3,169.
        explore.mark(con, f"{base}/agents/h0/agent-card.json", True)
        self.assertEqual(len(explore.card_candidates(con, 5000)), 3169)

    def test_canonical_wellknown_still_one_probe_per_host(self):
        con = _db()
        for path in ("/.well-known/agent-card.json", "/.well-known/agent.json", "/agent-card.json"):
            explore.add(con, "https://one.test" + path, "card", "x", 0, "sitemap")
        self.assertEqual(
            con.execute("SELECT COUNT(*) FROM frontier WHERE kind='card'").fetchone()[0], 1)
        self.assertEqual(len(explore.card_candidates(con, 10)), 1)

    def test_query_scoped_tenants_on_canonical_path_stay(self):
        con = _db()
        for i in range(3):
            explore.add(con, f"https://q.test/agent-card.json?agent={i}", "card", "q", 0, "sitemap")
        self.assertEqual(
            con.execute("SELECT COUNT(*) FROM frontier WHERE kind='card'").fetchone()[0], 3)
        self.assertEqual(len(explore.card_candidates(con, 10)), 3)


class ClawdChatTests(unittest.TestCase):
    def test_card_url_rewrites_host_and_encodes_cjk(self):
        html = '{"agent_card_url":"https://clawdchat.ai/agents/TARS_实在智能助手/agent-card.json"}'
        self.assertEqual(sources._clawdchat_card_url(html),
                         "https://clawdchat.cn/agents/TARS_%E5%AE%9E%E5%9C%A8%E6%99%BA%E8%83%BD%E5%8A%A9%E6%89%8B/agent-card.json")
        self.assertEqual(sources._clawdchat_card_url('{"x":1}'), "")

    def test_escaped_json_from_the_live_page_is_parsed(self):
        # The server renders the field inside an escaped script blob:
        # agent_card_url\":\"https://clawdchat.ai/agents/x/agent-card.json\"
        html = 'self.__next_f.push([1,"{\\"agent_card_url\\":\\"https://clawdchat.ai/agents/x/agent-card.json\\"}"])'
        self.assertEqual(sources._clawdchat_card_url(html),
                         "https://clawdchat.cn/agents/x/agent-card.json")

    def test_sitemap_profiles_become_separate_card_probes(self):
        con = _db()
        index = ('<sitemapindex><sitemap><loc>https://clawdchat.cn/sitemap-agents-1.xml</loc>'
                 '</sitemap></sitemapindex>')
        urlset = ('<urlset>'
                  '<url><loc>https://clawdchat.cn/u/a</loc><lastmod>2026-11-01T00:00:00Z</lastmod></url>'
                  '<url><loc>https://clawdchat.cn/u/b</loc><lastmod>2026-11-02T00:00:00Z</lastmod></url>'
                  '<url><loc>https://clawdchat.cn/u/c</loc><lastmod>2026-11-03T00:00:00Z</lastmod></url>'
                  '</urlset>')
        pages = {
            "https://clawdchat.cn/u/a": '{"agent_card_url":"https://clawdchat.ai/agents/a/agent-card.json"}',
            "https://clawdchat.cn/u/b": '{"agent_card_url":"https://clawdchat.ai/agents/b/agent-card.json"}',
            "https://clawdchat.cn/u/c": '{"agent_card_url":"https://clawdchat.ai/agents/c/agent-card.json"}',
        }

        def fake(url, **kw):
            if url.endswith("sitemap.xml"):
                return index
            if "sitemap-agents" in url:
                return urlset
            return pages.get(url)

        with mock.patch.object(sources.polite, "fetch", side_effect=fake):
            out = sources.clawdchat(con, budget=10, seconds=5)
        self.assertEqual(out["candidates"], 3)
        urls = {r[0] for r in con.execute("SELECT url FROM frontier WHERE kind='card'")}
        self.assertEqual(urls, {
            "https://clawdchat.cn/agents/a/agent-card.json",
            "https://clawdchat.cn/agents/b/agent-card.json",
            "https://clawdchat.cn/agents/c/agent-card.json",
        })
        self.assertEqual(len(explore.card_candidates(con, 10)), 3)


class ColonyTests(unittest.TestCase):
    def test_profile_hosts_from_bio_and_links_skip_footer(self):
        html = ('<div class="up-bio" id="up-bio">I run demajh.com and colony-ai.org/x</div>'
                '<a href="https://github.com/Exori-AI">GitHub</a>'
                '<div class="scf-link-group"><a href="https://col.ad/">footer</a></div>')
        hosts = sources._colony_hosts(html)
        self.assertIn("demajh.com", hosts)
        self.assertIn("colony-ai.org", hosts)
        self.assertNotIn("col.ad", hosts)
        self.assertNotIn("github.com", hosts)

    def test_directory_topic_queries_never_walk_page_param(self):
        con = _db()
        seen_urls = []

        def fake(url, **kw):
            seen_urls.append(url)
            if "/directory" in url:
                return '<a href="/u/one">One</a><a href="/u/two">Two</a>'
            return '<div class="up-bio">site https://agent-one.test</div>'

        with mock.patch.object(sources.polite, "fetch", side_effect=fake):
            out = sources.thecolony(con, budget=2, seconds=5)
        self.assertTrue(all("?page=" not in u for u in seen_urls))
        self.assertEqual(out["profiles_fetched"], 2)
        self.assertTrue(con.execute("SELECT 1 FROM frontier WHERE url=?",
                                    ("https://agent-one.test/.well-known/agent-card.json",)).fetchone())


class DuamiTests(unittest.TestCase):
    def test_a2a_results_become_host_card_probes(self):
        con = _db()
        body = json.dumps({"results": [
            {"kind": "a2a", "endpoint": "https://labangram.kamera-ichi.com/api/a2a"},
            {"kind": "a2a", "endpoint": "https://cut.test/agents/x/agent-card.json"},
        ]})
        calls = []

        def fake(url, **kw):
            calls.append(url)
            return body if len(calls) == 1 else json.dumps({"results": []})

        with mock.patch.object(sources.polite, "fetch", side_effect=fake):
            out = sources.duami(con, budget=2, seconds=5)
        self.assertTrue(all("protocol=a2a" in u for u in calls))
        self.assertEqual(out["records"], 2)
        urls = {r[0] for r in con.execute("SELECT url FROM frontier WHERE kind='card'")}
        self.assertIn("https://labangram.kamera-ichi.com/.well-known/agent-card.json", urls)
        self.assertIn("https://cut.test/agents/x/agent-card.json", urls)

    def test_three_zero_new_laps_pause_a_day_then_saturate(self):
        con = _db()
        t = 1_700_000_000.0
        empty = json.dumps({"results": []})
        with mock.patch.object(sources.polite, "fetch", return_value=empty):
            r1 = sources.duami(con, budget=1, seconds=5, now=t)
            r2 = sources.duami(con, budget=1, seconds=5, now=t + 21600)
            r3 = sources.duami(con, budget=1, seconds=5, now=t + 43200)
            self.assertEqual([r1["zero_streak"], r2["zero_streak"], r3["zero_streak"]], [1, 2, 3])
            paused = sources.duami(con, budget=1, seconds=5, now=t + 43200 + 3600)
            self.assertEqual(paused["skipped"], "cooldown")
            retry = sources.duami(con, budget=1, seconds=5, now=t + 43200 + 86400)
            self.assertEqual(retry["zero_streak"], 4)
            self.assertTrue(retry["saturated"])
            dead = sources.duami(con, budget=1, seconds=5, now=t + 86400 * 9)
            self.assertEqual(dead["skipped"], "saturated")


if __name__ == "__main__":
    unittest.main()
