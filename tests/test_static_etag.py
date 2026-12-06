"""Conditional-request (ETag / Last-Modified → 304) for the static file server.

Run: python3 -m unittest tests.test_static_etag -v
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

os.environ.setdefault("VERIFICATION_KEY_PATH", os.path.join(tempfile.mkdtemp(), "test_key.pem"))
os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")

import server  # noqa: E402


def _make_handler(headers=None):
    """Build a Handler without running __init__ (no real socket needed)."""
    h = server.Handler.__new__(server.Handler)
    h.headers = headers or {}
    return h


class StaticEtagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.body = b'{"cards": [], "count": 0}'
        self.path = os.path.join(self.tmp, "cards.json")
        with open(self.path, "wb") as f:
            f.write(self.body)
        self.stat = os.stat(self.path)
        self.etag = '"%x-%x"' % (self.stat.st_mtime_ns, self.stat.st_size)
        self.h = _make_handler()

    def _run(self):
        """Patch the filesystem lookup so do_GET's fallback serves our tmp file."""
        captured = {}

        def fake_send(code, body=b"", ctype="application/json", extra=None, head=False):
            captured.update(code=code, body=body, extra=extra or {})
            return (code, body)

        self.h._send = fake_send
        with mock.patch.object(server, "_safe_path", return_value=self.path):
            self.h._serve_static(self.path)
        return captured

    def test_fresh_get_carries_etag_and_last_modified(self):
        captured = {}

        def fake_send(code, body=b"", ctype="application/json", extra=None, head=False):
            captured.update(code=code, body=body, extra=extra or {})

        h = _make_handler({})
        h._send = fake_send
        with mock.patch.object(server, "_safe_path", return_value=self.path):
            h._serve_static(self.path)
        self.assertEqual(captured["code"], 200)
        self.assertEqual(captured["body"], self.body)
        self.assertEqual(captured["extra"].get("ETag"), self.etag)
        self.assertIn("Last-Modified", captured["extra"])

    def test_if_none_match_returns_304(self):
        captured = {}
        h = _make_handler({"If-None-Match": self.etag})
        h._send = lambda code, body=b"", ctype="application/json", extra=None, head=False: \
            captured.update(code=code, body=body)
        with mock.patch.object(server, "_safe_path", return_value=self.path):
            h._serve_static(self.path)
        self.assertEqual(captured["code"], 304)
        self.assertEqual(captured["body"], b"")

    def test_if_none_match_star_matches(self):
        captured = {}
        h = _make_handler({"If-None-Match": "*"})
        h._send = lambda code, body=b"", ctype="application/json", extra=None, head=False: \
            captured.update(code=code)
        with mock.patch.object(server, "_safe_path", return_value=self.path):
            h._serve_static(self.path)
        self.assertEqual(captured["code"], 304)

    def test_changed_etag_does_not_return_304(self):
        captured = {}
        h = _make_handler({"If-None-Match": '"stale-etag"'})
        h._send = lambda code, body=b"", ctype="application/json", extra=None, head=False: \
            captured.update(code=code)
        with mock.patch.object(server, "_safe_path", return_value=self.path):
            h._serve_static(self.path)
        self.assertEqual(captured["code"], 200)

    def test_if_modified_since_in_future_returns_304(self):
        captured = {}
        future = self.stat.st_mtime + 3600
        import email.utils
        ims = email.utils.formatdate(future, usegmt=True)
        h = _make_handler({"If-Modified-Since": ims})
        h._send = lambda code, body=b"", ctype="application/json", extra=None, head=False: \
            captured.update(code=code)
        with mock.patch.object(server, "_safe_path", return_value=self.path):
            h._serve_static(self.path)
        self.assertEqual(captured["code"], 304)


if __name__ == "__main__":
    unittest.main()
