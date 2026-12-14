import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import capability as cap
import status as vstatus
import verification


class SkillModeTest(unittest.TestCase):
    def test_read_only_skills(self):
        for name in ("search_agents", "get_status", "price_quote", "lookup_card"):
            self.assertEqual(cap.skill_mode({"id": name, "name": name}), "read_only", name)

    def test_side_effect_skills(self):
        for name in ("send_email", "notify_user", "create_order", "delete_card", "pay_invoice"):
            self.assertEqual(cap.skill_mode({"id": name, "name": name}), "side_effect", name)

    def test_unknown_is_conservative(self):
        self.assertEqual(cap.skill_mode({"id": "thing", "name": "thing"}), "unknown")
        self.assertEqual(cap.skill_mode({}), "unknown")

    def test_both_read_and_write_prefers_side_effect(self):
        self.assertEqual(cap.skill_mode({"id": "search_and_delete"}), "side_effect")

    def test_delivery_reason_is_specific(self):
        reason = cap.side_effect_reason({"id": "send_email"})
        self.assertIn("对外投递", reason)
        self.assertIn("收不回来", reason)

    def test_sandbox_evidence_keeps_quote(self):
        card = {"description": "Try our demo environment with test credentials."}
        self.assertIn("demo", cap.sandbox_evidence(card).lower())
        self.assertEqual(cap.sandbox_evidence({"description": "production agent"}), "")
        # A skill path or model name containing "demo"/"test" is not a declaration.
        self.assertEqual(cap.sandbox_evidence({"skills": [{"id": "ads-demo"}, {"id": "demo_match"}]}), "")
        self.assertIn("synthetic", cap.sandbox_evidence(
            {"description": "data_mode: demo, runs on synthetic input"}).lower())

    def test_authorization_defaults(self):
        self.assertEqual(cap.authorization({}), "not_requested")
        self.assertEqual(cap.authorization({}, "demo"), "sandbox")
        self.assertEqual(cap.authorization({"probe_authorization": "authorized"}), "authorized")
        self.assertEqual(cap.authorization({"probe_authorization": "denied"}, "demo"), "denied")


class TemplateTest(unittest.TestCase):
    def test_schema_args(self):
        skill = {"id": "search", "inputSchema": {
            "type": "object", "required": ["query"],
            "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}}}}
        self.assertEqual(cap.args_from_schema(skill)["query"], "test")

    def test_required_array_gets_one_element(self):
        skill = {"id": "assess", "inputSchema": {
            "type": "object", "required": ["jurisdictions", "codes"],
            "properties": {"jurisdictions": {"type": "array", "minItems": 1,
                                             "items": {"type": "string"}},
                           "codes": {"type": "array", "minItems": 1,
                                     "items": {"type": "string", "enum": ["ATX", "BNA"]}}}}}
        args = cap.args_from_schema(skill)
        self.assertTrue(args["jurisdictions"])
        self.assertEqual(args["codes"], ["ATX"])

    def test_l3_call_never_carries_example_arguments(self):
        skill = {"id": "send_email", "examples": [{"to": "a@b.c", "body": "hi"}]}
        call = cap.build_skill_calls("https://x.test/a2a", skill, "L3")[0]
        data = call["body"]["params"]["message"]["parts"][0]["data"]
        self.assertEqual(data["arguments"], {})

    def test_l2_call_uses_example(self):
        skill = {"id": "search", "examples": [{"query": "agents"}]}
        call = cap.build_skill_calls("https://x.test/a2a", skill, "L2")[0]
        data = call["body"]["params"]["message"]["parts"][0]["data"]
        self.assertEqual(data["arguments"], {"query": "agents"})

    def test_validation_classification(self):
        body = ('{"jsonrpc":"2.0","id":1,"error":{"code":-32602,'
                '"message":"Invalid params: missing required field query"}}')
        out, summary, _ = cap.classify_skill_response(400, body, tier="L3")
        self.assertEqual(out, "validation")
        self.assertIn("Invalid params", summary)

    def test_l3_success_is_flagged(self):
        body = '{"jsonrpc":"2.0","id":1,"result":{"kind":"task","id":"t1"}}'
        out, _, _ = cap.classify_skill_response(200, body, tier="L3")
        self.assertEqual(out, "unexpected_success")


class CopyAndRedactionTest(unittest.TestCase):
    def test_mismatch_labels_are_attribution_safe(self):
        for key in ("protocol_mismatch", "version_mismatch", "method_mismatch",
                    "input_shape_mismatch", "needs_skill"):
            self.assertIn("可达", vstatus.STATUS[key][0])
            self.assertIn("Reachable", vstatus.STATUS[key][1])
        self.assertNotIn("协议不符", vstatus.STATUS["protocol_mismatch"][0])

    def test_private_evidence_url_removed(self):
        self.assertEqual(verification.redact_url("http://127.0.0.1:8000/v/v_1"), "")
        self.assertEqual(verification.redact_url("http://192.168.1.9/x"), "")
        self.assertEqual(verification.redact_url("https://example.com/v/v_1"),
                         "https://example.com/v/v_1")

    def test_public_record_withholds_signed_private_urls_instead_of_rewriting(self):
        rec = {"id": "v_old", "subject": {"url": "http://127.0.0.1:8000/a"},
               "evidence": {"url": "http://127.0.0.1:8000/a",
                            "page": "http://localhost/v"}}
        out = verification.public_record(rec)
        self.assertTrue(out["withheld"])
        self.assertNotIn("127.0.0.1", str(out))
        self.assertNotIn("localhost", str(out))

    def test_public_record_redacts_only_post_signature_raw_and_citation(self):
        rec = {"subject": {"url": "https://public.example/card.json"},
               "check": {"attempts": [{"url": "https://public.example/a2a"}]},
               "evidence": {"raw": {"note": "http://10.0.0.2/private"}},
               "citation": {"page": "http://127.0.0.1:8000/v/x"}}
        out = verification.public_record(rec)
        self.assertNotIn("withheld", out)
        self.assertNotIn("10.0.0.2", str(out))
        self.assertNotIn("127.0.0.1", str(out))
        self.assertEqual(out["subject"]["url"], "https://public.example/card.json")

    def test_new_signed_record_is_already_public_and_verifiable(self):
        card = {"card_url": "https://public.example/card.json",
                "name": "Peer", "endpoint": "https://public.example/a2a",
                "exchange": "sent", "exchange_note": "tried http://127.0.0.1:2019/config"}
        rec = verification.build_record(card)
        self.assertNotIn("127.0.0.1", str(rec))
        self.assertTrue(verification.verify_record(rec)["ok"])
        self.assertFalse(verification.contains_private_evidence(rec))

    def test_private_targets_keep_distinct_internal_subject_keys(self):
        first = verification.build_record({
            "card_url": "http://127.0.0.1:2019/first", "name": "private",
            "exchange": "invalid_endpoint"}, checked_at="2026-12-25T00:00:00Z")
        second = verification.build_record({
            "card_url": "http://127.0.0.1:2019/second", "name": "private",
            "exchange": "invalid_endpoint"}, checked_at="2026-12-25T00:00:00Z")
        self.assertNotEqual(first["id"], second["id"])
        self.assertNotEqual(verification.subject_key(first), verification.subject_key(second))
        self.assertEqual(first["subject"]["url"], "")
        self.assertEqual(verification.subject_key(first), "withheld:" + first["id"])


if __name__ == "__main__":
    unittest.main()
