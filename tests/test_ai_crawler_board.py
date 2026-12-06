"""stats.html must surface a cumulative 'AI crawler tally' board backed by /api/ai-crawlers.

The daily traffic board is reset each day by design; the tally board is the
cumulative view the user asked for: which AI systems have fetched us and how
many times, never reset. This guards the DOM contract between the board and the
endpoint it fetches, so a rename on either side fails loudly.
"""

import os
import re
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def _stats_html():
    return open(os.path.join(ROOT, "stats.html"), encoding="utf-8").read()


class AiCrawlerBoardTests(unittest.TestCase):
    def setUp(self):
        self.html = _stats_html()

    def test_board_container_present(self):
        self.assertIn('id="aic"', self.html, "missing cumulative AI board container")

    def test_board_subtitle_present(self):
        self.assertIn('id="aictotsub"', self.html, "missing board subtitle node")

    def test_board_fetches_ai_crawlers_endpoint(self):
        self.assertIn('fetch("api/ai-crawlers"', self.html)

    def test_board_renderer_wired_to_fetch(self):
        self.assertIn("function renderAICumulative", self.html)
        self.assertIn(".then(renderAICumulative)", self.html)

    def test_renderer_reads_endpoint_fields(self):
        # renderer must consume the fields /api/ai-crawlers emits
        start = self.html.index("function renderAICumulative")
        body = self.html[start : start + 1200]
        for field in ("crawlers", "operators", "total_hits", ".ai", ".hits"):
            self.assertIn(field, body, f"renderer does not read {field}")

    def test_footer_links_endpoint(self):
        self.assertIn('href="api/ai-crawlers"', self.html)

    def test_board_labelled_cumulative_not_daily(self):
        # distinguish from the existing 'today' AI board
        self.assertRegex(self.html, r"累积|cumulative", "board should be labelled cumulative")


if __name__ == "__main__":
    unittest.main()
