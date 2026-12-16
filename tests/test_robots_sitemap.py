"""robots.txt must keep the evidence surface crawlable, and the credential
sitemap shard must hold only the stable latest aliases (never a frozen version)."""
import os
import re
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import exchange  # noqa: E402

ROBOTS = os.path.join(ROOT, "robots.txt")
ALIAS = "v_0123456789abcdef"
# Exactly what gets cited: blocking any of these defeats the point of the site.
EVIDENCE = (
    "/.well-known/verification-key.json",
    "/.well-known/mcp.json",
    "/v/" + ALIAS,
    "/a/example.html",
    "/api/verify",
    "/api/verifications/" + ALIAS + ".json",
    "/sitemap.xml",
    "/sitemap_index.xml",
    "/sitemap-verifications.xml",
    "/llms.txt",
    "/for-ai.md",
)


def rules():
    out = []
    with open(ROBOTS, encoding="utf-8") as f:
        for line in f:
            line = line.split("#")[0].strip()
            if line.startswith(("Allow:", "Disallow:")):
                action, _, path = line.partition(":")
                out.append((action, path.strip()))
    return out


class RobotsEvidenceTests(unittest.TestCase):
    def test_evidence_paths_are_not_blocked(self):
        disallow = [p for a, p in rules() if a == "Disallow"]
        for path in EVIDENCE:
            blocked = [d for d in disallow if path.startswith(d)]
            self.assertEqual(blocked, [], "%s is blocked by %r" % (path, blocked))

    def test_no_blanket_api_disallow(self):
        disallow = [p for a, p in rules() if a == "Disallow"]
        self.assertNotIn("/api", disallow, "a bare Disallow: /api kills every evidence endpoint")
        self.assertNotIn("/api/", disallow)

    def test_allow_comes_before_disallow(self):
        actions = [a for a, _ in rules()]
        self.assertIn("Allow", actions)
        last_allow = max(i for i, a in enumerate(actions) if a == "Allow")
        first_disallow = min(i for i, a in enumerate(actions) if a == "Disallow")
        self.assertLess(last_allow, first_disallow)

    def test_bulk_exports_stay_blocked(self):
        disallow = [p for a, p in rules() if a == "Disallow"]
        for path in ("/api/cards.json", "/api/cards-lite.json", "/api/grid.json",
                     "/api/visits.json", "/cards.json", "/cards.md",
                     "/private/", "/data/"):
            self.assertIn(path, disallow)

    def test_rules_live_in_one_user_agent_group(self):
        with open(ROBOTS, encoding="utf-8") as f:
            blocks = [b for b in re.split(r"\n\s*\n", f.read()) if b.strip()]
        ua_blocks = [b for b in blocks if re.search(r"(?m)^User-agent:", b)]
        self.assertEqual(len(ua_blocks), 1, "a blank line splits the group; rules after it are orphaned")
        for block in blocks:
            if "User-agent:" in block:
                continue
            self.assertFalse(re.search(r"(?m)^(Allow|Disallow):", block),
                             "Allow/Disallow outside the User-agent group is ignored by crawlers")

    def test_crawler_list_is_kept(self):
        with open(ROBOTS, encoding="utf-8") as f:
            ua = re.findall(r"(?m)^User-agent:\s*(.+)$", f.read())
        self.assertGreaterEqual(len(ua), 50)
        for name in ("*", "GPTBot", "ClaudeBot", "PerplexityBot"):
            self.assertIn(name, ua)


class VerificationSitemapTests(unittest.TestCase):
    def test_alias_gets_checked_at_as_lastmod(self):
        xml, last, meta = exchange._sitemap_verifications(
            [(ALIAS, "2026-12-14T03:00:00Z")], "https://x/")
        self.assertIn("<loc>https://x/v/%s</loc><lastmod>2026-12-14</lastmod>" % ALIAS, xml)
        self.assertEqual(last, "2026-12-14")
        self.assertEqual(meta, {"count": 1, "subjects": 1, "truncated": False})

    def test_immutable_versions_never_enter(self):
        frozen = "v_" + "a" * 64
        xml, _last, meta = exchange._sitemap_verifications(
            [(frozen, "2026-12-14T03:00:00Z"), (ALIAS, "2026-12-13T03:00:00Z")], "https://x/")
        self.assertNotIn(frozen, xml)
        self.assertEqual(meta["count"], 1)

    def test_cap_keeps_the_newest_and_flags_truncation(self):
        rows = [("v_%016x" % i, "2026-12-%02dT00:00:00Z" % (i + 1)) for i in range(10)]
        xml, last, meta = exchange._sitemap_verifications(rows, "https://x/", limit=3)
        self.assertEqual(xml.count("<url>"), 3)
        self.assertEqual(meta, {"count": 3, "subjects": 10, "truncated": True})
        newest = max(r[1][:10] for r in rows)
        self.assertEqual(last, newest)
        self.assertIn("<lastmod>%s</lastmod>" % newest, xml)

    def test_duplicate_alias_keeps_the_latest_day(self):
        xml, _last, _meta = exchange._sitemap_verifications(
            [(ALIAS, "2026-12-01T00:00:00Z"), (ALIAS, "2026-12-09T00:00:00Z")], "https://x/")
        self.assertEqual(xml.count("<url>"), 1)
        self.assertIn("<lastmod>2026-12-09</lastmod>", xml)

    def test_empty_input_emits_no_file_and_no_index_entry(self):
        xml, last, meta = exchange._sitemap_verifications([], "https://x/")
        self.assertEqual((xml, last), ("", ""))
        self.assertEqual(meta["count"], 0)
        _main, _diary, idx = exchange._sitemap_docs(
            {"updated": "2026-12-14T10:00:00Z"}, [], [], [], "https://x/")
        self.assertNotIn("sitemap-verifications.xml", idx)

    def test_index_registers_the_shard_with_its_own_lastmod(self):
        _xml, last, _meta = exchange._sitemap_verifications(
            [(ALIAS, "2026-12-09T00:00:00Z")], "https://x/")
        _main, _diary, idx = exchange._sitemap_docs(
            {"updated": "2026-12-14T10:00:00Z"}, [], [], [], "https://x/", verif_last=last)
        self.assertIn("<loc>https://x/sitemap-verifications.xml</loc>"
                      "<lastmod>2026-12-09</lastmod>", idx)

    def test_main_sitemap_does_not_carry_credentials(self):
        """The shard exists so the ~7MB main set never grows with /v/ pages."""
        _xml, last, _meta = exchange._sitemap_verifications(
            [(ALIAS, "2026-12-09T00:00:00Z")], "https://x/")
        main, _diary, _idx = exchange._sitemap_docs(
            {"updated": "2026-12-14T10:00:00Z"}, [], [], [], "https://x/", verif_last=last)
        self.assertNotIn("/v/", main)

    def test_no_frozen_version_in_any_document(self):
        frozen = "v_" + "b" * 64
        rows = [(frozen, "2026-12-09T00:00:00Z"), (ALIAS, "2026-12-09T00:00:00Z")]
        xml, last, _meta = exchange._sitemap_verifications(rows, "https://x/")
        main, diary, idx = exchange._sitemap_docs(
            {"updated": "2026-12-14T10:00:00Z"}, [], [], [], "https://x/", verif_last=last)
        for doc in (main, diary, idx, xml):
            self.assertNotIn("b" * 64, doc)


class ShardWiringTests(unittest.TestCase):
    def test_build_static_writes_and_indexes_the_shard(self):
        with open(os.path.join(ROOT, "exchange.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn('w("sitemap-verifications.xml", verif_xml)', src)
        self.assertIn("_sitemap_verifications(verif_rows", src)
        self.assertIn("verif_last=verif_last", src)

    def test_server_whitelists_the_shard(self):
        import server
        self.assertIn("sitemap-verifications.xml", server.STATIC_TOP,
                      "STATIC_TOP is an exact whitelist; without this the shard 404s")

    def test_caddy_routes_sitemap_shards_to_the_app(self):
        with open(os.path.join(ROOT, "deploy", "Caddyfile"), encoding="utf-8") as f:
            caddy = f.read()
        self.assertIn("/sitemap-*.xml", caddy)

    def test_deploy_doc_states_the_contract(self):
        with open(os.path.join(ROOT, "DEPLOY.md"), encoding="utf-8") as f:
            doc = f.read()
        for needle in ("13.5 robots 与 sitemap 分片", "sitemap-verifications.xml",
                       "VERIF_SITEMAP_LIMIT", "noindex", "truncated", "checked_at"):
            self.assertIn(needle, doc)


if __name__ == "__main__":
    unittest.main()
