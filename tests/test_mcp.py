"""Read-only MCP tools and JSON-RPC contract.

The tools must answer from the same snapshots the public API serves, must never
need a database for search/stats, and must not invent a second statistics path.

Run: python3 -m unittest tests.test_mcp -v
"""
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import mcp_tools  # noqa: E402

CARDS = [
    {"name": "Alpha Travel", "name_zh": "阿尔法旅行", "description": "travel planner agent",
     "category": "travel", "card_url": "https://alpha.test/.well-known/agent-card.json",
     "endpoint": "https://alpha.test/a2a", "skills": ["plan_trip", "search_hotels"],
     "slug": "alpha-travel-123456", "verify": "verified", "vid": "v_0123456789abcdef",
     "exchanged_at": "2026-12-02T10:00:00Z", "last_checked": "2026-12-02T10:00:00Z", "reason": ""},
    {"name": "Beta Dev", "name_zh": "贝塔开发", "description": "code tools",
     "category": "dev", "card_url": "https://beta.test/.well-known/agent-card.json",
     "endpoint": "https://beta.test/a2a", "skills": ["lint"], "slug": "beta-dev-654321",
     "verify": "self_described", "vid": "v_fedcba9876543210",
     "exchanged_at": "2026-12-01T10:00:00Z", "last_checked": "2026-12-01T10:00:00Z", "reason": ""},
]

RECORD = {
    "id": "v_0123456789abcdef",
    "subject": {"name": "Alpha Travel", "url": "https://alpha.test/.well-known/agent-card.json",
                "endpoint": "https://alpha.test/a2a"},
    "check": {"checked_at": "2026-12-02T10:00:00Z", "result": "verified", "status": "verified",
              "tier": "L1", "authorization": "not_requested"},
    "claim": {"zh": "端点回过话", "en": "The endpoint answered"},
    "signature": {"alg": "Ed25519", "key_id": "kid123", "value": "c2ln"},
    "evidence": {"sha256": "abc123", "excerpt": "HTTP 200 ack",
                 "url": "https://agent.test/api/verifications/v_0123456789abcdef.json",
                 "page": "https://agent.test/v/v_0123456789abcdef"},
}


def docs(name):
    if name == "api/grid.json":
        return {"updated": "2026-12-02T12:00:00Z", "count": len(CARDS), "cards": CARDS}
    if name == "api/stats.json":
        return {"updated": "2026-12-02T12:00:00Z", "cards": 2, "last_checked": "2026-12-02T11:00:00Z",
                "by_verify": {"verified": 1, "self_described": 1},
                "by_category": {"travel": 1, "dev": 1},
                "by_tier": {"L1": 2}, "by_authorization": {"not_requested": 2}}
    if name == "api/activity.json":
        return {"laps": [{"t": "2026-12-02T11:00:00Z"}, {"t": "2026-12-02T12:00:00Z"}]}
    return {}


class McpToolTest(unittest.TestCase):
    def setUp(self):
        mcp_tools._DOC_CACHE.clear()
        self.docs = mock.patch.object(mcp_tools, "_doc", side_effect=docs)
        self.nodb = mock.patch.object(mcp_tools, "_connect", return_value=None)
        self.docs.start()
        self.nodb.start()

    def tearDown(self):
        self.docs.stop()
        self.nodb.stop()
        mcp_tools._DOC_CACHE.clear()

    def test_search_filters_and_returns_required_fields(self):
        out = mcp_tools.search_cards({"query": "travel", "status": "verified"})
        self.assertEqual(out["total"], 1)
        self.assertEqual(out["data_as_of"], "2026-12-02T12:00:00Z")
        item = out["items"][0]
        for key in ("domain", "name", "description", "skills", "verification_status", "detail_url"):
            self.assertIn(key, item)
        self.assertEqual(item["domain"], "alpha.test")
        self.assertTrue(item["detail_url"].endswith("/a/alpha-travel-123456.html"))

    def test_search_accepts_legacy_status_and_rejects_unknown(self):
        out = mcp_tools.search_cards({"status": "ok"})
        self.assertEqual(out["total"], 1)
        with self.assertRaises(mcp_tools.ToolError):
            mcp_tools.search_cards({"status": "made_up"})

    def test_search_pagination(self):
        first = mcp_tools.search_cards({"limit": 1})
        self.assertEqual(first["returned"], 1)
        self.assertTrue(first["has_more"])
        second = mcp_tools.search_cards({"limit": 1, "offset": 1})
        self.assertEqual(second["items"][0]["name"], "Beta Dev")

    def test_get_card_by_slug_and_by_detail_url(self):
        for ref in ("alpha-travel-123456", "/a/alpha-travel-123456.html"):
            out = mcp_tools.get_card({"card": ref})
            self.assertEqual(out["card"]["name"], "Alpha Travel")
            self.assertEqual(out["card"]["status"], "verified")
            self.assertEqual(out["card"]["authorization"], "not_requested")
            self.assertTrue(out["card"]["verification_record_url"].endswith(
                "/api/verifications/v_0123456789abcdef.json"))
            self.assertFalse(out["card_raw_available"])
            self.assertIsNone(out["card_raw"])

    def test_get_card_by_domain(self):
        out = mcp_tools.get_card({"card": "beta.test"})
        self.assertEqual(out["card"]["name"], "Beta Dev")

    @mock.patch.object(mcp_tools, "_verification_record", return_value=RECORD)
    def test_get_verification_returns_signature_and_links(self, _rec):
        out = mcp_tools.get_verification({"id": "/v/v_0123456789abcdef"})
        self.assertEqual(out["signature"]["key_id"], "kid123")
        self.assertEqual(out["signature"]["alg"], "Ed25519")
        self.assertEqual(out["evidence"]["sha256"], "abc123")
        self.assertTrue(out["verify_page_url"].endswith("/v/v_0123456789abcdef"))
        self.assertTrue(out["public_key_url"].endswith("/.well-known/verification-key.json"))

    def test_get_verification_missing_is_a_tool_error(self):
        with self.assertRaises(mcp_tools.ToolError):
            mcp_tools.get_verification({"id": "v_deadbeefdeadbeef"})

    def test_stats_reuses_published_counters(self):
        out = mcp_tools.directory_stats({})
        self.assertEqual(out["total"], 2)
        self.assertEqual(out["by_status"], {"verified": 1, "self_described": 1})
        self.assertEqual(out["by_category"], {"travel": 1, "dev": 1})
        self.assertEqual(out["latest_lap"], "2026-12-02T12:00:00Z")
        self.assertEqual(out["data_as_of"], "2026-12-02T12:00:00Z")

    def test_capabilities_state_the_three_boundaries(self):
        out = mcp_tools.capabilities({})
        text = "\n".join(out["cannot"])
        for phrase in ("不代下单", "不代支付", "不代发消息"):
            self.assertIn(phrase, text)
        self.assertTrue(out["read_only"])


class McpProtocolTest(unittest.TestCase):
    def test_initialize_echoes_supported_protocol(self):
        out = mcp_tools.rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                             "params": {"protocolVersion": "2025-03-26"}})
        self.assertEqual(out["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(out["result"]["serverInfo"]["name"], "longyi-directory")

    def test_initialize_falls_back_to_latest(self):
        out = mcp_tools.rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                             "params": {"protocolVersion": "1999-01-01"}})
        self.assertEqual(out["result"]["protocolVersion"], mcp_tools.PROTOCOL_VERSION)

    def test_tools_list_has_five_read_only_tools(self):
        out = mcp_tools.rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = out["result"]["tools"]
        self.assertEqual({t["name"] for t in tools},
                         {"search_cards", "get_card", "get_verification",
                          "directory_stats", "capabilities"})
        for tool in tools:
            self.assertTrue(tool["annotations"]["readOnlyHint"])

    def test_notifications_have_no_response(self):
        self.assertIsNone(mcp_tools.rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertIsNone(mcp_tools.rpc({"jsonrpc": "2.0", "method": "notifications/cancelled"}))

    def test_unknown_method_is_an_error(self):
        out = mcp_tools.rpc({"jsonrpc": "2.0", "id": 3, "method": "no/such"})
        self.assertEqual(out["error"]["code"], -32601)

    def test_invalid_request_is_an_error(self):
        out = mcp_tools.rpc("not an object")
        self.assertEqual(out["error"]["code"], -32600)

    def test_tools_call_unknown_tool_is_iserror(self):
        out = mcp_tools.rpc({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                             "params": {"name": "drop_table", "arguments": {}}})
        self.assertTrue(out["result"]["isError"])

    def test_batch(self):
        out = mcp_tools.rpc([
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        ])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["result"], {})


if __name__ == "__main__":
    unittest.main()
