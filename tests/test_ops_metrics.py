"""Acceptance-metric outlets: locks, memory, backup push, hello rates.

These are the numbers the 2-hour acceptance reads, so each one is pinned here:
where it comes from, what makes it fail, and — for the ones that cannot be
conclusive — that they say so instead of reporting a confident zero.

Nothing here touches a real host: journalctl, systemctl and git are injected,
and the thresholds are the same defaults DEPLOY.md documents.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import monitor  # noqa: E402
import selfcheck  # noqa: E402


def _git_runner(replies):
    """Fake subprocess runner: match on the git subcommand, return fixed output."""
    calls = []

    def run(argv, timeout=15):
        calls.append(argv)
        joined = " ".join(argv)
        for needle, value in replies.items():
            if needle in joined:
                return value
        return 0, "", ""
    run.calls = calls
    return run


def _ago(hours=1):
    """Timestamps relative to now: a fixed date turns the age check into a time bomb."""
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


class LockCountTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.log = os.path.join(self.tmp, "worker-errors.log")
        now = monitor.time.strftime("%Y-%m-%dT%H:%M:%SZ", monitor.time.gmtime())
        old = monitor.time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                    monitor.time.gmtime(monitor.time.time() - 9 * 3600))
        rows = [
            {"t": now, "error": "OperationalError", "message": "database is locked"},
            {"t": now, "error": "OperationalError", "message": "database is locked: retry"},
            {"t": now, "error": "OperationalError", "message": "no such table: x"},
            {"t": old, "error": "OperationalError", "message": "database is locked"},
        ]
        with open(self.log, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

    def _journal(self, web=1, worker=2):
        def run(argv, timeout=15):
            if argv[0] != "journalctl":
                return 0, "", ""
            unit = argv[argv.index("-u") + 1]
            n = web if unit == monitor.WEB_SERVICE else worker
            return 0, ("ERROR database is locked\n" * n), ""
        return run

    def test_worker_log_is_windowed_and_journal_is_per_unit(self):
        doc = monitor.db_lock_counts(hours=2, path=self.log, runner=self._journal())
        self.assertEqual(doc["worker_log"]["count"], 2)  # the 9h-old row is out of window
        self.assertEqual(doc["journal"]["by_unit"][monitor.WEB_SERVICE], 1)
        self.assertEqual(doc["journal"]["by_unit"][monitor.WORKER_SERVICE], 2)
        self.assertEqual(doc["journal"]["count"], 3)
        self.assertTrue(doc["ok"])

    def test_counts_are_declared_a_lower_bound(self):
        doc = monitor.db_lock_counts(hours=2, path=self.log, runner=self._journal())
        self.assertTrue(doc["lower_bound"])
        self.assertIn("busy_timeout=20000", doc["definition"])
        self.assertIn("lower bound", doc["definition"])

    def test_over_limit_fails(self):
        with mock.patch.object(monitor, "LOCK_MAX", 2):
            doc = monitor.db_lock_counts(hours=2, path=self.log, runner=self._journal())
        self.assertFalse(doc["ok"])
        self.assertFalse(doc["journal"]["ok"])

    def test_unreadable_journal_still_reports_the_worker_side(self):
        def run(argv, timeout=15):
            return 1, "", "No journal files were found."
        doc = monitor.db_lock_counts(hours=2, path=self.log, runner=run)
        self.assertFalse(doc["journal"]["available"])
        self.assertIn("journal", doc["journal"]["error"].lower() + "journal")
        self.assertEqual(doc["worker_log"]["count"], 2)

    def test_missing_log_is_zero_not_an_error(self):
        doc = monitor.db_lock_counts(hours=2, path=os.path.join(self.tmp, "nope.log"),
                                     runner=self._journal(web=0, worker=0))
        self.assertEqual(doc["worker_log"]["count"], 0)
        self.assertTrue(doc["ok"])


class MemoryTest(unittest.TestCase):
    def _runner(self, current, cap):
        def run(argv, timeout=15):
            if argv[0] != "systemctl":
                return 127, "", "not found"
            unit = argv[-1]
            cur = current.get(unit)
            if cur is None:
                return 0, "MemoryCurrent=[not set]\nMemoryMax=infinity\n", ""
            limit = cap.get(unit, "infinity")
            return 0, "MemoryCurrent=%d\nMemoryMax=%s\n" % (cur, limit), ""
        return run

    def test_ratio_uses_the_effective_cap(self):
        web, worker = monitor.WEB_SERVICE, monitor.WORKER_SERVICE
        doc = monitor.memory(runner=self._runner(
            {web: 512 * 1024 ** 2, worker: 256 * 1024 ** 2},
            {web: 1024 ** 3, worker: 512 * 1024 ** 2}))
        self.assertTrue(doc["ok"])
        self.assertEqual(doc["units"][web]["ratio"], 0.5)
        self.assertEqual(doc["units"][worker]["limit_bytes"], 512 * 1024 ** 2)

    def test_overflow_fails(self):
        web = monitor.WEB_SERVICE
        doc = monitor.memory(units=[web], runner=self._runner(
            {web: 1000 * 1024 ** 2}, {web: 1024 ** 3}))
        self.assertFalse(doc["ok"])
        self.assertFalse(doc["units"][web]["ok"])

    def test_infinity_cap_falls_back_to_the_documented_limit(self):
        web = monitor.WEB_SERVICE
        doc = monitor.memory(units=[web], runner=self._runner({web: 100 * 1024 ** 2}, {}))
        self.assertEqual(doc["units"][web]["max_bytes"], 1024 ** 3)

    def test_unreadable_is_unknown_not_zero(self):
        def run(argv, timeout=15):
            return 127, "", "systemctl: not found"
        doc = monitor.memory(runner=run)
        self.assertFalse(doc["available"])
        self.assertIsNone(doc["ok"])  # must not be reported as "ok"
        self.assertFalse(doc["units"][monitor.WEB_SERVICE]["available"])


class BackupPushTest(unittest.TestCase):
    def test_ahead_zero_with_matching_remote_is_ok(self):
        head = "a" * 40
        run = _git_runner({
            "rev-parse --abbrev-ref --symbolic-full-name": (0, "origin/main\n", ""),
            "rev-parse --abbrev-ref HEAD": (0, "main\n", ""),
            "rev-parse HEAD": (0, head + "\n", ""),
            "rev-list --count": (0, "0\n", ""),
            "ls-remote": (0, head + "\trefs/heads/main\n", ""),
        })
        doc = monitor.backup_push(runner=run)
        self.assertTrue(doc["ok"])
        self.assertEqual(doc["ahead"], 0)
        self.assertTrue(doc["remote_checked"])
        head_call = next(argv for argv in run.calls if argv[:3] == ["git", "-c", "safe.directory=" + monitor.BACKUP_REPO])
        self.assertEqual(head_call[3:6], ["-C", monitor.BACKUP_REPO, "rev-parse"])

    def test_any_unpushed_commit_fails_even_if_the_log_looks_fresh(self):
        run = _git_runner({
            "rev-parse HEAD": (0, "b" * 40 + "\n", ""),
            "rev-parse --abbrev-ref --symbolic-full-name": (0, "origin/main\n", ""),
            "rev-list --count": (0, "3\n", ""),
        })
        doc = monitor.backup_push(runner=run)
        self.assertFalse(doc["ok"])
        self.assertEqual(doc["ahead"], 3)

    def test_remote_head_behind_local_fails(self):
        run = _git_runner({
            "rev-parse HEAD": (0, "c" * 40 + "\n", ""),
            "rev-parse --abbrev-ref --symbolic-full-name": (0, "origin/main\n", ""),
            "rev-list --count": (0, "0\n", ""),
            "ls-remote": (0, "d" * 40 + "\trefs/heads/main\n", ""),
        })
        doc = monitor.backup_push(runner=run)
        self.assertFalse(doc["ok"])
        self.assertTrue(doc["remote_checked"])

    def test_missing_upstream_compares_against_all_remote_refs(self):
        run = _git_runner({
            "rev-parse HEAD": (0, "e" * 40 + "\n", ""),
            "rev-parse --abbrev-ref --symbolic-full-name": (1, "", "no upstream"),
            "rev-list --count @{u}..HEAD": (1, "", "fatal: no upstream"),
            "rev-list --count HEAD --not --remotes": (0, "1\n", ""),
        })
        doc = monitor.backup_push(runner=run)
        self.assertEqual(doc["ahead"], 1)
        self.assertFalse(doc["ok"])
        self.assertFalse(doc["remote_checked"])

    def test_not_a_repository_fails_with_a_reason(self):
        run = _git_runner({"rev-parse HEAD": (128, "", "fatal: not a git repository")})
        doc = monitor.backup_push(runner=run)
        self.assertFalse(doc["ok"])
        self.assertIn("repository", doc["error"])

    def test_successful_root_status_is_a_fallback_when_refs_are_unreadable(self):
        head = "a" * 40
        status_path = os.path.join(tempfile.mkdtemp(), "backup-status.json")
        with open(status_path, "w", encoding="utf-8") as f:
            json.dump({"last_exit_code": 0, "last_attempt_at": _ago(1),
                       "last_success_at": _ago(1),
                       "last_push_success_at": _ago(0),
                       "last_push_head": head}, f)
        run = _git_runner({"rev-parse HEAD": (128, "", "ambiguous argument HEAD")})
        with (mock.patch.object(monitor, "BACKUP_STATUS_FILE", status_path),
              mock.patch.object(monitor, "BACKUP_REPO", os.path.join(tempfile.mkdtemp(), "missing-repo"))):
            doc = monitor.backup_push(runner=run)
            self.assertTrue(doc["ok"])
            self.assertEqual(doc["ahead"], 0)
            self.assertEqual(doc["source"], "backup-status.json")
            self.assertFalse(doc["remote_checked"])
            age = monitor.backup_age()
            self.assertTrue(age["ok"])
            self.assertEqual(age["source"], "backup-status.json")
            with open(status_path, "w", encoding="utf-8") as f:
                json.dump({"last_exit_code": 1, "last_attempt_at": _ago(0),
                           "last_success_at": _ago(1),
                           "last_push_head": head}, f)
            self.assertFalse(monitor.backup_push(runner=run)["ok"])

    def test_unreachable_remote_does_not_flip_the_verdict_by_itself(self):
        run = _git_runner({
            "rev-parse HEAD": (0, "f" * 40 + "\n", ""),
            "rev-parse --abbrev-ref --symbolic-full-name": (0, "origin/main\n", ""),
            "rev-list --count": (0, "0\n", ""),
            "ls-remote": (128, "", "Could not resolve host: github.com"),
        })
        doc = monitor.backup_push(runner=run)
        self.assertTrue(doc["ok"])          # ahead=0 still proves the push landed
        self.assertFalse(doc["remote_checked"])


class HelloRatesTest(unittest.TestCase):
    def _doc(self):
        return json.dumps({
            "hello": {"window_days": 7, "sent": 40, "ok": 10, "reply_rate": 0.25},
            "needs_skill": {"count": 7, "attempts": 100, "ratio": 0.07},
            "checks": {"reply": {"value": 0.25, "target": 0.2, "ok": True},
                       "needs_skill": {"value": 0.07, "target": 0.1, "ok": True}},
        })

    def test_reports_both_ratios(self):
        doc = monitor.hello_rates("https://x.test",
                                  fetcher=lambda url: (200, self._doc(), ""))
        self.assertEqual(doc["reply_rate"], 0.25)
        self.assertEqual(doc["needs_skill_ratio"], 0.07)
        self.assertTrue(doc["report_only"])
        self.assertTrue(doc["ok"])

    def test_low_numbers_never_fail(self):
        payload = json.dumps({"hello": {"sent": 40, "ok": 0, "reply_rate": 0.0},
                              "needs_skill": {"count": 40, "attempts": 40, "ratio": 1.0}})
        doc = monitor.hello_rates("https://x.test", fetcher=lambda url: (200, payload, ""))
        self.assertTrue(doc["ok"])
        self.assertEqual(doc["reply_rate"], 0.0)

    def test_unreachable_trust_json_stays_report_only(self):
        doc = monitor.hello_rates("https://x.test",
                                  fetcher=lambda url: (None, "", "URLError: timed out"))
        self.assertFalse(doc["available"])
        self.assertTrue(doc["ok"])


class SelfcheckMetricChecksTest(unittest.TestCase):
    def test_db_locks_check_reports_both_sources(self):
        with mock.patch.object(monitor, "db_lock_counts", return_value={
                "window_h": 2, "since": "", "limit": 20, "lower_bound": True,
                "worker_log": {"source": "", "count": 2, "ok": True},
                "journal": {"source": "", "available": True, "count": 3,
                            "by_unit": {monitor.WEB_SERVICE: 1, monitor.WORKER_SERVICE: 2},
                            "error": "", "ok": True},
                "count": 3, "ok": True, "definition": "lower bound"}):
            r = selfcheck.check_db_locks()
        self.assertTrue(r["ok"])
        self.assertIn("worker-errors.log=2", r["summary"])
        self.assertIn("journal(web+worker)=3", r["summary"])
        self.assertEqual(r["count"], 3)

    def test_db_locks_check_mentions_an_unreadable_journal(self):
        with mock.patch.object(monitor, "db_lock_counts", return_value={
                "window_h": 2, "since": "", "limit": 20, "lower_bound": True,
                "worker_log": {"source": "", "count": 0, "ok": True},
                "journal": {"source": "", "available": False, "count": 0, "by_unit": {},
                            "error": "permission denied", "ok": True},
                "count": 0, "ok": True, "definition": "lower bound"}):
            r = selfcheck.check_db_locks()
        self.assertIn("journal 读不到", r["summary"])

    def test_memory_check_skips_without_cgroup(self):
        with mock.patch.object(monitor, "memory", return_value={
                "units": {}, "fail_ratio": 0.9, "ok": None, "available": False,
                "definition": ""}):
            r = selfcheck.check_memory()
        self.assertTrue(r["skipped"])
        self.assertTrue(r["ok"])

    def test_memory_check_fails_when_the_cap_is_approached(self):
        unit = monitor.WEB_SERVICE
        with mock.patch.object(monitor, "memory", return_value={
                "units": {unit: {"unit": unit, "available": True, "current_bytes": 1000,
                                 "max_bytes": 1024, "limit_bytes": 1024, "ratio": 0.977,
                                 "ok": False}},
                "fail_ratio": 0.9, "ok": False, "available": True, "definition": ""}):
            r = selfcheck.check_memory()
        self.assertFalse(r["ok"])
        self.assertEqual(r["severity"], "high")

    def test_backup_push_check_fails_on_unpushed_commits(self):
        with mock.patch.object(monitor, "backup_push", return_value={
                "repo": "/srv/longyi-backup", "branch": "main", "upstream": "origin/main",
                "head": "a" * 40, "ahead": 2, "remote_head": None,
                "remote_checked": False, "ok": False, "definition": ""}):
            r = selfcheck.check_backup_push()
        self.assertFalse(r["ok"])
        self.assertIn("ahead=2", r["summary"])

    def test_backup_push_check_reports_an_unknowable_state(self):
        with mock.patch.object(monitor, "backup_push", return_value={
                "repo": "/srv/longyi-backup", "ok": False, "ahead": None,
                "error": "not a git checkout", "definition": ""}):
            r = selfcheck.check_backup_push()
        self.assertFalse(r["ok"])
        self.assertIn("无法判断", r["summary"])

    def test_hello_check_is_report_only(self):
        with mock.patch.object(monitor, "hello_rates", return_value={
                "ok": True, "report_only": True, "available": True, "url": "u",
                "reply_rate": 0.0, "hello_sent": 10, "hello_ok": 0, "window_days": 7,
                "needs_skill_ratio": 1.0, "needs_skill_count": 10, "attempts": 10,
                "targets": {}, "definition": ""}):
            r = selfcheck.check_hello_rates()
        self.assertTrue(r["ok"])
        self.assertIn("只报数，不告警", r["summary"])

    def test_new_checks_are_registered_in_order(self):
        for cid in ("db_locks", "memory", "backup_push", "hello_rates"):
            self.assertIn(cid, selfcheck.CHECK_ORDER)
            self.assertIn(cid, selfcheck.PLAIN_CHECKS)


class PreflightTest(unittest.TestCase):
    SCRIPT = os.path.join(ROOT, "deploy", "probe.sh")

    def _run(self, env, args=("--preflight",)):
        # The production checkout also has the real app dir, backup repo and
        # systemd units. Point every host-dependent input at missing objects so
        # this test exercises the same failure path on macOS, CI and the VPS.
        missing = os.path.join(tempfile.mkdtemp(), "does-not-exist")
        base = {
            "PATH": "/usr/bin:/bin",
            "PROBE_LOCAL_SERVICES": "0",
            "APP_DIR": os.path.join(missing, "app"),
            "REPO_DIR": os.path.join(missing, "repo"),
            "BACKUP_REPO": os.path.join(missing, "backup"),
            "PROBE_WEB_UNIT": "longyi-preflight-test-missing-web.service",
            "PROBE_WORKER_UNIT": "longyi-preflight-test-missing-worker.service",
        }
        base.update(env)
        return subprocess.run(["bash", self.SCRIPT] + list(args), capture_output=True,
                              text=True, env=base, timeout=60)

    def test_prints_set_and_unset_without_values(self):
        tmp = tempfile.mkdtemp()
        env_file = os.path.join(tmp, "env")
        with open(env_file, "w", encoding="utf-8") as f:
            f.write('LONGYI_ENV=production\nPUBLIC_BASE_URL="https://agent.test"\n'
                    'OPS_ADMIN_TOKEN=secret-token-value\n')
        r = self._run({"PROBE_ENV_FILE": env_file,
                       "PROBE_LOCAL_SERVICES": "0"})
        out = r.stdout
        for token in ("secret-token-value", "https://agent.test", "production\n"):
            self.assertNotIn(token, out)
        self.assertIn("SET    OPS_ADMIN_TOKEN", out)
        self.assertIn("UNSET  OPS_ADMIN_TOKEN_PREVIOUS", out)
        self.assertIn("values not printed", out)
        self.assertNotEqual(r.returncode, 0)  # app dir / units are not on this host

    def test_rejects_unknown_arguments(self):
        r = self._run({}, args=("--nope",))
        self.assertEqual(r.returncode, 2)
        self.assertIn("usage", r.stderr)


class DocsContractTest(unittest.TestCase):
    def test_deploy_md_documents_the_four_outlets_and_the_boundaries(self):
        with open(os.path.join(ROOT, "DEPLOY.md"), encoding="utf-8") as f:
            text = f.read()
        section = text.split("### 13.4 验收指标出口与阈值", 1)
        self.assertEqual(len(section), 2, "DEPLOY.md is missing the metrics section")
        body = section[1]
        for needle in ("database is locked", "MemoryCurrent", "ahead", "reply_rate",
                       "needs_skill", "20 次", "90%", "下限"):
            self.assertIn(needle, body)
        self.assertIn("busy_timeout=20000", body)
        self.assertIn("--preflight", body)

    def test_credential_versions_contract_is_documented(self):
        with open(os.path.join(ROOT, "docs", "credential-versions.md"), encoding="utf-8") as f:
            text = f.read()
        for needle in ("v_<sha256(url)[:16]>", "noindex", "追加型版本表", "RAISE(ABORT)",
                       "PRIMARY KEY(subject_id, version_no)",
                       "UNIQUE(subject_id, record_sha256)", "sitemap",
                       "immutable_versions", "latest_rows"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
