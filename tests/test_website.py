"""Regression tests: a card's website comes from what the card declares.

The crawler used to fall back to the endpoint or the card URL, so a registry
(card_url on the directory) had its own host written into the agent's website.
That made directories pose as the agent and polluted domain statistics.
"""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

os.environ.setdefault("VERIFICATION_KEY_PATH", os.path.join(tempfile.mkdtemp(), "test_key.pem"))
os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")

import exchange  # noqa: E402

CARD_URL = "https://for.you.com/api/a2a/search-signal"
SOURCE = "for.you.com"


class WebsiteProvenanceTests(unittest.TestCase):
    def test_card_website_field_wins(self):
        card = {"name": "A", "website": "https://a.example/site",
                "provider": {"organization": "P", "url": "https://p.example"}}
        out = exchange.summarize(card, CARD_URL, SOURCE)
        self.assertEqual(out["website"], "https://a.example/site")
        self.assertEqual(out["website_basis"], "website")

    def test_homepage_field(self):
        out = exchange.summarize({"name": "A", "homepage": "https://a.example"},
                                 CARD_URL, SOURCE)
        self.assertEqual(out["website"], "https://a.example")
        self.assertEqual(out["website_basis"], "homepage")

    def test_provider_url_goes_to_provider_site(self):
        """provider.url is the operator/platform site, not the agent's own website."""
        card = {"name": "A", "provider": {"organization": "P", "url": "https://op.example/docs"}}
        out = exchange.summarize(card, CARD_URL, SOURCE)
        self.assertIsNone(out["website"])
        self.assertIsNone(out["website_basis"])
        self.assertEqual(out["provider_site"], "https://op.example/docs")

    def test_explicit_website_and_provider_site_coexist(self):
        card = {"name": "A", "website": "https://a.example",
                "provider": {"organization": "P", "url": "https://op.example"}}
        out = exchange.summarize(card, CARD_URL, SOURCE)
        self.assertEqual(out["website"], "https://a.example")
        self.assertEqual(out["provider_site"], "https://op.example")

    def test_documentation_url_is_declared(self):
        out = exchange.summarize({"name": "A", "documentationUrl": "https://docs.example/x"},
                                 CARD_URL, SOURCE)
        self.assertEqual(out["website"], "https://docs.example/x")
        self.assertEqual(out["website_basis"], "documentationUrl")

    def test_no_declared_site_stays_empty(self):
        """The endpoint and card_url are provenance, never a website."""
        card = {"name": "Search Signal", "url": CARD_URL,
                "supportedInterfaces": [{"url": CARD_URL}]}
        out = exchange.summarize(card, CARD_URL, SOURCE)
        self.assertIsNone(out["website"])
        self.assertIsNone(out["website_basis"])
        self.assertEqual(out["card_url"], CARD_URL)
        self.assertEqual(out["source"], SOURCE)

    def test_enrich_never_invents_or_refills(self):
        cards = [{"name": "x", "category": "directory", "country_basis": "content",
                  "country_checked": True, "website": None,
                  "endpoint": CARD_URL, "card_url": CARD_URL}]
        exchange.enrich(cards)
        self.assertIsNone(cards[0]["website"])

    def test_enrich_only_normalizes_a_declared_site(self):
        cards = [{"name": "x", "category": "directory", "country_basis": "content",
                  "country_checked": True, "website": "https://a.example/api/v1",
                  "endpoint": CARD_URL, "card_url": CARD_URL}]
        exchange.enrich(cards)
        self.assertEqual(cards[0]["website"], "https://a.example")


if __name__ == "__main__":
    unittest.main()
