"""Regression tests for the remotely-triggerable abuse holes.

Three holes are covered:
  * /api/encounters: raw query cache keys, a rebuild-lock table that only grew,
    six whole-table aggregate scans per miss and no rate limit;
  * /api/verify: a 60s outbound probe running on a public request thread, where
    six clients could pin every slot and take /healthz down with them;
  * authorization._secret(): a literal "local-dev-only" fallback that made
    /stop forgeable whenever one environment variable was missing.

Run: python3 -m unittest tests.test_security_closure -v
"""
import hashlib
import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

os.environ.setdefault("VERIFICATION_KEY_PATH", os.path.join(tempfile.mkdtemp(), "test_key.pem"))
os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")

import authorization as authz  # noqa: E402
import config  # noqa: E402
import db  # noqa: E402
import ratelimit  # noqa: E402
import server  # noqa: E402
import verification  # noqa: E402


def wait_for(predicate, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def pool_has_free_worker(pool):
    if pool._slots.acquire(blocking=False):
        pool._slots.release()
        return True
    return False


class _HttpCase(unittest.TestCase):
    """Boot the real handler on an ephemeral port with a throwaway database."""

    server_kwargs = {}

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.old_db_path = db.PATH
        db.PATH = os.path.join(cls.tmp.name, "agent.db")
        cls._hit_patch = mock.patch.object(server, "_record_hit")
        cls._hit_patch.start()
        cls.httpd = server.BoundedThreadingHTTPServer(
            ("127.0.0.1", 0), server.Handler, **cls.server_kwargs)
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
        server._TTL_CACHE.clear()
        server._TTL_BUILD_LOCKS.clear()
        ratelimit._BUCKETS.clear()

    def request(self, method, path, timeout=10):
        con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            # Do not let a two-worker test server keep handling an idle
            # keep-alive connection while the next request tries to enter.
            con.request(method, path, headers={"Connection": "close"})
            resp = con.getresponse()
            raw = resp.read()
            headers = {k.lower(): v for k, v in resp.getheaders()}
            try:
                doc = json.loads(raw) if raw else {}
            except ValueError:
                doc = None
            return resp.status, doc, headers
        finally:
            con.close()


class EncountersKeyTests(unittest.TestCase):
    def test_key_ignores_order_junk_and_defaults(self):
        a = server._encounters_query("dir=out&page=2&q=Hello")
        b = server._encounters_query("q=hello&page=2&dir=out&junk=1&utm_source=x")
        c = server._encounters_query("q=hello&page=2&dir=out&page=9")
        self.assertEqual(a, b)
        # Repeated parameters keep the first value, so "page=9" cannot fork a key.
        self.assertEqual(a, c)
        self.assertNotIn("junk", a)
        self.assertNotIn("utm_source", a)

    def test_key_drops_unknown_vocabulary_and_clamps_lengths(self):
        key = server._encounters_query(
            "dir=DROP+TABLE&type=../../etc/passwd&result=bogus&page=99999999999&q=" + "a" * 500)
        parsed = dict(pair.split("=", 1) for pair in key.split("&") if pair)
        self.assertNotIn("dir", parsed)
        self.assertNotIn("type", parsed)
        self.assertNotIn("result", parsed)
        self.assertEqual(int(parsed["page"]), server._ENC_PAGE_MAX)
        self.assertEqual(len(parsed["q"]), server._ENC_Q_MAX)

    def test_default_query_is_empty(self):
        self.assertEqual(server._encounters_query(""), "")
        self.assertEqual(server._encounters_query("dir=all&page=1&per=20&q="), "")

    def test_build_lock_table_is_bounded(self):
        old_locks_max, old_cache_max = server._TTL_LOCKS_MAX, server._TTL_MAX
        try:
            server._TTL_LOCKS_MAX = 8
            server._TTL_MAX = 4
            for i in range(120):
                server._ttl(("encounters", "page=%d" % i), 30, lambda i=i: {"i": i})
            self.assertLessEqual(len(server._TTL_BUILD_LOCKS), 8)
            self.assertLessEqual(len(server._TTL_CACHE), 4)
        finally:
            server._TTL_LOCKS_MAX, server._TTL_MAX = old_locks_max, old_cache_max
            server._TTL_CACHE.clear()
            server._TTL_BUILD_LOCKS.clear()


class EncountersRouteTests(_HttpCase):
    def test_junk_queries_collapse_into_one_cached_build(self):
        calls = []

        def fake_doc(key):
            calls.append(key)
            return {"items": [], "counts": {}, "key": key}

        queries = ["dir=out&junk=1", "junk=2&dir=out", "dir=out&page=1&per=20",
                   "dir=out&q=&utm_campaign=abc", "utm_medium=y&dir=out"]
        with mock.patch.object(server, "_encounters_doc", side_effect=fake_doc):
            for query in queries:
                status, doc, _ = self.request("GET", "/api/encounters?" + query)
                self.assertEqual(status, 200)
                self.assertEqual(doc["key"], server._encounters_query("dir=out"))
        self.assertEqual(len(calls), 1, "all junk variants must share one rebuild")
        self.assertEqual(calls[0], server._encounters_query("dir=out"))

    def test_rate_limit_rejects_a_single_client(self):
        old = dict(ratelimit.RULES)
        ratelimit.RULES["encounters"] = (2, 60)
        try:
            with mock.patch.object(server, "_encounters_doc",
                                   side_effect=lambda key: {"items": [], "key": key}):
                statuses = [self.request("GET", "/api/encounters?page=%d" % i)[0]
                            for i in range(3)]
                self.assertEqual(statuses[:2], [200, 200])
                status, doc, headers = self.request("GET", "/api/encounters?page=9")
                self.assertEqual(status, 429)
                self.assertEqual(doc["route"], "encounters")
                self.assertIn("retry-after", headers)
        finally:
            ratelimit.RULES.clear()
            ratelimit.RULES.update(old)
            ratelimit._BUCKETS.clear()


class VerifyPoolTests(unittest.TestCase):
    def setUp(self):
        self.old_pool = server._VERIFY_POOL
        self.pool = server._ProbePool(1)
        server._VERIFY_POOL = self.pool

    def tearDown(self):
        self.pool.close()
        server._VERIFY_POOL = self.old_pool

    def test_saturated_pool_fails_fast_and_timed_out_probe_keeps_its_slot(self):
        gate = threading.Event()

        def probe(url):
            gate.wait(5)
            return {"card_url": url}

        with mock.patch.object(server, "_probe_verify", side_effect=probe):
            with self.assertRaises(server.VerifyTimeout):
                server.run_verify_probe("https://slow.test/card.json", timeout=0.1)
            started = time.time()
            with self.assertRaises(server.VerifyBusy):
                server.run_verify_probe("https://slow.test/card.json", timeout=0.1)
            self.assertLess(time.time() - started, 0.5, "busy must not wait for a slot")
            gate.set()
            self.assertTrue(wait_for(lambda: pool_has_free_worker(self.pool)))
            self.assertEqual(server.run_verify_probe("https://slow.test/card.json", timeout=1),
                             {"card_url": "https://slow.test/card.json"})

    def test_probe_errors_return_to_the_caller(self):
        with mock.patch.object(server, "_probe_verify", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                server.run_verify_probe("https://bad.test/card.json", timeout=1)


class VerifyHttpTests(_HttpCase):
    server_kwargs = {"max_workers": 2, "reserved": 1}

    def setUp(self):
        super().setUp()
        self.old_pool = server._VERIFY_POOL
        self.pool = server._ProbePool(1)
        server._VERIFY_POOL = self.pool
        self.gate = threading.Event()

    def tearDown(self):
        self.gate.set()
        self.pool.close()
        server._VERIFY_POOL = self.old_pool
        super().tearDown()

    def test_slow_probe_times_out_without_pinning_the_public_slot(self):
        def slow(url):
            self.gate.wait(5)
            return {"card_url": url}

        with mock.patch.object(server, "_probe_verify", side_effect=slow), \
                mock.patch.object(server, "VERIFY_TIMEOUT", 0.2):
            started = time.time()
            status, doc, headers = self.request(
                "GET", "/api/verify?url=https://slow.test/card.json")
            elapsed = time.time() - started
            self.assertEqual(status, 504)
            self.assertEqual(doc["code"], "verify_timeout")
            self.assertIn("retry-after", headers)
            self.assertLess(elapsed, 1.5, "the request thread must stop waiting at the deadline")

            # The caller stopped waiting at the deadline. The handler may need
            # one scheduler turn to finish writing/release its worker slot; wait
            # for that release instead of racing the first follow-up request on
            # a two-thread Python 3.10 server.
            self.assertTrue(wait_for(lambda: self.httpd._slots._value > 0),
                            "the finished request must give its public slot back")
            status, _, _ = self.request("GET", "/agent-card.json")
            self.assertEqual(status, 200)

            # Saturation of the *probe pool* is a fast 503, not a queue. Wait
            # for the previous HTTP handler to leave the two-thread server so
            # this reaches run_verify_probe instead of the connection cap.
            self.assertTrue(wait_for(lambda: self.httpd._slots._value > 0))
            status, doc, _ = self.request("GET", "/api/verify?url=https://slow.test/card.json")
            self.assertEqual(status, 503)
            self.assertEqual(doc["code"], "verify_busy")
        self.gate.set()
        self.assertTrue(wait_for(lambda: pool_has_free_worker(self.pool)))


class HealthReserveTests(_HttpCase):
    server_kwargs = {"max_workers": 2, "reserved": 1}

    def test_healthz_survives_when_every_public_slot_is_busy(self):
        gate = threading.Event()

        def blocked_doc(key):
            gate.wait(5)
            return {"items": [], "key": key}

        with mock.patch.object(server, "_encounters_doc", side_effect=blocked_doc):
            holder = threading.Thread(
                target=lambda: self.request("GET", "/api/encounters?dir=out", timeout=10),
                daemon=True)
            holder.start()
            self.assertTrue(wait_for(lambda: self.httpd._slots._value == 0),
                            "the only public slot must be pinned for this test")

            status, doc, _ = self.request("GET", "/healthz", timeout=5)
            self.assertEqual(status, 200)
            self.assertTrue(doc["ok"])

            # The reserve slot is not extra public capacity.
            status, _, _ = self.request("GET", "/agent-card.json", timeout=5)
            self.assertEqual(status, 503)

            gate.set()
            holder.join(timeout=5)


class AuthorizationSecretTests(unittest.TestCase):
    def _blank_secret(self):
        return mock.patch.dict(os.environ, {"PROBE_AUTH_SECRET": "", "AUTHORIZATION_SECRET": "",
                                            "VERIFICATION_HMAC_KEY": ""})

    def test_missing_secret_raises_instead_of_using_a_literal_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "missing.pem")
            with self._blank_secret(), mock.patch.object(config, "SIGNING_KEY_PATH", missing):
                with self.assertRaises(authz.SecretUnavailable) as ctx:
                    authz._secret()
                self.assertIn("PROBE_AUTH_SECRET", str(ctx.exception))
                with self.assertRaises(authz.SecretUnavailable):
                    authz.mint("stop", domain="a.test")
                with self.assertRaises(authz.SecretUnavailable):
                    authz.assert_configured()

    def test_startup_refuses_to_bind_without_a_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "missing.pem")
            with self._blank_secret(), \
                    mock.patch.object(config, "SIGNING_KEY_PATH", missing), \
                    mock.patch.object(server, "BoundedThreadingHTTPServer") as httpd:
                with self.assertRaises(authz.SecretUnavailable):
                    server.main()
                httpd.assert_not_called()

    def test_readable_signing_key_remains_a_valid_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "key.pem")
            with open(path, "wb") as f:
                f.write(b"test-pem")
            with self._blank_secret(), mock.patch.object(config, "SIGNING_KEY_PATH", path):
                self.assertEqual(
                    authz._secret(),
                    hashlib.sha256(b"test-pem\nlongyi-authorization-v1").digest())


class FailClosedSigningTests(unittest.TestCase):
    def test_production_missing_key_never_generates_identity(self):
        with tempfile.TemporaryDirectory() as d:
            missing = os.path.join(d, "missing.pem")
            with mock.patch.object(config, "LONGYI_ENV", "production"), \
                 mock.patch.object(config, "SIGNING_KEY_ENCRYPTED", False), \
                 mock.patch.object(config, "SIGNING_KEY_PATH", missing), \
                 mock.patch.object(verification, "_KEY_CACHE", {}):
                with self.assertRaises(RuntimeError):
                    verification.assert_signing_configured()
                with self.assertRaises(RuntimeError):
                    verification._load_key()
                self.assertFalse(os.path.exists(missing))

    def test_test_mode_can_generate_explicit_temporary_key(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "test.pem")
            with mock.patch.object(config, "LONGYI_ENV", "test"), \
                 mock.patch.object(config, "SIGNING_KEY_ENCRYPTED", False), \
                 mock.patch.object(config, "SIGNING_KEY_PATH", path), \
                 mock.patch.object(verification, "_KEY_CACHE", {}):
                self.assertEqual(verification._load_key()[2], "Ed25519")
                self.assertTrue(os.path.exists(path))

    def test_missing_cryptography_does_not_fall_back_to_hmac(self):
        # _load_key() memoises the key, so a cache filled by any earlier test
        # would short-circuit the imports below and make this pass without ever
        # exercising the fail-closed path.
        with mock.patch.object(verification, "_KEY_CACHE", {}), \
             mock.patch.dict("sys.modules", {"cryptography": None,
                                             "cryptography.hazmat": None,
                                             "cryptography.hazmat.primitives": None}):
            with self.assertRaises(RuntimeError):
                verification._load_key()


class VerifyDeadlineAndGlobalQuotaTests(unittest.TestCase):
    def test_verify_card_receives_one_absolute_deadline(self):
        seen = {}
        card = {"card_url": "https://deadline.test/card.json", "name": "D",
                "endpoint": "https://deadline.test/a2a"}
        def discover(url, **kwargs):
            seen["card_deadline"] = kwargs.get("deadline")
            return card, [], "", 200, url
        def handshake(card, deadline):
            seen["handshake_deadline"] = deadline
            return ("card_ok", "stopped", "test", "", [], "", "", "")
        deadline = time.time() + 7
        with mock.patch.object(verification.probe_matrix, "discover_card", side_effect=discover), \
             mock.patch.object(verification, "is_public_url", return_value=True), \
             mock.patch.object(verification, "_run_handshake", side_effect=handshake):
            verification.verify_card("https://deadline.test/card.json", do_handshake=True,
                                      con=None, deadline=deadline)
        self.assertEqual(seen["handshake_deadline"], deadline)
        self.assertLessEqual(seen["card_deadline"], deadline)

    def test_global_quota_is_process_wide(self):
        old = (server.VERIFY_GLOBAL_RATE, server._VERIFY_GLOBAL_CALLS)
        try:
            server.VERIFY_GLOBAL_RATE = 2
            server._VERIFY_GLOBAL_CALLS = []
            self.assertEqual(server.verify_global_allow()[0], True)
            self.assertEqual(server.verify_global_allow()[0], True)
            allowed, retry = server.verify_global_allow()
            self.assertFalse(allowed)
            self.assertGreater(retry, 0)
        finally:
            server.VERIFY_GLOBAL_RATE, server._VERIFY_GLOBAL_CALLS = old


if __name__ == "__main__":
    unittest.main()
