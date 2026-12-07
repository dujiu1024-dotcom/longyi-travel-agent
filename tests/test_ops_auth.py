"""Authentication boundary for internal sales/ops HTTP APIs."""
import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

os.environ.setdefault("VERIFICATION_KEY_PATH", os.path.join(tempfile.mkdtemp(), "test_key.pem"))
os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")

import config  # noqa: E402
import db  # noqa: E402
import server  # noqa: E402


class OpsAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.old_db_path = db.PATH
        db.PATH = os.path.join(cls.tmp.name, "agent.db")
        cls._hit_patch = mock.patch.object(server, "_record_hit")
        cls._hit_patch.start()
        cls.httpd = server.BoundedThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        cls._hit_patch.stop()
        db.PATH = cls.old_db_path
        cls.tmp.cleanup()

    def setUp(self):
        self.old_ops = config.OPS_ADMIN_TOKEN
        self.old_probe = config.PROBE_AUTH_SECRET
        config.OPS_ADMIN_TOKEN = "ops-test-token"
        config.PROBE_AUTH_SECRET = "legacy-probe-token"

    def tearDown(self):
        config.OPS_ADMIN_TOKEN = self.old_ops
        config.PROBE_AUTH_SECRET = self.old_probe

    def request(self, method, path, body=None, token=None, header="Authorization"):
        headers = {}
        if token is not None:
            headers[header] = "Bearer " + token if header == "Authorization" else token
        payload = None
        if body is not None:
            payload = json.dumps(body)
            headers["Content-Type"] = "application/json"
        con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            con.request(method, path, body=payload, headers=headers)
            resp = con.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else {}
        finally:
            con.close()

    def test_actions_require_token_for_read_and_write(self):
        status, _ = self.request("GET", "/api/actions")
        self.assertEqual(status, 401)
        status, _ = self.request("GET", "/api/actions", token="wrong")
        self.assertEqual(status, 401)
        status, _ = self.request("POST", "/api/actions",
                                 body={"op": "create", "title": "must not be created"})
        self.assertEqual(status, 401)

        status, doc = self.request("GET", "/api/actions", token="ops-test-token")
        self.assertEqual(status, 200)
        self.assertIn("items", doc)
        status, created = self.request(
            "POST", "/api/actions",
            body={"op": "create", "title": "authorized action"}, token="ops-test-token")
        self.assertEqual(status, 201)
        self.assertEqual(created["title"], "authorized action")

    def test_intel_requires_token_and_accepts_x_ops_header(self):
        status, _ = self.request("GET", "/api/intel.json")
        self.assertEqual(status, 401)
        status, doc = self.request("GET", "/api/intel.json", token="ops-test-token",
                                   header="X-Ops-Token")
        self.assertEqual(status, 200)
        self.assertIn("candidates", doc)

    def test_missing_server_secret_fails_closed(self):
        config.OPS_ADMIN_TOKEN = ""
        config.PROBE_AUTH_SECRET = ""
        status, _ = self.request("GET", "/api/actions", token="anything")
        self.assertEqual(status, 401)
        status, _ = self.request("GET", "/api/intel.json", token="anything")
        self.assertEqual(status, 401)

    def test_legacy_probe_secret_remains_temporary_fallback(self):
        config.OPS_ADMIN_TOKEN = ""
        status, doc = self.request("GET", "/api/actions", token="legacy-probe-token")
        self.assertEqual(status, 200)
        self.assertIn("items", doc)


if __name__ == "__main__":
    unittest.main()
