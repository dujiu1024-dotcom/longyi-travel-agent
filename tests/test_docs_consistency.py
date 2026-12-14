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

try:  # Ed25519 tests need the production dependency; plain stdlib runs skip them
    import cryptography  # noqa: F401
    HAVE_CRYPTO = True
except ImportError:
    HAVE_CRYPTO = False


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


class PublishedFactsTest(unittest.TestCase):
    """Public footers and headline numbers must come from the served facts.

    A hand-written ``v1.2.2``/``1,632`` is how the footer fell three minor
    versions behind agent-card.json and the card count drifted 4.8x. The shells
    keep neutral ``—`` placeholders; deploy/stamp_site_facts.py fills them from
    STATIC_DIR/agent-card.json and APP_DIR/api/stats.json.
    """

    SHELLS = ("index.html", "cards.html", "visits.html", "verify.html",
              "api.html", "startups.html")

    def test_shells_do_not_hardcode_a_version(self):
        for name in self.SHELLS:
            text = read(name)
            self.assertNotRegex(text, r"v\d+\.\d+\.\d+</",
                                f"{name} still hard-codes a footer version")
            self.assertIn("data-site-version", text,
                          f"{name} has no version placeholder to stamp")

    def test_shells_do_not_hardcode_card_counts(self):
        for name in ("cards.html", "api.html"):
            text = read(name)
            for stale in ("1,632", ">597<", "1632"):
                self.assertNotIn(stale, text, f"{name} still hard-codes {stale}")

    def test_stamp_uses_the_published_version(self):
        import sitefacts
        version = sitefacts.version(ROOT)
        self.assertTrue(version, "agent-card.json has no version")
        self.assertEqual(version, json.loads(read("agent-card.json"))["version"])
        for name in self.SHELLS:
            stamped = sitefacts.stamp(read(name), {"version": version})
            self.assertIn(">v%s<" % version, stamped,
                          f"{name} did not receive the published version")

    def test_stamp_uses_stats_json_counts(self):
        import sitefacts
        stats = json.loads(read(os.path.join("api", "stats.json")))
        counts = sitefacts.counts(ROOT)
        self.assertIsNotNone(counts, "api/stats.json missing")
        self.assertEqual(counts["cards"], stats["cards"])
        self.assertEqual(counts["verified"], (stats.get("by_verify") or {}).get("verified", 0))
        page = sitefacts.stamp('<span data-cards>—</span><b data-verified>—</b>',
                               dict(counts, version="9.9.9"))
        self.assertIn('<span data-cards>%s</span>' % format(counts["cards"], ","), page)
        self.assertIn('<b data-verified>%s</b>' % format(counts["verified"], ","), page)

    def test_docs_do_not_restate_live_counts(self):
        for name in ("README.md", "DEPLOY.md"):
            text = read(name)
            for stale in ("5,926", "2,800", "48.4%", "1,632", "1632", "2,799"):
                self.assertNotIn(stale, text,
                                 f"{name} restates the stale live value {stale}")


class SignatureRecipeTest(unittest.TestCase):
    """The published verification steps must match what the signer did."""

    @unittest.skipUnless(HAVE_CRYPTO, "cryptography not installed")
    def test_documented_recipe_verifies_a_public_record(self):
        import copy
        import hashlib
        import tempfile

        import config
        import verification

        tmp = tempfile.TemporaryDirectory()
        saved = (config.SIGNING_KEY_PATH, config.SIGNING_KEY_ENC_PATH,
                 config.SIGNING_KEY_PASSPHRASE_FILE, config.SIGNING_KEYRING_PATH,
                 config.SIGNING_KEY_ENCRYPTED)
        try:
            config.SIGNING_KEY_PATH = os.path.join(tmp.name, "key.pem")
            config.SIGNING_KEY_ENC_PATH = os.path.join(tmp.name, "key.pem.enc")
            config.SIGNING_KEY_PASSPHRASE_FILE = os.path.join(tmp.name, "key.pass")
            config.SIGNING_KEYRING_PATH = os.path.join(tmp.name, "keys.json")
            config.SIGNING_KEY_ENCRYPTED = False
            verification._KEY_CACHE.clear()
            card = {"name": "Peer", "card_url": "https://peer.test/card.json",
                    "endpoint": "https://peer.test/a2a", "exchange": "sent",
                    "exchanged_at": "2026-12-15T00:00:00Z",
                    "first_seen": "2026-12-15T00:00:00Z",
                    "last_seen": "2026-12-15T00:00:00Z"}
            rec = verification.build_record(card)
            # What the server actually serves: citation added after signing and
            # the raw evidence attached after signing.
            rec["evidence"]["raw"] = {"note": "attached after signing"}
            pub = verification.public_record(rec)
            pub["citation"] = {"html": "<a>badge</a>", "page": "https://agent.test/v/x"}

            # Step 1 in the docs: drop signature, citation, sha256 and raw.
            hashed = copy.deepcopy(pub)
            for key in ("signature", "citation"):
                hashed.pop(key, None)
            hashed["evidence"].pop("sha256", None)
            hashed["evidence"].pop("raw", None)
            self.assertEqual(
                hashlib.sha256(verification.canonical(hashed)).hexdigest(),
                pub["evidence"]["sha256"])
            # The old recipe (remove signature only) must NOT match.
            old = copy.deepcopy(pub)
            old.pop("signature", None)
            self.assertNotEqual(
                hashlib.sha256(verification.canonical(old)).hexdigest(),
                pub["evidence"]["sha256"])

            # Step 3: the key comes from the keyring by signature.key_id.
            self.assertTrue(verification.verify_record(pub, verification.all_public_keys())["ok"])
        finally:
            (config.SIGNING_KEY_PATH, config.SIGNING_KEY_ENC_PATH,
             config.SIGNING_KEY_PASSPHRASE_FILE, config.SIGNING_KEYRING_PATH,
             config.SIGNING_KEY_ENCRYPTED) = saved
            verification._KEY_CACHE.clear()
            tmp.cleanup()


class TierHonestyTest(unittest.TestCase):
    """A record without a tier says so; it is never rendered as L1."""

    REC = {
        "id": "v_test",
        "subject": {"url": "https://peer.test/.well-known/agent-card.json", "name": "Peer"},
        "check": {"checked_at": "2026-12-15T00:00:00Z", "method": "a2a",
                  "result": "verified", "status": "verified",
                  "level": "endpoint_answered"},
        "claim": {"zh": "端点应答", "en": "endpoint answered"},
        "confidence": 0.75,
        "evidence": {"page": "https://agent.test/v/v_test",
                     "url": "https://agent.test/api/verifications/v_test.json",
                     "sha256": "a" * 64, "excerpt": "ok"},
        "signature": {"alg": "Ed25519", "key_id": "k", "value": "x"},
    }

    def test_page_shows_tier_not_recorded(self):
        import verification
        page = verification.render_page(self.REC)
        self.assertIn("层级未记录", page)
        self.assertIn('data-en="Tier not recorded"', page)

    def test_jsonld_omits_an_unknown_tier(self):
        import verification
        doc = verification.verification_jsonld(self.REC)
        names = {p["name"]: p["value"] for p in doc["additionalProperty"]}
        self.assertNotIn("verificationTier", names)

    def test_jsonld_keeps_a_recorded_tier(self):
        import verification
        rec = dict(self.REC, check=dict(self.REC["check"], tier="L2"))
        doc = verification.verification_jsonld(rec)
        names = {p["name"]: p["value"] for p in doc["additionalProperty"]}
        self.assertEqual(names["verificationTier"], "L2")


if __name__ == "__main__":
    unittest.main()
