"""The smoke gate must verify a real signature, not just count rows.

`deploy/verify_record.py` is exercised against records built and rendered by the
real verification module, including an HTTP round trip through a local server,
so the deploy gate cannot silently regress into "a record has a key_id".
"""
import contextlib
import copy
import importlib.util
import io
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")

import verification  # noqa: E402


def _load_gate():
    path = os.path.join(ROOT, "deploy", "verify_record.py")
    spec = importlib.util.spec_from_file_location("longyi_verify_record_gate", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GATE = _load_gate()


def _card(**kw):
    card = {
        "name": "Peer Agent",
        "card_url": "https://peer.test/agent-card.json",
        "endpoint": "https://peer.test/a2a",
        "exchange": "sent",
        "exchanged_at": "2026-01-01T00:00:00Z",
    }
    card.update(kw)
    return card


def _record(**kw):
    return verification.build_record(_card(**kw), http_status=200, latency_ms=12,
                                     evidence_note="HTTP 200")


def _published(record):
    """The shape /api/verifications/<id>.json returns: public record + citation."""
    public = verification.public_record(copy.deepcopy(record))
    public["citation"] = {}
    return public


class SignatureGateTest(unittest.TestCase):
    def setUp(self):
        self.record = _record()
        self.keys = verification.public_key_doc()

    def test_real_record_verifies_with_its_published_key(self):
        ok, reason, kid = GATE.verify_signature(self.record, self.keys)
        self.assertTrue(ok, reason)
        self.assertEqual(kid, self.record["signature"]["key_id"])

    def test_published_citation_field_is_not_part_of_the_signature(self):
        published = _published(self.record)
        ok, reason, _kid = GATE.verify_signature(published, self.keys)
        self.assertTrue(ok, reason)

    def test_evidence_raw_attached_after_signing_is_ignored(self):
        record = _record()
        record["evidence"]["raw"] = {"body": "attached after signing"}
        ok, reason, _kid = GATE.verify_signature(record, self.keys)
        self.assertTrue(ok, reason)

    def test_tampered_claim_fails(self):
        record = copy.deepcopy(self.record)
        record["claim"]["en"] = "Tampered after signing"
        ok, reason, _kid = GATE.verify_signature(record, self.keys)
        self.assertFalse(ok)
        self.assertIn("sha256 mismatch", reason)

    def test_tampered_evidence_hash_fails(self):
        record = copy.deepcopy(self.record)
        record["evidence"]["sha256"] = "0" * 64
        ok, reason, _kid = GATE.verify_signature(record, self.keys)
        self.assertFalse(ok)
        self.assertIn("sha256 mismatch", reason)

    def test_unknown_key_id_fails(self):
        record = copy.deepcopy(self.record)
        record["signature"]["key_id"] = "0123456789abcdef"
        ok, reason, _kid = GATE.verify_signature(record, self.keys)
        self.assertFalse(ok)
        self.assertIn("not published", reason)

    def test_hmac_record_cannot_pass_the_public_gate(self):
        record = copy.deepcopy(self.record)
        record["signature"]["alg"] = "HMAC-SHA256"
        ok, reason, _kid = GATE.verify_signature(record, self.keys)
        self.assertFalse(ok)
        self.assertIn("not Ed25519", reason)


class PageStatusTest(unittest.TestCase):
    def setUp(self):
        self.record = _record()
        self.public = verification.public_record(copy.deepcopy(self.record))
        self.page = verification.render_page(self.public)
        self.vstatus, self.status_path = GATE.load_status_module([ROOT])

    def test_page_shows_the_signed_status(self):
        self.assertIsNotNone(self.vstatus, "status.py not found from the repo root")
        ok, reason, key = GATE.check_page_status(self.page, self.public, self.vstatus)
        self.assertTrue(ok, reason)
        self.assertEqual(key, "verified")

    def test_page_with_another_status_fails(self):
        broken = self.page.replace('data-en="verified"', 'data-en="unreachable"')
        self.assertNotEqual(broken, self.page)
        ok, reason, _key = GATE.check_page_status(broken, self.public, self.vstatus)
        self.assertFalse(ok)
        self.assertIn("does not declare status key", reason)

    def test_page_with_another_label_fails(self):
        broken = self.page.replace("<b>验真通过</b>", "<b>仅自述</b>")
        self.assertNotEqual(broken, self.page)
        ok, reason, _key = GATE.check_page_status(broken, self.public, self.vstatus)
        self.assertFalse(ok)
        self.assertIn("status label", reason)

    def test_status_outside_the_vocabulary_fails(self):
        record = copy.deepcopy(self.public)
        record["check"]["status"] = "invented_state"
        ok, reason, _key = GATE.check_page_status(self.page, record, self.vstatus)
        self.assertFalse(ok)
        self.assertIn("not in status.py", reason)


class _CannedHandler(BaseHTTPRequestHandler):
    routes = {}

    def do_GET(self):  # noqa: N802 - http.server API
        body = self.routes.get(self.path.split("?")[0])
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class PublishedRecordTest(unittest.TestCase):
    """Whole-gate behaviour over HTTP, the way smoke.sh calls it."""

    def _serve(self, record):
        public = verification.public_record(copy.deepcopy(record))
        rid = public["id"]
        public["citation"] = {}
        routes = {
            "/api/verifications.json": json.dumps({
                "updated": verification.now_iso(),
                "count": 1, "returned": 1, "truncated": False,
                "records": [verification.summary(public)],
            }),
            "/api/verifications/%s.json" % rid: json.dumps(public),
            "/.well-known/verification-key.json": json.dumps(verification.public_key_doc()),
            "/v/%s" % rid: verification.render_page(public),
        }
        handler = type("Canned", (_CannedHandler,), {"routes": routes})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return "http://127.0.0.1:%d" % server.server_address[1]

    def _run(self, base):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = GATE.main(["--base", base, "--status-module", ROOT, "--timeout", "5"])
        return code, out.getvalue()

    def test_gate_passes_on_a_real_published_record(self):
        base = self._serve(_record())
        code, out = self._run(base)
        self.assertEqual(code, 0, out)
        self.assertIn("PASS signature+status", out)

    def test_gate_fails_when_the_published_record_is_tampered(self):
        record = _record()
        record["subject"]["name"] = "Tampered"
        base = self._serve(record)
        code, out = self._run(base)
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL", out)
        self.assertIn("sha256 mismatch", out)


if __name__ == "__main__":
    unittest.main()
