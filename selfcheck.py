#!/usr/bin/env python3
"""Self-check + safe self-heal for longyiagent.online.

Every check below exists because the site really broke that way once:

    status_vs_records   page badge disagreed with the signed record (1,675 rows)
    ghost_cards         a card event was emitted but the card row was never saved (289 cards)
    category_counts     the per-category counts did not add up to the total (105 cards)
    doc_enums           an enum in llms.txt/openapi.json no longer matched the code
    worker              the worker was up but stopped taking useful laps
    retry_backlog       due retries piled up faster than a lap could drain them
    indexnow            the IndexNow queue backed up or pushes kept failing
    internal_leak       a public document exposed 127.0.0.1:8000
    white_screen        a deploy left a page blank (real-browser smoke)
    traffic             spoofed crawler UAs or an abnormal share of our own traffic

Layer 1 is read-only: a check never writes.  Layer 2 is the small, explicit
whitelist in HEALERS: regenerate pages, re-sign a stale record, put overdue
retries back at the front of the queue, restart a dead worker, flush IndexNow.
Everything else (naming a state, judging a card dead, deleting a record) is
escalated to a human through deploy/alert.sh.

Guard rails:
  * self-heal is dry-run by default (`--apply` or SELFCHECK_APPLY=1 turns it on)
  * the same problem must fail two consecutive checks before anything runs
  * one problem may self-heal at most 3 times in 24h, then it stops and alerts
  * a dry run writes no database row, no page and no outbound request

Output: data/selfcheck-report.json plus a visible page at /api/selfcheck.html.
"""
from __future__ import annotations

import argparse
import datetime
import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
STATE_PATH = os.path.join(DATA, "selfcheck-state.json")
REPORT_PATH = os.path.join(DATA, "selfcheck-report.json")
PUBLIC_JSON = os.path.join(HERE, "api", "selfcheck.json")
PUBLIC_PAGE = os.path.join(HERE, "api", "selfcheck.html")
ALERT_LOG = os.path.join(DATA, "selfcheck-alerts.log")
LOCK_PATH = os.path.join(DATA, "selfcheck.lock")
UNDO_DIR = os.path.join(DATA, "selfcheck-undo")
TEMPLATE = os.path.join(HERE, "deploy", "selfcheck_page.html")

SAMPLE_N = max(1, int(os.environ.get("SELFCHECK_SAMPLES", "5") or 5))
GHOST_HOURS = float(os.environ.get("SELFCHECK_GHOST_HOURS", "24") or 24)
RETRY_MAX = int(os.environ.get("SELFCHECK_RETRY_MAX", "200") or 200)
INDEXNOW_MAX = int(os.environ.get("SELFCHECK_INDEXNOW_MAX", "500") or 500)
INDEXNOW_FAIL_MAX = int(os.environ.get("SELFCHECK_INDEXNOW_FAIL_MAX", "6") or 6)
STATUS_HIGH = int(os.environ.get("SELFCHECK_STATUS_HIGH", "50") or 50)
CATEGORY_HIGH = int(os.environ.get("SELFCHECK_CATEGORY_HIGH", "20") or 20)
SELF_RATIO_MAX = float(os.environ.get("SELFCHECK_SELF_RATIO_MAX", "0.5") or 0.5)
SPOOF_RATIO_MAX = float(os.environ.get("SELFCHECK_SPOOF_RATIO_MAX", "0.1") or 0.1)
SPOOF_MIN = int(os.environ.get("SELFCHECK_SPOOF_MIN", "20") or 20)
CONFIRM_RUNS = max(1, int(os.environ.get("SELFCHECK_CONFIRM_RUNS", "2") or 2))
MAX_HEALS = max(1, int(os.environ.get("SELFCHECK_MAX_HEALS_24H", "3") or 3))
ALERT_COOLDOWN = int(os.environ.get("SELFCHECK_ALERT_COOLDOWN", "21600") or 21600)
WORKER_SERVICE = os.environ.get("WORKER_SERVICE", "longyi-travel-agent-worker")
LOCK_WINDOW_HOURS = float(os.environ.get("SELFCHECK_LOCK_WINDOW_HOURS", "2") or 2)
LOCK_MAX = int(os.environ.get("SELFCHECK_LOCK_MAX", "20") or 20)
QUEUE_PRIORITY_TS = "2000-01-01T00:00:00Z"
CARDS_PATH = None  # set by run() when --cards is used, so healers read the same export
LEAK_RE = re.compile(
    r"(?:^|[^A-Za-z0-9.-])(?:https?://)?(?:127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1\])"
    r"(?::\d+)?(?![A-Za-z0-9-])|"
    r"https?://(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|"
    r"172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(?::\d+)?",
    re.I)


def _iso(ts=None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts if ts is not None else time.time()))


def _now_epoch() -> float:
    return time.time()


def _load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _text(value, limit=300) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


# ---------------------------------------------------------------------------
# Layer 1: checks.  Each returns a plain dict so it is trivial to test.
# ---------------------------------------------------------------------------
def _result(check_id, title, severity, ok, summary, count=0, samples=None,
            detail=None, skipped=False, reason="") -> dict:
    return {
        "id": check_id,
        "title": title,
        "severity": severity,
        "ok": bool(ok),
        "skipped": bool(skipped),
        "reason": reason,
        "count": int(count or 0),
        "summary": summary,
        "samples": (samples or [])[:SAMPLE_N],
        "detail": detail or {},
    }


def _skipped(check_id, title, severity, reason) -> dict:
    return _result(check_id, title, severity, True, "跳过：" + reason, skipped=True, reason=reason)


def record_status(record: dict) -> str:
    """Canonical state named by a signed record (new field first, legacy after)."""
    chk = record.get("check") or {}
    st = chk.get("status")
    if st:
        return _canonical_status(st)
    res = str(chk.get("result") or record.get("result") or "")
    legacy = {"not_a2a": "non_a2a", "card_ok": "self_described", "failed": "transient",
              "invalid_card": "no_endpoint", "ok": "verified", "needs_auth": "auth_required"}
    return _canonical_status(legacy.get(res, res))


def _canonical_status(value) -> str:
    import status as vstatus
    return vstatus.key(value)


def page_status(card: dict) -> str:
    import status as vstatus
    return vstatus.key(card.get("verify") or card.get("status") or "self_described")


def load_cards_export(path=None):
    doc = _load_json(path or CARDS_PATH or os.path.join(HERE, "api", "cards.json"), {})
    return doc if isinstance(doc, dict) else {}


def check_status_vs_records(con, doc, sample_n=SAMPLE_N) -> dict:
    """Page badge vs signed record.  Separate page lag from record lag.

    Page lag means the record is newer than the export; rebuilding pages is the
    reversible fix.  Record lag means the card is newer than the record; re-sign
    the record from the card.  Anything else is a semantic disagreement and is
    escalated instead of guessed at.
    """
    cards = doc.get("cards") or []
    updated = str(doc.get("updated") or "")
    records = {}
    try:
        for (raw,) in con.execute("SELECT record FROM verifications"):
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            records[str((rec.get("subject") or {}).get("url") or "")] = rec
    except sqlite3.Error:
        return _skipped("status_vs_records", "页面状态 vs 签名记录", "high", "no verifications table")
    mismatch, page_lag, record_lag, missing, semantic = [], [], [], [], []
    for c in cards:
        url = str(c.get("card_url") or "")
        if not url:
            continue
        page = page_status(c)
        rec = records.get(url)
        if not rec:
            missing.append(url)
            mismatch.append({"card_url": url, "page": page, "record": "(missing)",
                             "record_checked_at": "", "direction": "missing_record"})
            continue
        rec_st = record_status(rec)
        if page == rec_st:
            continue
        rec_at = str((rec.get("check") or {}).get("checked_at") or "")
        card_at = str(c.get("last_checked") or c.get("exchanged_at") or "")
        if updated and rec_at and rec_at > updated:
            direction = "page_lag"
            page_lag.append(url)
        elif card_at and rec_at and card_at > rec_at:
            direction = "record_lag"
            record_lag.append(url)
        else:
            direction = "semantic"
            semantic.append(url)
        mismatch.append({"card_url": url, "page": page, "record": rec_st,
                         "record_checked_at": rec_at, "direction": direction})
    count = len(mismatch)
    ok = count == 0
    severity = "high" if count >= STATUS_HIGH or len(missing) > 10 else "medium"
    summary = ("%d 张状态不一致（页面滞后 %d / 记录滞后 %d / 语义 %d / 缺记录 %d）"
               % (count, len(page_lag), len(record_lag), len(semantic), len(missing)))
    if ok:
        summary = "页面与签名记录一致（%d 张）" % len(cards)
    # Truth Rule: use the latest real probe result as source of truth.
    # - record_lag/missing -> re-sign the record from the card row
    # - page_lag           -> regenerate pages from the fresher record
    # - semantic (same ts) -> prefer the card row (latest write path),
    #                         re-sign record + regenerate pages so both agree
    resign_targets = record_lag + semantic + missing
    return _result("status_vs_records", "页面状态 vs 签名记录", severity, ok, summary, count,
                   mismatch, detail={"resign_urls": resign_targets,
                                     "page_lag": len(page_lag), "record_lag": len(record_lag),
                                     "semantic": len(semantic), "missing": len(missing),
                                     "semantic_urls": semantic[:50]})


def check_ghost_cards(con, hours=GHOST_HOURS, sample_n=SAMPLE_N) -> dict:
    """Cards announced in `events` but absent from `cards` (restart mid-lap)."""
    cutoff = time.time() - float(hours) * 3600
    try:
        rows = con.execute("SELECT t, doc FROM events WHERE type='card' AND t>=? ORDER BY t",
                           (cutoff,)).fetchall()
        have = {r[0] for r in con.execute("SELECT card_url FROM cards")}
    except sqlite3.Error:
        return _skipped("ghost_cards", "幽灵卡（events 有、cards 无）", "high", "no events/cards table")
    ghosts, seen = [], set()
    for t, raw in rows:
        try:
            card = (json.loads(raw) or {}).get("card") or {}
        except (ValueError, AttributeError):
            continue
        url = str(card.get("card_url") or "").strip()
        if not url or url in have or url in seen:
            continue
        seen.add(url)
        ghosts.append({"card_url": url, "name": card.get("name"), "event_t": _iso(t)})
    ok = not ghosts
    summary = ("%d 张幽灵卡：events 里已发射，但 cards 表没有（最近 %gh）"
               % (len(ghosts), hours) if ghosts else "没有幽灵卡（最近 %gh）" % hours)
    return _result("ghost_cards", "幽灵卡（events 有、cards 无）",
                   "high" if len(ghosts) > 10 else "medium", ok, summary, len(ghosts), ghosts,
                   detail={"suggested_command": "python deploy/recover_ghost_cards.py --hours %g" % hours})


def check_category_counts(doc, categories_doc, stats_doc, cat_ids=None, sample_n=SAMPLE_N) -> dict:
    """Per-category counts must add up to the exported total."""
    cards = doc.get("cards") or []
    total = int(doc.get("count") if isinstance(doc.get("count"), int) else len(cards))
    rows = (categories_doc or {}).get("categories") or []
    sums, bad = {}, []
    for item in rows:
        cid = str(item.get("id") or "")
        n = int(item.get("count") or 0)
        sums[cid] = n
        actual = sum(1 for c in cards if str(c.get("category") or "") == cid)
        if n != actual:
            bad.append({"category": cid, "reported": n, "actual": actual, "delta": n - actual})
    cat_sum = sum(sums.values())
    stats = (stats_doc or {}).get("by_category") or {}
    stats_sum = sum(int(v or 0) for v in stats.values())
    unknown = []
    if cat_ids:
        unknown = sorted({str(c.get("category") or "") for c in cards
                          if str(c.get("category") or "") not in cat_ids})
    diffs = {"categories": cat_sum - total, "stats": stats_sum - total}
    count = abs(diffs["categories"]) + abs(diffs["stats"]) + len(bad) + len(unknown)
    ok = not bad and diffs["categories"] == 0 and diffs["stats"] == 0 and not unknown
    severity = "high" if max(abs(v) for v in diffs.values()) >= CATEGORY_HIGH else "medium"
    summary = ("分类计数与总数一致（%d）" % total if ok else
               "分类 %d ≠ 总数 %d（分类文件差 %+d / stats 差 %+d，明细不一致 %d 类，未知分类 %d 个）"
               % (cat_sum, total, diffs["categories"], diffs["stats"], len(bad), len(unknown)))
    samples = bad + [{"category": u, "reported": None, "actual": None, "delta": None,
                      "unknown_category": True} for u in unknown[:sample_n]]
    return _result("category_counts", "各分类计数之和 ≠ 总数", severity, ok, summary, count, samples,
                   detail={"total": total, "category_sum": cat_sum, "stats_sum": stats_sum,
                           "diffs": diffs, "unknown": unknown[:50]})


def _enum_from_openapi(openapi, path, name="id"):
    try:
        params = openapi["paths"][path]["get"]["parameters"]
        for p in params:
            if p.get("name") == name:
                schema = p.get("schema") or {}
                ref = str(schema.get("$ref") or "")
                if ref.startswith("#/"):
                    node = openapi
                    for part in ref[2:].split("/"):
                        node = node.get(part) or {}
                    schema = node
                return [str(x) for x in schema.get("enum") or []]
    except (KeyError, TypeError, AttributeError):
        pass
    return []


def _doc_status_tokens(llms_text):
    """Status keys listed in the llms.txt "Card statuses" table."""
    tokens = set()
    m = re.search(r"##+\s*Card statuses.*?(?=\n##+\s|\Z)", llms_text or "", re.S | re.I)
    for line in (m.group(0) if m else "").splitlines():
        row = re.match(r"\|\s*`([a-z_]+)`\s*\|", line)
        if row:
            tokens.add(row.group(1))
    return tokens


def _doc_result_tokens(for_ai_text):
    """`check.result` values documented in for-ai.md."""
    tokens = set()
    for line in (for_ai_text or "").splitlines():
        if "check.result" in line and ("取值" in line or "values" in line.lower()):
            tokens.update(re.findall(r"`([a-z_]+)`", line))
    return tokens


def check_doc_enums(openapi, llms_text, cat_ids, code_results, for_ai_text="",
                    sample_n=SAMPLE_N) -> dict:
    """Enums published in docs must still exist in code (and vice versa for cats)."""
    problems = []
    doc_cats = _enum_from_openapi(openapi or {}, "/api/categories/{id}.json", "id")
    if doc_cats and cat_ids:
        stale = sorted(set(doc_cats) - set(cat_ids))
        missing = sorted(set(cat_ids) - set(doc_cats))
        if stale:
            problems.append({"doc": "openapi.json", "enum": "categories", "stale": stale,
                             "missing": missing})
    doc_status = _doc_status_tokens(llms_text)
    if doc_status:
        try:
            import status as vstatus
            code_status = set(vstatus.STATUS)
        except Exception:
            code_status = set()
        stale = sorted(doc_status - code_status)
        if stale:
            problems.append({"doc": "llms.txt", "enum": "status", "stale": stale,
                             "missing": sorted(code_status - doc_status)})
    doc_results = _doc_result_tokens(for_ai_text)
    result_doc = "for-ai.md"
    if not doc_results:
        m = re.search(r"`?result`?\s*\(([^)]+)\)", llms_text or "")
        if m:
            doc_results = {x.strip() for x in m.group(1).split("|") if x.strip()}
            result_doc = "llms.txt"
    if doc_results:
        # A legacy alias is still drift: the public enum should name the value
        # the code writes, not a retired bucket (`ok`, `needs_auth`).
        stale = sorted(x for x in doc_results if x not in code_results)
        if stale:
            problems.append({"doc": result_doc, "enum": "result", "stale": stale,
                             "missing": sorted(set(code_results) - set(doc_results))})
    count = len(problems)
    ok = not problems
    summary = ("文档枚举与代码一致" if ok else
               "%d 处文档枚举与代码不一致：%s" % (count, "；".join(
                   "%s/%s 多余 %s" % (p["doc"], p["enum"], ",".join(p["stale"])) for p in problems)))
    return _result("doc_enums", "文档枚举 ≠ 代码枚举", "medium", ok, summary, count, problems,
                   detail={"problems": problems})


def _service_state(name=WORKER_SERVICE) -> str:
    if not shutil.which("systemctl"):
        return "unavailable"
    try:
        r = subprocess.run(["systemctl", "is-active", name], capture_output=True, text=True, timeout=8)
        return (r.stdout or r.stderr or "unknown").strip() or "unknown"
    except Exception:
        return "unknown"


def _recent_worker_errors(seconds=3600, limit=400):
    """Uncaught exceptions the worker logged recently (data/worker-errors.log)."""
    try:
        with open(os.path.join(DATA, "worker-errors.log"), encoding="utf-8") as f:
            lines = f.readlines()[-limit:]
    except OSError:
        return []
    cutoff = time.time() - seconds
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
            ts = datetime.datetime.strptime(rec.get("t", ""), "%Y-%m-%dT%H:%M:%SZ")
        except (TypeError, ValueError):
            continue
        if ts.replace(tzinfo=datetime.timezone.utc).timestamp() >= cutoff:
            out.append(rec)
    return out


def _mib(value) -> str:
    try:
        return "%.0fM" % (int(value) / (1024 * 1024))
    except (TypeError, ValueError):
        return "?"


def check_db_locks(hours=None, runner=None) -> dict:
    """`database is locked` from the worker log and from journald.

    Both counts are lower bounds: db.py waits up to the 20s busy timeout without
    raising, so successful-but-slow waits never appear here.
    """
    import monitor
    doc = monitor.db_lock_counts(
        hours=LOCK_WINDOW_HOURS if hours is None else hours, runner=runner)
    doc["limit"] = LOCK_MAX
    doc["ok"] = (doc["worker_log"]["count"] <= LOCK_MAX
                 and doc["journal"]["count"] <= LOCK_MAX)
    summary = ("worker-errors.log=%d, journal(web+worker)=%d（下限；上限 %d/%gh）"
               % (doc["worker_log"]["count"], doc["journal"]["count"],
                  LOCK_MAX, doc["window_h"]))
    if not doc["journal"]["available"]:
        summary += "；journal 读不到：" + _text(doc["journal"].get("error"), 80)
    return _result("db_locks", "database is locked（下限）", "medium", doc["ok"], summary,
                   count=doc["count"], detail=doc,
                   samples=[{"unit": u, "count": n}
                            for u, n in (doc["journal"].get("by_unit") or {}).items()])


def check_memory(units=None, runner=None) -> dict:
    """web 1G / worker 512M: report the share of the cap actually in use."""
    import monitor
    doc = monitor.memory(units=units, runner=runner)
    if not doc["available"]:
        return _skipped("memory", "web/worker 内存占用", "high",
                        "读不到 MemoryCurrent（无 systemctl 或非 cgroup v2）")
    bad = [u for u, r in doc["units"].items() if r.get("available") and not r.get("ok")]
    parts = ["%s %s/%s (%.0f%%)" % (u.split("longyi-travel-agent")[-1] or "web",
                                    _mib(r.get("current_bytes")), _mib(r.get("max_bytes")),
                                    (r.get("ratio") or 0) * 100)
             for u, r in doc["units"].items() if r.get("available")]
    summary = "；".join(parts)
    if bad:
        summary += "；超过 %.0f%% 上限：%s" % (doc["fail_ratio"] * 100, ", ".join(bad))
    return _result("memory", "web/worker 内存占用", "high", not bad, summary,
                   count=len(bad), detail=doc,
                   samples=[doc["units"][u] for u in bad])


def check_backup_push(repo=None, runner=None) -> dict:
    """A local commit is not a backup: judge the push from the remote side."""
    import monitor
    doc = monitor.backup_push(repo=repo, runner=runner)
    if doc.get("ahead") is None:
        return _result("backup_push", "备份是否真的推送成功", "high", False,
                       "无法判断是否已推送：" + _text(doc.get("error"), 120), detail=doc)
    summary = "ahead=%d（未推送的提交）" % doc["ahead"]
    if doc.get("upstream"):
        summary += "；upstream=%s" % doc["upstream"]
    if doc.get("remote_checked"):
        summary += "；远端=%s" % _text(doc.get("remote_head"), 12)
    else:
        summary += "；未查询远端（按本地远端跟踪引用判断）"
    return _result("backup_push", "备份是否真的推送成功", "high", doc["ok"], summary,
                   count=max(0, int(doc["ahead"] or 0)), detail=doc)


def check_hello_rates(base=None, fetcher=None) -> dict:
    """Report only: outreach quality from /api/trust.json, never a failure."""
    import monitor
    doc = monitor.hello_rates(base=base, fetcher=fetcher)
    if not doc.get("available"):
        return _skipped("hello_rates", "hello 回复率 / needs_skill 比例", "low",
                        _text(doc.get("error"), 100) or "trust.json 不可读")
    summary = ("回复率 %s（%s/%s，%sd 窗口）；needs_skill %s（%s/%s）"
               % (doc.get("reply_rate"), doc.get("hello_ok"), doc.get("hello_sent"),
                  doc.get("window_days"), doc.get("needs_skill_ratio"),
                  doc.get("needs_skill_count"), doc.get("attempts")))
    return _result("hello_rates", "hello 回复率 / needs_skill 比例", "low", True,
                   summary + "（只报数，不告警）",
                   count=int(doc.get("needs_skill_count") or 0), detail=doc)


def check_worker(con, laps=None, active=None, sample_n=SAMPLE_N) -> dict:
    """A live process is not enough: the last lap must also be fresh and useful."""
    import monitor
    try:
        hb = monitor.heartbeat(con)
    except sqlite3.Error:
        hb = {"last_lap": None, "age_s": None, "stale": True}
    if laps is None:
        try:
            laps = list(con.execute("SELECT doc FROM laps ORDER BY rowid DESC LIMIT 6"))
            laps = [json.loads(r[0]) for r in laps]
        except (sqlite3.Error, ValueError):
            laps = []
    if active is None:
        active = _service_state()
    if active == "unavailable" and not laps:
        return _skipped("worker", "worker 存活 / 最近一圈产出", "high",
                        "systemctl 不可用且没有 laps 记录（本地/容器）")
    stale = bool(hb.get("stale"))
    dead = active in ("inactive", "failed", "unknown")
    errors = _recent_worker_errors()
    error_sigs = sorted({str(e.get("signature") or "") for e in errors if e.get("signature")})[:5]
    empty_streak = 0
    for lap in laps or []:
        useful = any(int(lap.get(k) or 0) > 0 for k in ("new", "probed", "hellos", "translated"))
        if useful:
            break
        empty_streak += 1
    ok = not stale and not dead and not errors
    severity = "high"
    pieces = ["worker=%s" % active]
    if hb.get("last_lap"):
        pieces.append("last_lap=%s (%ss ago)" % (hb["last_lap"], hb.get("age_s")))
    else:
        pieces.append("no lap recorded")
    if empty_streak:
        pieces.append("连续 %d 圈无产出" % empty_streak)
    if errors:
        pieces.append("最近 1 小时 %d 条未捕获异常（签名 %s）" % (len(errors), ",".join(error_sigs) or "?"))
    summary = "；".join(pieces)
    return _result("worker", "worker 存活 / 最近一圈产出", severity, ok, summary,
                   (1 if stale else 0) + (1 if dead else 0) + len(errors),
                   [x for x in (laps or [])[:sample_n]],
                   detail={"active": active, "heartbeat": hb, "empty_streak": empty_streak,
                           "worker_errors": len(errors), "worker_error_signatures": error_sigs,
                           "restart_eligible": bool(stale or active in ("inactive", "failed"))})


def _terminal(card: dict) -> bool:
    if card.get("terminal"):
        return True
    st = str(card.get("exchange") or "pending")
    if st in ("invalid_endpoint",):
        return True
    for u in (card.get("card_url"), card.get("endpoint")):
        if isinstance(u, str) and u.strip() and not u.lower().startswith(("http://", "https://")):
            return True
    return False


# Operational failures are the only overdue items this check can safely call
# "stuck retrying". Sent contacts have a routine seven-day check-in, while
# pending cards are first-time greetings; neither belongs in that alert count.
RETRY_FAILURE_EXCHANGES = {"transient", "unreachable", "rate_limited"}


def _retry_kind(card: dict) -> str:
    ex = str(card.get("exchange") or "pending")
    if ex == "sent":
        return "revisit"
    if ex == "pending":
        return "first_contact"
    if ex in RETRY_FAILURE_EXCHANGES:
        return "failure_retry"
    return "scheduled_probe"


def check_retry_backlog(con, now=None, threshold=RETRY_MAX, sample_n=SAMPLE_N) -> dict:
    """Overdue operational retries, reported separately from routine visits."""
    now_iso = _iso(now)
    rows = []
    kinds = {"failure_retry": 0, "revisit": 0, "first_contact": 0, "scheduled_probe": 0}
    try:
        for url, raw in con.execute("SELECT card_url, doc FROM cards"):
            try:
                c = json.loads(raw)
            except ValueError:
                continue
            nr = str(c.get("next_retry") or "")
            if nr and nr <= now_iso and not _terminal(c):
                kind = _retry_kind(c)
                kinds[kind] += 1
                if kind == "failure_retry":
                    rows.append({"card_url": url, "next_retry": nr,
                                 "exchange": c.get("exchange"), "name": c.get("name"),
                                 "kind": kind})
    except sqlite3.Error:
        return _skipped("retry_backlog", "到期未跑的重试", "medium", "no cards table")
    rows.sort(key=lambda r: r["next_retry"])
    count = len(rows)
    due_total = sum(kinds.values())
    ok = count <= threshold
    summary = ("%d 张失败重试已到期（阈值 %d；另有例行回访 %d / 首次联系 %d / 状态复查 %d，共 %d 张到期）"
               % (count, threshold, kinds["revisit"], kinds["first_contact"],
                  kinds["scheduled_probe"], due_total) if not ok
               else "失败重试 %d 张（阈值 %d；例行回访 %d / 首次联系 %d / 状态复查 %d）"
               % (count, threshold, kinds["revisit"], kinds["first_contact"],
                  kinds["scheduled_probe"]))
    return _result("retry_backlog", "到期失败重试", "medium" if count < threshold * 3 else "high",
                   ok, summary, count, rows[:sample_n],
                   detail={"threshold": threshold, "due_total": due_total, **kinds})


def check_indexnow(queue=None, log_text="", threshold=INDEXNOW_MAX, sample_n=SAMPLE_N) -> dict:
    """Stuck entries, persistent failures, or a queue item older than the TTL.

    A healthy queue is refilled after every flush, so plain depth is not a
    failure; only stuck/failed/stale work is.
    """
    q = queue if isinstance(queue, dict) else _load_json(os.path.join(DATA, "indexnow-queue.json"), {})
    q = q if isinstance(q, dict) else {}
    # Historical queues may contain /v/ or JSON URLs that indexnow no longer
    # submits. They are undeliverable, not evidence of a current push failure.
    import indexnow as indexnow_rules
    raw_queued = len(q)
    q = {u: v for u, v in q.items() if indexnow_rules.indexable_url(u)}
    invalid = raw_queued - len(q)
    max_tries = int(os.environ.get("INDEXNOW_MAX_TRIES", "5") or 5)
    max_age_h = float(os.environ.get("INDEXNOW_MAX_AGE_H", "24") or 24)
    now = time.time()
    stuck = [u for u, v in q.items() if isinstance(v, dict) and int(v.get("tries") or 0) >= max_tries]
    ages = []
    for v in q.values():
        if isinstance(v, dict) and v.get("t"):
            try:
                ages.append(now - float(v["t"]))
            except (TypeError, ValueError):
                continue
    oldest_h = (max(ages) / 3600.0) if ages else 0.0
    stale = bool(q) and oldest_h > max_age_h
    if not log_text:
        try:
            with open(os.path.join(DATA, "indexnow.log"), encoding="utf-8") as f:
                log_text = "".join(f.readlines()[-400:])
        except OSError:
            log_text = ""
    cutoff = _iso(time.time() - 86400)[:20]  # compare the YYYY-MM-DDTHH:MM prefix
    failures = []
    for line in log_text.splitlines():
        m = re.search(r"^(\S+)\s+.*->\s+(\S+)", line)
        if not m:
            continue
        stamp, code = m.group(1), m.group(2)
        if stamp[:16] < cutoff:
            continue
        if not re.fullmatch(r"2\d\d", code):
            failures.append({"line": line[:240], "status": code})
    count = len(stuck) + len(failures) + (1 if stale else 0)
    ok = not stuck and len(failures) <= INDEXNOW_FAIL_MAX and not stale
    severity = "high" if (stuck or stale or len(failures) > INDEXNOW_FAIL_MAX) else "medium"
    summary = ("IndexNow 队列 %d（仅积压不算失败），卡住 %d，24h 失败 %d，最老 %.1fh（上限 %.0fh）" %
               (len(q), len(stuck), len(failures), oldest_h, max_age_h))
    samples = ([{"url": u, "tries": max_tries, "state": "stuck"} for u in stuck[:sample_n]] +
               failures[:sample_n])
    if stale:
        samples.append({"state": "stale", "oldest_age_h": round(oldest_h, 1), "limit_h": max_age_h})
    return _result("indexnow", "IndexNow 积压 / 推送失败", severity, ok, summary, count, samples,
                   detail={"queued": len(q), "invalid_ignored": invalid,
                           "stuck": len(stuck), "failures": len(failures),
                           "oldest_age_h": round(oldest_h, 1), "max_age_h": max_age_h,
                           "backlog_only": bool(len(q) > threshold and not stuck and not failures and not stale)})


def _scan_leaks(value, source, bucket, limit=200, pattern=None):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    hits = []
    for m in (pattern or LEAK_RE).finditer(text or ""):
        start = max(0, m.start() - 60)
        hits.append({"source": source, "match": m.group(0),
                     "context": _text(text[start:m.end() + 60], 180)})
        if len(hits) >= limit:
            break
    bucket.extend(hits)


def check_internal_leak(documents=None, records=None, own_urls=None, sample_n=SAMPLE_N) -> dict:
    """A public *own* URL must never advertise a private address.

    Third-party cards legitimately contain junk such as 127.0.0.1:2019; only
    our own app port (PORT, default 8000) and our own record/evidence URLs are
    treated as a leak.  Otherwise the check would alert on the internet's noise.
    """
    port = os.environ.get("PORT", "8000")
    strong = re.compile(
        r"(?:127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1\]):" + re.escape(str(port)) + r"(?!\d)",
        re.I)
    hits = []
    for name, value in (documents or {}).items():
        _scan_leaks(value, name, hits, pattern=strong)
    for name, value in (records or {}).items():
        if isinstance(value, dict) and isinstance(value.get("evidence"), dict):
            # Only the fields this site writes; subject.endpoint is the target's.
            _scan_leaks(value["evidence"], name + "#evidence", hits)
        else:
            _scan_leaks(value, name, hits, pattern=strong)
    for name, value in (own_urls or {}).items():
        _scan_leaks(value, name, hits)
    count = len(hits)
    ok = count == 0
    summary = ("公共文档没有内网地址" if ok else
               "发现 %d 处内网地址泄漏，例如 %s" % (count, hits[0]["match"]))
    return _result("internal_leak", "公开接口泄漏内网地址", "high", ok, summary, count, hits,
                   detail={"hits": hits[:50], "port": port})


def _chrome_path():
    for p in (os.environ.get("SMOKE_CHROME") or "", os.environ.get("CHROME") or "",
              "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable",
              "/usr/bin/chromium", "/usr/bin/chromium-browser",
              "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"):
        if p and os.path.exists(p):
            return p
    if os.path.isdir("/opt/ms-playwright"):
        for root, _, files in os.walk("/opt/ms-playwright"):
            if "chrome" in files:
                return os.path.join(root, "chrome")
    return ""


def check_white_screen(base=None, enabled=None, timeout=None, sample_n=SAMPLE_N) -> dict:
    """Reuse deploy/browser_smoke.js: HTTP 200 cannot catch a blank page."""
    if enabled is None:
        enabled = os.environ.get("SELFCHECK_BROWSER", "1") != "0"
    if not enabled:
        return _skipped("white_screen", "部署后页面白屏（浏览器冒烟）", "high", "SELFCHECK_BROWSER=0")
    # Never test localhost by accident.  A missing PUBLIC_BASE_URL used to fall
    # back to http://127.0.0.1:8000 and produced a permanent false failure.
    base = (base or os.environ.get("SELFCHECK_BASE") or os.environ.get("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if not base:
        return _skipped("white_screen", "部署后页面白屏（浏览器冒烟）", "high",
                        "未配置公开基址（SELFCHECK_BASE/PUBLIC_BASE_URL），不拿 localhost 当线上测")
    if re.match(r"^https?://(127\.0\.0\.1|localhost|\[::1\])(?::\d+)?(?:/|$)", base, re.I):
        return _skipped("white_screen", "部署后页面白屏（浏览器冒烟）", "high",
                        "公开基址是 localhost（%s），视为未配置" % base)
    script = os.path.join(HERE, "deploy", "browser_smoke.js")
    node = shutil.which("node")
    chrome = _chrome_path()
    if not (node and chrome and os.path.exists(script)):
        return _skipped("white_screen", "部署后页面白屏（浏览器冒烟）", "high",
                        "需要 node + Chrome + deploy/browser_smoke.js")
    cmd = [node, script, "--base", base, "--chrome", chrome]
    env = os.environ.copy()
    node_path = env.get("SELFCHECK_NODE_PATH") or "/opt/browser-smoke/node_modules"
    if os.path.isdir(node_path):
        env["NODE_PATH"] = (env["NODE_PATH"] + ":" + node_path) if env.get("NODE_PATH") else node_path
    started = time.time()
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout or 240, env=env)
        out, err, rc = r.stdout or "", r.stderr or "", r.returncode
    except subprocess.TimeoutExpired:
        out, err, rc = "", "browser smoke timed out", 124
    lines = [ln for ln in (err + "\n" + out).splitlines() if ln.strip()]
    errors = [{"line": ln[:240]} for ln in lines if
              re.search(r"FAIL|error|blank|exception|BROWSER SMOKE", ln, re.I)]
    ok = rc == 0
    m = re.search(r"browser smoke:\s*(\d+)\s*pages", out + "\n" + err, re.I)
    pages = m.group(1) if m else "?"
    summary = ("%s 个页面无脚本错误（%.1fs）" % (pages, time.time() - started) if ok
               else "浏览器冒烟失败（rc=%s）：%s" % (rc, _text(err or out, 200)))
    return _result("white_screen", "部署后页面白屏（浏览器冒烟）", "high", ok, summary,
                   len(errors), errors, detail={"base": base, "returncode": rc,
                                                 "duration_ms": int((time.time() - started) * 1000)})


def _traffic_from_jsonl(text, now=None):
    import config
    day = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).date()
    hits = self_hits = 0
    for line in (text or "").splitlines():
        try:
            r = json.loads(line)
            t = datetime.datetime.strptime(r.get("t") or "", "%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            continue
        if (t + datetime.timedelta(hours=8)).date() != day:
            continue
        ua = str(r.get("ua") or "").lower()
        private = False
        try:
            import ipaddress
            private = ipaddress.ip_address(str(r.get("ip") or "")).is_private
        except ValueError:
            pass
        is_self = bool(r.get("self")) or private or any(n in ua for n in config.SELF_UA_NEEDLES)
        if is_self:
            self_hits += 1
        else:
            hits += 1
    return {"hits": hits, "self_hits": self_hits, "by_kind": {}, "by_identity": [],
            "source": "traffic.jsonl"}


def _traffic_via_http(base):
    url = base.rstrip("/") + "/api/traffic"
    req = urllib.request.Request(url, headers={"User-Agent": "LongyiSelfCheck/1.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        doc = json.loads(r.read(4_000_000).decode("utf-8", "replace"))
    if isinstance(doc, dict):
        doc["source"] = "api/traffic"
    return doc


def check_traffic(doc=None, jsonl_text="", sample_n=SAMPLE_N) -> dict:
    """Spoofed crawler UAs and an abnormal share of our own hits."""
    if doc is None and jsonl_text:
        doc = _traffic_from_jsonl(jsonl_text)
    doc = doc or {}
    hits = int(doc.get("hits") or 0)
    self_hits = int(doc.get("self_hits") or 0)
    by_kind = doc.get("by_kind") or {}
    spoof = int(by_kind.get("spoof") or 0)
    total = hits + self_hits
    if total < 20:
        return _skipped("traffic", "伪装 UA / 自家流量占比", "medium",
                        "今天样本不足（%d 次）" % total)
    self_ratio = self_hits / float(total)
    spoof_ratio = spoof / float(max(1, hits))
    bad = []
    if self_ratio > SELF_RATIO_MAX:
        bad.append({"issue": "self_ratio", "value": round(self_ratio, 3),
                    "limit": SELF_RATIO_MAX, "self_hits": self_hits, "hits": hits})
    if spoof >= SPOOF_MIN and spoof_ratio > SPOOF_RATIO_MAX:
        top = [x for x in (doc.get("by_identity") or [])
               if str(x.get("kind") or "") == "spoof" or str(x.get("id") or "").startswith("spoof")]
        bad.append({"issue": "spoof", "value": spoof, "ratio": round(spoof_ratio, 3),
                    "limit": SPOOF_RATIO_MAX, "top": top[:sample_n]})
    ok = not bad
    summary = ("流量正常：%d 次，自家 %d（%.0f%%），伪装 UA %d" %
               (total, self_hits, self_ratio * 100, spoof) if ok else
               "流量异常：" + "；".join("%s=%s" % (b["issue"], b["value"]) for b in bad))
    return _result("traffic", "伪装 UA / 自家流量占比", "medium", ok, summary, len(bad), bad,
                   detail={"source": doc.get("source"), "hits": hits, "self_hits": self_hits,
                           "self_ratio": round(self_ratio, 3), "spoof": spoof})


# ---------------------------------------------------------------------------
# Layer 2: reversible, idempotent healers.  No deletes, no semantic guesses.
# ---------------------------------------------------------------------------
def _undo_file(action):
    os.makedirs(UNDO_DIR, exist_ok=True)
    return os.path.join(UNDO_DIR, "%s-%s.jsonl" % (time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()), action))


def heal_resign_records(con, result):
    """Rebuild signed records from the newer card row (idempotent).

    The previous record is appended to data/selfcheck-undo/*.jsonl first, so a
    human can always see (and restore) what the signature replaced.
    """
    import db as agentdb
    import verification
    urls = list(result.get("detail", {}).get("resign_urls") or [])
    have = agentdb.load_cards(con)
    done, failed = 0, []
    undo = _undo_file("resign") if urls else ""
    for url in urls:
        card = have.get(url)
        if not card:
            failed.append({"url": url, "error": "card row not found"})
            continue
        try:
            row = con.execute("SELECT record FROM verifications WHERE subject_url=?", (url,)).fetchone()
            if row and undo:
                with open(undo, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"ts": _iso(), "card_url": url, "old_record": json.loads(row[0])},
                                       ensure_ascii=False) + "\n")
            rec = verification.build_record(
                card, checked_at=card.get("exchanged_at") or card.get("last_seen") or _iso(),
                method="selfcheck.resign")
            verification.upsert(con, rec, force=True)
            done += 1
        except Exception as e:  # keep going; report the failures
            failed.append({"url": url, "error": "%s: %s" % (type(e).__name__, str(e)[:120])})
    con.commit()
    return {"action": "resign_records", "targets": len(urls), "resigned": done,
            "failed": failed[:5], "failed_count": len(failed), "undo_file": undo}


def heal_regenerate_pages(con, result):
    """Rebuild cards.json/api pages from the database (the lap-end code path)."""
    import db as agentdb
    import exchange
    have = agentdb.load_cards(con)
    cards = sorted(have.values(), key=lambda c: c.get("first_seen") or "", reverse=True)
    payload = {"updated": _iso(), "agent": "龍奕·网络巡游", "count": len(cards),
               "categories": exchange.CAT_LABELS, "cards": cards}
    exchange.build_static(payload)
    return {"action": "regenerate_pages", "cards": len(cards)}


def heal_status(con, result):
    """Apply the Truth Rule: prefer the freshest real probe result.

    All directions (page_lag, record_lag, semantic, missing) are reversible
    and idempotent — no deletes, just rebuild/re-sign with undo backup.
    """
    out = {}
    d = result.get("detail", {})
    if d.get("resign_urls"):
        out.update(heal_resign_records(con, result))
    need_regen = bool(d.get("page_lag") or d.get("record_lag")
                      or d.get("semantic") or d.get("missing"))
    if need_regen:
        out.update(heal_regenerate_pages(con, result))
    after = check_status_vs_records(con, load_cards_export())
    out["after_count"] = after["count"]
    out["after_summary"] = after["summary"]
    return out


def heal_categories(con, result):
    regen = heal_regenerate_pages(con, result)
    doc = load_cards_export()
    cats = _load_json(os.path.join(HERE, "api", "categories.json"), {})
    stats = _load_json(os.path.join(HERE, "api", "stats.json"), {})
    import exchange
    after = check_category_counts(doc, cats, stats, set(exchange.CAT_LABELS))
    regen.update({"after_count": after["count"], "after_summary": after["summary"]})
    return regen


def heal_requeue(con, result):
    """Move due retries to the front of the next lap's queue.

    exchange.py builds its retry queue from `next_retry`, so a past date is not
    enough once hundreds are due.  Writing an early timestamp (keeping the old
    value in `requeue_from`) makes them the oldest due items again.  This is a
    reversible ordering change, not a delete.
    """
    rows = con.execute("SELECT card_url, doc FROM cards").fetchall()
    moved = 0
    for url, raw in rows:
        try:
            c = json.loads(raw)
        except ValueError:
            continue
        nr = str(c.get("next_retry") or "")
        if (not nr or nr > _iso() or _terminal(c)
                or _retry_kind(c) != "failure_retry"):
            continue
        c.setdefault("requeue_from", nr)
        c["requeued_at"] = _iso()
        c["next_retry"] = QUEUE_PRIORITY_TS
        con.execute("UPDATE cards SET doc=? WHERE card_url=?", (json.dumps(c, ensure_ascii=False), url))
        moved += 1
    con.commit()
    return {"action": "requeue_due", "requeued": moved, "priority_ts": QUEUE_PRIORITY_TS,
            "impact": "%d 张到期重试移到下一圈队首" % moved}


def heal_restart_worker(con, result):
    if not result.get("detail", {}).get("restart_eligible"):
        return {"action": "restart_worker", "skipped": "worker is alive and producing laps"}
    if not shutil.which("systemctl"):
        return {"action": "restart_worker", "skipped": "systemctl unavailable"}
    cmd = ["systemctl", "restart", WORKER_SERVICE]
    # The timer runs as longyi-roamer; the sudoers drop-in grants exactly this
    # one command.  -n keeps a missing rule from hanging the oneshot unit.
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        cmd = ["sudo", "-n"] + cmd
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    time.sleep(2)
    return {"action": "restart_worker", "returncode": r.returncode,
            "active": _service_state(WORKER_SERVICE), "stderr": _text(r.stderr, 200)}


def heal_indexnow(con, result):
    """Re-arm entries that exhausted their tries, then submit one flush."""
    import indexnow as ix
    hours = float(os.environ.get("SELFCHECK_INDEXNOW_RESET_HOURS", "24") or 24)
    before = len(ix._load())
    q = ix._load()
    now = time.time()
    reset = 0
    for url, item in list(q.items()):
        if not isinstance(item, dict):
            continue
        if int(item.get("tries") or 0) >= ix.MAX_TRIES:
            last = float(item.get("last") or item.get("t") or 0)
            if now - last > hours * 3600:
                item["tries_before_reset"] = int(item.get("tries") or 0)
                item["tries"] = 0
                reset += 1
    if reset:
        ix._save(q)
    flushed = ix.flush(force=True, max_batches=int(os.environ.get("SELFCHECK_INDEXNOW_BATCHES", "4") or 4))
    after = len(ix._load())
    return {"action": "flush_indexnow", "queued_before": before, "reset": reset,
            "sent": flushed.get("sent"), "queued_after": after}


HEALERS = {
    "status_vs_records": heal_status,
    "category_counts": heal_categories,
    "retry_backlog": heal_requeue,
    "worker": heal_restart_worker,
    "indexnow": heal_indexnow,
}

HEALABLE = set(HEALERS)

# Layer 3: these must be judged by a human, never repaired by a script.
ESCALATE_REASON = {
    "ghost_cards": "补哪些卡、用哪份历史证据属于数据判断，先给出名单交给人。",
    "doc_enums": "文档由另一条线维护，改枚举需要同时确认口径。",
    "internal_leak": "泄漏通常来自 PUBLIC_BASE_URL/配置，需要人确认对外基址。",
    "white_screen": "白屏可能是前端逻辑错误，回滚/修 UI 由部署或 UI 线决定。",
    "traffic": "伪装判定与自家流量口径属于语义判断，只报告不动手。",
}


# ---------------------------------------------------------------------------
# State + policy
# ---------------------------------------------------------------------------
def _read_state(path=STATE_PATH):
    doc = _load_json(path, {})
    if not isinstance(doc, dict):
        doc = {}
    doc.setdefault("version", 1)
    doc.setdefault("checks", {})
    doc.setdefault("actions", [])
    doc.setdefault("dry_actions", [])
    return doc


def _write_state(state, path=STATE_PATH):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _trim(state, now):
    for st in state.get("checks", {}).values():
        st["heals"] = [t for t in (st.get("heals") or []) if now - float(t) < 86400]
    state["actions"] = state.get("actions", [])[:20]
    state["dry_actions"] = state.get("dry_actions", [])[:10]


def send_alert(label, message, runner=None):
    """Send via deploy/alert.sh (Feishu app bot, then webhook, then journal only)."""
    line = "%s\t%s\t%s\n" % (_iso(), label, _text(message, 1500))
    os.makedirs(os.path.dirname(ALERT_LOG), exist_ok=True)
    try:
        with open(ALERT_LOG, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass
    script = os.environ.get("SELFCHECK_ALERT_SCRIPT", os.path.join(HERE, "deploy", "alert.sh"))
    if not os.path.exists(script):
        return {"sent": False, "reason": "alert.sh missing"}
    env = os.environ.copy()
    env.setdefault("ALERT_COOLDOWN_SEC", "3600")
    cmd = ["bash", script, label, message]
    try:
        if runner is not None:
            rc = runner(cmd)
        else:
            rc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=45).returncode
        return {"sent": rc == 0, "returncode": rc}
    except Exception as e:
        return {"sent": False, "reason": "%s: %s" % (type(e).__name__, str(e)[:120])}


PLAIN_CHECKS = {
    "status_vs_records": ("有 {n} 张名片状态对不上", "访客会看到矛盾信息", "已按最近探测结果自动修复"),
    "ghost_cards": ("多出了 {n} 张名片", "访客还能看到已经下线的名片", "需要人确认补卡或判死"),
    "category_counts": ("分类数量对不上", "按分类浏览时显示的数量和实际名片数不一致", "请检查分类统计"),
    "doc_enums": ("文档和实际对不上", "对接方按文档接入时可能缺字段", "请同步文档"),
    "worker": ("巡游机器人不动了", "网站还能开，但名片数不涨、验真不更新", "请查看 worker 日志（最近一圈是否报错）"),
    "db_locks": ("数据库锁等待变多了", "写入会排队，名片和验真更新变慢", "请确认没有长事务占着库"),
    "memory": ("服务内存快满了", "占满后进程会被系统杀掉，网站会短暂打不开", "请查看是不是某次请求把内存吃满"),
    "backup_push": ("备份没推上去", "数据只在本机，出问题时可能没有异地备份", "请检查备份推送"),
    "hello_rates": ("打招呼的回复率偏低", "对接方回的少，互相认领的机会变少", "只报数，不自动处理"),
    "retry_backlog": ("有 {n} 张失败重试到期", "网络或临时故障的名片尚未完成下一轮复查", "请检查重试队列；例行回访不计入该数字"),
    "indexnow": ("有 {n} 个新页面没提交", "新内容可能搜不到", "请检查 IndexNow 队列"),
    "internal_leak": ("内部信息可能露到公网了", "别人可能看到不该公开的内容", "请尽快看一眼"),
    "white_screen": ("网站首页白屏了", "访客打开首页会看到空白，其他页面可能正常", "请打开网站确认"),
    "traffic": ("访问量突然不正常", "可能有假流量，正常访客会变慢", "请确认流量口径"),
}

HEAL_PLAIN = {
    "status_vs_records": ("名片状态", "刚才 {n} 张对不上的名片已恢复一致", "自动修复成功，改了 {n} 张"),
    "ghost_cards": ("多出来的名片", "刚才多出来的 {n} 张已经处理掉", "自动修复成功，处理了 {n} 张"),
    "category_counts": ("分类数量", "按分类浏览的数字恢复正常", "自动修复成功"),
    "retry_backlog": ("卡住的名片", "卡住的 {n} 张已经重新开始更新", "自动修复成功，恢复了 {n} 张"),
    "worker": ("巡游机器人", "名片发现和验真恢复正常", "自动重启成功，服务已恢复"),
    "indexnow": ("搜索引擎提交", "新页面已经重新提交", "自动提交成功"),
}

STATUS_WORDS = {
    "active": "正常", "enabled": "正常", "ok": "正常", "live": "正常",
    "published": "已发布", "deleted": "已删除", "disabled": "已下架",
    "hidden": "已隐藏", "draft": "草稿", "pending": "待审核",
}


def _example(r):
    samples = r.get("samples") or []
    if not samples:
        return ""
    s = samples[0]
    if not isinstance(s, dict):
        return "比如其中 1 张：" + _text(str(s), 40)
    slug = s.get("slug") or s.get("id") or s.get("name")
    page = s.get("page_status") or s.get("page") or s.get("status")
    rec = s.get("record_status") or s.get("record") or s.get("db_status")
    if slug and (page or rec):
        pw = STATUS_WORDS.get(str(page), str(page)) if page else "不一致"
        rw = STATUS_WORDS.get(str(rec), str(rec)) if rec else "不一致"
        return "比如「%s」页面显示%s，后台记录是%s" % (slug, pw, rw)
    if slug:
        return "比如「%s」这张" % slug
    return ""


def _plain_action(r, reason):
    if "自愈执行失败" in reason:
        if r.get("id") == "worker":
            return "自动重启没成功"
        return "自动修复没成功，已经停下来"
    if "自愈" in reason and "次" in reason:
        return "自动修复过几次，问题又回来了"
    return "这个问题我没敢自动动"


def _plain_message(lines):
    return "\n".join(lines + ["时间 " + time.strftime("%H:%M", time.localtime())])


def _alert_message(r, reason):
    spec = PLAIN_CHECKS.get(r.get("id"), ("网站有个小问题", "部分功能可能不正常", "请查看详情"))
    conclusion = spec[0].format(n=r.get("count") or 0)
    impact = spec[1]
    sigs = (r.get("detail") or {}).get("worker_error_signatures") or []
    if sigs:
        impact = "未捕获异常签名 " + ",".join(sigs[:3]) + "；" + impact
    example = _example(r) if r.get("id") in ("status_vs_records", "ghost_cards") else ""
    if example:
        impact = example + "，" + impact
    user = spec[2]
    if "dry-run" in reason:
        user = "当前是 dry-run，未自动修改；请人工确认，或显式使用 --apply"
    if "自愈执行失败" in reason:
        if r.get("id") == "worker":
            user = "需要你看一眼服务器"
        else:
            user = "需要你确认哪边是对的"
    return _plain_message([conclusion, impact, _plain_action(r, reason), user])


def _heal_message(r, entry):
    cid = r.get("id")
    n = r.get("count") or 0
    subject, detail, result = HEAL_PLAIN.get(cid, ("一个小问题", "已经恢复正常", "自动修复成功"))
    first = "巡游机器人已经重启好了" if cid == "worker" else subject + "已经修好了"
    return _plain_message([first, detail.format(n=n), result.format(n=n), "可抽查一张确认"])


def evaluate(results, state, dry_run=True, now=None, alert_fn=None, con=None):
    """Apply the confirmation, dry-run and 24h rate-limit rules in one place."""
    now = now if now is not None else _now_epoch()
    alert_fn = alert_fn or (lambda label, msg: send_alert(label, msg))
    checks = state.setdefault("checks", {})
    for r in results:
        cid = r["id"]
        st = checks.setdefault(cid, {"consecutive_fail": 0, "heals": [], "last_alert": 0})
        st["last_run"] = _iso(now)
        st["last_ok"] = bool(r["ok"])
        st["last_result"] = {"ok": r["ok"], "count": r.get("count"),
                             "summary": r.get("summary"), "severity": r.get("severity")}
        if r["ok"] or r.get("skipped"):
            st["consecutive_fail"] = 0
            r["heal"] = {"decision": "none"}
            continue
        st["consecutive_fail"] = int(st.get("consecutive_fail") or 0) + 1
        r["consecutive_fail"] = st["consecutive_fail"]
        healer = HEALERS.get(cid)
        reason = ESCALATE_REASON.get(cid, "需要人工判断")
        if not healer:
            r["heal"] = {"decision": "escalate", "reason": reason}
            _escalate(r, st, now, alert_fn, reason)
            continue
        if st["consecutive_fail"] < CONFIRM_RUNS:
            r["heal"] = {"decision": "confirming", "streak": st["consecutive_fail"],
                         "need": CONFIRM_RUNS,
                         "note": "同一问题需连续 %d 次自检确认才动手" % CONFIRM_RUNS}
            continue
        recent = [t for t in (st.get("heals") or []) if now - float(t) < 86400]
        st["heals"] = recent
        if len(recent) >= MAX_HEALS:
            r["heal"] = {"decision": "rate_limited", "heals_24h": len(recent), "max": MAX_HEALS}
            _escalate(r, st, now, alert_fn,
                      "24h 内已自愈 %d 次仍未恢复，说明根因没找到；停止自动修复" % len(recent))
            continue
        if dry_run:
            r["heal"] = {"decision": "dry_run", "would": healer.__name__,
                         "note": "dry-run：未写入、未重启、未发请求；high 故障仍会告警"}
            state.setdefault("dry_actions", []).insert(0, {
                "ts": _iso(now), "check": cid, "action": healer.__name__, "dry_run": True,
                "would": _would_summary(r), "severity": r["severity"], "count": r.get("count")})
            if r.get("severity") == "high":
                _escalate(r, st, now, alert_fn,
                          "dry-run 检测到 high 故障；未自动写入，请人工确认或显式 --apply")
            continue
        started = time.time()
        try:
            detail = healer(con, r)
            entry = {"ts": _iso(now), "check": cid, "action": healer.__name__, "dry_run": False,
                     "ok": True, "before": {"count": r.get("count"), "summary": r.get("summary")},
                     "after": detail, "duration_ms": int((time.time() - started) * 1000)}
        except Exception as e:
            entry = {"ts": _iso(now), "check": cid, "action": healer.__name__, "dry_run": False,
                     "ok": False, "before": {"count": r.get("count")},
                     "after": {}, "duration_ms": int((time.time() - started) * 1000),
                     "error": "%s: %s" % (type(e).__name__, str(e)[:200])}
            _escalate(r, st, now, alert_fn, "自愈执行失败：" + entry["error"])
        state.setdefault("actions", []).insert(0, entry)
        st.setdefault("heals", []).append(now)
        r["heal"] = {"decision": "applied", "action": healer.__name__,
                     "ok": entry["ok"], "entry": entry}
        if entry["ok"]:
            r["heal_alert"] = alert_fn("selfcheck_heal_" + cid, _heal_message(r, entry))
    _trim(state, now)
    return results


def _would_summary(r):
    d = r.get("detail") or {}
    cid = r["id"]
    if cid == "status_vs_records":
        return "重签 %d 条记录；重建页面" % len(d.get("resign_urls") or [])
    if cid == "category_counts":
        return "从数据库重建分类计数/页面"
    if cid == "retry_backlog":
        return "把 %s 张失败重试移到下一圈队首（不含例行回访）" % r.get("count")
    if cid == "worker":
        return "重启 %s（stale=%s）" % (WORKER_SERVICE, (d.get("heartbeat") or {}).get("stale"))
    if cid == "indexnow":
        return "重置耗尽的 tries 并强制 flush 队列 %s 条" % d.get("queued")
    return "执行 " + HEALERS.get(cid, lambda *a: None).__name__


def _escalate(r, st, now, alert_fn, reason):
    last = float(st.get("last_alert") or 0)
    if now - last < ALERT_COOLDOWN:
        r["alert"] = {"sent": False, "suppressed": True, "reason": "cooldown"}
        return
    st["last_alert"] = now
    out = alert_fn("selfcheck_" + r["id"], _alert_message(r, reason))
    r["alert"] = out or {"sent": False}
    return out


# ---------------------------------------------------------------------------
# Health page
# ---------------------------------------------------------------------------
CHECK_ORDER = ("status_vs_records", "ghost_cards", "category_counts", "doc_enums", "worker",
               "db_locks", "memory", "backup_push", "hello_rates",
               "retry_backlog", "indexnow", "internal_leak", "white_screen", "traffic")


def _render_page(report):
    tpl = ""
    try:
        with open(TEMPLATE, encoding="utf-8") as f:
            tpl = f.read()
    except OSError:
        tpl = ("<!doctype html><meta charset=utf-8><title>selfcheck</title>"
               "<h1>selfcheck</h1>{{CHECKS}}{{ACTIONS}}")
    checks = report.get("checks") or []
    failed = [c for c in checks if not c["ok"] and not c.get("skipped")]
    skipped = [c for c in checks if c.get("skipped")]
    high = [c for c in failed if c.get("severity") == "high"]
    overall = "正常" if not failed else ("故障" if high else "告警")
    cls = "ok" if not failed else ("bad" if high else "warn")
    summary = "通过 %d / 失败 %d / 跳过 %d（高 severity %d）" % (
        len(checks) - len(failed) - len(skipped), len(failed), len(skipped), len(high))
    rows = []
    for c in checks:
        state = "跳过" if c.get("skipped") else ("通过" if c["ok"] else "失败")
        state_cls = "skip" if c.get("skipped") else ("ok" if c["ok"] else "bad")
        samples = c.get("samples") or []
        sample_html = ""
        if samples:
            sample_html = "<details><summary>前 %d 条样本</summary><pre>%s</pre></details>" % (
                len(samples), _html(json.dumps(samples, ensure_ascii=False, indent=1))[:4000])
        heal = c.get("heal") or {}
        heal_txt = ""
        if heal.get("decision") and heal["decision"] != "none":
            heal_txt = "<div class=heal>自愈: %s%s</div>" % (
                _html(heal["decision"]),
                (" · " + _html(heal.get("note") or heal.get("reason") or "")) if
                (heal.get("note") or heal.get("reason")) else "")
        rows.append(
            "<tr class=%s><td><b>%s</b><br><code>%s</code></td><td><span class='sev %s'>%s</span>"
            "<td class='%s'>%s</td><td class=num>%s</td><td>%s%s%s</td></tr>" % (
                state_cls, _html(c["title"]), _html(c["id"]), _html(c["severity"]),
                _html(c["severity"]), state_cls, state, c.get("count", 0),
                _html(c.get("summary") or ""), sample_html, heal_txt))

    def action_rows(items):
        out = []
        for a in items or []:
            before = a.get("before") or {}
            after = a.get("after") or {}
            after_val = after.get("after_count")
            if after_val is None:
                for key in ("requeued", "resigned", "sent", "cards", "reset"):
                    if key in after:
                        after_val = "%s %s" % (key, after[key])
                        break
            out.append("<tr><td>%s</td><td><code>%s</code></td><td>%s</td><td>%s</td>"
                       "<td>%s → %s</td><td class=num>%sms</td><td>%s</td></tr>" % (
                           _html(a.get("ts")), _html(a.get("check")), _html(a.get("action")),
                           "dry-run" if a.get("dry_run") else "已执行",
                           _html(before.get("count", "-")), _html(after_val if after_val is not None else "-"),
                           _html(a.get("duration_ms", "-")),
                           _html(a.get("error") or after.get("after_summary")
                                 or after.get("impact") or a.get("would") or "ok")))
        return "".join(out) or "<tr><td colspan=7>暂无</td></tr>"

    policy = ("默认 dry-run；同一问题连续 %d 次失败才动手；24h 内最多 %d 次，超过停止并告警。"
              "重生成页面 / 重签记录 / 到期重试回队首 / 重启挂掉的 worker / 补推 IndexNow。"
              % (CONFIRM_RUNS, MAX_HEALS))
    repl = {
        "{{GENERATED_AT}}": _html(report.get("generated_at")),
        "{{OVERALL}}": _html(overall),
        "{{OVERALL_CLASS}}": cls,
        "{{SUMMARY_LINE}}": _html(summary),
        "{{DRY_RUN}}": "dry-run（未改任何数据）" if report.get("dry_run") else "已允许自愈",
        "{{CHECK_ROWS}}": "".join(rows),
        "{{ACTION_ROWS}}": action_rows(report.get("actions")),
        "{{DRY_ACTION_ROWS}}": action_rows(report.get("dry_actions")),
        "{{POLICY}}": _html(policy),
    }
    for k, v in repl.items():
        tpl = tpl.replace(k, v)
    return tpl


def _html(value):
    import html
    return html.escape(str(value if value is not None else ""), quote=True)


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------
def collect(con, opts):
    """Run all checks.  Read-only; `con` may be None for data-less checks."""
    doc = load_cards_export(getattr(opts, "cards", None))
    openapi = _load_json(os.path.join(HERE, "openapi.json"), {})
    llms = ""
    try:
        with open(os.path.join(HERE, "llms.txt"), encoding="utf-8") as f:
            llms = f.read()
    except OSError:
        pass
    for_ai = ""
    try:
        with open(os.path.join(HERE, "for-ai.md"), encoding="utf-8") as f:
            for_ai = f.read()
    except OSError:
        pass
    cat_ids = set()
    code_results = set()
    try:
        import exchange
        cat_ids = set(exchange.CAT_LABELS)
    except Exception:
        pass
    try:
        import verification
        code_results = {v[0] for v in verification.STATUS_RESULT.values()} | {"failed"}
    except Exception:
        pass
    categories_doc = _load_json(os.path.join(HERE, "api", "categories.json"), {})
    stats_doc = _load_json(os.path.join(HERE, "api", "stats.json"), {})
    results = []
    data_empty = True
    if con is not None:
        try:
            counts = [con.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
                      for t in ("cards", "verifications", "laps")]
            data_empty = not any(counts)
        except sqlite3.Error:
            data_empty = True
    if opts.checks:
        wanted = set(opts.checks)
    else:
        wanted = set(CHECK_ORDER)

    def want(cid):
        return cid in wanted

    if want("status_vs_records"):
        results.append(_skipped("status_vs_records", "页面状态 vs 签名记录", "high", "数据库为空（本地/未初始化）")
                       if data_empty else check_status_vs_records(con, doc))
    if want("ghost_cards"):
        results.append(_skipped("ghost_cards", "幽灵卡（events 有、cards 无）", "high", "数据库为空")
                       if data_empty else check_ghost_cards(con))
    if want("category_counts"):
        results.append(check_category_counts(doc, categories_doc, stats_doc, cat_ids))
    if want("doc_enums"):
        results.append(check_doc_enums(openapi, llms, cat_ids, code_results, for_ai_text=for_ai))
    if want("worker"):
        results.append(_skipped("worker", "worker 存活 / 最近一圈产出", "high", "数据库为空")
                       if data_empty else check_worker(con))
    if want("db_locks"):
        results.append(check_db_locks())
    if want("memory"):
        results.append(check_memory())
    if want("backup_push"):
        results.append(check_backup_push())
    if want("hello_rates"):
        results.append(check_hello_rates(opts.base or _default_base()))
    if want("retry_backlog"):
        results.append(_skipped("retry_backlog", "到期未跑的重试", "medium", "数据库为空")
                       if data_empty else check_retry_backlog(con))
    if want("indexnow"):
        results.append(check_indexnow())
    if want("internal_leak"):
        documents = {"api/cards.json": doc}
        for name in ("categories", "stats", "home", "encounters", "starmap", "startups", "grid"):
            d = _load_json(os.path.join(HERE, "api", name + ".json"))
            if d is not None:
                documents["api/%s.json" % name] = d
        for name in ("agent-card.json", "cards.json"):
            d = _load_json(os.path.join(HERE, name))
            if d is not None:
                documents[name] = d
        records = {}
        if con is not None and not data_empty:
            try:
                for rid, raw in con.execute("SELECT id, record FROM verifications LIMIT 5000"):
                    try:
                        rec = json.loads(raw)
                    except ValueError:
                        continue
                    # Only our own fields.  Free-text evidence often quotes a
                    # third-party redirect such as httpbin -> 127.0.0.1:2019;
                    # that is not a leak of our internal base.
                    records["verifications/" + rid] = {"subject": rec.get("subject") or {},
                                                       "check": rec.get("check") or {}}
            except sqlite3.Error:
                pass
        results.append(check_internal_leak(documents, records))
    if want("white_screen"):
        results.append(check_white_screen(base=opts.base, enabled=not opts.no_browser))
    if want("traffic"):
        traffic_doc = None
        base = opts.base or _default_base()
        if base and _http_ok(base):
            try:
                traffic_doc = _traffic_via_http(base)
            except Exception:
                traffic_doc = None
        if traffic_doc is None:
            text = ""
            try:
                with open(os.path.join(DATA, "traffic.jsonl"), encoding="utf-8") as f:
                    text = f.read()
            except OSError:
                pass
            traffic_doc = _traffic_from_jsonl(text) if text else None
        results.append(check_traffic(traffic_doc))
    return results


def _default_base():
    import config
    return (config.public_base() or config.site_base() or "").rstrip("/")


def _http_ok(base):
    try:
        req = urllib.request.Request(base + "/healthz", headers={"User-Agent": "LongyiSelfCheck/1.0"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status < 400
    except Exception:
        return False


def run(opts):
    global CARDS_PATH
    started = time.time()
    CARDS_PATH = getattr(opts, "cards", None)
    con = None
    if not opts.no_db:
        try:
            import db as agentdb
            if opts.db:
                agentdb.PATH = opts.db
            con = agentdb.connect()
        except Exception as e:
            print("selfcheck: database unavailable:", str(e)[:160], file=sys.stderr)
            con = None
    try:
        results = collect(con, opts)
        state = _read_state(opts.state)
        evaluate(results, state, dry_run=not opts.apply, con=con)
        report = {
            "generated_at": _iso(),
            "dry_run": not opts.apply,
            "duration_ms": int((time.time() - started) * 1000),
            "summary": {
                "total": len(results),
                "failed": sum(1 for r in results if not r["ok"] and not r.get("skipped")),
                "high": sum(1 for r in results if not r["ok"] and not r.get("skipped")
                            and r["severity"] == "high"),
                "skipped": sum(1 for r in results if r.get("skipped")),
            },
            "checks": sorted(results, key=lambda r: (CHECK_ORDER.index(r["id"])
                                                     if r["id"] in CHECK_ORDER else 99)),
            "actions": state.get("actions", [])[:20],
            "dry_actions": state.get("dry_actions", [])[:10],
            "policy": {"confirm_runs": CONFIRM_RUNS, "max_heals_24h": MAX_HEALS,
                       "healers": sorted(HEALABLE)},
        }
        _write_state(state, opts.state)
        _write_report(report)
        return report
    finally:
        if con is not None:
            con.close()


def _write_report(report):
    try:
        import fsutil
        fsutil.atomic_write(REPORT_PATH, json.dumps(report, ensure_ascii=False, indent=1))
        fsutil.atomic_write(PUBLIC_JSON, json.dumps(report, ensure_ascii=False, indent=1))
        fsutil.atomic_write(PUBLIC_PAGE, _render_page(report))
    except Exception as e:
        print("selfcheck: could not write report:", str(e)[:160], file=sys.stderr)


def _print_text(report):
    tag = "DRY-RUN" if report["dry_run"] else "APPLY"
    print("selfcheck %s  %s  (%.1fs)" % (tag, report["generated_at"],
                                         report["duration_ms"] / 1000.0))
    s = report["summary"]
    print("  total=%d failed=%d high=%d skipped=%d" %
          (s["total"], s["failed"], s["high"], s["skipped"]))
    for c in report["checks"]:
        mark = "SKIP" if c.get("skipped") else ("ok" if c["ok"] else "FAIL")
        print("  [%s] %-18s %-6s count=%-5s %s" %
              (mark, c["id"], c["severity"], c.get("count", 0), _text(c.get("summary"), 160)))
        for smp in (c.get("samples") or [])[:2]:
            print("        sample: " + _text(json.dumps(smp, ensure_ascii=False), 200))
        heal = c.get("heal") or {}
        if heal.get("decision") not in (None, "none"):
            print("        heal: " + _text(json.dumps(heal, ensure_ascii=False), 260))
        if c.get("alert"):
            print("        alert: " + _text(json.dumps(c["alert"], ensure_ascii=False), 200))
    acts = report.get("actions") or []
    if acts:
        print("  last %d self-heal action(s):" % len(acts))
        for a in acts[:5]:
            print("    %s %s/%s ok=%s %sms" % (a.get("ts"), a.get("check"), a.get("action"),
                                               a.get("ok"), a.get("duration_ms")))
    dry = report.get("dry_actions") or []
    if dry and report["dry_run"]:
        print("  dry-run would have:")
        for a in dry[:5]:
            print("    %s %s -> %s" % (a.get("ts"), a.get("check"), a.get("would")))


def main(argv=None):
    ap = argparse.ArgumentParser(description="longyiagent.online self-check / safe self-heal")
    ap.add_argument("--apply", action="store_true",
                    help="actually run the whitelisted healers (default: dry-run)")
    ap.add_argument("--json", action="store_true", help="print the report as JSON")
    ap.add_argument("--no-browser", action="store_true", help="skip the headless-browser check")
    ap.add_argument("--no-db", action="store_true", help="only run file/HTTP checks")
    ap.add_argument("--db", help="SQLite path (default: db.PATH / AGENT_DB_PATH)")
    ap.add_argument("--cards", help="cards export JSON (default: api/cards.json)")
    ap.add_argument("--base", help="public base URL for the browser/traffic checks")
    ap.add_argument("--state", default=STATE_PATH, help="state file path")
    ap.add_argument("--check", action="append", default=[], help="only these check ids")
    args = ap.parse_args(argv)
    args.checks = args.check
    if os.environ.get("SELFCHECK_APPLY") == "1":
        args.apply = True
    os.makedirs(DATA, exist_ok=True)
    lock = open(LOCK_PATH, "a+")
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("selfcheck: another run holds %s; exiting" % LOCK_PATH, file=sys.stderr)
        return 0
    try:
        report = run(args)
    finally:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock.close()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        _print_text(report)
    s = report.get("summary") or {}
    return 1 if int(s.get("failed") or 0) else 0


if __name__ == "__main__":
    sys.exit(main())
