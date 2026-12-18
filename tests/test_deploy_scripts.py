"""Release-gate regressions for the deploy scripts themselves.

The gate is only as good as the script that runs it, so these assertions fail
the unit-test step if a future edit drops the signature check, re-adds a
silently swallowed rollback step, or stops snapshotting the Caddyfile/units.
"""
import glob
import os
import re
import subprocess
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DEPLOY = os.path.join(ROOT, "deploy")


def read(name):
    with open(os.path.join(DEPLOY, name), encoding="utf-8") as f:
        return f.read()


def rollback_block(text):
    start = text.index('log "post-deploy smoke tests"')
    return text[start:]


class ShellSyntaxTest(unittest.TestCase):
    def test_every_deploy_script_parses(self):
        scripts = sorted(glob.glob(os.path.join(DEPLOY, "*.sh")))
        worker = os.path.join(DEPLOY, "worker-loop")
        if os.path.isfile(worker):
            scripts.append(worker)
        self.assertGreaterEqual(len(scripts), 8)
        result = subprocess.run(["bash", "-n", *scripts], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


class RollbackTest(unittest.TestCase):
    def setUp(self):
        self.text = read("deploy.sh")
        self.block = rollback_block(self.text)

    def test_no_restore_swallows_failure(self):
        for line in self.text.splitlines():
            if "tar -xzf" in line:
                self.assertNotIn("|| true", line, line)

    def test_rollback_is_the_single_tested_script_entrypoint(self):
        rollback = read("rollback.sh")
        self.assertIn("etc/caddy/Caddyfile", rollback)
        self.assertIn("longyi-travel-agent.service.d/signing-key.conf", rollback)
        self.assertIn("daemon-reload", rollback)
        self.assertIn("restore_system", rollback)
        self.assertIn('bash "$SNAP/deploy/rollback.sh"', self.block)
        self.assertNotIn("rollback() {", self.text)

    def test_failed_rollback_is_not_reported_as_success(self):
        self.assertIn("rollback reported failed steps", self.block)
        self.assertIn("INCOMPLETE", read("rollback.sh"))

    def test_snapshot_records_the_revision_and_both_databases(self):
        self.assertIn("snapshot_sqlite agent.db", self.text)
        self.assertIn("snapshot_sqlite payments.db", self.text)
        # Regression: `local name=$1 dest="$BK/${name}.db"` expands $name
        # before assignment under set -u and aborts every real deploy.
        self.assertIn("  local name src dest\n  name=$1\n  src=$2\n", self.text)
        self.assertIn('  dest="$BK/${name}.db"', self.text)
        self.assertIn("-o -name 'agent-card.json'", self.text)
        self.assertIn('"$SNAP"/agent-card.json', self.text)
        self.assertIn("previous_revision=", self.text)
        self.assertIn('PREV_REV=${DEPLOY_PREV_REV:-$(git -C "$REPO_DIR" rev-parse HEAD', self.text)
        self.assertIn('"$BK/REV"', self.text)
        rollback = read("rollback.sh")
        self.assertIn("restore_repo", rollback)
        self.assertIn('REPO_DIR=${REPO_DIR:-/srv/longyi-travel-agent-src}', rollback)
        self.assertIn('git -C "$REPO_DIR" reset --hard "$rev"', rollback)
        self.assertIn("REPO_DIR=\"$REPO_DIR\"", self.block)
        self.assertIn("PRAGMA integrity_check", self.text)


class SignatureGateTest(unittest.TestCase):
    def test_smoke_runs_the_signature_gate(self):
        text = read("smoke.sh")
        self.assertIn("verify_record.py", text)
        self.assertIn("--status-module", text)
        self.assertIn("fail \"signature:", text)
        self.assertIn("--self-test-tamper", text)
        self.assertIn("checks_ok", text)
        self.assertIn("checks_skipped", text)
        self.assertIn("passed=%d", text)
        self.assertIn("failed=%d", text)
        self.assertIn("skipped=%d", text)
        self.assertIn("total=%d", text)
        self.assertIn("SMOKE_ALLOW_MISSING_OPS_TOKEN", text)

    def test_gate_recomputes_hash_and_verifies_ed25519(self):
        text = read("verify_record.py")
        self.assertIn("hashlib.sha256", text)
        self.assertIn("Ed25519PublicKey", text)
        self.assertIn("evidence sha256 mismatch", text)

    def test_gate_treats_server_additions_as_unsigned(self):
        text = read("verify_record.py")
        self.assertIn("UNSIGNED_ADDITIONS = (", text)
        # Both are attached after signing; a verifier that keeps either one
        # fails every published record on its own hash check.
        self.assertIn('"citation"', text)
        self.assertIn('"snapshot"', text)


class RequirementsLockTest(unittest.TestCase):
    def test_lock_pins_are_concrete_versions(self):
        with open(os.path.join(ROOT, "requirements.lock"), encoding="utf-8") as f:
            pins = [line.strip() for line in f
                    if line.strip() and not line.strip().startswith("#")]
        self.assertTrue(pins)
        for pin in pins:
            self.assertRegex(pin, r"^[A-Za-z0-9_.-]+==[0-9][0-9A-Za-z.]*$", pin)

    def test_ci_installs_the_actual_lock_and_all_shell_syntax(self):
        with open(os.path.join(ROOT, ".github", "workflows", "ci.yml"), encoding="utf-8") as f:
            text = f.read()
        # A pin that does not exist on PyPI has to fail in a named step, before
        # the install step. The lock this repo shipped was uninstallable, so the
        # dry run is the regression test for that, not a nicety.
        self.assertIn("pip install --dry-run -r requirements.lock", text)
        self.assertIn("pip install -r requirements.lock", text)
        # Every deploy script, not a hand-picked list that a new *.sh can miss.
        self.assertIn("mapfile -t scripts", text)
        self.assertIn('bash -n "${scripts[@]}"', text)
        self.assertNotIn("for script in deploy/*.sh deploy/worker-loop", text)
        self.assertIn("python -m unittest discover -s tests", text)


if __name__ == "__main__":
    unittest.main()
