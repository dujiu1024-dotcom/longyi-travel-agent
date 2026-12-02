"""deploy.sh must accept exactly one lock path and reject alternate ones early."""
import os
import subprocess
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(ROOT, "deploy", "deploy.sh")


def run_deploy(extra):
    env = {k: v for k, v in os.environ.items()
           if k not in ("DEPLOY_LOCK", "DEPLOY_PINNED")}
    env.update(extra)
    return subprocess.run(["bash", SCRIPT], env=env, capture_output=True,
                          text=True, timeout=20)


class DeployLockTest(unittest.TestCase):
    def test_rejects_alternate_deploy_lock(self):
        r = run_deploy({"DEPLOY_LOCK": "/tmp/alternate-deploy.lock"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("only supported path", r.stderr)
        self.assertIn("/var/lock/longyi-deploy.lock", r.stderr)

    def test_rejects_alternate_lock_in_environment(self):
        r = run_deploy({"SOME_OTHER_LOCK": "/tmp/alternate-deploy.lock"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("another deploy lock", r.stderr)

    def test_accepts_canonical_lock(self):
        # The canonical path is accepted; the script then stops at the root
        # check in this test (we never run it as root here).
        if os.geteuid() == 0:
            self.skipTest("would deploy as root")
        r = run_deploy({"DEPLOY_LOCK": "/var/lock/longyi-deploy.lock"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("must run as root", r.stderr)
        self.assertNotIn("refusing to deploy", r.stderr)


if __name__ == "__main__":
    unittest.main()
