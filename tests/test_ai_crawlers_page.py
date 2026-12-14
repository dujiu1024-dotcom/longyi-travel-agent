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


class TallyBoardTests(unittest.TestCase):
    """The rewritten standalone page must keep full nav + list ALL major AIs."""

    def setUp(self):
        self.html = open(os.path.join(ROOT, "ai-crawlers.html"), encoding="utf-8").read()

    def test_has_full_desktop_nav_with_09_current(self):
        self.assertIn('aria-label="主导航"', self.html, "missing full sidebar nav")
        self.assertIn('aria-current="page"><b>09</b>', self.html, "09 not marked current")
        for n in ("01", "07", "08", "09"):
            self.assertIn(f"<b>{n}</b>", self.html)

    def test_roster_covers_all_backend_ai_identities(self):
        # frontend roster keys must exactly equal backend ai identities, else a
        # crawled AI would render as pending or a pending as crawled.
        import importlib.util
        import json as _json
        import sys
        spec = importlib.util.spec_from_file_location("_srv_roster", os.path.join(ROOT, "server.py"))
        srv = importlib.util.module_from_spec(spec)
        sys.modules["_srv_roster"] = srv
        spec.loader.exec_module(srv)
        backend = {k for k, v in srv._UA_KIND.items() if v == "ai"}
        m = re.search(r"var ROSTER=\{([\s\S]*?)\n  \};", self.html)
        self.assertTrue(m, "ROSTER not found")
        keys = set(re.findall(r"^\s*\"?([A-Za-z0-9.\- ]+)\"?\s*:\s*\[", m.group(1), re.M))
        self.assertEqual(keys, backend,
                         f"roster mismatch: extra={keys - backend} missing={backend - keys}")

    def test_board_lists_uncrawled_ai_and_does_not_equate_crawl_with_indexing(self):
        self.assertIn("tcard tc-miss", self.html, "no uncrawled-card styling")
        self.assertIn("尚未抓取", self.html)
        self.assertNotIn("待收录", self.html)
        self.assertIn("不等于已建立搜索索引", self.html)
        self.assertIn("not proof of indexing, citation or recommendation", self.html)

    def test_hero_shows_indexed_and_total(self):
        for fid in ("h-total", "h-indexed", "h-roster2", "h-first"):
            self.assertIn(f'id="{fid}"', self.html)

    def test_backends_new_regional_ais_exist(self):
        src = open(os.path.join(ROOT, "server.py"), encoding="utf-8").read()
        for ai in ("iFlytek", "SenseTime", "MiniMax", "Naver", "Yandex AI", "360 AI", "Sogou AI", "Baidu AI"):
            self.assertIn(f'"{ai}"', src, f"backend missing {ai}")

    def test_roster_each_entry_has_company_and_country(self):
        # every roster entry = [zh, en, company-zh, company-en, bot-token, flag,
        # country-zh, country-en] = 8 fields
        m = re.search(r"var ROSTER=\{([\s\S]*?)\n  \};", self.html)
        entries = re.findall(r"\[\s*(\"[^\"]*\"(?:\s*,\s*\"[^\"]*\"){7})\s*\]", m.group(1))
        self.assertEqual(len(entries), 39, f"expected 39 eight-field entries, got {len(entries)}")
        for e in entries:
            fields = re.findall(r'"([^"]*)"', e)
            self.assertEqual(len(fields), 8, f"entry not 8 fields: {fields}")
            self.assertTrue(fields[2], "missing company-zh")
            self.assertTrue(fields[3], "missing company-en")
            # flag = two regional-indicator codepoints (U+1F1E6..U+1F1FF)
            self.assertTrue(all(0x1F1E6 <= ord(ch) <= 0x1F1FF for ch in fields[5]),
                            f"bad flag: {fields[5]!r}")
            self.assertTrue(fields[6] and fields[7], "missing country zh/en")

    def test_high_user_models_present(self):
        # user asked for Mistral(France), Apple/Microsoft, plus Huawei/Zhipu China additions
        for key in ("Mistral:", "Apple:", "Microsoft:", "OpenAI:", "Gemini:", "Qwen:",
                    "Huawei:", "Zhipu:", "Brave:", "Exa:", "Tavily:"):
            self.assertIn(key, self.html, f"roster missing {key.rstrip(':')}")

    def test_country_filter_bar_present(self):
        self.assertIn('id="filters"', self.html)
        self.assertIn("filters button", self.html)
