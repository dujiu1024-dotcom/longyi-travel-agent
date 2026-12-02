"""Regression tests for the technical-debt hardening pass.

Run: python3 -m unittest discover -s tests -v
"""
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

os.environ.setdefault("VERIFICATION_KEY_PATH", os.path.join(tempfile.mkdtemp(), "test_key.pem"))
os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")
os.environ.pop("VERIFY_ALLOW_LOCAL", None)

import atlas  # noqa: E402
import fsutil  # noqa: E402
import jobs  # noqa: E402
import maintenance  # noqa: E402
import netguard  # noqa: E402
import polite  # noqa: E402
import probe_matrix  # noqa: E402
import server  # noqa: E402
import verification  # noqa: E402
from deploy import backup_export  # noqa: E402


class NetguardTests(unittest.TestCase):
    def test_private_literal_and_metadata_blocked(self):
        self.assertFalse(netguard.is_public_url("http://127.0.0.1:2019/config/"))
        self.assertFalse(netguard.is_public_url("http://169.254.169.254/latest/meta-data/"))
        self.assertFalse(netguard.is_public_url("http://10.0.0.5/a2a"))
        self.assertFalse(netguard.is_public_url("http://localhost:8000/"))

    def test_non_standard_port_blocked(self):
        self.assertFalse(netguard.is_public_url("https://example.com:8443/"))
        self.assertFalse(netguard.is_public_url("http://example.com:8080/"))

    def test_hostname_resolving_private_blocked(self):
        with mock.patch("netguard.resolve", return_value=["10.1.2.3"]):
            self.assertFalse(netguard.is_public_url("https://evil.test/card.json"))

    def test_public_host_allowed(self):
        with mock.patch("netguard.resolve", return_value=["93.184.216.34"]):
            self.assertTrue(netguard.is_public_url("https://example.com/card.json"))

    def test_redirect_target_revalidated(self):
        with mock.patch("netguard.is_public_url", return_value=False):
            self.assertEqual(netguard.redirect_target("https://public.test/", "http://127.0.0.1:2019/"), "")

    def test_verification_delegates(self):
        with mock.patch("netguard.is_public_url", return_value=False) as guard:
            self.assertFalse(verification.is_public_url("https://example.com/card.json"))
            guard.assert_called_once()


class ProbeRedirectTests(unittest.TestCase):
    def test_no_auto_redirect(self):
        h = probe_matrix._NoRedirect()
        self.assertIsNone(h.redirect_request(None, None, 302, "", {}, "http://127.0.0.1:2019/"))

    def test_request_blocks_private_before_network(self):
        st, body, err, hdrs = probe_matrix._request("http://127.0.0.1:2019/config/", timeout=0.1)
        self.assertIsNone(st)
        self.assertIn("blocked", err)

    def test_redirect_body_not_persisted(self):
        items = [{"url": "https://public.test/a2a", "method": "POST", "body": {},
                  "headers": {}, "variant": "1.0-jsonrpc"}]
        calls = []

        def fake_post(url, payload, headers, timeout=6, deadline=None):
            calls.append(url)
            if len(calls) == 1:
                return 302, "", "", {"Location": "https://public.test/next"}
            return 200, "<html>SECRET-INTERNAL-BODY</html>", "", {}

        with mock.patch("probe_matrix.build_plan", return_value=items), \
                mock.patch("probe_matrix.post_json", side_effect=fake_post), \
                mock.patch("probe_matrix.netguard.is_public_url", return_value=True), \
                mock.patch("probe_matrix.netguard.redirect_target", return_value="https://public.test/next"):
            out = probe_matrix.probe_endpoint("https://public.test/a2a", timeout=1)
        blob = json.dumps(out, ensure_ascii=False)
        self.assertNotIn("SECRET-INTERNAL-BODY", blob)
        self.assertEqual(calls, ["https://public.test/a2a", "https://public.test/next"])
        self.assertTrue(any(a.get("state") == "blocked" for a in out["attempts"]) or
                        any("redirect target" in (a.get("note") or "") for a in out["attempts"]))

    def test_blocked_redirect_is_not_fetched(self):
        items = [{"url": "https://public.test/a2a", "method": "POST", "body": {},
                  "headers": {}, "variant": "1.0-jsonrpc"}]
        calls = []

        def fake_post(url, payload, headers, timeout=6, deadline=None):
            calls.append(url)
            return 302, "", "", {"Location": "http://127.0.0.1:2019/config/"}

        with mock.patch("probe_matrix.build_plan", return_value=items), \
                mock.patch("probe_matrix.post_json", side_effect=fake_post), \
                mock.patch("probe_matrix.netguard.is_public_url", return_value=True), \
                mock.patch("probe_matrix.netguard.redirect_target", return_value=""):
            out = probe_matrix.probe_endpoint("https://public.test/a2a", timeout=1)
        self.assertEqual(calls, ["https://public.test/a2a"])
        self.assertTrue(any("not a public" in (a.get("note") or "") for a in out["attempts"]))


class ServerGuardTests(unittest.TestCase):
    def test_client_ip_uses_rightmost_hop_from_local_proxy(self):
        h = {"X-Forwarded-For": "1.2.3.4, 5.6.7.8"}
        self.assertEqual(server.client_ip(h, "127.0.0.1"), "5.6.7.8")

    def test_client_ip_ignores_xff_from_public_peer(self):
        h = {"X-Forwarded-For": "9.9.9.9"}
        self.assertEqual(server.client_ip(h, "8.8.8.8"), "8.8.8.8")

    def test_client_ip_rejects_garbage(self):
        h = {"X-Forwarded-For": "not-an-ip"}
        self.assertEqual(server.client_ip(h, "127.0.0.1"), "127.0.0.1")

    def test_ttl_cache_hits_then_expires(self):
        server._TTL_CACHE.clear()
        calls = []
        with mock.patch("server.time.time", side_effect=[100, 101, 111]):
            self.assertEqual(server._ttl("k", 10, lambda: calls.append(1) or "a"), "a")
            self.assertEqual(server._ttl("k", 10, lambda: calls.append(1) or "b"), "a")
            self.assertEqual(server._ttl("k", 10, lambda: calls.append(1) or "c"), "c")
        self.assertEqual(len(calls), 2)


class AsyncJobTests(unittest.TestCase):
    def test_submit_runs_in_background_and_dedups(self):
        seen = []
        url = "https://jobs-%d.test/card.json" % time.time_ns()
        with mock.patch("jobs._run", side_effect=lambda u: seen.append(u)):
            self.assertTrue(jobs.submit_verify(url))
            self.assertTrue(jobs.submit_verify(url))  # deduped while in flight
            self.assertTrue(jobs.wait_idle(3))
        self.assertEqual(seen, [url])


class MaintenanceTests(unittest.TestCase):
    def test_vacuum_keeps_database_valid(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "t.db")
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE t(x TEXT)")
        con.executemany("INSERT INTO t VALUES (?)", [("x" * 200,) for _ in range(50)])
        con.commit()
        con.close()
        out = maintenance.vacuum(path)
        self.assertEqual(out["integrity"], "ok")
        self.assertLessEqual(out["after_bytes"], out["before_bytes"])


class AtomicWriteTests(unittest.TestCase):
    def test_replaces_content_without_leftover_temp(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "x.json")
        fsutil.atomic_write(p, '{"a":1}')
        fsutil.atomic_write(p, '{"a":2}')
        with open(p, encoding="utf-8") as f:
            self.assertEqual(f.read(), '{"a":2}')
        self.assertEqual([n for n in os.listdir(d) if n.startswith(".tmp-")], [])

    def test_replacement_is_readable_by_other_users(self):
        """The worker writes JSON; the web process (another user) must read it."""
        import stat
        d = tempfile.mkdtemp()
        p = os.path.join(d, "visits.json")
        os.chmod(d, 0o755)
        fsutil.atomic_write(p, "{}")
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode) & 0o444, 0o444)
        # A file left 0600 by an older release is repaired on the next write.
        os.chmod(p, 0o600)
        fsutil.atomic_write(p, '{"a":1}')
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode) & 0o444, 0o444)


class AtlasRefreshTests(unittest.TestCase):
    def test_dns_failure_keeps_last_known_geo(self):
        con = sqlite3.connect(":memory:")
        atlas.ensure(con)
        import datetime
        old_iso = datetime.datetime.fromtimestamp(time.time() - 60 * 86400, datetime.timezone.utc
                                                   ).strftime("%Y-%m-%dT%H:%M:%SZ")
        con.execute("INSERT INTO card_geo(card_url,host,ip,cc,city,lat,lon,source,resolved_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    ("https://a.test/card.json", "a.test", "93.1.2.3", "US", "Ashburn", 39.0, -77.5,
                     "ip", old_iso))
        con.commit()
        card = {"card_url": "https://a.test/card.json", "endpoint": "https://a.test/a2a", "country": "US"}
        with mock.patch("atlas._one", return_value=("a.test", None)):
            n = atlas.refresh(con, [card], limit=10)
        self.assertEqual(n, 1)
        row = con.execute("SELECT ip,city,lat,lon,source,resolved_at FROM card_geo").fetchone()
        self.assertEqual(row[1], "Ashburn")
        self.assertEqual(row[4], "ip")
        self.assertNotEqual(row[5], old_iso)
        con.close()


class PoliteGuardTests(unittest.TestCase):
    def test_fetch_rejects_private_url(self):
        self.assertIsNone(polite.fetch("http://127.0.0.1:2019/config/", timeout=0.1))

    def test_fetch_checks_each_url(self):
        with mock.patch("polite.netguard.is_public_url", return_value=False) as guard:
            self.assertIsNone(polite.fetch("https://example.com/x"))
            guard.assert_called()


class BackupRetentionTests(unittest.TestCase):
    def test_retention_clause_for_iso_and_epoch_tables(self):
        now = __import__("datetime").datetime(2026, 12, 2, tzinfo=__import__("datetime").timezone.utc)
        sql, params = backup_export.retention_where("visits", days=30, now=now)
        self.assertIn("WHERE t >=", sql)
        self.assertEqual(params, ["2026-11-02T00:00:00Z"])
        sql, params = backup_export.retention_where("events", days=30, now=now)
        self.assertIsInstance(params[0], float)
        self.assertEqual(backup_export.retention_where("cards", days=30, now=now), ("", []))

    def test_zero_days_keeps_everything(self):
        self.assertEqual(backup_export.retention_where("visits", days=0), ("", []))


class ConfigRegressionTests(unittest.TestCase):
    def _read(self, rel):
        with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
            return f.read()

    def test_vacuum_removed_from_exchange_loop(self):
        self.assertNotIn('con.execute("VACUUM")', self._read("exchange.py"))

    def test_caddy_has_access_log_hsts_and_no_store_assets(self):
        caddy = self._read(os.path.join("deploy", "Caddyfile"))
        self.assertIn("log", caddy)
        self.assertIn("Strict-Transport-Security", caddy)
        self.assertIn('Cache-Control "no-cache"', caddy)
        self.assertIn("header_up X-Forwarded-For {remote_host}", caddy)

    def test_deploy_rotates_release_snapshots(self):
        self.assertIn("BACKUP_KEEP", self._read(os.path.join("deploy", "deploy.sh")))

    def test_worldmap_pan_does_not_reapply_sizes(self):
        js = self._read("worldmap.js")
        self.assertIn("requestAnimationFrame", js)
        self.assertIn("var dots = Array.prototype.slice.call", js)
        move = js.split('el.addEventListener("pointermove"', 1)[1].split("});", 1)[0]
        self.assertNotIn("apply()", move)


if __name__ == "__main__":
    unittest.main()
