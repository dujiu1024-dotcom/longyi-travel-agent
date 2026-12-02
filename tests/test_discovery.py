"""Tests for discoverability: static card links, sitemap lastmod/index, OG, AI UAs."""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "deploy"))

os.environ.setdefault("VERIFICATION_KEY_PATH", os.path.join(tempfile.mkdtemp(), "test_key.pem"))
os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")

import build_cards_index  # noqa: E402
import exchange  # noqa: E402
import server  # noqa: E402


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

    def test_missing_marker_is_a_no_op(self):
        tpl = "<html>no marker</html>"
        out, n = build_cards_index.build(tpl, [{"slug": "x", "name": "X"}])
        self.assertEqual(out, tpl)
        self.assertEqual(n, 0)


class SitemapTests(unittest.TestCase):
    def test_per_card_lastmod_and_diary_index(self):
        db = {"updated": "2026-12-02T10:00:00Z"}
        slim = [{"slug": "a", "last_checked": "2026-12-01T08:00:00Z", "first_seen": "2026-11-01T00:00:00Z"},
                {"slug": "b", "first_seen": "2026-11-20T00:00:00Z"}]
        diary = [("2026-12-02", "2026-12-02T21:00:00Z", "ok"),
                 ("2026-12-01", "2026-12-01T21:00:00Z", "failed")]
        main, dx, idx = exchange._sitemap_docs(db, slim, ["cards.html", "a/a.html"], diary, "https://x/")
        self.assertIn("<loc>https://x/a/a.html</loc><lastmod>2026-12-01</lastmod>", main)
        self.assertIn("<loc>https://x/a/b.html</loc><lastmod>2026-11-20</lastmod>", main)
        self.assertIn("<loc>https://x/diary/2026-12-02</loc><lastmod>2026-12-02</lastmod>", dx)
        self.assertIn("<loc>https://x/diary/2026-12-01</loc>", dx)  # failed entries still have a page
        self.assertIn("https://x/sitemap.xml", idx)
        self.assertIn("https://x/sitemap-diary.xml", idx)
        self.assertIn("<lastmod>2026-12-02</lastmod>", idx)


class HomeMetadataTests(unittest.TestCase):
    def test_home_has_canonical_and_og(self):
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            html = f.read()
        self.assertIn('rel="canonical" href="https://longyiagent.online/"', html)
        self.assertIn('property="og:title"', html)
        self.assertIn('property="og:url" content="https://longyiagent.online/"', html)
        self.assertIn('name="twitter:card"', html)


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
