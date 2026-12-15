import unittest
from datetime import datetime, timedelta, timezone

import status


def hist(*items):
    out = []
    for i, st in enumerate(items):
        out.append({"checked_at": (datetime(2026, 12, 2, tzinfo=timezone.utc)
                                   - timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "network": "production", "status": st})
    return out


class StatusTest(unittest.TestCase):
    def test_404_is_no_endpoint(self):
        card = {"exchange": "error", "exchange_note": "message/send 404: nope"}
        self.assertEqual(status.classify_card(card), "no_endpoint")

    def test_html_200_is_non_a2a(self):
        card = {"exchange": "error", "exchange_note": "message/send 200: <!doctype html><html>"}
        self.assertEqual(status.classify_card(card), "non_a2a")

    def test_payment_and_rate(self):
        self.assertEqual(status.classify_card({"exchange": "error", "exchange_note": "HTTP 402 x402"}), "payment_required")
        self.assertEqual(status.classify_card({"exchange": "error", "exchange_note": "message/send 429: slow down"}), "rate_limited")

    def test_5xx_is_transient(self):
        self.assertEqual(status.classify_card({"exchange": "error", "exchange_note": "HTTP 503"}), "transient")

    def test_single_timeout_is_not_unreachable(self):
        card = {"exchange": "unreachable", "exchange_note": "TimeoutError: read timed out"}
        self.assertEqual(status.classify_card(card, hist("transient")), "transient")

    def test_cross_time_failures_promote_to_unreachable(self):
        card = {"exchange": "unreachable", "exchange_note": "TimeoutError: read timed out"}
        self.assertEqual(status.classify_card(card, hist("transient", "transient")), "unreachable")

    def test_local_only_failures_stay_transient(self):
        card = {"exchange": "unreachable", "exchange_note": "TimeoutError"}
        rows = [{"checked_at": "2026-12-02T00:00:00Z", "network": "local", "status": "transient"},
                {"checked_at": "2026-12-01T00:00:00Z", "network": "local", "status": "transient"}]
        self.assertEqual(status.classify_card(card, rows), "transient")

    def test_backoff_1_6_24_72(self):
        # transient gets its own ladder whose first step is 15 minutes (0.25h): the
        # cheapest re-check in the system, so a DNS/5xx blip is retried same-round
        # instead of idling an hour. rate_limited keeps the gentler 1/6/24/72 ladder
        # so a 429 host is never re-polled every 15 minutes.
        self.assertEqual([status.retry_hours("transient", n) for n in (1, 2, 3, 4)], [0.25, 1, 6, 24])
        self.assertEqual(status.retry_hours("rate_limited", 9), 72)

    def test_self_host(self):
        self.assertEqual(status.classify_card({"card_url": "https://longyiagent.online/a/x"}), "self_node")

    def test_no_endpoint_needs_evidence(self):
        # A blanket "no endpoint" with only a network failure is not evidence.
        self.assertEqual(status.classify_card(
            {"exchange": "no_endpoint", "exchange_note": "URLError: timed out"}), "transient")
        self.assertEqual(status.classify_card(
            {"exchange": "no_endpoint", "exchange_note": "GET 404: nope"}), "no_endpoint")
        self.assertEqual(status.classify_card(
            {"exchange": "no_endpoint", "exchange_note": "no usable A2A endpoint in card"}), "no_endpoint")

    def test_protocol_mismatch_needs_positive_evidence(self):
        cases = (("HTTP 200: -32009 version not supported", "version_mismatch"),
                 ("message/send 200: -32601 method not found", "method_mismatch"),
                 ("HTTP 200: skill id required", "needs_skill"))
        for note, want in cases:
            for ex in ("version", "method", "needs_skill"):
                self.assertEqual(status.classify_card(
                    {"exchange": ex, "exchange_note": note}), want)
        # 404/405 alone must never become a protocol mismatch.
        self.assertEqual(status.classify_card(
            {"exchange": "version", "exchange_note": "GET 405: <html>"}), "no_endpoint")
        self.assertEqual(status.classify_card({"exchange": "version"}), "transient")

    def test_html_is_non_a2a_only_on_2xx(self):
        self.assertEqual(status.classify_card(
            {"exchange": "error", "exchange_note": "GET 200: <!doctype html><html>"}), "non_a2a")
        self.assertEqual(status.classify_card(
            {"exchange": "error", "exchange_note": "GET 404: <!doctype html><html>"}), "no_endpoint")
        self.assertEqual(status.classify_card(
            {"exchange": "error", "exchange_note": "GET 405: <html>"}), "no_endpoint")
        self.assertEqual(status.classify_card(
            {"exchange": "error", "exchange_note": "GET 401: <html>auth</html>"}), "auth_required")

    def test_relative_and_mailto_are_terminal(self):
        for url in ("/", "a/b", "mailto:someone@example.com"):
            card = {"card_url": url, "exchange": "pending"}
            self.assertEqual(status.classify_card(card), "invalid_endpoint")
            self.assertEqual(status.retry_hours("invalid_endpoint"), 0)
        # A valid card_url must not hide an unprobeable endpoint.
        self.assertEqual(status.classify_card(
            {"card_url": "https://ok.test/card.json", "endpoint": "/a2a", "exchange": "pending"}),
            "invalid_endpoint")
        self.assertEqual(status.classify_card(
            {"card_url": "https://ok.test/card.json", "endpoint": "mailto:a@ok.test", "exchange": "pending"}),
            "invalid_endpoint")

    def test_400_protocol_signal_beats_404_no_endpoint(self):
        note = ("message/send 400: -32602 invalid params | "
                "REST → HTTP 404: <html>not found</html>")
        card = {"exchange": "no_endpoint", "exchange_note": note}
        self.assertEqual(status.classify_card(card), "input_shape_mismatch")

    def test_note_codes_need_http_context(self):
        self.assertEqual(status._note_codes("x402Version 1 supports x402"), set())
        self.assertEqual(status._note_codes("HTTP 402 payment required"), {402})
        self.assertEqual(status._note_codes("message/send 429: slow down"), {429})

    def test_payment_backoff_is_long(self):
        self.assertEqual(status.retry_hours("payment_required"), 720)

    def test_health_counters_follow_status(self):
        card = status.apply_health({"consecutive_failures": 2, "last_success_at": "old"},
                                   "transient", "2026-12-02T00:00:00Z",
                                   "POST x: TimeoutError | last_error_class=TimeoutError")
        self.assertEqual(card["consecutive_failures"], 3)
        self.assertEqual(card["last_error_class"], "TimeoutError")
        self.assertEqual(card["last_success_at"], "old")
        card = status.apply_health(card, "verified", "2026-12-03T00:00:00Z", "")
        self.assertEqual(card["consecutive_failures"], 0)
        self.assertEqual(card["last_success_at"], "2026-12-03T00:00:00Z")

    def test_latest_protocol_answer_outranks_an_old_429(self):
        card = {"exchange": "needs_skill",
                "exchange_note": "SendMessage 200: -32602 Unknown skill 'Hi!'",
                "probe": {"attempts": [
                    {"phase": "handshake", "http_status": 429, "state": "rate_limited",
                     "note": "rate limit: HTTP 429"}]}}
        self.assertEqual(status.classify_card(card), "needs_skill")

    def test_latest_429_keeps_rate_limit_and_marks_the_second_cause(self):
        card = {"exchange": "rate_limited",
                "exchange_note": "message/send 400: Provide one of: data (array), csv (string), or source_url (string)",
                "probe": {"attempts": [
                    {"phase": "handshake", "http_status": 400, "state": "error",
                     "note": "Provide one of: data, csv, source_url"},
                    {"phase": "handshake", "http_status": 429, "state": "rate_limited",
                     "note": "rate limit: HTTP 429"}]}}
        self.assertEqual(status.classify_card(card), "rate_limited")
        self.assertEqual(status.causes(card), ["rate_limited", "input_shape_mismatch"])

    def test_non_payload_failures_are_not_input_shape(self):
        cases = (
            # A redirect means the advertised URL is not the A2A endpoint; the
            # hostname contains "structured" but the payload was never parsed.
            ("HTTP 307 redirect: redirect: HTTP 307 -> http://structured-output-agent.test/a2a/",
             "no_endpoint"),
            ("message/send 400: -32600 Bad Request: Missing session ID",
             "protocol_mismatch"),
            ("message/send 200: -32603 Agent execution finished without a result",
             "transient"),
            ("SendMessage 400: -32602 A2A_EXTENSION_VERSION_REFUSED",
             "version_mismatch"),
        )
        for note, want in cases:
            self.assertEqual(status.classify_card(
                {"exchange": "no_endpoint", "exchange_note": note}), want, note)

    def test_real_schema_rejection_stays_input_shape(self):
        self.assertEqual(status.classify_card(
            {"exchange": "method",
             "exchange_note": "message/send 400: -32602 Invalid params: 'agent_description' "
                              "must be a non-empty string"}), "input_shape_mismatch")

    def test_live_mcp_service_is_its_own_status(self):
        self.assertEqual(status.classify_card(
            {"exchange": "method", "endpoint": "https://x.test/mcp",
             "exchange_note": "message/send 200: -32601 Method not found",
             "mcp": {"ok": True, "n_tools": 5}}),
            "mcp_endpoint")
        self.assertIn("mcp_endpoint", status.STATUS)
        self.assertIn("mcp_endpoint", status.ORDER)

    def test_non_mapping_mcp_field_does_not_crash_classification(self):
        for base in ({"exchange": "no_endpoint", "exchange_note": "HTTP 404"},
                     {"exchange": "method", "exchange_note": "HTTP 200: -32601"}):
            expected = status.classify_card(dict(base))
            for value in ("https://mcp.example/sse", "", ["mcp"], True):
                with self.subTest(value=value):
                    self.assertEqual(status.classify_card({**base, "mcp": value}), expected)
            self.assertEqual(status.classify_card({**base, "mcp": {"ok": False}}), expected)

    def test_mcp_and_sse_are_not_method_mismatch(self):
        self.assertEqual(status.classify_card(
            {"exchange": "method", "endpoint": "https://x.test/mcp",
             "exchange_note": "message/send 200: -32601 Method not found"}),
            "non_a2a")
        self.assertEqual(status.classify_card(
            {"exchange": "method", "endpoint": "https://x.test/mcp",
             "exchange_note": "REST 404: 404 page not found"}),
            "non_a2a")
        self.assertEqual(status.classify_card(
            {"exchange": "method", "endpoint": "https://x.test/a2a",
             "exchange_note": "event: message\ndata: {}"}),
            "non_a2a")
        self.assertEqual(status.classify_card(
            {"exchange": "method", "endpoint": "https://x.test/a2a",
             "exchange_note": "message/send 200: -32601 Method not found"}),
            "method_mismatch")

    def test_daily_backoff_and_retry_after(self):
        self.assertEqual([status.retry_hours("rate_limited", n, daily=True) for n in (1, 2, 3, 9)],
                         [6, 12, 24, 24])
        self.assertEqual(status.retry_hours("rate_limited", 1, daily=True, retry_after=7200), 2)
        card = {"exchange": "rate_limited", "exchanged_at": "2026-12-02T00:00:00Z",
                "exchange_note": "429 daily limit reached", "retry_after_seconds": 7200}
        hist = [{"checked_at": "2026-12-02T00:00:00Z", "network": "production", "status": "rate_limited"}]
        self.assertEqual(status.next_retry_from(card, hist), "2026-12-02T02:00:00Z")


if __name__ == "__main__":
    unittest.main()
