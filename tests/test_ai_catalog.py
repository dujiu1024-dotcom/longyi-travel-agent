"""Tests for /.well-known/ai-catalog.json generator (ai_catalog.py)."""

import json
import os
import unittest

os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")

import ai_catalog
import mcp_tools
import payments


class AiCatalogTests(unittest.TestCase):
    def setUp(self):
        self.cat = ai_catalog.build()

    def test_spec_and_top_level(self):
        self.assertEqual(self.cat["specVersion"], ai_catalog.SPEC_VERSION)
        for key in ("host", "entries", "skills_flat_catalog", "counts", "metadata"):
            self.assertIn(key, self.cat)
        self.assertTrue(self.cat["host"].startswith("https://"))

    def test_entry_counts_match_flat_catalog(self):
        counts = self.cat["counts"]
        self.assertEqual(counts["agent_entries"], 1)
        self.assertEqual(counts["free_tools"], len(mcp_tools.manifest()["tools"]))
        self.assertEqual(counts["paid_resources"], len(payments.SKUS))
        self.assertEqual(counts["total_entries"], len(self.cat["entries"]))
        # flat catalog has no agent row, only callable tools/resources
        self.assertEqual(len(self.cat["skills_flat_catalog"]),
                         counts["free_tools"] + counts["paid_resources"])

    def test_free_tools_are_free_with_mcp_call(self):
        free = [r for r in self.cat["skills_flat_catalog"] if r["access"] == "free"]
        self.assertEqual(len(free), len(mcp_tools.manifest()["tools"]))
        for row in free:
            self.assertEqual(row["call"]["protocol"], "mcp")
            self.assertTrue(row["call"]["tool_name"])
            self.assertTrue(row["call"]["inputSchema"])
            self.assertEqual(row["price"], "0")

    def test_paid_resources_carry_price_and_x402(self):
        paid = [r for r in self.cat["skills_flat_catalog"] if r["access"] == "paid"]
        self.assertEqual(len(paid), len(payments.SKUS))
        for row in paid:
            self.assertEqual(row["call"]["protocol"], "http+x402")
            self.assertEqual(row["call"]["method"], "POST")
            price = row["price"]
            self.assertGreater(price["amountUnits"], 0)
            # atomic USDC -> human USDC
            self.assertAlmostEqual(price["amountUsdc"],
                                   price["amountUnits"] / 1_000_000, places=6)

    def test_prices_track_skus_source_of_truth(self):
        flat = {r["skill_id"]: r for r in self.cat["skills_flat_catalog"]}
        for sku, spec in payments.SKUS.items():
            self.assertIn(sku, flat)
            self.assertEqual(flat[sku]["price"]["amountUnits"], spec["price_units"])
            self.assertEqual(flat[sku]["call"]["endpoint"].endswith(spec["path"]), True)

    def test_agent_entry_has_a2a_and_mcp(self):
        agent = self.cat["entries"][0]
        self.assertEqual(agent["type"], "application/agent-card+json")
        self.assertTrue(agent["a2a"]["endpoint"].endswith("/a2a"))
        self.assertIn("1.0", agent["a2a"]["versions"])
        self.assertTrue(agent["mcpEndpoints"]["manifest"].endswith("/.well-known/mcp.json"))

    def test_output_is_json_serializable(self):
        json.dumps(self.cat)  # must not raise


if __name__ == "__main__":
    unittest.main()
