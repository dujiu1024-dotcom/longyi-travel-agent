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
    start = text.index("rollback() {")
    end = text.index("if ! run_smoke; then")
    return text[start:end]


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

    def test_rollback_covers_caddyfile_and_units(self):
        self.assertIn('"$BK/Caddyfile"', self.block)
        self.assertIn('"$BK/units.list"', self.block)
        self.assertIn("daemon-reload", self.block)

    def test_rollback_reruns_smoke(self):
        self.assertIn("run_smoke", self.block)
        self.assertIn("post-rollback smoke failed", self.block)

    def test_rollback_records_every_outcome(self):
        self.assertIn("ROLLBACK_LOG", self.text)
        self.assertIn("rollback_note", self.block)
        self.assertIn("ROLLBACK INCOMPLETE", self.block)

    def test_snapshot_records_the_revision_and_both_databases(self):
        self.assertIn("snapshot_sqlite agent.db", self.text)
        self.assertIn("snapshot_sqlite payments.db", self.text)
        self.assertIn("previous_revision=%s", self.text)
        self.assertIn('printf \'%s\\tsnapshot\\trevision=%s', self.text)

    def test_previous_revision_survives_the_reexec(self):
        self.assertIn('DEPLOY_PREV_REV="$PREV_REV"', self.text)


class SignatureGateTest(unittest.TestCase):
    def test_smoke_runs_the_signature_gate(self):
        text = read("smoke.sh")
        self.assertIn("verify_record.py", text)
        self.assertIn("--status-module", text)
        self.assertIn("fail \"signature:", text)

    def test_gate_recomputes_hash_and_verifies_ed25519(self):
        text = read("verify_record.py")
        self.assertIn("hashlib.sha256", text)
        self.assertIn("Ed25519PublicKey", text)
        self.assertIn("evidence sha256 mismatch", text)

    def test_gate_treats_server_additions_as_unsigned(self):
        self.assertIn('UNSIGNED_ADDITIONS = ("citation",)', read("verify_record.py"))


class RequirementsLockTest(unittest.TestCase):
    def test_lock_pins_are_concrete_versions(self):
        with open(os.path.join(ROOT, "requirements.lock"), encoding="utf-8") as f:
            pins = [line.strip() for line in f
                    if line.strip() and not line.strip().startswith("#")]
        self.assertTrue(pins)
        for pin in pins:
            self.assertRegex(pin, r"^[A-Za-z0-9_.-]+==[0-9][0-9A-Za-z.]*$", pin)

    def test_ci_checks_lock_installability_before_installing(self):
        with open(os.path.join(ROOT, ".github", "workflows", "ci.yml"), encoding="utf-8") as f:
            text = f.read()
        dry_run = text.index("pip install --dry-run -r requirements.lock")
        install = text.index("pip install -r requirements.lock")
        self.assertLess(dry_run, install, "the dry-run gate must run before the real install")


if __name__ == "__main__":
    unittest.main()
