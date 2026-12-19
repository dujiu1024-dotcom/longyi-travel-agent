"""Tests for discoverability: static card links, sitemap lastmod/index, OG, AI UAs."""
import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "deploy"))

os.environ.setdefault("VERIFICATION_KEY_PATH", os.path.join(tempfile.mkdtemp(), "test_key.pem"))
os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")

import build_cards_index  # noqa: E402
import exchange  # noqa: E402
import server  # noqa: E402


class LiteExportTests(unittest.TestCase):
    def test_lite_export_preserves_discovery_fields_and_omits_long_evidence(self):
        card = {
            "name": "Agent A", "slug": "agent-a", "category": "other",
            "card_url": "https://a.example/.well-known/agent-card.json",
            "endpoint": "https://a.example/a2a", "verify": "verified", "vid": "v_a",
            "description": "x" * 5000, "description_zh": "长描述" * 1000,
            "skill_summary": "long skill evidence", "tries": [{"huge": "trail"}],
        }
        item = exchange._lite_cards([card], "https://agent.test/")[0]
        self.assertEqual(item["verify"], "verified")
        self.assertEqual(item["detail"], "https://agent.test/a/agent-a.html")
        self.assertEqual(item["verification"], "https://agent.test/v/v_a")
        self.assertNotIn("description", item)
        self.assertNotIn("description_zh", item)
        self.assertNotIn("skill_summary", item)
        self.assertNotIn("tries", item)


class LiteStaticPathTests(unittest.TestCase):
    def test_lite_snapshot_is_servable(self):
        full = server._safe_path("/api/cards-lite.json")
        self.assertIsNotNone(full)
        self.assertTrue(full.endswith(os.path.join("api", "cards-lite.json")))


class OnboardingTests(unittest.TestCase):
    def test_onboarding_documents_permissions_and_is_linked_from_llms(self):
        for name in ("onboarding.html", "onboarding.md"):
            with open(os.path.join(ROOT, name), encoding="utf-8") as f:
                text = f.read()
            self.assertIn("agent-card.json", text)
            self.assertIn("denied", text.lower()) if name.endswith(".md") else None
            self.assertIn("/api/cards-lite.json", text)
        with open(os.path.join(ROOT, "llms.txt"), encoding="utf-8") as f:
            self.assertIn("/onboarding.md", f.read())

    def test_deploy_installs_runtime_template_and_smoke_checks_route(self):
        with open(os.path.join(ROOT, "deploy", "deploy.sh"), encoding="utf-8") as f:
            deploy = f.read()
        sync = deploy.split('log "sync app code"', 1)[1].split('rm -rf "$APP_DIR/__pycache__"', 1)[0]
        self.assertIn('"$SNAP"/*.html', sync)
        self.assertTrue(os.path.isfile(os.path.join(ROOT, "onboarding.html")))
        with open(os.path.join(ROOT, "deploy", "smoke.sh"), encoding="utf-8") as f:
            smoke = f.read()
        self.assertIn('"$BASE/onboarding"', smoke)


class McpRegistryMetadataTests(unittest.TestCase):
    def test_public_and_registry_metadata_copies_match_and_validate_basics(self):
        paths = (os.path.join(ROOT, "server.json"),
                 os.path.join(ROOT, ".well-known", "server.json"))
        docs = []
        for path in paths:
            with open(path, encoding="utf-8") as f:
                docs.append(json.load(f))
        self.assertEqual(docs[0], docs[1])
        for doc in docs:
            self.assertLessEqual(len(doc["description"]), 100)
            self.assertNotIn("@latest", doc["$schema"])
            self.assertEqual(doc["name"], "io.github.dujiu1024-dotcom/longyi-directory")
            self.assertEqual(doc["remotes"][0]["url"], "https://longyiagent.online/mcp")


class StaticCardIndexTests(unittest.TestCase):
    def test_build_replaces_marker_with_sorted_detail_links(self):
        tpl = "<ul><!--STATIC_CARDS_START--><!--STATIC_CARDS_END--></ul>"
        rows = [{"slug": "b-card", "name": "Bee"}, {"slug": "a-card", "name": "Aye"},
                {"slug": "", "name": "skip"}, {"slug": "../bad", "name": "skip"}]
        out, n = build_cards_index.build(tpl, rows)
        self.assertEqual(n, 2)
        self.assertLess(out.index('a/a-card.html'), out.index('a/b-card.html'))
        self.assertIn('href="a/a-card.html"', out)
        self.assertNotIn("bad", out)
        self.assertIn("<!--STATIC_CARDS_START-->", out)  # markers survive for the next run

    def test_a_partial_read_is_ignored_when_detail_pages_disagree(self):
        """Detail pages on disk say the directory is bigger than this read."""
        import sitegen
        self.assertTrue(sitegen._too_few([{}] * 5, 8090))
        self.assertFalse(sitegen._too_few([{}] * 5000, 8090))
        self.assertFalse(sitegen._too_few([{}] * 5, 40))

    def test_partial_build_never_shrinks_the_crawlable_index(self):
        """A worker build that saw part of the directory must keep the old block:
        the release gate asserts >=100 detail links and a crawler would see the
        short version."""
        import sitegen
        existing = "".join('<li><a href="a/c-%03d.html">C</a></li>' % i for i in range(300))
        short = "".join('<li><a href="a/c-%03d.html">C</a></li>' % i for i in range(5))
        grown = "".join('<li><a href="a/c-%03d.html">C</a></li>' % i for i in range(400))
        self.assertTrue(sitegen._keep_existing_block(existing, short))
        self.assertFalse(sitegen._keep_existing_block(existing, grown))
        self.assertFalse(sitegen._keep_existing_block("", short))

    def test_deploy_build_keeps_a_larger_previous_block(self):
        """A half-written grid.json must not shrink the crawlable index."""
        links = "".join('<li><a href="a/c-%03d.html">C</a></li>' % i for i in range(300))
        tpl = "<ul><!--STATIC_CARDS_START-->%s<!--STATIC_CARDS_END--></ul>" % links
        rows = [{"slug": "c-%03d" % i, "name": "C%03d" % i} for i in range(5)]
        out, n = build_cards_index.build(tpl, rows)
        self.assertEqual(out, tpl, "the previous 300-link block must survive")
        self.assertEqual(n, 5)

    def test_missing_marker_is_a_no_op(self):
        tpl = "<html>no marker</html>"
        out, n = build_cards_index.build(tpl, [{"slug": "x", "name": "X"}])
        self.assertEqual(out, tpl)
        self.assertEqual(n, 0)

    def test_build_inlines_only_prefix_and_adds_expand_button(self):
        """Above the inline threshold only a crawlable prefix is inlined, plus an
        expand button that renders the tail client-side from grid.json."""
        tpl = "<ul><!--STATIC_CARDS_START--><!--STATIC_CARDS_END--></ul>"
        limit = build_cards_index.STATIC_INLINE
        rows = [{"slug": "c-%03d" % i, "name": "Card %03d" % i} for i in range(limit + 50)]
        out, n = build_cards_index.build(tpl, rows)
        self.assertEqual(n, limit + 50)
        # Only the prefix is inlined as static links.
        inlined = len(re.findall(r'href="a/c-\d+\.html"', out))
        self.assertEqual(inlined, limit)
        self.assertIn('href="a/c-000.html"', out)
        self.assertNotIn('href="a/c-%03d.html"' % limit, out)  # first tail entry absent
        # Expand button carries the real total and the client-side hook.
        self.assertIn("expandStatic", out)
        self.assertIn('data-total="%d"' % (limit + 50), out)
        # Markers survive for idempotent re-runs.
        self.assertIn("<!--STATIC_CARDS_START-->", out)

    def test_build_at_or_below_threshold_inlines_everything(self):
        """At/below the threshold there is no expand button — full static index."""
        tpl = "<ul><!--STATIC_CARDS_START--><!--STATIC_CARDS_END--></ul>"
        limit = build_cards_index.STATIC_INLINE
        rows = [{"slug": "c-%03d" % i, "name": "Card %03d" % i} for i in range(limit)]
        out, n = build_cards_index.build(tpl, rows)
        self.assertEqual(n, limit)
        self.assertNotIn("expandStatic", out)
        self.assertNotIn("staticMore", out)


class SitemapTests(unittest.TestCase):
    def test_per_card_lastmod_uses_content_date_not_probe_time(self):
        db = {"updated": "2026-12-14T10:00:00Z"}
        slim = [{"slug": "a", "content_updated_at": "2026-11-30T08:00:00Z",
                 "last_checked": "2026-12-14T08:00:00Z", "first_seen": "2026-11-01T00:00:00Z"},
                {"slug": "b", "first_seen": "2026-11-20T00:00:00Z"}]
        diary = [("2026-12-02", "2026-12-02T21:00:00Z", "ok"),
                 ("2026-12-01", "2026-12-01T21:00:00Z", "failed")]
        main, dx, idx = exchange._sitemap_docs(db, slim, ["a/a.html"], diary, "https://x/")
        self.assertIn("<loc>https://x/a/a.html</loc><lastmod>2026-11-30</lastmod>", main)
        self.assertIn("<loc>https://x/a/b.html</loc><lastmod>2026-11-20</lastmod>", main)
        self.assertNotIn("<loc>https://x/a/a.html</loc><lastmod>2026-12-14</lastmod>", main)
        self.assertIn("<loc>https://x/diary/2026-12-02</loc><lastmod>2026-12-02</lastmod>", dx)
        self.assertIn("<loc>https://x/diary/2026-12-01</loc>", dx)  # failed entries still have a page
        self.assertIn("https://x/sitemap.xml", idx)
        self.assertIn("https://x/sitemap-diary.xml", idx)
        self.assertIn("<lastmod>2026-12-02</lastmod>", idx)

    def test_robots_allows_public_api_and_private_paths_stay_blocked(self):
        text = open(os.path.join(ROOT, "robots.txt"), encoding="utf-8").read()
        rules = [ln.strip() for ln in text.splitlines() if ln.strip().startswith(("Allow:", "Disallow:"))]
        self.assertIn("Allow: /", rules)
        # Substring matching would flag a legitimate "Disallow: /api/cards.json";
        # what matters is that no rule blocks the whole /api/ tree.
        self.assertNotIn("Disallow: /api/", rules)
        self.assertNotIn("Disallow: /api", rules)
        self.assertIn("Disallow: /private/", rules)
        self.assertIn("Sitemap: https://longyiagent.online/sitemap_index.xml", text)

    def test_generated_sitemaps_use_public_site_not_test_runtime(self):
        with mock.patch.dict(os.environ, {"SITE_BASE_URL": "https://longyiagent.online",
                                          "PUBLIC_BASE_URL": "https://agent.test"}):
            base = exchange.public_site_base()
            main, dx, idx = exchange._sitemap_docs(
                {"updated": "2026-12-15T00:00:00Z"}, [], [], [], base)
        for doc in (main, dx, idx):
            self.assertNotIn("agent.test", doc)
        self.assertIn("<loc>https://longyiagent.online/</loc>", main)
        self.assertIn("https://longyiagent.online/sitemap.xml", idx)

    def test_empty_diary_index_falls_back_to_main_lastmod(self):
        db = {"updated": "2026-12-14T10:00:00Z"}
        main, dx, idx = exchange._sitemap_docs(db, [], [], [], "https://x/")
        self.assertEqual(dx.count("<url>"), 0)
        main_date = re.search(r"<loc>https://x/sitemap.xml</loc><lastmod>([^<]+)</lastmod>", idx).group(1)
        diary_date = re.search(r"<loc>https://x/sitemap-diary.xml</loc><lastmod>([^<]+)</lastmod>", idx).group(1)
        self.assertEqual(diary_date, main_date)
        self.assertIn("https://x/sitemap-diary.xml", idx)


class ContentVersionTests(unittest.TestCase):
    def test_volatile_probe_fields_do_not_change_signature(self):
        import sitegen
        a = {"name": "A", "verify": "transient", "exchanged_at": "2026-12-14T01:00:00Z",
             "next_retry": "2026-12-15T01:00:00Z", "tries": 3,
             "exchange_reply": {"replies": [1, 2, 3]}}
        b = {**a, "exchanged_at": "2026-12-14T02:00:00Z", "next_retry": "2026-12-16T02:00:00Z",
             "tries": 4, "exchange_reply": {"replies": [1, 2, 3, 4]}}
        self.assertEqual(sitegen.card_content_signature(a), sitegen.card_content_signature(b))
        b["verify"] = "verified"
        self.assertNotEqual(sitegen.card_content_signature(a), sitegen.card_content_signature(b))
        b["verify"] = "transient"
        b["description_zh"] = "新的公开简介"
        self.assertNotEqual(sitegen.card_content_signature(a), sitegen.card_content_signature(b))

    def test_content_version_manifest_roundtrip(self):
        import sitegen
        with tempfile.TemporaryDirectory() as td:
            old_here = sitegen.HERE
            sitegen.HERE = td
            try:
                os.makedirs(os.path.join(td, "data"))
                sitegen.save_content_versions({"demo": ["0123456789abcdef", "2026-12-01"]})
                self.assertEqual(sitegen.load_content_versions(),
                                 {"demo": ["0123456789abcdef", "2026-12-01"]})
            finally:
                sitegen.HERE = old_here

    def test_write_pages_only_reports_material_changes(self):
        import sitegen
        with tempfile.TemporaryDirectory() as td:
            old_here = sitegen.HERE
            sitegen.HERE = td
            try:
                card = {"slug": "demo", "name": "Demo", "description": "English",
                        "description_zh": "中文", "verify": "verified", "exchange": "sent",
                        "first_seen": "2026-11-01", "card_url": "https://demo.test/card.json",
                        "endpoint": "https://demo.test/a2a", "category": "dev", "skills": ["x"]}
                _, changed_new = sitegen.write_pages([card], {}, "https://x/")
                self.assertEqual(changed_new, ["demo"])
                card.update({"exchanged_at": "2026-12-14T01:00:00Z", "last_checked": "2026-12-14T01:00:00Z",
                             "next_retry": "2026-12-15T01:00:00Z", "tries": 9})
                _, changed_same = sitegen.write_pages([card], {}, "https://x/")
                self.assertEqual(changed_same, [])
                card["description_zh"] = "更新后的公开简介"
                _, changed_edit = sitegen.write_pages([card], {}, "https://x/")
                self.assertEqual(changed_edit, ["demo"])
            finally:
                sitegen.HERE = old_here


class HomeVerificationCountTests(unittest.TestCase):
    def test_offcatalog_count_uses_indexed_card_url(self):
        import sitegen
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE cards (card_url TEXT UNIQUE, doc TEXT NOT NULL)")
        con.execute("CREATE TABLE verifications (subject_url TEXT)")
        con.execute("INSERT INTO cards VALUES (?, ?)",
                    ("https://known.test/card.json", '{"card_url":"https://known.test/card.json"}'))
        con.executemany("INSERT INTO verifications VALUES (?)",
                        [("https://known.test/card.json",), ("https://offcatalog.test/card.json",)])
        plan = "\n".join(str(row[-1]) for row in con.execute(
            "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM verifications v WHERE NOT EXISTS "
            "(SELECT 1 FROM cards c WHERE c.card_url=v.subject_url)"))
        self.assertIn("SEARCH c", plan)
        written = {}
        sitegen.home_and_encounters([], "2026-12-16T00:00:00Z", con,
                                    lambda rel, text: written.__setitem__(rel, text))
        home = json.loads(written["api/home.json"])
        self.assertEqual(home["verify_records"], 2)
        self.assertEqual(home["verify_offcatalog"], 1)
        con.close()


class SearchVerificationFilesTests(unittest.TestCase):
    def test_verification_files_are_servable(self):
        expected = {
            "googlea8c787c5315de5a3.html": "google-site-verification:",
            "baidu_verify_codeva-vAkTTaevx1.html": "9e5f567393cfff60a83cd3f3359267da",
            "BingSiteAuth.xml": "07C7E67A3DB76642F8A1A4F2F87221CC",
            "yandex_a12a7ff2a46bdbd.html": "a12a7ff2a46bdbd",
            "yandex_a121a7ff2a46dbdb.html": "a121a7ff2a46dbdb",
        }
        for name, needle in expected.items():
            full = server._safe_path("/" + name)
            self.assertIsNotNone(full, name)
            with open(full, encoding="utf-8") as f:
                self.assertIn(needle, f.read(), name)

    def test_deploy_installs_and_smoke_checks_verification_files(self):
        deploy = open(os.path.join(ROOT, "deploy", "deploy.sh"), encoding="utf-8").read()
        smoke = open(os.path.join(ROOT, "deploy", "smoke.sh"), encoding="utf-8").read()
        for name in ("googlea8c787c5315de5a3.html", "baidu_verify_codeva-vAkTTaevx1.html"):
            self.assertIn(name, deploy)
            self.assertIn(name, smoke)


class HomeMetadataTests(unittest.TestCase):
    def test_home_has_canonical_and_og(self):
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            html = f.read()
        self.assertIn('rel="canonical" href="https://longyiagent.online/"', html)
        self.assertIn('property="og:title"', html)
        self.assertIn('property="og:url" content="https://longyiagent.online/"', html)
        self.assertIn('name="twitter:card"', html)


class EnglishMirrorTests(unittest.TestCase):
    def test_home_and_cards_list_english_alternates(self):
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            home = f.read()
        with open(os.path.join(ROOT, "cards.html"), encoding="utf-8") as f:
            cards = f.read()
        for page, zh, en in ((home, "https://longyiagent.online/", "https://longyiagent.online/en/"),
                             (cards, "https://longyiagent.online/cards.html",
                              "https://longyiagent.online/en/cards.html")):
            self.assertIn('hreflang="zh-CN" href="%s"' % zh, page)
            self.assertIn('hreflang="en" href="%s"' % en, page)

    def test_sitemap_has_en_urls_and_alternates(self):
        db = {"updated": "2026-12-02T10:00:00Z"}
        slim = [{"slug": "a", "last_checked": "2026-12-01T08:00:00Z"}]
        main, _, _ = exchange._sitemap_docs(db, slim, ["cards.html", "a/a.html"], [], "https://x/")
        self.assertIn("<loc>https://x/en/</loc>", main)
        self.assertIn("<loc>https://x/en/cards.html</loc>", main)
        self.assertIn("<loc>https://x/en/a/a.html</loc>", main)
        self.assertIn('hreflang="en" href="https://x/en/a/a.html"', main)
        self.assertIn('xmlns:xhtml=', main)

    def test_app_serves_public_brand_assets_and_english_home(self):
        for path in ("/favicon.ico", "/manifest.webmanifest", "/logo-mark.png",
                     "/og-image.png"):
            full = server._safe_path(path)
            self.assertIsNotNone(full, path)
            self.assertTrue(os.path.isfile(full), path)
        self.assertTrue(server._safe_path("/en/").endswith("/en/index.html"))
        self.assertTrue(server._safe_path("/en/cards.html").endswith("/en/cards.html"))
        self.assertEqual(server._safe_path("/en/"), server._safe_path("/en/index.html"))
        self.assertIsNone(server._safe_path("/en/../server.py"))
        self.assertIsNone(server._safe_path("/c/smoke/agent-card.json"))

    def test_personal_return_address_route(self):
        self.assertIsNotNone(server._PERSONAL_CARD_RX.fullmatch("c/smoke/agent-card.json"))
        self.assertIsNone(server._PERSONAL_CARD_RX.fullmatch("c/../server.py"))
        self.assertIsNone(server._PERSONAL_CARD_RX.fullmatch("c/a/b/agent-card.json"))

    def test_build_en_mirror_sends_unmirrored_links_to_root(self):
        import build_en_mirror
        src = ('<html lang="zh" data-l="zh"><head><title>x</title>'
               '<script>try{var l=localStorage.getItem("lang")}</script></head><body>'
               '<a href="verify.html">v</a><a href="a/s.html">d</a><a href="cards.html">c</a>'
               '<script src="site.js?v=1"></script></body></html>')
        out = build_en_mirror.mirror(src, "index.html")
        self.assertIn('<html lang="en" data-l="en">', out)
        self.assertIn('href="/verify.html"', out)
        self.assertIn('href="a/s.html"', out)
        self.assertIn('href="cards.html"', out)
        self.assertIn('src="/site.js?v=1"', out)


class BotVerificationTests(unittest.TestCase):
    def test_reverse_dns_must_match_forward_lookup(self):
        from unittest import mock
        with mock.patch.object(server.socket, "gethostbyaddr", return_value=("crawl-1.googlebot.com", [], ["1.2.3.4"])):
            with mock.patch.object(server.socket, "gethostbyname_ex", return_value=("crawl-1.googlebot.com", [], ["1.2.3.4"])):
                self.assertEqual(server._rdns_ok("1.2.3.4"), "crawl-1.googlebot.com")
            with mock.patch.object(server.socket, "gethostbyname_ex", return_value=("crawl-1.googlebot.com", [], ["9.9.9.9"])):
                self.assertIsNone(server._rdns_ok("1.2.3.4"))

    def test_spoofed_bot_is_not_counted_as_that_bot(self):
        from unittest import mock
        server._RDNS.clear()
        server._rdns_left[0] = 10
        with mock.patch.object(server, "_rdns_check", return_value=(None, True)):
            self.assertFalse(server._bot_verified("Google", "203.0.113.9"))
        server._RDNS.clear()
        server._rdns_left[0] = 10
        with mock.patch.object(server, "_rdns_check",
                               return_value=("crawl-1.googlebot.com", True)):
            self.assertTrue(server._bot_verified("Google", "203.0.113.9"))


class OwnVisitTests(unittest.TestCase):
    def test_marker_fingerprint_and_ip_priority(self):
        self.assertEqual(server._self_reason("curl/8", "1.2.3.4", "own=1"), "cookie")
        fp = server.hashlib.sha256(b"203.0.113.7").hexdigest()[:12]
        old = server.config.SELF_FPS
        try:
            server.config.SELF_FPS = {fp}
            self.assertEqual(server._self_reason("curl/8", "203.0.113.7", ""), "fp")
        finally:
            server.config.SELF_FPS = old
        self.assertEqual(server._self_reason("Mozilla/5.0 (compatible; Googlebot/2.1)",
                                             "223.160.160.94", ""), "ip")

    def test_fake_googlebot_from_diagnostic_machine_is_own(self):
        for _ in range(5):
            self.assertTrue(server._is_self(
                "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
                "223.160.160.94", ""))


class AICrawlerIdentityTests(unittest.TestCase):
    def test_new_ai_crawlers_are_identified_as_ai(self):
        cases = {
            "Mozilla/5.0 (compatible; MistralAI-User/1.0)": "Mistral",
            "Mozilla/5.0 (compatible; cohere-ai)": "Cohere",
            "Mozilla/5.0 (compatible; YouBot/1.0)": "You.com",
            "Diffbot/1.0": "Diffbot",
            "AI2Bot/1.0": "AI2",
            "Qwen/1.0": "Qwen",
            "Mozilla/5.0 (compatible; MoonshotBot/1.0)": "Moonshot",
        }
        for ua, want in cases.items():
            self.assertEqual(server._identify(ua), want, ua)
            self.assertEqual(server._UA_KIND[want], "ai", ua)


if __name__ == "__main__":
    unittest.main()
