"""Embeddable badges and the off-site citation counter.

These tests pin the counting contract: only a real browser render whose
Referer host differs from the verified card's host enters the headline.
"""
import json
import os
import sqlite3
import sys
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import citation_track  # noqa: E402
import citations  # noqa: E402
import config  # noqa: E402
import readers  # noqa: E402
import verification  # noqa: E402

SITE = config.site_base().rstrip("/")

CHROME = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def _db():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE verifications ("
                "id TEXT PRIMARY KEY, subject_url TEXT UNIQUE, subject_name TEXT, "
                "result TEXT, level TEXT, confidence REAL, checked_at TEXT, "
                "record TEXT NOT NULL, signature TEXT, signature_alg TEXT, key_id TEXT, "
                "created_at TEXT NOT NULL)")
    return con


def _rec(con, rid, url, result="verified", name="Agent"):
    rec = {
        "id": rid,
        "subject": {"type": "agent_card", "url": url, "name": name,
                    "endpoint": url.replace("/card.json", "/a2a")},
        "check": {"checked_at": "2026-12-01T00:00:00Z", "method": "a2a.message/send",
                  "http_status": 200, "response_state": "ok", "result": result,
                  "level": "L1", "status": "verified" if result == "verified" else "self_described"},
        "confidence": 0.95,
        "ttl_hours": 168,
        "next_check_at": "2026-12-08T00:00:00Z",
        "claim": {"zh": "验真通过", "en": "Verified"},
        "evidence": {"url": "https://longyiagent.online/api/verifications/%s.json" % rid,
                     "page": "https://longyiagent.online/v/%s" % rid,
                     "sha256": "e" * 64, "excerpt": "ok"},
        "source": {"card_url": url, "card_sha256": "c" * 64, "discovered_via": "test"},
        "signature": {"alg": "Ed25519", "key_id": "key-2026-12", "value": "sig"},
    }
    con.execute("INSERT INTO verifications VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid, url, name, result, "L1", 0.95, rec["check"]["checked_at"],
                 json.dumps(rec), "sig", "Ed25519", "key-2026-12", "2026-12-01T00:00:00Z"))
    con.commit()
    return rec


class ClassifyTests(unittest.TestCase):
    def test_only_cross_host_browser_render_is_offsite(self):
        self.assertEqual(citation_track.classify(
            "https://peer.example/blog/post", CHROME, "agent.example"), "offsite")

    def test_same_host_is_not_offsite_even_with_www(self):
        self.assertEqual(citation_track.classify(
            "https://www.agent.example/", CHROME, "agent.example"), "same_domain")

    def test_our_own_site_is_self(self):
        self.assertEqual(citation_track.classify(
            "https://longyiagent.online/stats.html", CHROME, "agent.example"), "self")
        self.assertEqual(citation_track.classify(
            "https://www.longyiagent.online/x", CHROME, "agent.example"), "self")

    def test_script_ua_and_empty_referer_are_separate(self):
        self.assertEqual(citation_track.classify(
            "https://peer.example/blog", "curl/8.4.0", "agent.example"), "script")
        self.assertEqual(citation_track.classify(
            "https://peer.example/blog", "python-requests/2.31", "agent.example"), "script")
        self.assertEqual(citation_track.classify(
            "https://peer.example/blog", CHROME, "agent.example"), "offsite")
        self.assertEqual(citation_track.classify("", CHROME, "agent.example"), "no_referer")
        self.assertEqual(citation_track.classify(
            "https://peer.example/blog", "", "agent.example"), "script")

    def test_non_image_fetch_metadata_cannot_fake_an_embed(self):
        self.assertEqual(citation_track.classify(
            "https://peer.example/blog", CHROME, "agent.example",
            {"Sec-Fetch-Dest": "document"}), "script")
        self.assertEqual(citation_track.classify(
            "https://peer.example/blog", CHROME, "agent.example",
            {"Sec-Fetch-Dest": "image"}), "offsite")

    def test_non_http_referer_is_not_counted(self):
        self.assertEqual(citation_track.classify(
            "android-app://com.example", CHROME, "agent.example"), "no_referer")

    def test_project_github_pages_is_not_a_self_citation_host(self):
        url = "https://dujiu1024-dotcom.github.io/longyi-travel-agent/"
        self.assertFalse(citations.is_self_url(url))
        self.assertFalse(readers._self_url(url))
        self.assertEqual(citation_track.classify(url, CHROME, "agent.example"), "offsite")

    def test_explicit_cite_hosts_remain_self(self):
        with unittest.mock.patch.dict(os.environ, {"CITE_HOSTS": "owned.example"}):
            self.assertTrue(citations.is_self_url("https://www.owned.example/page"))
            self.assertEqual(citation_track.classify(
                "https://owned.example/page", CHROME, "agent.example"), "self")


class RecordTests(unittest.TestCase):
    def setUp(self):
        self.con = _db()
        _rec(self.con, "v_a", "https://agent.example/card.json")

    def tearDown(self):
        self.con.close()

    def test_same_domain_same_card_counts_once_per_day(self):
        t = 1764720000.0  # 2025-12-03T04:00:00Z, one UTC+8 day
        for _ in range(3):
            citation_track.record(self.con, "v_a", "agent.example",
                                  "https://peer.example/blog", CHROME, ts=t)
        doc = citation_track.stats(self.con)
        self.assertEqual(doc["offsite"]["pairs"], 1)
        self.assertEqual(doc["offsite"]["hits"], 3)
        self.assertEqual(doc["metric"]["value"], 1)

    def test_next_day_is_a_new_citation_row(self):
        citation_track.record(self.con, "v_a", "agent.example",
                              "https://peer.example/blog", CHROME, ts=1764720000.0)
        citation_track.record(self.con, "v_a", "agent.example",
                              "https://peer.example/blog", CHROME, ts=1764720000.0 + 86400)
        doc = citation_track.stats(self.con)
        self.assertEqual(doc["offsite"]["pairs"], 1)  # same domain + card
        self.assertEqual(doc["offsite"]["domains"], 1)
        self.assertEqual(doc["offsite"]["hits"], 2)
        self.assertEqual(len(doc["recent"]), 2)

    def test_forged_or_non_offsite_renders_do_not_enter_the_metric(self):
        # A fake Referer sent with curl is automation, not a page view.
        citation_track.record(self.con, "v_a", "agent.example",
                              "https://victim.example/page", "curl/8.4.0")
        # Same-host embed.
        citation_track.record(self.con, "v_a", "agent.example",
                              "https://agent.example/home", CHROME)
        # Our own page.
        citation_track.record(self.con, "v_a", "agent.example",
                              "https://longyiagent.online/", CHROME)
        # No Referer at all.
        citation_track.record(self.con, "v_a", "agent.example", "", CHROME)
        doc = citation_track.stats(self.con)
        self.assertEqual(doc["metric"]["value"], 0)
        self.assertEqual(doc["offsite"]["pairs"], 0)
        self.assertEqual(doc["buckets"]["script"]["pairs"], 1)
        self.assertEqual(doc["buckets"]["same_domain"]["pairs"], 1)
        self.assertEqual(doc["buckets"]["self"]["pairs"], 1)
        self.assertEqual(doc["buckets"]["no_referer"]["pairs"], 1)

    def test_historical_misclassified_github_pages_self_row_is_recomputed(self):
        citation_track.record(self.con, "v_a", "agent.example",
                              "https://dujiu1024-dotcom.github.io/longyi-travel-agent/",
                              CHROME, ts=1764720000.0)
        # Simulate the old classifier's persisted bucket without changing hits.
        self.con.execute("UPDATE citation_hits SET bucket='self'")
        self.con.commit()
        doc = citation_track.stats(self.con)
        self.assertEqual(doc["offsite"]["pairs"], 1)
        self.assertEqual(doc["buckets"]["self"]["pairs"], 0)
        again = citation_track.stats(self.con)
        self.assertEqual(again["offsite"]["pairs"], 1)

    def test_two_referring_domains_are_two_citations(self):
        citation_track.record(self.con, "v_a", "agent.example",
                              "https://one.example/", CHROME)
        citation_track.record(self.con, "v_a", "agent.example",
                              "https://two.example/", CHROME)
        doc = citation_track.stats(self.con)
        self.assertEqual(doc["offsite"]["pairs"], 2)
        self.assertEqual(doc["offsite"]["domains"], 2)
        self.assertEqual([x["domain"] for x in doc["by_domain"]],
                         ["one.example", "two.example"])

    def test_domain_badge_uses_a_pseudo_card(self):
        citation_track.record(self.con, "domain:agent.example", "agent.example",
                              "https://peer.example/", CHROME)
        doc = citation_track.stats(self.con)
        self.assertEqual(doc["offsite"]["pairs"], 1)
        self.assertEqual(doc["recent"][0]["card"], "domain:agent.example")


class RequestTests(unittest.TestCase):
    def setUp(self):
        self.con = _db()
        _rec(self.con, "v_a", "https://agent.example/card.json", name="Agent A")
        _rec(self.con, "v_b", "https://agent.example/other.json", result="partial", name="Agent B")

    def tearDown(self):
        self.con.close()

    def test_badge_request_counts_and_renders_dark_svg(self):
        svg, cache = citation_track.badge_request(
            self.con, "id=v_a",
            {"User-Agent": CHROME, "Referer": "https://peer.example/post"})
        self.assertIn("<svg", svg)
        self.assertIn('fill="#0a0e11"', svg)
        self.assertIn("longyiagent.online", svg)
        self.assertIn("verified", svg)
        self.assertTrue(cache.startswith("public"))
        doc = citation_track.stats(self.con)
        self.assertEqual(doc["metric"]["value"], 1)

    def test_badge_request_with_forged_curl_referer_is_not_counted(self):
        citation_track.badge_request(
            self.con, "id=v_a",
            {"User-Agent": "curl/8.4.0", "Referer": "https://peer.example/post"})
        doc = citation_track.stats(self.con)
        self.assertEqual(doc["metric"]["value"], 0)
        self.assertEqual(doc["buckets"]["script"]["pairs"], 1)

    def test_unknown_card_does_not_count(self):
        svg, cache = citation_track.badge_request(
            self.con, "id=v_missing",
            {"User-Agent": CHROME, "Referer": "https://peer.example/post"})
        self.assertIn("unknown", svg)
        self.assertEqual(cache, "no-store")
        self.assertEqual(citation_track.stats(self.con)["metric"]["value"], 0)

    def test_domain_badge_aggregates_records(self):
        svg, _ = citation_track.badge_request(
            self.con, "domain=agent.example",
            {"User-Agent": CHROME, "Referer": "https://peer.example/post"})
        self.assertIn("verified", svg)
        doc = citation_track.stats(self.con)
        self.assertEqual(doc["metric"]["value"], 1)

    def test_summary_doc_has_status_time_key_and_hash(self):
        doc = citation_track.summary_doc(self.con, card="v_a")
        self.assertTrue(doc["ok"])
        self.assertTrue(doc["verified"])
        self.assertEqual(doc["checked_at"], "2026-12-01T00:00:00Z")
        self.assertEqual(doc["key_id"], "key-2026-12")
        self.assertEqual(doc["evidence_sha256"], "e" * 64)
        self.assertIn("/v/v_a", doc["embed"]["html"])
        self.assertIn("/badge.svg?id=v_a", doc["embed"]["html"])
        self.assertIn('referrerpolicy="origin"', doc["embed"]["html"])
        self.assertEqual(doc["embed"]["referrerpolicy"], "origin")

    def test_domain_summary_lists_cards(self):
        doc = citation_track.summary_doc(self.con, domain="agent.example")
        self.assertTrue(doc["ok"])
        self.assertEqual(doc["cards"], 2)
        self.assertEqual(doc["verified_cards"], 1)
        self.assertEqual({r["id"] for r in doc["records"]}, {"v_a", "v_b"})

    def test_verification_page_has_parseable_jsonld_without_changing_record(self):
        rec = json.loads(self.con.execute(
            "SELECT record FROM verifications WHERE id='v_a'").fetchone()[0])
        original = json.dumps(rec, sort_keys=True)
        page = verification.render_page(rec)
        marker = '<script type="application/ld+json">'
        self.assertIn(marker, page)
        raw = page.split(marker, 1)[1].split("</script>", 1)[0]
        doc = json.loads(raw)
        self.assertEqual(doc["@type"], "CreativeWork")
        self.assertEqual(doc["@id"], "https://longyiagent.online/v/v_a")
        self.assertEqual(doc["identifier"], "v_a")
        self.assertEqual(doc["about"]["name"], "Agent A")
        props = {p["name"]: p["value"] for p in doc["additionalProperty"]}
        self.assertEqual(props["evidenceSha256"], "e" * 64)
        self.assertEqual(props["signatureAlgorithm"], "Ed25519")
        self.assertEqual(json.dumps(rec, sort_keys=True), original)

    def test_embed_snippets_point_at_verification_page_and_json(self):
        rec = json.loads(self.con.execute(
            "SELECT record FROM verifications WHERE id='v_a'").fetchone()[0])
        emb = citation_track.embed_for_record(rec)
        self.assertIn("/v/v_a", emb["html"])
        self.assertIn("/badge.svg?id=v_a", emb["html"])
        self.assertEqual(emb["json"], SITE + "/api/badge.json?card=v_a")
        dom = citation_track.embed_for_domain("agent.example")
        self.assertIn("/badge.svg?domain=agent.example", dom["html"])
        self.assertIn("/badge.json?domain=agent.example", dom["json"])


if __name__ == "__main__":
    unittest.main()
