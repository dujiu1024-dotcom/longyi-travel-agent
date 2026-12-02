"""Tests for discovery sources: parsing, quotas, attribution and politeness.

Run: python3 -m unittest discover -s tests -v
"""
import json
import os
import sqlite3
import sys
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
        self.assertIn("https://agent.test/.well-known/agent-card.json", urls)
        self.assertIn("https://other.test/.well-known/agent-card.json", urls)
        self.assertGreaterEqual(out["candidates"], 2)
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


if __name__ == "__main__":
    unittest.main()
