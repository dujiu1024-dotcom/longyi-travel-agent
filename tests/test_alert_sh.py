"""alert.sh must write cooldown stamps as the runtime user, not root-only paths."""
import os
import subprocess
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(ROOT, "deploy", "alert.sh")


class AlertShTest(unittest.TestCase):
    def _env(self, state_dir):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("FEISHU_", "ALERT_"))}
        env.update({
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "ALERT_STATE_DIR": state_dir,
            "ALERT_COOLDOWN_SEC": "600",
            "ALERT_SKIP_ENV_FILE": "1",
            "ALERT_WEBHOOK_URL": "",
            "FEISHU_APP_ID": "",
        })
        return env

    def _run(self, state_dir, label):
        return subprocess.run(["bash", SCRIPT, label, "test message"],
                              env=self._env(state_dir), capture_output=True,
                              text=True, timeout=20)

    def test_stamp_is_writable_then_cooldown_suppresses(self):
        import tempfile
        state = tempfile.mkdtemp()
        first = self._run(state, "unit.test")
        self.assertEqual(first.returncode, 0, first.stderr)
        stamp = os.path.join(state, "unit.test.last")
        self.assertTrue(os.path.exists(stamp))
        with open(stamp, encoding="utf-8") as f:
            self.assertRegex(f.read().strip(), r"^\d+$")
        self.assertTrue(os.stat(stamp).st_mode & 0o020, "stamp must be group-writable")
        self.assertNotIn("Permission denied", first.stderr)

        second = self._run(state, "unit.test")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("suppressed", second.stderr)
        self.assertNotIn("Permission denied", second.stderr)


if __name__ == "__main__":
    unittest.main()
