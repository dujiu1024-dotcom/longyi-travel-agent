"""FAQPage JSON-LD + llms.txt citation block must carry >=15 Q&A each.

Search / RAG engines (ChatGPT, Perplexity, Doubao, Kimi, ...) harvest FAQPage
structured data and llms.txt 'Questions this site answers' blocks to decide
which site to cite for a recommendation-style query. This guards the citation
surface: every answer must be non-empty, name real endpoints, and cover both
recommendation ('which/where/find') and comparison ('difference') intents.
"""

import json
import os
import re
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
MIN_QUESTIONS = 15

RECOMMEND_RE = re.compile(
    r"\b(where|which|find|list|directory|how do i|can i)\b"
    r"|哪里|哪些|怎么|如何|在哪|找",
    re.I,
)
COMPARE_RE = re.compile(r"\bdifference|vs\b|区别|对比|比较", re.I)


def _faq_page():
    html = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
    blocks = re.findall(
        r'<script type="application/ld\+json">(.*?)</script>', html, re.S
    )
    faq_blocks = [b for b in blocks if '"FAQPage"' in b]
    assert len(faq_blocks) == 1, f"expected 1 FAQPage block, got {len(faq_blocks)}"
    return json.loads(faq_blocks[0])


def _llms_questions():
    txt = open(os.path.join(ROOT, "llms.txt"), encoding="utf-8").read()
    section = re.search(
        r"## Questions this site answers.*?\n(.*?)(?=\n## )", txt, re.S
    )
    assert section, "llms.txt missing 'Questions this site answers' block"
    return [ln for ln in section.group(1).splitlines() if ln.strip().startswith("- ")]


class FaqJsonLdTests(unittest.TestCase):
    def setUp(self):
        self.page = _faq_page()
        self.questions = self.page["mainEntity"]

    def test_page_type_is_faqpage(self):
        self.assertEqual(self.page["@type"], "FAQPage")

    def test_at_least_min_questions(self):
        self.assertGreaterEqual(len(self.questions), MIN_QUESTIONS)

    def test_every_question_has_name_and_nonempty_answer(self):
        for q in self.questions:
            self.assertEqual(q["@type"], "Question")
            self.assertTrue(q.get("name", "").strip(), f"empty name: {q}")
            ans = q.get("acceptedAnswer", {})
            self.assertEqual(ans.get("@type"), "Answer")
            self.assertTrue(ans.get("text", "").strip(), f"empty answer: {q['name']}")

    def test_unique_question_names(self):
        names = [q["name"] for q in self.questions]
        self.assertEqual(len(names), len(set(names)), "duplicate question names")

    def test_answers_embed_real_endpoints(self):
        for q in self.questions:
            text = q["acceptedAnswer"]["text"]
            self.assertIn("longyiagent.online", text, f"no site link: {q['name']}")

    def test_covers_recommendation_intent(self):
        hits = [q["name"] for q in self.questions if RECOMMEND_RE.search(q["name"])]
        self.assertGreaterEqual(
            len(hits), 4, f"too few recommendation-style questions: {hits}"
        )

    def test_covers_comparison_intent(self):
        hits = [q["name"] for q in self.questions if COMPARE_RE.search(q["name"])]
        self.assertTrue(hits, "no comparison-style question (A2A vs MCP)")

    def test_every_answer_is_visible_in_static_html(self):
        html = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        block = re.search(r"<!--SEO_FAQ_START-->(.*?)<!--SEO_FAQ_END-->", html, re.S)
        self.assertIsNotNone(block, "visible FAQ block is missing")
        visible = block.group(1)
        for q in self.questions:
            answer = q["acceptedAnswer"]["text"]
            # The visible English answer is HTML-escaped and must be present in
            # the initial response, not only inside machine-readable JSON-LD.
            import html as html_lib
            self.assertIn(html_lib.escape(answer), visible, q["name"])
            self.assertIn(html_lib.escape(q["name"]), visible, q["name"])
        self.assertNotIn("5,799", html, "stale hard-coded directory count in FAQ")


class VerifyFaqTests(unittest.TestCase):
    """The verification page must answer 'how do I check this record' in text.

    Search and RAG engines quote the record page far more often than the home
    page for verification-intent queries, so the page needs its own FAQPage
    block plus the same answers in the initial HTML.
    """

    MIN_VERIFY_QUESTIONS = 8

    def setUp(self):
        self.html = open(os.path.join(ROOT, "verify.html"), encoding="utf-8").read()
        blocks = re.findall(
            r'<script type="application/ld\+json">(.*?)</script>', self.html, re.S
        )
        faq_blocks = [b for b in blocks if '"FAQPage"' in b]
        self.assertEqual(len(faq_blocks), 1, "verify.html needs one FAQPage block")
        self.page = json.loads(faq_blocks[0])
        self.questions = self.page["mainEntity"]

    def test_page_type_is_faqpage(self):
        self.assertEqual(self.page["@type"], "FAQPage")

    def test_at_least_min_questions(self):
        self.assertGreaterEqual(len(self.questions), self.MIN_VERIFY_QUESTIONS)

    def test_unique_question_names(self):
        names = [q["name"] for q in self.questions]
        self.assertEqual(len(names), len(set(names)), "duplicate question names")

    def test_every_answer_names_a_real_endpoint(self):
        for q in self.questions:
            self.assertEqual(q["@type"], "Question")
            text = q.get("acceptedAnswer", {}).get("text", "")
            self.assertTrue(text.strip(), f"empty answer: {q['name']}")
            self.assertIn("longyiagent.online", text, f"no site link: {q['name']}")

    def test_covers_record_integrity_and_citation(self):
        names = " ".join(q["name"] for q in self.questions).lower()
        self.assertIn("altered", names, "no answer on checking record integrity")
        self.assertIn("cite", names, "no answer on citing a record")

    def test_every_answer_is_visible_in_static_html(self):
        import html as html_lib

        block = re.search(r"<!--VERIFY_FAQ_START-->(.*?)<!--VERIFY_FAQ_END-->",
                          self.html, re.S)
        self.assertIsNotNone(block, "visible verify FAQ block is missing")
        visible = block.group(1)
        for q in self.questions:
            answer = q["acceptedAnswer"]["text"]
            self.assertIn(html_lib.escape(q["name"]), visible, q["name"])
            self.assertIn(html_lib.escape(answer), visible, q["name"])

    def test_page_declares_canonical(self):
        self.assertIn('rel="canonical" href="https://longyiagent.online/verify.html"',
                      self.html)


class LlmsQuestionsTests(unittest.TestCase):
    def test_at_least_min_question_lines(self):
        lines = _llms_questions()
        self.assertGreaterEqual(len(lines), MIN_QUESTIONS)

    def test_question_lines_reference_endpoints(self):
        lines = _llms_questions()
        with_endpoints = [ln for ln in lines if "/api/" in ln or "longyiagent.online" in ln]
        self.assertGreaterEqual(
            len(with_endpoints),
            12,
            "most citation lines should name a real endpoint",
        )


if __name__ == "__main__":
    unittest.main()
