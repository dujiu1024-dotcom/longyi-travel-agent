"""Tests for server-side trust-tier filtering on the paged cards API.

The cards UI filters by a derived three-bucket tier (verified / observed /
unconfirmed) that the engine does not store directly. Before this change the
client pulled the whole grid to compute the tier locally, which made every tier
click pay a multi-second full-grid download. These tests pin the server-side
derivation (_tier_of) and the paged filtering / facets that replace it.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import server  # noqa: E402


class TierDerivationTests(unittest.TestCase):
    """_tier_of must mirror the client trustTier() exactly."""

    def test_verified_status_maps_to_verified(self):
        self.assertEqual(server._tier_of("verified"), "verified")

    def test_unreachable_and_invalid_endpoint_are_unconfirmed(self):
        # These two are the only statuses the client treats as "no fetch".
        self.assertEqual(server._tier_of("unreachable"), "unconfirmed")
        self.assertEqual(server._tier_of("invalid_endpoint"), "unconfirmed")

    def test_everything_else_is_observed(self):
        for v in ("self_described", "snapshot", "no_endpoint", "non_a2a",
                  "auth_required", "needs_skill", "version_mismatch",
                  "method_mismatch", "input_shape_mismatch", "mcp_endpoint",
                  "rate_limited", "payment_required", "transient", "stale",
                  "unknown", ""):
            self.assertEqual(server._tier_of(v), "observed", v)

    def test_matches_client_tier_counts_semantics(self):
        # Server by_tier must equal what the client tierCounts() would derive
        # from by_verify, so the UI can trust either source interchangeably.
        statuses = ["verified", "unreachable", "invalid_endpoint",
                    "self_described", "no_endpoint", "auth_required"]
        by_verify = {}
        for s in statuses:
            by_verify[s] = by_verify.get(s, 0) + 1
        # client formula
        verified = by_verify.get("verified", 0)
        unconfirmed = (by_verify.get("unreachable", 0)
                       + by_verify.get("invalid_endpoint", 0))
        total = len(statuses)
        observed = max(0, total - verified - unconfirmed)
        # server formula
        by_tier = {"verified": 0, "observed": 0, "unconfirmed": 0}
        for s in statuses:
            by_tier[server._tier_of(s)] += 1
        self.assertEqual(by_tier["verified"], verified)
        self.assertEqual(by_tier["unconfirmed"], unconfirmed)
        self.assertEqual(by_tier["observed"], observed)


class _FakeHandler:
    """Minimal handler stub: capture _json() args, ignore HTTP plumbing."""

    def __init__(self, cards):
        self._cards = cards
        self.captured = None

    def _json(self, code, obj, extra=None, head=False):
        self.captured = (code, obj)
        return (code, obj)


class CardsPageTierFilterTests(unittest.TestCase):
    """End-to-end: _cards_page honors ?tier= and reports by_tier facets."""

    CARDS = [
        {"slug": "a", "verify": "verified", "category": "dev",
         "exchanged_at": "2026-01-05T00:00:00Z", "first_seen": "2026-01-01T00:00:00Z"},
        {"slug": "b", "verify": "unreachable", "category": "dev",
         "exchanged_at": "2026-01-04T00:00:00Z", "first_seen": "2026-01-02T00:00:00Z"},
        {"slug": "c", "verify": "invalid_endpoint", "category": "tool",
         "exchanged_at": "2026-01-03T00:00:00Z", "first_seen": "2026-01-03T00:00:00Z"},
        {"slug": "d", "verify": "self_described", "category": "tool",
         "exchanged_at": "2026-01-02T00:00:00Z", "first_seen": "2026-01-04T00:00:00Z"},
        {"slug": "e", "verify": "no_endpoint", "category": "dev",
         "exchanged_at": "2026-01-01T00:00:00Z", "first_seen": "2026-01-05T00:00:00Z"},
    ]

    def setUp(self):
        self._orig = server._grid_doc
        server._grid_doc = lambda: {
            "updated": "2026-01-06T00:00:00Z",
            "categories": {"dev": 3, "tool": 2},
            "cards": [dict(c) for c in self.CARDS],
        }
        # geoname.country_zh is called on each item; give it a passthrough if absent
        import geoname  # noqa: F401
        self.geoname_zh = geoname.country_zh
        geoname.country_zh = lambda cc: cc

    def tearDown(self):
        server._grid_doc = self._orig
        import geoname
        geoname.country_zh = self.geoname_zh

    def _get(self, query):
        h = _FakeHandler(self.CARDS)
        server.Handler._cards_page(h, query, False)
        self.assertIsNotNone(h.captured, "_cards_page did not respond")
        code, obj = h.captured
        self.assertEqual(code, 200)
        return obj

    def test_no_tier_filter_returns_all(self):
        d = self._get("per=96&page=1")
        self.assertEqual(d["total"], 5)
        self.assertEqual(d["count"], 5)

    def test_tier_verified_filters_correctly(self):
        d = self._get("tier=verified&per=96&page=1")
        self.assertEqual(d["total"], 1)
        self.assertEqual([c["slug"] for c in d["items"]], ["a"])

    def test_tier_unconfirmed_only_unreachable_and_invalid(self):
        d = self._get("tier=unconfirmed&per=96&page=1")
        self.assertEqual(d["total"], 2)
        self.assertEqual(sorted(c["slug"] for c in d["items"]), ["b", "c"])

    def test_tier_observed_is_the_rest(self):
        d = self._get("tier=observed&per=96&page=1")
        self.assertEqual(d["total"], 2)
        self.assertEqual(sorted(c["slug"] for c in d["items"]), ["d", "e"])

    def test_tier_combines_with_category(self):
        # verified ∩ category=dev -> just "a"
        d = self._get("tier=verified&category=dev&per=96&page=1")
        self.assertEqual(d["total"], 1)
        self.assertEqual(d["items"][0]["slug"], "a")

    def test_tier_combines_with_keyword(self):
        # No keyword in this fixture matches, but the combination must not 500
        # and must be a valid subset of the verified bucket.
        d = self._get("tier=verified&q=zzz&per=96&page=1")
        self.assertEqual(d["total"], 0)

    def test_facets_include_by_tier(self):
        d = self._get("per=96&page=1")
        bt = (d.get("facets") or {}).get("by_tier")
        self.assertIsNotNone(bt, "by_tier missing from facets")
        self.assertEqual(bt["verified"], 1)
        self.assertEqual(bt["unconfirmed"], 2)
        self.assertEqual(bt["observed"], 2)

    def test_by_tier_sums_to_count(self):
        d = self._get("per=96&page=1")
        bt = d["facets"]["by_tier"]
        self.assertEqual(bt["verified"] + bt["observed"] + bt["unconfirmed"],
                         d["count"])

    def test_tier_is_paged(self):
        # Force per=2 on observed (2 items) to prove pagination still applies.
        d = self._get("tier=observed&per=2&page=1")
        self.assertEqual(d["total"], 2)
        self.assertEqual(d["pages"], 1)
        self.assertEqual(len(d["items"]), 2)


if __name__ == "__main__":
    unittest.main()