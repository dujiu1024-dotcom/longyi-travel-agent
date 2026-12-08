import os
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class WorkerLoopTest(unittest.TestCase):
    def test_sigterm_reaches_python_child_and_exits_quickly(self):
        if os.name == "nt":
            self.skipTest("POSIX signals")
        with tempfile.TemporaryDirectory() as d:
            script = os.path.join(d, "fake-python")
            with open(script, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\ntrap 'exit 0' TERM INT\nwhile true; do sleep 1; done\n")
            os.chmod(script, 0o755)
            env = dict(os.environ, LONGYI_APP_DIR=d, LONGYI_PYTHON=script)
            start = time.monotonic()
            proc = subprocess.Popen(["bash", os.path.join(ROOT, "deploy", "worker-loop")],
                                    env=env, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
            time.sleep(0.5)
            proc.terminate()
            try:
                rc = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                self.fail("worker loop did not stop within 5s")
            self.assertEqual(rc, 0)
            self.assertLess(time.monotonic() - start, 5)

    def test_failed_lap_exits_nonzero_for_systemd_backoff(self):
        if os.name == "nt":
            self.skipTest("POSIX signals")
        with tempfile.TemporaryDirectory() as d:
            script = os.path.join(d, "fake-python")
            with open(script, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\nexit 7\n")
            os.chmod(script, 0o755)
            env = dict(os.environ, LONGYI_APP_DIR=d, LONGYI_PYTHON=script)
            proc = subprocess.run(["bash", os.path.join(ROOT, "deploy", "worker-loop")],
                                  env=env, capture_output=True, timeout=5)
            self.assertEqual(proc.returncode, 7)


if __name__ == "__main__":
    unittest.main()
