"""Tests for the cumulative AI-crawler tally + the broadened crawler UA rules.

We want to prove, with a real number, which AI operators have crawled us and how
many times — accumulated forever, not wiped by the 15-day traffic.jsonl prune.
"""

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

os.environ.setdefault("VERIFICATION_KEY_PATH", os.path.join(tempfile.mkdtemp(), "test_key.pem"))
os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")

import server  # noqa: E402


class BroadCrawlerRulesTests(unittest.TestCase):
    """Every AI that could ever recommend/cite us must be recognised."""

    def test_major_ai_operators_are_recognised_as_ai(self):
        cases = {
            "Mozilla/5.0 (compatible; GPTBot/1.2; +https://openai.com/gptbot)": "OpenAI",
            "Mozilla/5.0 (compatible; ClaudeBot/1.0; +claudebot@anthropic.com)": "Anthropic",
            "Mozilla/5.0 (compatible; PerplexityBot/1.0)": "Perplexity",
            "Mozilla/5.0 (compatible; GrokBot/1.0; +https://x.ai/)": "xAI",
            "xAI-SearchBot/1.0 (+https://x.ai/bot)": "xAI",
            "Mozilla/5.0 (compatible; DoubaoBot/1.0; +https://www.doubao.com/)": "Doubao",
            "Mozilla/5.0 (compatible; Bytespider; spider-feedback@bytedance.com)": "ByteDance",
            "Mozilla/5.0 (compatible; KimiBot/1.0; +https://kimi.moonshot.cn/)": "Moonshot",
            "Mozilla/5.0 (compatible; YuanbaoBot/1.0; +https://yuanbao.tencent.com/)": "Tencent",
            "Mozilla/5.0 (compatible; DeepSeekBot/1.0)": "DeepSeek",
            "Mozilla/5.0 (compatible; Qwen/1.0)": "Qwen",
            "Google-CloudVertexBot/1.0": "Gemini",
            "Mozilla/5.0 (compatible; Google-Extended)": "Gemini",
            "Mozilla/5.0 (compatible; DuckAssistBot/1.0)": "DuckDuckGo AI",
            "MistralAI-User/1.0": "Mistral",
        }
        for ua, want in cases.items():
            ident = server._identify(ua)
            self.assertEqual(ident, want, ua)
            self.assertEqual(server._UA_KIND.get(ident), "ai",
                             f"{ident} should be classed 'ai' ({ua})")
        # Ordinary Googlebot stays a search crawler, not an AI one.
        self.assertEqual(server._identify("Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"), "Google")
        self.assertEqual(server._UA_KIND["Google"], "search")

    def test_doubao_and_bytespider_are_both_byte_family_ai(self):
        # Doubao (豆包) is ByteDance's dedicated AI bot; Bytespider is the older
        # shared crawler. Both must count as 'ai', under their own operator labels.
        for ua in ("DoubaoBot/1.0", "Mozilla/5.0 (compatible; Bytespider)"):
            self.assertEqual(server._UA_KIND.get(server._identify(ua)), "ai", ua)


class AiCrawlerTallyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "ai_crawler_hits.jsonl")
        self._orig_path = server._AI_TALLY_PATH
        server._AI_TALLY_PATH = self.path

    def tearDown(self):
        server._AI_TALLY_PATH = self._orig_path

    def test_tally_accumulates_hits_per_operator(self):
        for _ in range(3):
            server._tally_ai_crawler("/llms.txt", "Mozilla/5.0 (compatible; GPTBot/1.2)")
        for _ in range(2):
            server._tally_ai_crawler("/agent-card.json", "xAI-SearchBot/1.0")
        tally = server._ai_crawler_tally()
        self.assertEqual(tally["OpenAI"]["hits"], 3)
        self.assertEqual(tally["xAI"]["hits"], 2)

    def test_self_hits_are_not_counted(self):
        # Our own marked browser must never inflate the AI tally.
        with mock.patch.object(server, "_is_self", return_value=True):
            server._tally_ai_crawler("/llms.txt", "Mozilla/5.0 (compatible; GPTBot/1.2)")
        self.assertNotIn("OpenAI", server._ai_crawler_tally())

    def test_non_ai_hits_are_ignored(self):
        server._tally_ai_crawler("/", "Mozilla/5.0 (Windows NT 10.0) Chrome/120")
        server._tally_ai_crawler("/", "curl/8.7.1")
        self.assertEqual(server._ai_crawler_tally(), {})

    def test_missing_tally_file_yields_empty_not_crash(self):
        server._AI_TALLY_PATH = os.path.join(self.tmp, "does_not_exist.jsonl")
        self.assertEqual(server._ai_crawler_tally(), {})

    def test_tally_survives_across_reads(self):
        # The whole point: the counter is durable, independent of traffic.jsonl pruning.
        server._tally_ai_crawler("/llms.txt", "Mozilla/5.0 (compatible; DoubaoBot/1.0)")
        first = server._ai_crawler_tally()["Doubao"]["hits"]
        server._tally_ai_crawler("/llms.txt", "Mozilla/5.0 (compatible; DoubaoBot/1.0)")
        second = server._ai_crawler_tally()["Doubao"]["hits"]
        self.assertEqual(second, first + 1)


if __name__ == "__main__":
    unittest.main()
