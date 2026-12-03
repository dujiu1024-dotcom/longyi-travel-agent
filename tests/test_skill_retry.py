import json
import os
import unittest
from unittest import mock

import probe_matrix as pm


def card(*skills):
    return {"skills": list(skills)}


def body_data(item):
    return item["body"]["params"]["message"]["parts"][0]["data"]


class SkillRetryPlanTest(unittest.TestCase):
    def test_skill_input_envelope_uses_card_example(self):
        c = card({"id": "fx.convert", "name": "Currency conversion",
                  "examples": [{"skill": "fx.convert", "input": {"amount": "1", "from": "USD", "to": "JPY"}}]})
        item = pm._retry_item(c, "https://x.test/a2a", "A data part carrying {skill, input} is required.")
        self.assertIsNotNone(item)
        self.assertEqual(item["skill"], "fx.convert")
        self.assertEqual(body_data(item)["input"]["from"], "USD")

    def test_metadata_skill_uses_text_example(self):
        c = card({"id": "signal-feeds", "name": "Signal Feeds",
                  "examples": ["What models are moving right now?"]})
        note = 'Cannot determine target skill. Set message.metadata.skill to signal-feeds.'
        item = pm._retry_item(c, "https://x.test/a2a", note)
        self.assertIsNotNone(item)
        msg = item["body"]["params"]["message"]
        self.assertEqual(msg["metadata"]["skill"], "signal-feeds")
        self.assertEqual(msg["parts"][0]["kind"], "text")

    def test_capability_envelope_and_wire_name(self):
        c = card({"id": "crypto-market-snapshot", "name": "Crypto market snapshot",
                  "examples": [{"symbol": "BTC"}]})
        note = 'data Part must carry capabilityId, input (object) and predicate (object)'
        item = pm._retry_item(c, "https://x.test/a2a", note)
        data = body_data(item)
        self.assertEqual(data["capabilityId"], "crypto-market-snapshot")
        self.assertIn("predicate", data)

    def test_mutating_skills_are_never_selected(self):
        c = card({"id": "aamio_open", "name": "Open thread"},
                 {"id": "agent-wake", "name": "Wake agent"},
                 {"id": "order_create", "name": "Create order"},
                 {"id": "get_status", "name": "Get status"})
        item = pm._retry_item(c, "https://x.test/a2a", "A data part carrying {skill, input} is required.")
        self.assertEqual(item["skill"], "get_status")

    def test_default_off_sends_nothing(self):
        with mock.patch.dict(os.environ, {"SKILL_RETRY_MODE": "off"}), \
                mock.patch.object(pm, "post_json") as post:
            out = pm.bounded_skill_retry(card({"id": "get_status"}), "https://x.test/a2a",
                                         "A data part carrying {skill, input} is required.")
        self.assertEqual(out["outcome"], "skipped")
        post.assert_not_called()

    def test_full_server_example_is_used_verbatim(self):
        example = {"id": 1, "jsonrpc": "2.0", "method": "message/send", "params": {"message": {
            "kind": "message", "messageId": "example-1",
            "metadata": {"gaip_tool": "gaip_observe_listing"},
            "parts": [{"data": {"url": "https://shop.example.com/p/1"}, "kind": "data"}],
            "role": "user"}}}
        note = "HTTP 400 " + json.dumps({"error": {"code": -32602, "data": {
            "allowed_tools": ["gaip_observe_listing"], "example": example}}})
        c = card({"id": "gaip-observe-listing", "name": "GAIP observe listing",
                  "examples": [{"url": "https://shop.example.com/p/1"}]})
        item = pm._retry_item(c, "https://x.test/a2a", note)
        self.assertEqual(item["envelope"], "full")
        self.assertEqual(item["body"], example)

    def test_json_string_example_goes_as_text_on_1_0(self):
        c = {"protocolVersion": "1.0", "skills": [
            {"id": "pakish_get_catalog", "name": "Pakish catalog",
             "examples": ['{"tool":"pakish_get_catalog","arguments":{}}']}]}
        note = "method: JSONRPC SendMessage + skill pakish_get_catalog rejected: -32602; Supported versions: 1.0"
        item = pm._retry_item(c, "https://x.test/a2a", note)
        self.assertEqual(item["body"]["method"], "SendMessage")
        self.assertEqual(item["body"]["params"]["message"]["parts"][0]["kind"], "text")
        self.assertIn("pakish_get_catalog", item["body"]["params"]["message"]["parts"][0]["text"])

    def test_natural_language_schema_example_goes_as_text(self):
        c = card({"id": "assess_agent_risk", "name": "Assess agent risk",
                  "inputSchema": {"type": "object", "required": ["agent_description"],
                                  "properties": {"agent_description": {"type": "string"}}},
                  "examples": ["Assess risk for a CV screening agent in Germany"]})
        note = "Invalid params: 'agent_description' must be a non-empty string"
        item = pm._retry_item(c, "https://x.test/a2a", note)
        self.assertEqual(item["body"]["params"]["message"]["parts"][0]["kind"], "text")
        self.assertIn("CV screening", item["body"]["params"]["message"]["parts"][0]["text"])

    def test_32601_stops_after_one_attempt(self):
        resp = '{"jsonrpc":"2.0","id":"probe-retry","error":{"code":-32601,"message":"Method not found"}}'
        with mock.patch.dict(os.environ, {"SKILL_RETRY_MODE": "shadow"}), \
                mock.patch.object(pm, "post_json", return_value=(200, resp, "", {})) as post:
            out = pm.bounded_skill_retry(card({"id": "get_status"}), "https://x.test/a2a",
                                         "A data part carrying {skill, input} is required.")
        self.assertEqual(post.call_count, 1)
        self.assertEqual(out["outcome"], "stopped")
        self.assertEqual(out["code"], -32601)


if __name__ == "__main__":
    unittest.main()
