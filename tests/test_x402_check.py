import base64
import json
import unittest
from unittest import mock

import x402_check

CHALLENGE = {
    "x402Version": 2,
    "resource": {"url": "https://api.example.com/paid", "description": "Example",
                 "mimeType": "application/json"},
    "accepts": [{
        "scheme": "exact",
        "network": "eip155:8453",
        "amount": "20000",
        "asset": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        "payTo": "0x" + "11" * 20,
        "maxTimeoutSeconds": 60,
        "extra": {"name": "USD Coin", "version": "2"},
        "outputSchema": {"input": {"type": "object"}},
    }],
    "extensions": {"bazaar": {"schema": {"properties": {"input": {"type": "object"}}}}},
}


def response(status=402, doc=None, header=True):
    body = json.dumps(doc if doc is not None else CHALLENGE).encode()
    headers = {"content-type": "application/json"}
    if header:
        headers["payment-required"] = base64.b64encode(body).decode()
    return {"ok": True, "status": status, "headers": headers,
            "content_type": "application/json", "raw": body if not header else b"",
            "elapsed_ms": 12}


class UrlGuardTest(unittest.TestCase):
    def test_rejects_private_and_invalid_targets(self):
        for url in ("http://127.0.0.1/x", "http://localhost:8000/x", "http://10.0.0.5/x",
                    "http://169.254.169.254/latest/meta-data", "http://[::1]/x",
                    "ftp://example.com/x", "http://user:pass@example.com/x",
                    "http://93.184.216.34:8080/x"):
            with self.subTest(url=url):
                with self.assertRaises(x402_check.CheckError):
                    x402_check.validate_public_url(url)

    def test_rejects_write_methods(self):
        with self.assertRaises(x402_check.CheckError):
            x402_check.check_endpoint("https://example.com/paid", method="POST")


class ParseTest(unittest.TestCase):
    def test_header_is_decoded_first(self):
        parsed = x402_check.parse_challenge(response())
        self.assertEqual(parsed["source"], "PAYMENT-REQUIRED header")
        self.assertEqual(parsed["doc"]["x402Version"], 2)

    def test_body_is_fallback(self):
        parsed = x402_check.parse_challenge(response(header=False))
        self.assertEqual(parsed["source"], "response body")
        self.assertTrue(parsed["body_decodable"])


class AnalyzeTest(unittest.TestCase):
    def setUp(self):
        self.fac = mock.patch("x402_check.probe_facilitator",
                              return_value={"declared": "https://facilitator.example",
                                            "reachable": True, "status": 200, "latency_ms": 5})
        self.fac.start()
        self.addCleanup(self.fac.stop)

    def test_compliant_challenge(self):
        out = x402_check.analyze_response("https://api.example.com/paid", "GET", response())
        self.assertTrue(out["compliant"], out["suspicious"])
        self.assertEqual(out["score"], 100)
        self.assertEqual(out["price_usdc"], 0.02)
        self.assertEqual(out["network"], "eip155:8453")
        self.assertTrue(out["challenge"]["bazaar"])
        self.assertFalse(out["settlements"]["checked"])

    def test_non_402_is_not_compliant(self):
        out = x402_check.analyze_response("https://api.example.com/paid", "GET", response(status=200))
        self.assertFalse(out["compliant"])
        self.assertIn("http_402", {x["code"] for x in out["suspicious"]})

    def test_wrong_asset_and_network_are_flagged(self):
        doc = json.loads(json.dumps(CHALLENGE))
        doc["accepts"][0]["asset"] = "0x" + "22" * 20
        doc["accepts"][0]["network"] = "eip155:1"
        out = x402_check.analyze_response("https://api.example.com/paid", "GET",
                                          response(doc=doc), settlements=False)
        codes = {x["code"] for x in out["suspicious"]}
        self.assertIn("asset_usdc_base", codes)
        self.assertIn("network_caip2", codes)
        self.assertFalse(out["compliant"])


if __name__ == "__main__":
    unittest.main()
