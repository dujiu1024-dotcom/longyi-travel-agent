"""Regression tests for the technical-debt hardening pass.

Run: python3 -m unittest discover -s tests -v
"""
import json
import os
import sqlite3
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


class LegacySchemaTests(unittest.TestCase):
    def test_connect_adds_nick_before_encounters_query(self):
        import db
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "agent.db")
            old_path = db.PATH
            db.PATH = path
            con = sqlite3.connect(path)
            con.executescript(db.SCHEMA)
            con.executescript("""
                CREATE TABLE visits_legacy(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, t TEXT, kind TEXT,
                    method TEXT, from_name TEXT, text TEXT, cards TEXT,
                    ip_country TEXT, city TEXT);
                DROP TABLE visits;
                ALTER TABLE visits_legacy RENAME TO visits;
            """)
            con.commit()
            con.close()
            try:
                con = db.connect()
                try:
                    cols = {r[1] for r in con.execute("PRAGMA table_info(visits)")}
                    self.assertIn("nick", cols)
                    self.assertIn("who", cols)
                    query = server._encounters_query("page=1&per=15&type=content")
                    doc = server._encounters_doc(query)
                    self.assertEqual(doc["items"], [])
                finally:
                    con.close()
            finally:
                db.PATH = old_path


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

    def test_ttl_single_flight_serves_stale_during_rebuild(self):
        """A burst must not stack N rebuilds, and must not block behind one."""
        server._TTL_CACHE.clear()
        server._TTL_BUILD_LOCKS.clear()
        builds = []
        gate = threading.Event()

        def build():
            builds.append(1)
            gate.wait(2.0)  # hold the rebuild open so others arrive mid-build
            return {"v": len(builds)}

        # Populate a fresh snapshot, then hand-expire it so the burst sees a
        # stale value but no in-flight rebuild yet.
        self.assertEqual(server._ttl("k", 30, lambda: {"v": 0}), {"v": 0})
        server._TTL_CACHE["k"] = (time.time() - 1, {"v": 0})

        results = []
        threads = [threading.Thread(target=lambda: results.append(
            server._ttl("k", 30, build))) for _ in range(8)]
        for t in threads:
            t.start()
        time.sleep(0.05)
        gate.set()  # release the in-flight rebuild
        for t in threads:
            t.join()

        self.assertEqual(len(builds), 1, "burst must trigger a single rebuild")
        # Stale-while-rebuild: mid-rebuild callers get the previous snapshot,
        # the rebuilder gets the fresh one. Only these two values are legal.
        self.assertEqual(set(str(r) for r in results), {"{'v': 0}", "{'v': 1}"})

    def test_warm_once_populates_route_cache_keys(self):
        """One warming pass must fill the same _TTL_CACHE keys the routes read."""
        server._TTL_CACHE.clear()
        next_due = [0.0] * len(server._WARM_SPECS)  # everything due immediately
        server._warm_once(next_due)
        for i, (key, _, _, _) in enumerate(server._WARM_SPECS):
            hit = server._TTL_CACHE.get(key)
            self.assertIsNotNone(hit, f"{key} must be warmed into _TTL_CACHE")
            self.assertGreater(hit[0], time.time(), f"{key} snapshot must be unexpired")
            self.assertGreater(next_due[i], time.time(),
                               f"{key} next-due must be pushed past now")
        # The stats page's heaviest endpoint is warmed by design.
        self.assertIn("verifications:list", server._TTL_CACHE)

    def test_warm_once_tolerates_a_failing_spec(self):
        """A raising build must not block the specs around it."""
        server._TTL_CACHE.clear()
        original = server._WARM_SPECS
        try:
            server._WARM_SPECS = (
                ("bad", 30, lambda: (_ for _ in ()).throw(RuntimeError("boom")), 20),
                ("good", 30, lambda: {"ok": 1}, 20),
            )
            server._warm_once([0.0, 0.0])
        finally:
            server._WARM_SPECS = original
        self.assertNotIn("bad", server._TTL_CACHE, "failing spec leaves nothing warm")
        self.assertIsNotNone(server._TTL_CACHE.get("good"),
                             "the spec after the failure still warms")


class AsyncJobTests(unittest.TestCase):
    def test_submit_runs_in_background_and_dedups(self):
        seen = []
        url = "https://jobs-%d.test/card.json" % time.time_ns()
        gate = threading.Event()

        def fake_run(u):
            seen.append(u)
            gate.wait(3)  # keep the first job in flight until both submits happen

        with mock.patch("jobs._run", side_effect=fake_run):
            self.assertTrue(jobs.submit_verify(url))
            self.assertTrue(jobs.submit_verify(url))  # deduped while in flight
            gate.set()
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

    def test_validated_ip_is_pinned_for_connect(self):
        with mock.patch("netguard.resolve", return_value=["93.184.216.34"]):
            self.assertTrue(netguard.is_public_url("https://example.com/x", pin_address=True))
        self.assertEqual(netguard.pinned_ip("example.com"), "93.184.216.34")
        conn = netguard.PinnedHTTPConnection("example.com", 80, timeout=2)
        with mock.patch("netguard.socket.create_connection") as create:
            create.return_value = mock.MagicMock()
            conn.connect()
        self.assertEqual(create.call_args[0][0][0], "93.184.216.34")

    def test_local_bypass_refuses_production_start(self):
        env = {"VERIFY_ALLOW_LOCAL": "1", "PUBLIC_BASE_URL": "https://longyiagent.online"}
        with mock.patch.dict(os.environ, env, clear=False):
            with self.assertRaises(SystemExit):
                netguard.assert_production_safe()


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
        with open(os.path.join(ROOT, "deploy", "longyi-backup.service"), encoding="utf-8") as f:
            service = f.read()
        self.assertIn("0 disables pruning", service)
        with open(os.path.join(ROOT, "deploy", "backup_export.py"), encoding="utf-8") as f:
            exporter = f.read()
        self.assertIn("0 disables row pruning", exporter)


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


class VisitTranslationTests(unittest.TestCase):
    def _con(self, texts):
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE visits (id INTEGER PRIMARY KEY AUTOINCREMENT, t TEXT, text TEXT, "
                    "text_zh TEXT, text_en TEXT, trans TEXT, trans_at TEXT, "
                    "quality TEXT, quality_note TEXT, quality_at TEXT)")
        for i, text in enumerate(texts):
            con.execute("INSERT INTO visits(t,text) VALUES (?,?)",
                        ("2026-12-02T00:00:%02dZ" % i, text))
        con.commit()
        return con

    def test_batch_translates_and_keeps_original(self):
        import exchange
        con = self._con(["你好，来打个招呼", "Open want: road bike", ""])
        calls = []

        def fake(prompt, n):
            calls.append(n)
            texts = json.loads(prompt.rsplit("\n\n", 1)[1])
            table = {"你好，来打个招呼": ("你好，来打个招呼", "Hi, just saying hello"),
                     "Open want: road bike": ("公开需求：公路车", "Open want: road bike")}
            return [{"zh": table[t][0], "en": table[t][1]} for t in texts]

        self.assertEqual(exchange.translate_visits(con, llm=fake), 2)
        rows = con.execute("SELECT text,text_zh,text_en,trans FROM visits ORDER BY id").fetchall()
        self.assertEqual(rows[0][0], "你好，来打个招呼")  # original untouched
        self.assertEqual(rows[0][2], "Hi, just saying hello")
        self.assertEqual(rows[1][1], "公开需求：公路车")
        self.assertTrue(all(r[3] == "ok" for r in rows[:2]))
        self.assertEqual(calls, [2])

    def test_failure_marks_row_and_keeps_original(self):
        import exchange
        con = self._con(["Bonjour, je viens visiter"])
        self.assertEqual(exchange.translate_visits(con, llm=lambda prompt, n: None), 0)
        text, zh, en, trans = con.execute(
            "SELECT text,text_zh,text_en,trans FROM visits").fetchone()
        self.assertEqual(text, "Bonjour, je viens visiter")
        self.assertIsNone(zh)
        self.assertIsNone(en)
        self.assertEqual(trans, "failed")

    def test_no_provider_key_is_a_no_op(self):
        import exchange
        con = self._con(["hello"])
        old = {k: os.environ.pop(k, None) for k in exchange.LLM_KEY_ENVS}
        try:
            self.assertEqual(exchange.translate_visits(con), 0)
            self.assertIsNone(con.execute("SELECT trans FROM visits").fetchone()[0])
        finally:
            for k, v in old.items():
                if v is not None:
                    os.environ[k] = v


class LLMProviderCooldownTests(unittest.TestCase):
    def setUp(self):
        import exchange
        self.exchange = exchange
        self.saved_env = {k: os.environ.get(k) for k in exchange.LLM_KEY_ENVS}
        self.saved_env["GROQ_MODEL"] = os.environ.get("GROQ_MODEL")
        for k in exchange.LLM_KEY_ENVS:
            os.environ.pop(k, None)
        self.old_dead = dict(exchange.DEAD)
        self.old_until = dict(exchange.DEAD_UNTIL)
        exchange.DEAD.clear()
        exchange.DEAD_UNTIL.clear()

    def tearDown(self):
        for k, v in self.saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.exchange.DEAD.clear()
        self.exchange.DEAD.update(self.old_dead)
        self.exchange.DEAD_UNTIL.clear()
        self.exchange.DEAD_UNTIL.update(self.old_until)

    def test_cooled_down_provider_is_retried(self):
        ex = self.exchange
        os.environ["GROQ_API_KEY"] = "test-key"
        os.environ["GROQ_MODEL"] = "test-model"
        ex.DEAD["GROQ_API_KEY"] = 2
        ex.DEAD_UNTIL["GROQ_API_KEY"] = time.monotonic() + 300
        with mock.patch.object(ex.urllib.request, "urlopen") as urlopen:
            self.assertIsNone(ex.llm_json("prompt", 1))
            urlopen.assert_not_called()

        # Cooldown elapsed: the same provider is probed again automatically.
        ex.DEAD_UNTIL["GROQ_API_KEY"] = 0
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(
            {"choices": [{"message": {"content": '[{"title":"t","body":"b"}]'}}]}).encode()
        meta = {}
        with mock.patch.object(ex.urllib.request, "urlopen", return_value=response):
            arr = ex.llm_json("prompt", 1, meta=meta)
        self.assertEqual(arr, [{"title": "t", "body": "b"}])
        self.assertEqual(meta["provider"], "GROQ_API_KEY")
        self.assertEqual(ex.DEAD.get("GROQ_API_KEY"), 0)


class StatusMachineTests(unittest.TestCase):
    def test_hello_all_network_failure_is_transient(self):
        import exchange
        with mock.patch.object(exchange, "post_any",
                               return_value=(None, "", "URLError: <urlopen error timed out>")):
            state, note = exchange.hello({}, endpoint="https://down.test/a2a")
        self.assertEqual(state, "transient")
        self.assertIn("last_error_class=", note)

    def test_attempt_status_uses_http_code_not_only_html(self):
        import sitegen
        self.assertEqual(sitegen._attempt_status(
            {"http_status": 404, "detail": "<!doctype html><html>not found"}), "no_endpoint")
        self.assertEqual(sitegen._attempt_status(
            {"http_status": 405, "detail": "<html>method not allowed"}), "no_endpoint")
        self.assertEqual(sitegen._attempt_status(
            {"http_status": 200, "detail": "<!doctype html><html>"}), "non_a2a")
        self.assertEqual(sitegen._attempt_status(
            {"http_status": 401, "detail": "authentication required"}), "auth_required")

    def test_save_cards_keeps_newer_stored_evidence(self):
        import db as agentdb
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE cards (identity TEXT PRIMARY KEY, card_url TEXT UNIQUE, name TEXT, "
                    "endpoint TEXT, exchange TEXT, first_seen TEXT, last_seen TEXT, doc TEXT NOT NULL)")
        con.execute("CREATE TABLE aliases (url TEXT PRIMARY KEY, identity TEXT NOT NULL)")
        old = {"card_url": "https://guard.test/card", "name": "Newer", "exchange": "sent",
               "exchanged_at": "2026-12-02T00:00:00Z", "status": "verified"}
        con.execute("INSERT INTO cards VALUES (?,?,?,?,?,?,?,?)",
                    ("id", old["card_url"], "Newer", "", "sent", "", "", json.dumps(old)))
        stale = {"card_url": "https://guard.test/card", "name": "Older", "exchange": "transient",
                 "exchanged_at": "2026-12-01T00:00:00Z", "status": "transient"}
        agentdb.save_cards(con, {stale["card_url"]: stale}, lambda c: "id")
        doc = json.loads(con.execute("SELECT doc FROM cards").fetchone()[0])
        self.assertEqual(doc["exchange"], "sent")
        self.assertEqual(doc["status"], "verified")

    def test_worker_snapshot_cannot_erase_card_denial(self):
        import db as agentdb
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE cards (identity TEXT PRIMARY KEY, card_url TEXT UNIQUE, name TEXT, "
                    "endpoint TEXT, exchange TEXT, first_seen TEXT, last_seen TEXT, doc TEXT NOT NULL)")
        con.execute("CREATE TABLE aliases (url TEXT PRIMARY KEY, identity TEXT NOT NULL)")
        con.execute("CREATE TABLE authorization_stops (subject_type TEXT, subject TEXT, active INTEGER)")
        url = "https://guard.test/card"
        denied = {"card_url": url, "name": "Guard", "exchange": "pending",
                  "exchanged_at": "2026-12-02T00:00:00Z",
                  "probe_authorization": "denied", "authorization_updated_at": "2026-12-02T01:00:00Z",
                  "auth_paused": True, "terminal": True}
        con.execute("INSERT INTO cards VALUES (?,?,?,?,?,?,?,?)",
                    ("id", url, "Guard", "", "pending", "", "", json.dumps(denied)))
        # Worker loaded before /deny, then finishes a probe with a newer exchanged_at.
        stale = {"card_url": url, "name": "Guard", "exchange": "sent",
                 "exchanged_at": "2026-12-02T02:00:00Z", "status": "verified"}
        agentdb.save_cards(con, {url: stale}, lambda c: "id")
        doc = json.loads(con.execute("SELECT doc FROM cards").fetchone()[0])
        self.assertEqual(doc["exchange"], "sent")  # probe evidence may advance
        self.assertEqual(doc["probe_authorization"], "denied")
        self.assertTrue(doc["auth_paused"])
        self.assertTrue(doc["terminal"])
        self.assertTrue(agentdb.card_probe_blocked(con, url))

    def test_explicit_reauthorization_clears_stale_worker_pause(self):
        import db as agentdb
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE cards (identity TEXT PRIMARY KEY, card_url TEXT UNIQUE, name TEXT, "
                    "endpoint TEXT, exchange TEXT, first_seen TEXT, last_seen TEXT, doc TEXT NOT NULL)")
        con.execute("CREATE TABLE aliases (url TEXT PRIMARY KEY, identity TEXT NOT NULL)")
        con.execute("CREATE TABLE authorization_stops (subject_type TEXT, subject TEXT, active INTEGER)")
        url = "https://guard.test/card"
        authorized = {"card_url": url, "name": "Guard", "probe_authorization": "authorized",
                      "authorization_updated_at": "2026-12-02T03:00:00Z"}
        con.execute("INSERT INTO cards VALUES (?,?,?,?,?,?,?,?)",
                    ("id", url, "Guard", "", "sent", "", "", json.dumps(authorized)))
        stale = {"card_url": url, "name": "Guard", "probe_authorization": "denied",
                 "authorization_updated_at": "2026-12-01T00:00:00Z",
                 "auth_paused": True, "terminal": True}
        agentdb.save_cards(con, {url: stale}, lambda c: "id")
        doc = json.loads(con.execute("SELECT doc FROM cards").fetchone()[0])
        self.assertEqual(doc["probe_authorization"], "authorized")
        self.assertNotIn("auth_paused", doc)
        self.assertFalse(agentdb.card_probe_blocked(con, url))

    def test_active_domain_stop_blocks_probe_for_any_card_on_host(self):
        import db as agentdb
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE cards (identity TEXT PRIMARY KEY, card_url TEXT UNIQUE, name TEXT, "
                    "endpoint TEXT, exchange TEXT, first_seen TEXT, last_seen TEXT, doc TEXT NOT NULL)")
        con.execute("CREATE TABLE authorization_stops (subject_type TEXT, subject TEXT, active INTEGER)")
        con.execute("INSERT INTO authorization_stops VALUES ('domain','guard.test',1)")
        self.assertTrue(agentdb.card_probe_blocked(con, "https://agent.guard.test/card"))
        self.assertFalse(agentdb.card_probe_blocked(con, "https://other.test/card"))

    def test_older_verification_does_not_overwrite_newer(self):
        import verification
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE verifications (id TEXT PRIMARY KEY, subject_url TEXT, subject_name TEXT, "
                    "result TEXT, level TEXT, confidence REAL, checked_at TEXT, record TEXT, "
                    "signature TEXT, signature_alg TEXT, key_id TEXT, created_at TEXT)")
        card = {"card_url": "https://guard.test/card", "name": "Guard", "exchange": "sent"}
        newer = verification.build_record(card, checked_at="2026-12-02T00:00:00Z")
        older = verification.build_record(card, checked_at="2026-12-01T00:00:00Z")
        self.assertTrue(verification.upsert(con, newer))
        self.assertFalse(verification.upsert(con, older))
        stored = json.loads(con.execute("SELECT record FROM verifications").fetchone()[0])
        self.assertEqual(stored["check"]["checked_at"], "2026-12-02T00:00:00Z")


class GeoNameTests(unittest.TestCase):
    def test_known_city_and_country_names(self):
        import geoname
        cases = {"Jinan": "济南", "Jinrongjie": "金融街", "Tai Wai": "大围", "Kwai Chung": "葵涌",
                 "Santa Clara": "圣克拉拉", "Ashburn": "阿什本", "Shibuya City": "涩谷",
                 "Los Angeles": "洛杉矶", "Hohhot": "呼和浩特", "Taiyuan": "太原",
                 "Nanjing": "南京", "Chengdu": "成都", "Dublin": "都柏林"}
        for en, zh in cases.items():
            self.assertEqual(geoname.city_zh(en, {}), None)  # empty map: unknown
            self.assertEqual(geoname.CITY_ZH[en], zh)
        self.assertEqual(geoname.country_zh("US"), "美国")
        self.assertEqual(geoname.country_zh("HK"), "中国香港")
        self.assertIsNone(geoname.country_zh("ZZ"))

    def test_unknown_city_stays_unknown(self):
        import geoname
        self.assertIsNone(geoname.city_zh("Atlantis", {}))
        self.assertIsNone(geoname.city_zh("", {}))

    def test_ensure_seeds_the_table(self):
        import geoname
        con = sqlite3.connect(":memory:")
        geoname.ensure(con)
        self.assertEqual(con.execute("SELECT zh FROM geo_names WHERE city='Jinan'").fetchone()[0], "济南")
        self.assertGreaterEqual(con.execute("SELECT count(*) FROM geo_names").fetchone()[0], 95)
        geoname.ensure(con)  # idempotent
        self.assertEqual(con.execute("SELECT count(*) FROM geo_names").fetchone()[0],
                         len(geoname.CITY_ZH))
        con.close()


if __name__ == "__main__":
    unittest.main()
