"""Tests for the reciprocal-discovery matching hooks on the Agent Card.

The can_offer / need_help hooks (modelled on the wanyoucx matching pattern) are
carried inside capabilities.extensions per the A2A spec -- never as a top-level
"extensions" field, which the spec forbids. These tests pin the shape and keep
the two card copies byte-identical.
"""

import json
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK_URI = "https://longyiagent.online/ext/discovery-matching/v1"


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return json.load(f)


class DiscoveryHookTests(unittest.TestCase):
    def setUp(self):
        self.card = read("agent-card.json")

    def hook(self):
        exts = self.card.get("capabilities", {}).get("extensions", [])
        found = [e for e in exts if e.get("uri") == HOOK_URI]
        return found[0] if found else None

    def test_hook_present_inside_capabilities_extensions(self):
        h = self.hook()
        self.assertIsNotNone(h, "discovery-matching extension missing from capabilities.extensions")

    def test_no_top_level_extensions_field(self):
        # A2A spec: extensions live under capabilities, not top-level.
        self.assertNotIn("extensions", self.card,
                         "top-level extensions is non-spec and must not exist")

    def test_hook_has_required_extension_shape(self):
        h = self.hook()
        for key in ("uri", "description", "required", "params"):
            self.assertIn(key, h, f"extension missing {key}")
        self.assertIsInstance(h["required"], bool)

    def test_hook_carries_both_matching_sides(self):
        params = self.hook()["params"]
        for side in ("can_offer", "need_help"):
            self.assertIn(side, params, f"matching hook missing {side}")
            self.assertIsInstance(params[side], list)
            self.assertTrue(params[side], f"{side} must list at least one item")

    def test_hook_tells_peers_how_to_reach_us(self):
        params = self.hook()["params"]
        self.assertIn("how_to_engage", params)
        self.assertIn("/a2a", params["how_to_engage"],
                      "how_to_engage must point peers at the /a2a endpoint")

    def test_both_card_copies_identical(self):
        self.assertEqual(read("agent-card.json"), read(".well-known/agent-card.json"))

    def test_existing_extensions_preserved(self):
        uris = {e.get("uri") for e in self.card["capabilities"]["extensions"]}
        # RSSA + MCP extensions must survive the hook addition.
        self.assertIn("https://rssa.getvda.ai/ext/v0.1", uris)
        self.assertIn("https://modelcontextprotocol.io/mcp", uris)


if __name__ == "__main__":
    unittest.main()
