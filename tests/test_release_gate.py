"""Release-gate contracts: rollback drill with stubbed systemctl/caddy, the smoke
gate's assertion count and page coverage, the static files that must not ship,
and the signature gate itself (deploy/verify_record.py) driven by real records.

The drill never touches a real host: STATIC_DIR/APP_DIR/BK/SYS_ROOT point at a
temporary tree and SYSTEMCTL/CADDY point at stubs that record their arguments.
"""
import contextlib
import copy
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")

import verification  # noqa: E402

DEPLOY = os.path.join(ROOT, "deploy", "deploy.sh")
ROLLBACK = os.path.join(ROOT, "deploy", "rollback.sh")
SMOKE = os.path.join(ROOT, "deploy", "smoke.sh")
BROWSER = os.path.join(ROOT, "deploy", "browser_smoke.js")
CADDYFILE = os.path.join(ROOT, "deploy", "Caddyfile")
ENV_EXAMPLE = os.path.join(ROOT, "deploy", "longyi-travel-agent.env.example")

APP_FILE_NAMES = (
    "server.py", "requirements.txt", "requirements.lock", "DEPLOY.md", "LICENSE",
    "SECURITY.md", "pricing.html", "onboarding.html", "onboarding.md", "sitefacts.py",
    "agent-card.json",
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
        self.repo = os.path.join(self.tmp, "repo")
        self.bk = os.path.join(self.tmp, "backup")
        self.root = os.path.join(self.tmp, "root")
        for d in (self.static, self.app, self.repo, self.bk, self.root):
            os.makedirs(d, exist_ok=True)
        subprocess.run(["git", "-C", self.repo, "init", "-q"], check=True)
        subprocess.run(["git", "-C", self.repo, "config", "user.email", "rollback@example.test"], check=True)
        subprocess.run(["git", "-C", self.repo, "config", "user.name", "Rollback Test"], check=True)
        write(os.path.join(self.repo, "deploy", "backup.sh"), "# previous repo helper\n")
        subprocess.run(["git", "-C", self.repo, "add", "."], check=True)
        subprocess.run(["git", "-C", self.repo, "commit", "-qm", "previous"], check=True)
        self.prev_rev = subprocess.run(["git", "-C", self.repo, "rev-parse", "HEAD"],
                                       capture_output=True, text=True, check=True).stdout.strip()
        write(os.path.join(self.bk, "REV"),
              "previous_revision=%s\nnew_revision=failed\n" % self.prev_rev)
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
                if k not in ("BK", "STATIC_DIR", "APP_DIR", "REPO_DIR", "SYS_ROOT", "SYSTEMCTL",
                             "CADDY", "WEB_SERVICE", "WORKER_SERVICE")}
        base.update({
            "PATH": self.bin + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
            "STATIC_DIR": self.static,
            "APP_DIR": self.app,
            "REPO_DIR": self.repo,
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
        write(os.path.join(self.repo, "deploy", "backup.sh"), "# failed repo helper\n")
        subprocess.run(["git", "-C", self.repo, "add", "."], check=True)
        subprocess.run(["git", "-C", self.repo, "commit", "-qm", "failed"], check=True)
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
        # Timer/helper units run from REPO_DIR; it must return to the same REV.
        self.assertEqual(read(os.path.join(self.repo, "deploy", "backup.sh")),
                         "# previous repo helper\n")
        self.assertEqual(subprocess.run(["git", "-C", self.repo, "rev-parse", "HEAD"],
                                        capture_output=True, text=True).stdout.strip(),
                         self.prev_rev)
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

    def test_dirty_repo_is_not_hard_reset_without_explicit_stash(self):
        self._snapshot()
        self._backups()
        self._failed_release()
        write(os.path.join(self.repo, "deploy", "manual-hotfix.sh"), "keep me\n")
        subprocess.run(["git", "-C", self.repo, "add", "deploy/manual-hotfix.sh"], check=True)
        result = self._run()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("uncommitted tracked changes", result.stderr)
        self.assertEqual(read(os.path.join(self.repo, "deploy", "manual-hotfix.sh")),
                         "keep me\n")

    def test_unknown_previous_revision_fails_instead_of_claiming_repo_rollback(self):
        self._snapshot()
        self._backups()
        self._failed_release()
        write(os.path.join(self.bk, "REV"), "previous_revision=unknown\nnew_revision=failed\n")
        result = self._run()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no previous_revision", result.stderr)
        self.assertIn("INCOMPLETE", result.stderr)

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
        # The production installer also uses *.py and *.html globs. Check the
        # explicit helpers here; wildcard coverage is asserted by shell syntax
        # and the restore drill rather than by pretending they are literal names.
        self.assertIn('"$SNAP"/*.html', sync)
        self.assertIn('"$SNAP"/*.py', sync)
        self.assertIn("sitefacts.py", sync)
        block = read(ROLLBACK).split("APP_FILES=(", 1)[1].split(")", 1)[0]
        for name in ("pricing.html", "onboarding.md", "sitefacts.py", "requirements.lock"):
            self.assertIn(name, set(block.split()))


class ReleaseGateContractTest(unittest.TestCase):
    def test_smoke_always_prints_the_assertion_count(self):
        smoke = read(SMOKE)
        self.assertIn("checks_ok=$((checks_ok + 1))", smoke)
        self.assertIn("total=$((checks_ok + ${#failures[@]}))", smoke)
        # macOS /bin/bash 3.2 errors on "${empty_array[@]}" under set -u.
        self.assertIn('${auth_header[@]+"${auth_header[@]}"}', smoke)
        self.assertRegex(smoke, r"passed=%d failed=0 skipped=%d total=%d")
        self.assertRegex(smoke, r"passed=%d failed=%d skipped=%d total=%d")
        # the count is printed after the failure branch, so both paths reach it
        self.assertLess(smoke.index("SMOKE FAILED"), smoke.index('"$checks_ok" "$total" >&2'))

    def test_smoke_missing_ops_token_fails_unless_explicit_local_skip(self):
        smoke = read(SMOKE)
        self.assertIn('skip "ops APIs authorized checks', smoke)
        self.assertIn('fail "ops APIs: no OPS_ADMIN_TOKEN', smoke)
        self.assertIn("SMOKE_ALLOW_MISSING_OPS_TOKEN", smoke)
        self.assertIn("OPS_ADMIN_TOKEN", read(ENV_EXAMPLE))
        self.assertIn("LONGYI_ENV=production", read(ENV_EXAMPLE))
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

    def test_rollback_is_only_reported_after_the_previous_release_passes_smoke(self):
        # rollback.sh exiting 0 means the restore steps ran, not that the old
        # release serves. The deploy must re-run the same gate and separate the
        # two outcomes instead of assuming the rollback worked.
        smoke = read(DEPLOY).split('log "post-deploy smoke tests"', 1)[1]
        rollback_at = smoke.index('bash "$SNAP/deploy/rollback.sh"')
        after = smoke[rollback_at:]
        self.assertIn('bash "$SNAP/deploy/smoke.sh"', after)
        self.assertIn("post-rollback smoke passed", after)
        self.assertIn("ROLLBACK INCOMPLETE", after)
        self.assertLess(after.index('bash "$SNAP/deploy/smoke.sh"'),
                        after.index("post-rollback smoke passed"))

    def test_ci_checks_rollback_shell_syntax(self):
        # rollback.sh is covered by the deploy/*.sh glob the CI step parses; the
        # assertion follows the glob so it cannot pass on a stale file list.
        ci = read(os.path.join(ROOT, ".github", "workflows", "ci.yml"))
        self.assertIn("deploy/*.sh", ci)
        self.assertEqual(os.path.dirname(ROLLBACK), os.path.join(ROOT, "deploy"))
        self.assertTrue(os.path.isfile(ROLLBACK))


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


def _keep_key_cache_clean(case):
    """Sign here, but leave verification._KEY_CACHE as found.

    _load_key() memoises the signing key, and test_security_closure asserts
    fail-closed behaviour by clearing sys.modules["cryptography"] and expecting
    _load_key() to raise. A key cached by this module would short-circuit that
    import and turn a real regression test into a silent pass.
    """
    saved = dict(verification._KEY_CACHE)
    case.addCleanup(lambda: (verification._KEY_CACHE.clear(),
                             verification._KEY_CACHE.update(saved)))


def _published(record):
    """The shape /api/verifications/<id>.json returns: public record + citation."""
    public = verification.public_record(copy.deepcopy(record))
    public["citation"] = {}
    return public


class VerifyRecordSignatureTest(unittest.TestCase):
    """The gate must verify a real signature, not merely find a key_id."""

    def setUp(self):
        _keep_key_cache_clean(self)
        self.record = _record()
        self.keys = verification.public_key_doc()

    def test_real_record_verifies_with_its_published_key(self):
        ok, reason, kid = GATE.verify_signature(self.record, self.keys)
        self.assertTrue(ok, reason)
        self.assertEqual(kid, self.record["signature"]["key_id"])

    def test_published_citation_field_is_not_part_of_the_signature(self):
        ok, reason, _kid = GATE.verify_signature(_published(self.record), self.keys)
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


class VerifyRecordPageStatusTest(unittest.TestCase):
    """The rendered /v/<id> page must show the status the record was signed with."""

    def setUp(self):
        _keep_key_cache_clean(self)
        self.record = _record()
        self.public = verification.public_record(copy.deepcopy(self.record))
        self.page = verification.render_page(copy.deepcopy(self.public))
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


class VerifyRecordGateHttpTest(unittest.TestCase):
    """Whole-gate behaviour over HTTP, the way smoke.sh calls it."""

    def setUp(self):
        _keep_key_cache_clean(self)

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
