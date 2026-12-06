"""The 'AI crawler tally' must be reachable from the site navigation menu.

The board used to be buried in a collapsed fold on a non-default stats tab, so
users never saw it. Now it has its own page (ai-crawlers.html), is on the
static allowlist, and every top-level page links to it as menu item 09 from
both the desktop and mobile nav. This guards that contract.
"""

import os
import re
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

# every top-level page that carries the full desktop+mobile nav
NAV_PAGES = [
    "api.html", "cards.html", "demand.html", "index.html",
    "startups.html", "stats.html", "verify.html", "visits.html",
]
DESK_09 = 'href="ai-crawlers.html"'
MOB_09 = "09 AI 收录"
MOB_09_EN = "09 AI crawlers"


class PageExistsTests(unittest.TestCase):
    def test_page_file_present(self):
        self.assertTrue(os.path.isfile(os.path.join(ROOT, "ai-crawlers.html")))

    def test_page_on_static_allowlist(self):
        src = open(os.path.join(ROOT, "server.py"), encoding="utf-8").read()
        self.assertIn('"ai-crawlers.html"', src, "not in server.py STATIC_TOP")

    def test_page_in_sitemap_generator(self):
        src = open(os.path.join(ROOT, "exchange.py"), encoding="utf-8").read()
        self.assertIn('"ai-crawlers.html"', src, "not listed in _sitemap_docs")

    def test_page_in_llms_machine_entry_points(self):
        txt = open(os.path.join(ROOT, "llms.txt"), encoding="utf-8").read()
        self.assertIn("/ai-crawlers.html", txt)


class NavMenuTests(unittest.TestCase):
    def test_every_nav_page_links_desktop_09(self):
        for name in NAV_PAGES:
            html = open(os.path.join(ROOT, name), encoding="utf-8").read()
            self.assertIn(DESK_09, html, f"{name} missing desktop 09 link")

    def test_every_nav_page_links_mobile_09(self):
        for name in NAV_PAGES:
            html = open(os.path.join(ROOT, name), encoding="utf-8").read()
            self.assertIn(MOB_09, html, f"{name} missing mobile 09 label")
            self.assertIn(MOB_09_EN, html, f"{name} missing mobile 09 en label")

    def test_desktop_09_numbered_after_diary(self):
        html = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        i08 = html.index('href="/diary"')
        i09 = html.index(DESK_09)
        self.assertGreater(i09, i08, "09 should come after 08 日记")

    def test_desktop_09_label(self):
        html = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        self.assertIn("<b>09</b>", html)
        self.assertIn("AI 收录", html)

    def test_mobile_nav_has_9_items(self):
        html = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        m = re.search(r'<nav class="mnav".*?</nav>', html, re.S)
        self.assertTrue(m)
        items = re.findall(r"<a ", m.group(0))
        self.assertEqual(len(items), 9, f"expected 9 mobile nav items, got {len(items)}")


class BoardPageTests(unittest.TestCase):
    def setUp(self):
        self.html = open(os.path.join(ROOT, "ai-crawlers.html"), encoding="utf-8").read()

    def test_fetches_ai_crawlers_endpoint(self):
        self.assertIn("api/ai-crawlers", self.html)

    def test_renders_endpoint_fields(self):
        for field in ("total_hits", "operators", "crawlers", "hits", "first", "last"):
            self.assertIn(field, self.html)

    def test_bilingual_labels(self):
        self.assertIn("AI 收录", self.html)
        self.assertIn("AI crawler", self.html)

    def test_has_faqpage_structured_data(self):
        self.assertIn('"FAQPage"', self.html)

    def test_board_container_kept_for_language_toggle(self):
        # outerHTML replacement would drop the container id and break re-render on lang switch
        self.assertIn('id="board"', self.html)
        self.assertNotIn("outerHTML", self.html)


if __name__ == "__main__":
    unittest.main()
