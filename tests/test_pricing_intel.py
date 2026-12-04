import unittest

import pricing_intel


def card(url, price, verify="verified", category="payments", checked="2026-12-04T00:00:00Z"):
    return {"card_url": url, "name": url.rsplit("/", 1)[-1], "endpoint": url,
            "price": price, "verify": verify, "category": category, "last_checked": checked}


class ParsePriceTest(unittest.TestCase):
    def test_modes(self):
        cases = {
            "$0.02 per call": (0.02, "per_call"),
            "0.01 USDC": (0.01, "fixed"),
            "1 USDC": (1.0, "fixed"),
            "x402": (None, "x402_unspecified"),
            "$0.00": (0.0, "free"),
            "$5 per month": (5.0, "per_month"),
        }
        for raw, (amount, mode) in cases.items():
            with self.subTest(raw=raw):
                p = pricing_intel.parse_price(raw)
                self.assertEqual(p["usdc"], amount)
                self.assertEqual(p["mode"], mode)

    def test_empty(self):
        self.assertEqual(pricing_intel.parse_price(""), {"raw": None, "usdc": None, "mode": None})


class BuildTest(unittest.TestCase):
    def test_filters_dead_and_unverified(self):
        cards = [
            card("https://a/1", "$0.02 per call"),
            card("https://a/2", "$0.01 per call"),
            card("https://a/3", "x402"),
            card("https://a/4", "$0.03", verify="self_described"),
            card("https://a/5", None),
        ]
        out = pricing_intel.build(cards, {"https://a/1", "https://a/2", "https://a/3"},
                                  category=None, limit=10)
        self.assertEqual(out["coverage"]["total_cards"], 5)
        self.assertEqual(out["coverage"]["priced_cards"], 4)
        self.assertEqual(out["coverage"]["verified_priced"], 3)
        self.assertEqual(out["coverage"]["usable"], 3)
        self.assertEqual(out["summary"]["count"], 3)
        self.assertEqual(out["summary"]["numeric_count"], 2)
        self.assertEqual(out["summary"]["modes"]["x402_unspecified"], 1)
        self.assertEqual(out["summary"]["per_call"]["count"], 2)
        self.assertEqual(out["summary"]["per_call"]["median"], 0.015)
        self.assertEqual({i["card_url"] for i in out["items"]},
                         {"https://a/1", "https://a/2", "https://a/3"})

    def test_category_filter_keeps_global_coverage(self):
        cards = [card("https://a/1", "$0.02", category="payments"),
                 card("https://a/2", "$0.01", category="trust")]
        out = pricing_intel.build(cards, {"https://a/1", "https://a/2"},
                                  category="trust", limit=10)
        self.assertEqual(out["coverage"]["usable"], 2)
        self.assertEqual(out["coverage"]["filtered_usable"], 1)
        self.assertEqual(out["summary"]["count"], 1)
        self.assertEqual(out["items"][0]["card_url"], "https://a/2")

    def test_alive_urls_prefers_latest_probe(self):
        class Con:
            def execute(self, sql):
                if "host_probe" in sql:
                    return [("https://a/1", "valid"), ("https://a/2", "blocked")]
                return [("https://a/2", "verified"), ("https://a/2", "unreachable")]
        self.assertEqual(pricing_intel.alive_urls(Con()), {"https://a/1", "https://a/2"})


if __name__ == "__main__":
    unittest.main()
