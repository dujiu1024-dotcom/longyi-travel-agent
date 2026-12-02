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
        self.assertEqual([status.retry_hours("transient", n) for n in (1, 2, 3, 4)], [1, 6, 24, 72])
        self.assertEqual(status.retry_hours("rate_limited", 9), 72)

    def test_self_host(self):
        self.assertEqual(status.classify_card({"card_url": "https://longyiagent.online/a/x"}), "self_node")


if __name__ == "__main__":
    unittest.main()
