"""Anti-drift tests: every machine document must agree with the code.

The single source is machine_schema, which re-exports status.STATUS (18
statuses) and capability.TIERS / capability.AUTH_STATUSES.  If any document
lists an extra/missing status, tier or authorization value, or the OpenAPI
contract drifts, the build fails here.
"""
import json
import os
import re
import unittest

import capability
import machine_schema as schema
import status

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DOCS = ("llms.txt", "llms-full.txt", "for-ai.md", "openapi.json")


def read(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return f.read()


def mentions(text, token):
    return bool(re.search(r"(?<![A-Za-z0-9_])" + re.escape(token) + r"(?![A-Za-z0-9_])", text))


class VocabularyTest(unittest.TestCase):
    def test_code_has_exactly_18_statuses(self):
        self.assertEqual(len(status.STATUS), 18)
        self.assertEqual(len(status.ORDER), 18)
        self.assertEqual(set(status.STATUS), set(status.ORDER))

    def test_single_source_reexports_the_engine(self):
        self.assertEqual(tuple(schema.STATUS_ORDER), tuple(status.ORDER))
        self.assertEqual(schema.STATUS_KEYS, frozenset(status.STATUS))
        self.assertEqual(tuple(schema.TIER_ORDER), tuple(capability.TIERS))
        self.assertEqual(tuple(schema.AUTH_STATUSES), tuple(capability.AUTH_STATUSES))

    def test_every_document_lists_every_status(self):
        for doc in DOCS:
            text = read(doc)
            found = {k for k in schema.STATUS_ORDER if mentions(text, k)}
            self.assertEqual(found, set(schema.STATUS_ORDER),
                             f"{doc} is missing statuses: {sorted(set(schema.STATUS_ORDER) - found)}")
            extra = {name for name in re.findall(r"`([a-z][a-z0-9_]+)`", text)
                     if name.endswith(("_mismatch", "_required", "_limited", "_endpoint",
                                       "_described", "_node", "_dormant"))
                     and name not in schema.STATUS_KEYS
                     and name != "not_a2a"}  # check.result value, not a card status
            self.assertFalse(extra, f"{doc} invents status-like keys: {sorted(extra)}")

    def test_status_labels_match_code(self):
        for doc in ("llms.txt", "for-ai.md"):
            text = read(doc)
            for key, meta in schema.STATUS.items():
                self.assertTrue(mentions(text, key), f"{doc} misses {key}")
                self.assertIn(meta[0], text, f"{doc} uses a stale zh label for {key}")
                self.assertIn(meta[1], text, f"{doc} uses a stale en label for {key}")

    def test_old_names_are_marked_renamed(self):
        for doc in ("llms.txt", "llms-full.txt", "for-ai.md"):
            text = read(doc)
            for old, (new, _zh, _en) in schema.STATUS_RENAMES.items():
                if old in ("ok", "self", "down", "auth", "proto", "version", "method"):
                    continue  # short legacy keys are covered by the mapping table
                self.assertIn(old, text, f"{doc} does not mention renamed label {old}")
                self.assertIn(new, text, f"{doc} does not map {old} to {new}")


class AgentCardTest(unittest.TestCase):
    def test_legacy_well_known_card_is_identical_to_canonical(self):
        with open(os.path.join(ROOT, "agent-card.json"), "rb") as f:
            canonical = json.load(f)
        for rel in (".well-known/agent-card.json", ".well-known/agent.json"):
            with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
                card = json.load(f)
            self.assertEqual(card, canonical, f"{rel} drifted from agent-card.json")
            self.assertEqual(card["url"], "https://longyiagent.online/a2a")


class OpenAPITest(unittest.TestCase):
    def setUp(self):
        self.doc = json.loads(read("openapi.json"))
        self.schemas = self.doc["components"]["schemas"]

    def test_api_version_matches_schema(self):
        self.assertEqual(self.doc["info"]["version"], schema.API_VERSION)
        self.assertEqual(self.doc["info"]["x-api-version"], schema.API_VERSION)
        self.assertEqual(self.doc["info"]["x-status-vocabulary-version"],
                         schema.STATUS_VOCABULARY_VERSION)

    def test_status_enum_is_exact(self):
        self.assertEqual(self.schemas["Status"]["enum"], list(schema.STATUS_ORDER))

    def test_tier_enum_is_exact(self):
        self.assertEqual(self.schemas["Tier"]["enum"], list(schema.TIER_ORDER))

    def test_authorization_enum_is_exact(self):
        self.assertEqual(self.schemas["Authorization"]["enum"], list(schema.AUTH_STATUSES))

    def test_card_schema_has_every_documented_field(self):
        props = set(self.schemas["Card"]["properties"])
        documented = {name for name, _type, where, _meaning in schema.CARD_FIELDS
                      if where in ("cards", "cards/grid")}
        missing = documented - props
        self.assertFalse(missing, f"openapi Card is missing: {sorted(missing)}")

    def test_grid_fields_are_card_fields(self):
        card_names = {f[0] for f in schema.CARD_FIELDS}
        self.assertFalse(set(schema.GRID_FIELDS) - card_names,
                         f"grid-only fields were not documented: {set(schema.GRID_FIELDS) - card_names}")

    def test_verification_check_has_every_documented_field(self):
        props = set(self.schemas["VerificationCheck"]["properties"])
        documented = {name.split(".", 1)[1] for name, _t, _m in schema.VERIFICATION_FIELDS
                      if name.startswith("check.")}
        self.assertFalse(documented - props,
                         f"openapi VerificationCheck is missing: {sorted(documented - props)}")

    def test_key_paths_exist(self):
        for path in ("/api/cards", "/api/cards.json", "/api/verifications.json",
                     "/api/verifications/{id}.json", "/api/verify", "/api/stats.json",
                     "/api/grid.json", "/healthz", "/.well-known/verification-key.json"):
            self.assertIn(path, self.doc["paths"], f"openapi.json misses {path}")


class DocumentationTest(unittest.TestCase):
    def test_every_tier_is_documented(self):
        for doc in ("llms.txt", "llms-full.txt", "for-ai.md"):
            text = read(doc)
            for tier, meta in schema.VERIFICATION_LAYERS.items():
                self.assertIn(tier, text, f"{doc} misses tier {tier}")
                self.assertIn(meta["zh"], text, f"{doc} misses tier label {meta['zh']}")

    def test_every_authorization_state_is_documented(self):
        for doc in ("llms.txt", "llms-full.txt", "for-ai.md"):
            text = read(doc)
            found = {a for a in schema.AUTH_STATUSES if mentions(text, a)}
            self.assertEqual(found, set(schema.AUTH_STATUSES),
                             f"{doc} misses authorization states: {sorted(set(schema.AUTH_STATUSES) - found)}")

    def test_every_field_is_documented(self):
        for doc in ("llms-full.txt", "for-ai.md"):
            text = read(doc)
            missing = {name for name, _t, where, _m in schema.CARD_FIELDS
                       if where in ("cards", "cards/grid") and not mentions(text, name)}
            self.assertFalse(missing, f"{doc} misses card fields: {sorted(missing)}")
            missing_v = {name for name, _t, _m in schema.VERIFICATION_FIELDS if not mentions(text, name)}
            self.assertFalse(missing_v, f"{doc} misses verification fields: {sorted(missing_v)}")

    def test_machine_entries_are_listed(self):
        for doc in ("llms-full.txt", "for-ai.md"):
            text = read(doc)
            for entry in schema.MACHINE_ENTRIES:
                self.assertIn(entry["path"], text, f"{doc} misses machine entry {entry['path']}")

    def test_api_version_is_visible(self):
        for doc in ("llms.txt", "llms-full.txt", "for-ai.md"):
            self.assertIn(schema.API_VERSION, read(doc), f"{doc} does not show API version")

    def test_agent_card_is_accurate(self):
        card = json.loads(read("agent-card.json"))
        self.assertTrue(card["url"].startswith("https://longyiagent.online/a2a"))
        self.assertEqual(card["documentationUrl"], "https://longyiagent.online/llms.txt")
        ids = [s["id"] for s in card["skills"]]
        self.assertEqual(len(ids), len(set(ids)), "duplicate skill ids")
        self.assertEqual(set(ids), {"capability-inquiry", "agent-lookup", "agent-verification",
                                    "journey-digest", "card-exchange", "paid-card-lookup",
                                    "paid-card-verify", "paid-stats-snapshot", "paid-batch-status",
                                    "paid-x402-check", "paid-pricing-intel"})
        paid = [s for s in card["skills"] if s.get("paid")]
        self.assertEqual(len(paid), 6)
        for s in paid:
            self.assertIn(s["pricing"]["unit"], ("per_call", "per_item"))
            self.assertIn("EIP-3009", s["pricing"]["settlement"])
            self.assertEqual(s["pricing"]["currency"], "USDC")
        for tier in schema.TIER_ORDER:
            self.assertIn(tier, card["description"], f"agent-card.json description misses {tier}")
        versions = {i.get("protocolVersion") for i in card.get("supportedInterfaces", [])}
        self.assertTrue({"0.3.0", "1.0"} <= versions, versions)
        exts = {e.get("uri"): e for e in card.get("capabilities", {}).get("extensions", [])}
        mcp = exts.get("https://modelcontextprotocol.io/mcp")
        self.assertIsNotNone(mcp, "agent-card.json misses the MCP extension")
        self.assertEqual(mcp["params"]["url"], "https://longyiagent.online/mcp")
        self.assertEqual(mcp["params"]["manifest"],
                         "https://longyiagent.online/.well-known/mcp.json")
        self.assertNotIn("MCP", {i.get("protocolBinding") for i in card["supportedInterfaces"]})
        # A2A spec: capabilities.extensions must be an ARRAY of {uri,description,required,params}
        self.assertIsInstance(card.get("capabilities", {}).get("extensions"), list,
                              "capabilities.extensions must be a list per A2A spec")
        self.assertNotIn("extensions", card,
                         "non-spec top-level extensions must be removed")

    def test_well_known_card_is_the_same(self):
        self.assertEqual(read("agent-card.json"), read(".well-known/agent-card.json"))

    def test_generated_snapshot_fields_are_documented(self):
        """The checked-in api/*.json snapshots must not grow undocumented fields."""
        card_names = {f[0] for f in schema.CARD_FIELDS}
        path = os.path.join(ROOT, "api", "cards.json")
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                doc = json.load(f)
            if doc.get("cards"):
                unknown = set(doc["cards"][0]) - card_names
                self.assertFalse(unknown, f"api/cards.json has undocumented fields: {sorted(unknown)}")
        gpath = os.path.join(ROOT, "api", "grid.json")
        if os.path.exists(gpath):
            with open(gpath, encoding="utf-8") as f:
                grid = json.load(f)
            unknown = set(grid.get("fields") or []) - card_names
            self.assertFalse(unknown, f"api/grid.json has undocumented fields: {sorted(unknown)}")


if __name__ == "__main__":
    unittest.main()
