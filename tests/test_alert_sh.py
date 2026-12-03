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

    def _run(self, state_dir, label, message=None):
        if message is None:
            message = ("巡游机器人停了\n"
                       "它负责发现新名片和验真，网站还能开，但名片数不涨、验真不更新\n"
                       "自动重启没成功\n"
                       "需要你看一眼服务器\n"
                       "时间 23:10")
        return subprocess.run(["bash", SCRIPT, label, message],
                              env=self._env(state_dir), capture_output=True,
                              text=True, timeout=20)

    def test_stamp_is_writable_then_repeat_is_suppressed(self):
        import tempfile
        state = tempfile.mkdtemp()
        first = self._run(state, "unit.test")
        self.assertEqual(first.returncode, 0, first.stderr)
        stamp = os.path.join(state, "unit.test.last")
        self.assertTrue(os.path.exists(stamp))
        with open(stamp, encoding="utf-8") as f:
            self.assertRegex(f.read().strip(), r"^\d+ \d+$")
        self.assertTrue(os.stat(stamp).st_mode & 0o020, "stamp must be group-writable")
        self.assertNotIn("Permission denied", first.stderr)

        second = self._run(state, "unit.test")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("suppressed", second.stderr)
        self.assertNotIn("还是那个问题", second.stderr)
        self.assertNotIn("巡游机器人停了", second.stderr)
        self.assertNotIn("Permission denied", second.stderr)

        third = self._run(state, "unit.test")
        self.assertEqual(third.returncode, 0, third.stderr)
        self.assertIn("suppressed", third.stderr)
        self.assertNotIn("巡游机器人停了", third.stderr)

    def test_cooldown_expiry_sends_again(self):
        import tempfile
        import time
        state = tempfile.mkdtemp()
        first = self._run(state, "unit.expire")
        self.assertIn("巡游机器人停了", first.stderr)
        time.sleep(2)
        env = self._env(state)
        env["ALERT_COOLDOWN_SEC"] = "1"
        again = subprocess.run(["bash", SCRIPT, "unit.expire", "巡游机器人停了\n时间 23:10"],
                               env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("巡游机器人停了", again.stderr)
        self.assertNotIn("suppressed", again.stderr)

    def test_default_message_names_the_service(self):
        import tempfile
        state = tempfile.mkdtemp()
        out = subprocess.run(["bash", SCRIPT, "longyi-travel-agent-worker"],
                             env=self._env(state), capture_output=True,
                             text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("巡游机器人停了", out.stderr)
        self.assertIn("名片数不涨", out.stderr)


if __name__ == "__main__":
    unittest.main()
