"""Release-gate contracts: rollback drill with stubbed systemctl/caddy, the smoke
gate's assertion count and page coverage, and the static files that must not ship.

The drill never touches a real host: STATIC_DIR/APP_DIR/BK/SYS_ROOT point at a
temporary tree and SYSTEMCTL/CADDY point at stubs that record their arguments.
"""
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DEPLOY = os.path.join(ROOT, "deploy", "deploy.sh")
ROLLBACK = os.path.join(ROOT, "deploy", "rollback.sh")
SMOKE = os.path.join(ROOT, "deploy", "smoke.sh")
BROWSER = os.path.join(ROOT, "deploy", "browser_smoke.js")
CADDYFILE = os.path.join(ROOT, "deploy", "Caddyfile")
ENV_EXAMPLE = os.path.join(ROOT, "deploy", "longyi-travel-agent.env.example")

APP_FILE_NAMES = (
    "server.py", "requirements.txt", "requirements.lock", "DEPLOY.md", "LICENSE",
    "SECURITY.md", "pricing.html", "onboarding.html", "onboarding.md",
)


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def write(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, mode)


def make_tar(src_dir, dest, names=None):
    subprocess.run(["tar", "-czf", dest, "-C", src_dir] + (names or ["."]), check=True)


class RollbackDrillTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rollback-drill-")
        self.addCleanup(self._cleanup)
        self.bin = os.path.join(self.tmp, "bin")
        self.calls = os.path.join(self.tmp, "calls.log")
        self.fail_file = os.path.join(self.tmp, "fail.steps")
        write(self.fail_file, "")
        for name in ("systemctl", "caddy"):
            write(os.path.join(self.bin, name), f"""#!/bin/sh
printf '%s %s\\n' "{name}" "$*" >>"{self.calls}"
if [ -f "{self.fail_file}" ] && grep -qxF "{name} $*" "{self.fail_file}"; then
  echo "stub {name} $* exits 1" >&2
  exit 1
fi
exit 0
""", 0o755)
        self.static = os.path.join(self.tmp, "static")
        self.app = os.path.join(self.tmp, "app")
        self.bk = os.path.join(self.tmp, "backup")
        self.root = os.path.join(self.tmp, "root")
        for d in (self.static, self.app, self.bk, self.root):
            os.makedirs(d, exist_ok=True)
        # What the previous release left on disk.
        self.prev_static = os.path.join(self.tmp, "prev-static")
        write(os.path.join(self.prev_static, "index.html"), "<html>previous release</html>")
        self.prev_app = os.path.join(self.tmp, "prev-app")
        for name in APP_FILE_NAMES:
            write(os.path.join(self.prev_app, name), "# previous %s\n" % name)
        # /etc as it was before the failed release: the drop-in and the worker
        # unit do not exist yet, so a rollback must delete the one it installs.
        write(os.path.join(self.root, "etc", "caddy", "Caddyfile"), "# previous Caddyfile\n")
        write(os.path.join(self.root, "etc", "systemd", "system",
                           "longyi-travel-agent.service"), "[Service]\n# previous unit\n")
        write(os.path.join(self.root, "etc", "sudoers.d", "longyi-selfcheck"), "previous sudoers\n")

    def _cleanup(self):
        for dirpath, dirnames, filenames in os.walk(self.tmp):
            for name in dirnames + filenames:
                try:
                    os.chmod(os.path.join(dirpath, name), 0o755)
                except OSError:
                    pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, args=None, env=None):
        base = {k: v for k, v in os.environ.items()
                if k not in ("BK", "STATIC_DIR", "APP_DIR", "SYS_ROOT", "SYSTEMCTL",
                             "CADDY", "WEB_SERVICE", "WORKER_SERVICE")}
        base.update({
            "PATH": self.bin + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
            "STATIC_DIR": self.static,
            "APP_DIR": self.app,
            "BK": self.bk,
            "SYS_ROOT": self.root,
            "SYSTEMCTL": os.path.join(self.bin, "systemctl"),
            "CADDY": os.path.join(self.bin, "caddy"),
            "WEB_SERVICE": "longyi-travel-agent",
            "WORKER_SERVICE": "longyi-travel-agent-worker",
        })
        base.update(env or {})
        return subprocess.run(["bash", ROLLBACK] + (args or []), env=base,
                              capture_output=True, text=True, timeout=60)

    def _snapshot(self):
        result = self._run(["--snapshot-system", self.bk])
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def _backups(self):
        make_tar(self.prev_static, os.path.join(self.bk, "static.tar.gz"))
        make_tar(self.prev_app, os.path.join(self.bk, "app-code.tar.gz"),
                 sorted(os.listdir(self.prev_app)))

    def _failed_release(self):
        write(os.path.join(self.static, "index.html"), "<html>new release</html>")
        write(os.path.join(self.app, "server.py"), "# new release\n")
        write(os.path.join(self.app, "requirements.lock"), "cffi==9.9.9\n")
        write(os.path.join(self.root, "etc", "caddy", "Caddyfile"), "# new Caddyfile\n")
        write(os.path.join(self.root, "etc", "systemd", "system",
                           "longyi-travel-agent.service"), "[Service]\n# new unit\n")
        write(os.path.join(self.root, "etc", "systemd", "system",
                           "longyi-travel-agent.service.d", "signing-key.conf"), "new drop-in\n")

    def _call_log(self):
        return read(self.calls) if os.path.exists(self.calls) else ""

    def test_snapshot_records_only_files_that_existed(self):
        self._snapshot()
        manifest = read(os.path.join(self.bk, "system.manifest")).split()
        self.assertIn("etc/caddy/Caddyfile", manifest)
        self.assertIn("etc/systemd/system/longyi-travel-agent.service", manifest)
        self.assertIn("etc/sudoers.d/longyi-selfcheck", manifest)
        self.assertNotIn("etc/systemd/system/longyi-travel-agent.service.d/signing-key.conf", manifest)
        self.assertNotIn("etc/systemd/system/longyi-travel-agent-worker.service", manifest)
        self.assertTrue(os.path.getsize(os.path.join(self.bk, "system.tar.gz")) > 0)

    def test_snapshot_archives_clean_member_names(self):
        # SYS_ROOT with a trailing slash must not produce //etc/... members: the
        # restore unpacks them into SYS_ROOT again.
        result = self._snapshot_with({"SYS_ROOT": self.root + "/"})
        self.assertEqual(result.returncode, 0, result.stderr)
        listing = subprocess.run(["tar", "-tzf", os.path.join(self.bk, "system.tar.gz")],
                                 capture_output=True, text=True, check=True).stdout.split()
        self.assertIn("etc/caddy/Caddyfile", listing)
        self.assertFalse([name for name in listing if name.startswith("/") or "//" in name])

    def test_snapshot_defaults_to_the_real_root(self):
        # The production call passes no SYS_ROOT at all.
        result = self._snapshot_with({"SYS_ROOT": "/"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(os.path.exists(os.path.join(self.bk, "system.manifest")))

    def _snapshot_with(self, env):
        return self._run(["--snapshot-system", self.bk], env=env)

    def test_rollback_restores_every_file_the_release_replaced(self):
        self._snapshot()
        self._backups()
        self._failed_release()
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rollback: ok", result.stdout)
        # static tree
        self.assertEqual(read(os.path.join(self.static, "index.html")),
                         "<html>previous release</html>")
        # every app file deploy.sh installs, including requirements.lock
        for name in APP_FILE_NAMES:
            with open(os.path.join(self.app, name), encoding="utf-8") as f:
                self.assertEqual(f.read(), "# previous %s\n" % name, name)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.app, "server.py")).st_mode), 0o444)
        # /etc files the failed release overwrote are back, the one it added is gone
        self.assertEqual(read(os.path.join(self.root, "etc", "caddy", "Caddyfile")),
                         "# previous Caddyfile\n")
        self.assertIn("previous unit", read(os.path.join(
            self.root, "etc", "systemd", "system", "longyi-travel-agent.service")))
        self.assertFalse(os.path.exists(os.path.join(
            self.root, "etc", "systemd", "system", "longyi-travel-agent.service.d",
            "signing-key.conf")))
        calls = self._call_log()
        self.assertIn("systemctl daemon-reload", calls)
        self.assertIn("systemctl restart longyi-travel-agent", calls)
        self.assertIn("systemctl try-restart longyi-travel-agent-worker", calls)
        self.assertIn("systemctl reload caddy", calls)
        self.assertIn("caddy validate --config %s/etc/caddy/Caddyfile --adapter caddyfile"
                      % self.root, calls)

    def test_missing_app_backup_is_reported_and_static_is_still_restored(self):
        self._snapshot()
        make_tar(self.prev_static, os.path.join(self.bk, "static.tar.gz"))
        self._failed_release()
        result = self._run()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing app-code backup", result.stderr)
        self.assertIn("rollback: INCOMPLETE", result.stderr)
        # A rollback does not stop at the first failure: static is already back.
        self.assertEqual(read(os.path.join(self.static, "index.html")),
                         "<html>previous release</html>")

    def test_failed_restart_names_the_step_and_exits_non_zero(self):
        self._snapshot()
        self._backups()
        self._failed_release()
        write(self.fail_file, "systemctl restart longyi-travel-agent\n")
        result = self._run()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("systemctl restart longyi-travel-agent", result.stderr)
        self.assertIn("rollback: INCOMPLETE (1 step(s) failed", result.stderr)
        self.assertNotIn("rollback: ok", result.stderr)

    def test_failed_caddy_validation_of_the_restored_file_is_fatal(self):
        self._snapshot()
        self._backups()
        self._failed_release()
        write(self.fail_file, "caddy validate --config %s/etc/caddy/Caddyfile --adapter caddyfile\n"
              % self.root)
        result = self._run()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("restored Caddyfile does not validate", result.stderr)

    def test_missing_backup_stamp_is_a_usage_error(self):
        result = self._run(env={"BK": ""})
        self.assertEqual(result.returncode, 2)
        self.assertIn("BK", result.stderr)

    def test_app_file_list_matches_deploy_install_list(self):
        deploy = read(DEPLOY)
        sync = deploy.split('log "sync app code"', 1)[1].split('rm -rf "$APP_DIR/__pycache__"', 1)[0]
        installed = set(re.findall(r'\$SNAP/([A-Za-z0-9._-]+)', sync))
        self.assertIn("pricing.html", installed)
        self.assertIn("onboarding.md", installed)
        block = read(ROLLBACK).split("APP_FILES=(", 1)[1].split(")", 1)[0]
        self.assertEqual(installed, set(block.split()))


class ReleaseGateContractTest(unittest.TestCase):
    def test_smoke_always_prints_the_assertion_count(self):
        smoke = read(SMOKE)
        self.assertIn("checks_ok=$((checks_ok + 1))", smoke)
        self.assertIn("total=$((checks_ok + ${#failures[@]}))", smoke)
        self.assertRegex(smoke, r"smoke: %d checks passed")
        self.assertRegex(smoke, r"smoke: %d/%d checks passed")
        # the count is printed after the failure branch, so both paths reach it
        self.assertLess(smoke.index("SMOKE FAILED"), smoke.index("smoke: %d/%d checks passed"))

    def test_smoke_skips_authorized_ops_checks_without_a_token(self):
        smoke = read(SMOKE)
        self.assertIn('skip "ops APIs authorized checks', smoke)
        self.assertNotIn('fail "ops APIs: no OPS_ADMIN_TOKEN', smoke)
        self.assertIn("OPS_ADMIN_TOKEN", read(ENV_EXAMPLE))
        # anonymous rejection is still a hard assertion
        self.assertIn('expected anonymous HTTP 401', smoke)

    def test_smoke_asserts_two_detail_and_two_credential_pages(self):
        smoke = read(SMOKE)
        self.assertIn('structured_check "/a/$slug"', smoke)
        self.assertIn('structured_check "/v/$rid"', smoke)
        self.assertIn("detail_slugs | head -n 2", smoke)
        self.assertIn("out[:2]", smoke)
        # each page asserts 200, a non-empty <title> and parseable JSON-LD
        self.assertIn("HTTP 200", smoke)
        self.assertIn("empty or missing <title>", smoke)
        self.assertIn("application/ld\\+json", smoke)
        self.assertIn("unparseable JSON-LD", smoke)

    def test_browser_smoke_accepts_runtime_pages(self):
        browser = read(BROWSER)
        self.assertIn('arg("extra"', browser)
        self.assertIn('name.startsWith("extra:")', browser)
        self.assertIn("--extra", read(SMOKE))

    def test_static_sitemap_index_is_not_shipped(self):
        # It pointed at https://agent.test/...; serving it after an app-route
        # failure feeds search engines a domain that does not exist. exchange.py
        # generates the real one into the app directory on every lap.
        self.assertFalse(os.path.exists(os.path.join(ROOT, "sitemap_index.xml")))
        deploy = read(DEPLOY)
        web_files = deploy.split("WEB_FILES=(", 1)[1].split("\n)", 1)[0]
        self.assertNotIn("sitemap_index.xml", web_files)
        self.assertIn('w("sitemap_index.xml"', read(os.path.join(ROOT, "exchange.py")))

    def test_caddyfile_routes_sitemap_shards_to_the_app(self):
        lines = [line for line in read(CADDYFILE).splitlines() if line.strip().startswith("@app path")]
        self.assertEqual(len(lines), 1)
        self.assertIn("/sitemap-*.xml", lines[0])
        self.assertIn("/sitemap_index.xml", lines[0])
        caddy = shutil.which("caddy")
        if not caddy:
            self.skipTest("caddy binary is not installed here; validate on the deploy host")
        result = subprocess.run([caddy, "validate", "--config", CADDYFILE, "--adapter", "caddyfile"],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_deploy_snapshots_system_config_and_calls_rollback(self):
        deploy = read(DEPLOY)
        self.assertIn('bash "$SNAP/deploy/rollback.sh" --snapshot-system "$BK"', deploy)
        self.assertIn('bash "$SNAP/deploy/rollback.sh"', deploy)
        self.assertIn("refusing to deploy without a rollback point", deploy)
        self.assertNotIn('tar -xzf "$BK/static.tar.gz"', deploy)
        self.assertNotIn('tar -xzf "$BK/app-code.tar.gz"', deploy)

    def test_ci_checks_rollback_shell_syntax(self):
        ci = read(os.path.join(ROOT, ".github", "workflows", "ci.yml"))
        self.assertIn("deploy/rollback.sh", ci)


if __name__ == "__main__":
    unittest.main()
