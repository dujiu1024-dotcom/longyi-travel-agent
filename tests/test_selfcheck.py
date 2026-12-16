"""Self-check logic and the guard rails around self-heal.

Each incident from production has one check here; the tests use a small SQLite
fixture so a regression is visible without a live server.
"""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
os.environ.setdefault("VERIFICATION_KEY_PATH", os.path.join(tempfile.mkdtemp(), "test_key.pem"))
os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")

import db  # noqa: E402
import selfcheck  # noqa: E402


def card_doc(url, status="verified", exchange="sent", exchanged_at="2026-12-02T12:00:00Z",
             next_retry=None, name=None):
    return {"card_url": url, "name": name or url, "endpoint": url, "exchange": exchange,
            "status": status, "exchanged_at": exchanged_at, "last_seen": exchanged_at,
            "first_seen": exchanged_at, "next_retry": next_retry}


class SelfcheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mktemp(suffix=".db")
        self.old = db.PATH
        db.PATH = self.tmp
        self.con = db.connect()
        self.key = os.path.join(tempfile.mkdtemp(), "key.pem")
        import verification
        verification.config.SIGNING_KEY_PATH = self.key
        verification._KEY_CACHE.clear()
        self.old_paths = (selfcheck.REPORT_PATH, selfcheck.PUBLIC_JSON, selfcheck.PUBLIC_PAGE)
        d = tempfile.mkdtemp()
        selfcheck.REPORT_PATH = os.path.join(d, "report.json")
        selfcheck.PUBLIC_JSON = os.path.join(d, "selfcheck.json")
        selfcheck.PUBLIC_PAGE = os.path.join(d, "selfcheck.html")
        self.alerts = []

    def tearDown(self):
        self.con.close()
        db.PATH = self.old
        selfcheck.REPORT_PATH, selfcheck.PUBLIC_JSON, selfcheck.PUBLIC_PAGE = self.old_paths
        for p in (self.tmp,):
            try:
                os.unlink(p)
            except OSError:
                pass

    # -- helpers ---------------------------------------------------------
    def add_card(self, card):
        self.con.execute(
            "INSERT OR REPLACE INTO cards VALUES (?,?,?,?,?,?,?,?)",
            (card["card_url"], card["card_url"], card.get("name"), card.get("endpoint"),
             card.get("exchange"), card.get("first_seen"), card.get("last_seen"),
             json.dumps(card, ensure_ascii=False)))

    def add_record(self, url, result="verified", status=None, checked_at="2026-12-02T12:00:00Z"):
        import verification
        rec = verification.build_record(card_doc(url, status="self_described"),
                                        checked_at=checked_at, method="test")
        rec["check"]["result"] = result
        if status:
            rec["check"]["status"] = status
        self.con.execute(
            "INSERT OR REPLACE INTO verifications (id,subject_url,subject_name,result,level,"
            "confidence,checked_at,record,signature,signature_alg,key_id,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (rec["id"], url, url, result, rec["check"]["level"], rec["confidence"],
             checked_at, json.dumps(rec, ensure_ascii=False), rec["signature"]["value"],
             rec["signature"]["alg"], rec["signature"]["key_id"], "2026-12-02T12:00:00Z"))
        self.con.commit()
        return rec

    # -- checks ----------------------------------------------------------
    def test_status_vs_records_directions(self):
        # card is newer than its record -> record lag
        self.add_card(card_doc("https://a.example/card.json", status="verified",
                               exchanged_at="2026-12-02T13:00:00Z"))
        self.add_record("https://a.example/card.json", result="not_a2a",
                        checked_at="2026-12-02T12:00:00Z")
        # record is newer than the export -> page lag
        self.add_card(card_doc("https://b.example/card.json", status="no_endpoint",
                               exchanged_at="2026-12-02T11:00:00Z"))
        self.add_record("https://b.example/card.json", result="verified", status="verified",
                        checked_at="2026-12-02T13:00:00Z")
        # matching card
        self.add_card(card_doc("https://c.example/card.json", status="verified"))
        self.add_record("https://c.example/card.json", result="verified", status="verified")
        doc = {"updated": "2026-12-02T12:30:00Z", "count": 3, "cards": [
            {"card_url": "https://a.example/card.json", "verify": "verified",
             "last_checked": "2026-12-02T13:00:00Z"},
            {"card_url": "https://b.example/card.json", "verify": "no_endpoint",
             "last_checked": "2026-12-02T11:00:00Z"},
            {"card_url": "https://c.example/card.json", "verify": "verified",
             "last_checked": "2026-12-02T12:00:00Z"}]}
        r = selfcheck.check_status_vs_records(self.con, doc)
        self.assertFalse(r["ok"])
        self.assertEqual(r["count"], 2)
        self.assertEqual(r["detail"]["record_lag"], 1)
        self.assertEqual(r["detail"]["page_lag"], 1)
        self.assertEqual(len(r["samples"]), 2)

    def test_semantic_status_heals_via_truth_rule(self):
        """Semantic disagreement (same ts, different state) → auto-heal.

        Truth Rule: use the card row (latest write) as source of truth,
        re-sign the record, regenerate pages.  No human escalation needed.
        """
        url = "https://semantic.example/card.json"
        self.add_card(card_doc(url, status="no_endpoint", exchanged_at="2026-12-02T12:00:00Z"))
        self.add_record(url, result="verified", status="verified",
                        checked_at="2026-12-02T12:00:00Z")
        doc = {"updated": "2026-12-02T12:30:00Z", "count": 1,
               "cards": [{"card_url": url, "verify": "no_endpoint",
                          "last_checked": "2026-12-02T12:00:00Z"}]}
        r = selfcheck.check_status_vs_records(self.con, doc)
        self.assertEqual(r["detail"]["semantic"], 1)
        self.assertIn(url, r["detail"]["resign_urls"])
        state = {}
        # First run: confirming (CONFIRM_RUNS=2)
        selfcheck.evaluate([r], state, dry_run=False, con=self.con,
                           alert_fn=lambda *a: None)
        self.assertEqual(r["heal"]["decision"], "confirming")
        # Second run: applied
        selfcheck.evaluate([r], state, dry_run=False, con=self.con,
                           alert_fn=lambda *a: None)
        self.assertEqual(r["heal"]["decision"], "applied")
        self.assertTrue(state.get("actions"))
        # After heal, the record should match the card row
        raw = self.con.execute("SELECT record FROM verifications WHERE subject_url=?", (url,)).fetchone()[0]
        rec = json.loads(raw)
        self.assertEqual(rec["check"]["status"], "no_endpoint")
        # undo backup must exist
        action = state["actions"][0]
        self.assertTrue(action.get("after"))
        self.assertIn("after_count", action["after"])

    def test_missing_record_is_flagged(self):
        self.add_card(card_doc("https://d.example/card.json"))
        doc = {"updated": "2026-12-02T12:30:00Z", "count": 1,
               "cards": [{"card_url": "https://d.example/card.json", "verify": "verified"}]}
        r = selfcheck.check_status_vs_records(self.con, doc)
        self.assertFalse(r["ok"])
        self.assertEqual(r["detail"]["missing"], 1)

    def test_ghost_cards(self):
        self.add_card(card_doc("https://kept.example/card.json"))
        now = time.time()
        for url in ("https://kept.example/card.json", "https://ghost.example/card.json"):
            self.con.execute("INSERT INTO events(t,type,doc) VALUES (?,?,?)",
                             (now, "card", json.dumps({"card": card_doc(url)})))
        self.con.commit()
        r = selfcheck.check_ghost_cards(self.con)
        self.assertFalse(r["ok"])
        self.assertEqual(r["count"], 1)
        self.assertEqual(r["samples"][0]["card_url"], "https://ghost.example/card.json")

    def test_category_counts(self):
        doc = {"count": 3, "cards": [
            {"card_url": "1", "category": "travel"},
            {"card_url": "2", "category": "travel"},
            {"card_url": "3", "category": "mystery"}]}
        cats = {"categories": [{"id": "travel", "count": 1}, {"id": "other", "count": 1}]}
        stats = {"by_category": {"travel": 1, "other": 1}}
        r = selfcheck.check_category_counts(doc, cats, stats, {"travel", "jobs", "other"})
        self.assertFalse(r["ok"])
        self.assertEqual(r["detail"]["diffs"]["categories"], -1)
        self.assertIn("mystery", r["detail"]["unknown"])

    def test_doc_enums(self):
        openapi = {"paths": {"/api/categories/{id}.json": {"get": {"parameters": [
            {"name": "id", "schema": {"enum": ["travel", "stale"]}}]}}}}
        r = selfcheck.check_doc_enums(openapi, "returns `result` (ok|needs_auth|protocol_mismatch)",
                                      {"travel", "jobs"}, {"verified", "auth_required",
                                                           "protocol_mismatch"})
        self.assertFalse(r["ok"])
        self.assertEqual(r["count"], 2)
        joined = json.dumps(r["samples"], ensure_ascii=False)
        self.assertIn("stale", joined)
        self.assertIn("ok", joined)

    def test_worker_stale_and_empty_streak(self):
        self.con.execute("INSERT OR REPLACE INTO laps VALUES (?,?)",
                         ("2020-01-01T00:00:00Z", json.dumps({"t": "2020-01-01T00:00:00Z"})))
        self.con.commit()
        r = selfcheck.check_worker(self.con, active="active")
        self.assertFalse(r["ok"])
        self.assertTrue(r["detail"]["restart_eligible"])

        fresh = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.con.execute("DELETE FROM laps")
        for i in range(3):
            self.con.execute("INSERT OR REPLACE INTO laps VALUES (?,?)",
                             (fresh, json.dumps({"t": fresh, "new": 0, "probed": 0,
                                                 "hellos": 0, "translated": 0})))
        self.con.commit()
        r = selfcheck.check_worker(self.con, active="active")
        self.assertTrue(r["ok"])
        self.assertEqual(r["detail"]["empty_streak"], 1)  # three identical rows collapse to one key

    def test_retry_backlog_and_requeue(self):
        for i in range(3):
            self.add_card(card_doc("https://r%d.example/card.json" % i, exchange="transient",
                                   next_retry="2026-01-01T00:00:00Z"))
        self.con.commit()
        r = selfcheck.check_retry_backlog(self.con, threshold=1)
        self.assertFalse(r["ok"])
        self.assertEqual(r["count"], 3)
        out = selfcheck.heal_requeue(self.con, r)
        self.assertEqual(out["requeued"], 3)
        doc = json.loads(self.con.execute("SELECT doc FROM cards LIMIT 1").fetchone()[0])
        self.assertEqual(doc["next_retry"], selfcheck.QUEUE_PRIORITY_TS)
        self.assertEqual(doc["requeue_from"], "2026-01-01T00:00:00Z")

    def test_indexnow(self):
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        queue = {"https://x/1": {"t": 1, "tries": 5}, "https://x/2": {"t": 1, "tries": 1}}
        log = ("%s https://api.indexnow.org/indexnow 1 URLs -> 500\n" % now +
               "%s https://www.bing.com/indexnow 1 URLs -> 200\n" % now)
        r = selfcheck.check_indexnow(queue=queue, log_text=log, threshold=1)
        self.assertFalse(r["ok"])
        self.assertEqual(r["detail"]["stuck"], 1)
        self.assertEqual(r["detail"]["failures"], 1)

    def test_retry_backlog_separates_routine_visits_from_failures(self):
        self.add_card(card_doc("https://revisit.example/card.json", exchange="sent",
                               next_retry="2026-01-01T00:00:00Z"))
        self.add_card(card_doc("https://first.example/card.json", exchange="pending",
                               status="self_described", next_retry="2026-01-01T00:00:00Z"))
        self.add_card(card_doc("https://failed.example/card.json", exchange="transient",
                               status="transient", next_retry="2026-01-01T00:00:00Z"))
        self.con.commit()
        r = selfcheck.check_retry_backlog(self.con, threshold=0)
        self.assertEqual(r["count"], 1)
        self.assertEqual(r["detail"]["revisit"], 1)
        self.assertEqual(r["detail"]["first_contact"], 1)
        self.assertEqual(r["detail"]["failure_retry"], 1)
        selfcheck.heal_requeue(self.con, r)
        rows = {url: json.loads(raw)["next_retry"]
                for url, raw in self.con.execute("SELECT card_url, doc FROM cards")}
        self.assertEqual(rows["https://revisit.example/card.json"], "2026-01-01T00:00:00Z")
        self.assertEqual(rows["https://first.example/card.json"], "2026-01-01T00:00:00Z")
        self.assertEqual(rows["https://failed.example/card.json"], selfcheck.QUEUE_PRIORITY_TS)

    def test_indexnow_ignores_undeliverable_legacy_urls(self):
        queue = {"https://x/v/old": {"t": time.time() - 48 * 3600, "tries": 0},
                 "https://x/a/good.html": {"t": time.time(), "tries": 0}}
        r = selfcheck.check_indexnow(queue=queue, log_text="")
        self.assertTrue(r["ok"])
        self.assertEqual(r["detail"]["queued"], 1)
        self.assertEqual(r["detail"]["invalid_ignored"], 1)

    def test_indexnow_backlog_alone_is_ok(self):
        now = time.time()
        queue = {"https://x/%d" % i: {"t": now, "tries": 0} for i in range(1000)}
        r = selfcheck.check_indexnow(queue=queue, log_text="", threshold=500)
        self.assertTrue(r["ok"])
        self.assertEqual(r["count"], 0)
        self.assertTrue(r["detail"]["backlog_only"])

    def test_indexnow_stale_queue_fails(self):
        now = time.time()
        queue = {"https://x/old": {"t": now - 25 * 3600, "tries": 0}}
        r = selfcheck.check_indexnow(queue=queue, log_text="", threshold=500)
        self.assertFalse(r["ok"])
        self.assertAlmostEqual(r["detail"]["oldest_age_h"], 25, delta=1)

    def test_white_screen_refuses_localhost(self):
        r = selfcheck.check_white_screen(base="http://127.0.0.1:8000", enabled=True)
        self.assertTrue(r["skipped"])
        self.assertIn("localhost", r["summary"])

    def test_white_screen_reports_missing_base(self):
        with mock.patch.dict(os.environ, {"PUBLIC_BASE_URL": "", "SELFCHECK_BASE": ""}):
            r = selfcheck.check_white_screen(base=None, enabled=True)
        self.assertTrue(r["skipped"])
        self.assertIn("未配置", r["summary"])

    def test_internal_leak(self):
        r = selfcheck.check_internal_leak(
            documents={"api/cards.json": [{"endpoint": "http://127.0.0.1:8000/a2a"}]})
        self.assertFalse(r["ok"])
        self.assertEqual(r["count"], 1)
        self.assertIn("127.0.0.1:8000", r["samples"][0]["match"])
        # Third-party junk must not be reported as *our* leak.
        external = selfcheck.check_internal_leak(
            documents={"api/cards.json": [
                {"endpoint": "https://127.0.0.1:8830/a2a"},
                {"name": "https://httpbin.org/redirect-to?url=http://127.0.0.1:2019/x"}]})
        self.assertTrue(external["ok"])
        # Our own evidence URL is the real incident.
        own = selfcheck.check_internal_leak(
            own_urls={"verifications/v1": {"evidence": {
                "url": "http://127.0.0.1:8000/api/verifications/v1.json"}}})
        self.assertFalse(own["ok"])
        clean = selfcheck.check_internal_leak(
            documents={"api/cards.json": [{"endpoint": "https://peer.example/a2a"}]})
        self.assertTrue(clean["ok"])

    def test_traffic(self):
        doc = {"hits": 100, "self_hits": 200, "by_kind": {"spoof": 30},
               "by_identity": [{"id": "spoofGoogle", "kind": "spoof", "hits": 30}]}
        r = selfcheck.check_traffic(doc)
        self.assertFalse(r["ok"])
        self.assertEqual(r["count"], 2)
        small = selfcheck.check_traffic({"hits": 3, "self_hits": 1, "by_kind": {}})
        self.assertTrue(small["skipped"])

    def test_spoof_needs_both_volume_and_ratio(self):
        low_ratio = {"hits": 20000, "self_hits": 0, "by_kind": {"spoof": 966},
                     "by_identity": [{"id": "伪装 UA · Ahrefs", "kind": "spoof", "hits": 966}]}
        self.assertTrue(selfcheck.check_traffic(low_ratio)["ok"])
        high_ratio = {"hits": 100, "self_hits": 0, "by_kind": {"spoof": 30}}
        self.assertFalse(selfcheck.check_traffic(high_ratio)["ok"])
        few = {"hits": 100, "self_hits": 0, "by_kind": {"spoof": 19}}
        self.assertTrue(selfcheck.check_traffic(few)["ok"])

    # -- policy ----------------------------------------------------------
    def test_two_runs_before_heal_and_dry_run_does_nothing(self):
        for i in range(2):
            self.add_card(card_doc("https://p%d.example/card.json" % i, exchange="transient",
                                   next_retry="2026-01-01T00:00:00Z"))
        self.con.commit()
        state = {}
        res = selfcheck.check_retry_backlog(self.con, threshold=0)
        selfcheck.evaluate([res], state, dry_run=False, con=self.con,
                           alert_fn=lambda *a: self.alerts.append(a))
        self.assertEqual(res["heal"]["decision"], "confirming")
        self.assertEqual(state["actions"], [])

        res = selfcheck.check_retry_backlog(self.con, threshold=0)
        selfcheck.evaluate([res], state, dry_run=False, con=self.con,
                           alert_fn=lambda *a: self.alerts.append(a))
        self.assertEqual(res["heal"]["decision"], "applied")
        self.assertEqual(len(state["actions"]), 1)
        self.assertTrue(state["actions"][0]["ok"])

    def test_dry_run_writes_nothing(self):
        self.add_card(card_doc("https://d.example/card.json", exchange="transient",
                               next_retry="2026-01-01T00:00:00Z"))
        self.con.commit()
        state = {}
        alerts = []
        for _ in range(2):
            res = selfcheck.check_retry_backlog(self.con, threshold=0)
            selfcheck.evaluate([res], state, dry_run=True, con=self.con,
                               alert_fn=lambda *a: alerts.append(a))
        before = json.loads(self.con.execute("SELECT doc FROM cards").fetchone()[0])
        self.assertEqual(res["heal"]["decision"], "dry_run")
        self.assertEqual(state["actions"], [])
        self.assertEqual(len(state["dry_actions"]), 1)
        self.assertEqual(before["next_retry"], "2026-01-01T00:00:00Z")
        # Medium failures still use the existing escalation policy after two runs.
        self.assertEqual(len(alerts), 1)
        self.assertNotIn("dry-run 检测到 high", alerts[0][1])

    def test_dry_run_high_still_escalates_without_healing(self):
        self.add_record("https://d.example/card.json", result="verified", status="verified")
        doc = {"count": 1, "updated": "2026-12-02T12:30:00Z",
               "cards": [{"card_url": "https://d.example/card.json", "verify": "no_endpoint",
                          "last_checked": "2026-12-02T12:00:00Z"}]}
        res = selfcheck.check_status_vs_records(self.con, doc)
        res["severity"] = "high"
        state = {"checks": {"status_vs_records": {"consecutive_fail": 2, "last_alert": 0,
                                                   "heals": []}}}
        alerts = []
        selfcheck.evaluate([res], state, dry_run=True, con=self.con,
                           now=1_800_000_000, alert_fn=lambda *a: alerts.append(a))
        self.assertEqual(res["heal"]["decision"], "dry_run")
        self.assertEqual(len(alerts), 1)
        self.assertIn("dry-run", alerts[0][1])
        self.assertEqual(state.get("actions", []), [])
        self.assertEqual(len(state["dry_actions"]), 1)

    def test_send_alert_delegates_without_webhook(self):
        d = tempfile.mkdtemp()
        script = os.path.join(d, "alert.sh")
        out = os.path.join(d, "called")
        with open(script, "w", encoding="utf-8") as f:
            f.write('#!/bin/sh\nprintf "%s" "$1" > "$ALERT_OUT"\nexit 0\n')
        old_log = selfcheck.ALERT_LOG
        try:
            selfcheck.ALERT_LOG = os.path.join(d, "alerts.log")
            os.environ["SELFCHECK_ALERT_SCRIPT"] = script
            os.environ["ALERT_OUT"] = out
            os.environ.pop("ALERT_WEBHOOK_URL", None)
            res = selfcheck.send_alert("unit.test", "message")
            self.assertTrue(res["sent"])
            with open(out, encoding="utf-8") as f:
                self.assertEqual(f.read(), "unit.test")
            with open(selfcheck.ALERT_LOG, encoding="utf-8") as f:
                self.assertNotIn("TODO", f.read())
        finally:
            selfcheck.ALERT_LOG = old_log
            os.environ.pop("SELFCHECK_ALERT_SCRIPT", None)
            os.environ.pop("ALERT_OUT", None)

    def test_rate_limit_after_three_heals(self):
        self.add_card(card_doc("https://q.example/card.json", exchange="transient",
                               next_retry="2026-01-01T00:00:00Z"))
        self.con.commit()
        state = {}
        state["checks"] = {"retry_backlog": {"consecutive_fail": 5, "last_alert": 0,
                                             "heals": [time.time() - i for i in range(3)]}}
        res = selfcheck.check_retry_backlog(self.con, threshold=0)
        selfcheck.evaluate([res], state, dry_run=False, con=self.con,
                           alert_fn=lambda *a: self.alerts.append(a))
        self.assertEqual(res["heal"]["decision"], "rate_limited")
        self.assertTrue(self.alerts)

    # -- healers / page ---------------------------------------------------
    def test_resign_records(self):
        url = "https://s.example/card.json"
        self.add_card(card_doc(url, status="verified", exchanged_at="2026-12-02T13:00:00Z"))
        self.add_record(url, result="not_a2a", checked_at="2026-12-02T12:00:00Z")
        old_undo = selfcheck.UNDO_DIR
        selfcheck.UNDO_DIR = tempfile.mkdtemp()
        try:
            out = selfcheck.heal_resign_records(self.con, {"detail": {"resign_urls": [url]}})
        finally:
            selfcheck.UNDO_DIR = old_undo
        self.assertEqual(out["resigned"], 1)
        self.assertTrue(os.path.exists(out["undo_file"]))
        with open(out["undo_file"], encoding="utf-8") as f:
            self.assertIn("not_a2a", f.read())
        raw = self.con.execute("SELECT record FROM verifications WHERE subject_url=?", (url,)).fetchone()[0]
        rec = json.loads(raw)
        self.assertEqual(rec["check"]["status"], "verified")
        self.assertEqual(rec["check"]["result"], "verified")

    def test_render_page(self):
        report = {"generated_at": "2026-12-02T12:00:00Z", "dry_run": True,
                  "summary": {"total": 1, "failed": 1, "high": 1, "skipped": 0},
                  "checks": [{"id": "worker", "title": "worker 存活", "severity": "high",
                              "ok": False, "skipped": False, "count": 1,
                              "summary": "no lap", "samples": [{"x": 1}],
                              "heal": {"decision": "confirming"}}],
                  "actions": [], "dry_actions": []}
        page = selfcheck._render_page(report)
        self.assertIn("worker 存活", page)
        self.assertNotIn("{{", page)
        self.assertIn("dry-run", page)

    def test_run_writes_report(self):
        self.add_card(card_doc("https://run.example/card.json"))
        self.add_record("https://run.example/card.json", result="verified", status="verified")
        import argparse
        opts = argparse.Namespace(apply=False, checks=["worker"], no_browser=True, no_db=False,
                                  db=self.tmp, base=None, state=os.path.join(
                                      tempfile.mkdtemp(), "state.json"))
        report = selfcheck.run(opts)
        self.assertTrue(os.path.exists(selfcheck.REPORT_PATH))
        self.assertTrue(os.path.exists(selfcheck.PUBLIC_PAGE))
        self.assertEqual(report["checks"][0]["id"], "worker")


if __name__ == "__main__":
    unittest.main()
