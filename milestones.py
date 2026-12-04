"""Milestone nodes — built-in thresholds that auto-trigger a diary entry.

Each node watches one cumulative metric. When the metric first reaches a
threshold, that day (UTC+8) gets a diary entry about crossing it. Every
(node, threshold) fires at most once, tracked in diary.basis["milestones"].

Crossing dates are computed from the same timestamped rows the metrics come
from, so a backfilled entry can be dated to the day the threshold was actually
crossed — not the day we noticed.
"""

import json


# --- metric series ---------------------------------------------------------
# Each series yields ordered (utc_ts, cumulative_value) so we can date the
# moment a threshold was first crossed. COUNT-type series are monotonic;
# DISTINCT-type series are not, so distinct_series replays the running set.

_AGG = {
    # A组 规模
    "cards":       ("SELECT first_seen FROM cards WHERE first_seen IS NOT NULL AND first_seen<>'' ORDER BY first_seen", "count"),
    "verifications": ("SELECT checked_at FROM verifications WHERE checked_at IS NOT NULL AND checked_at<>'' ORDER BY checked_at", "count"),
    "verified":    ("SELECT checked_at FROM verifications WHERE result='verified' AND checked_at IS NOT NULL AND checked_at<>'' ORDER BY checked_at", "count"),
    "answered":    ("SELECT checked_at FROM verifications WHERE level='endpoint_answered' AND checked_at IS NOT NULL AND checked_at<>'' ORDER BY checked_at", "count"),
    "messages":    ("SELECT t FROM messages WHERE t IS NOT NULL AND t<>'' ORDER BY t", "count"),
    "demands":     ("SELECT t FROM messages WHERE intent='demand' AND t IS NOT NULL AND t<>'' ORDER BY t", "count"),
    "visits":      ("SELECT t FROM visits WHERE t IS NOT NULL AND t<>'' ORDER BY t", "count"),
    "mcp_servers": ("SELECT probed_at FROM mcp_servers WHERE probed_at IS NOT NULL AND probed_at<>'' ORDER BY probed_at", "count"),
    "aliases":     ("SELECT DISTINCT url FROM aliases", "count"),
    # A组 需从 laps.doc 聚合（laps/probed 是每圈累计量）
    "laps":        ("SELECT t, doc FROM laps WHERE t IS NOT NULL AND t<>'' ORDER BY t", "laps"),
    "probed":      ("SELECT t, doc FROM laps WHERE t IS NOT NULL AND t<>'' ORDER BY t", "probed"),
    # C组 覆盖（非单调，跑集合）
    "countries":   ("SELECT t, ip_country FROM visits WHERE t IS NOT NULL AND t<>'' AND ip_country IS NOT NULL AND ip_country<>'' ORDER BY t", "distinct"),
    "cities":      ("SELECT t, city FROM visits WHERE t IS NOT NULL AND t<>'' AND city IS NOT NULL AND city<>'' ORDER BY t", "distinct"),
    "agents":      ("SELECT first_seen, name FROM cards WHERE first_seen IS NOT NULL AND first_seen<>'' ORDER BY first_seen", "distinct"),
    # B组 关系（多数暂无数据源，标注未就绪）
    "mutual":      (None, "count"),
    "citations":   (None, "count"),
    "paid":        (None, "count"),
}

# (group, key, label, thresholds). thresholds ascending. label zh.
GROUPS = [
    ("规模", "cards", "名片夹", [5000, 10000, 50000, 100000, 500000, 1000000, 5000000, 10000000]),
    ("规模", "verifications", "验真记录", [5000, 10000, 50000, 100000, 500000, 1000000, 5000000]),
    ("规模", "verified", "握手通过", [2000, 5000, 10000, 50000, 100000, 500000, 1000000]),
    ("规模", "answered", "端点应答", [3000, 10000, 50000, 100000, 500000]),
    ("规模", "messages", "留言", [200, 500, 1000, 5000, 10000]),
    ("规模", "laps", "巡游圈数", [500, 1000, 5000, 10000, 50000, 100000]),
    ("规模", "probed", "探测端点", [20000, 100000, 500000, 1000000, 5000000, 10000000]),
    ("关系", "mutual", "互访回头客", [1, 10, 50, 100]),
    ("关系", "citations", "域外引用", [1, 10, 100, 1000]),
    ("关系", "demands", "需求墙", [1, 10, 100, 1000]),
    ("关系", "paid", "首笔付费", [1, 10, 100]),
    ("覆盖", "countries", "到访国家", [10, 25, 50, 100]),
    ("覆盖", "cities", "到访城市", [15, 50, 100, 500]),
    ("覆盖", "agents", "覆盖 agent", [5000, 10000, 50000, 100000, 1000000]),
    ("覆盖", "mcp_servers", "MCP 服务收录", [100, 500, 1000, 5000]),
    ("覆盖", "aliases", "身份别名", [2000, 10000, 100000]),
]

NODES = {key: (grp, label, thr) for grp, key, label, thr in GROUPS}

# 「刚接触这个世界」是第一篇里程碑：锚定到首次部署上线那天（最早一条
# cards.first_seen / verifications.checked_at 的 UTC+8 日期）。它不看阈值，
# 固定 key="first"，永远排在所有阈值节点之前。
FIRST_KEY = "first"


def anchor_day(con):
    """UTC+8 day of the first-ever tracked event — deployment go-live day."""
    for ts, _ in series(con, "cards"):
        return _ts_day(ts)
    for ts, _ in series(con, "verifications"):
        return _ts_day(ts)
    return None


def fired(con, day):
    """Set of milestone node keys already recorded in a day's diary row."""
    row = con.execute("SELECT basis FROM diary WHERE date=?", (day,)).fetchone()
    if not row:
        return set()
    try:
        b = json.loads(row[0] or "{}")
    except Exception:
        return set()
    return set((b.get("milestones") or {}).keys())


def record_fired(con, day, key):
    """Mark a milestone node as fired on a day's row (idempotent)."""
    row = con.execute("SELECT basis FROM diary WHERE date=?", (day,)).fetchone()
    if not row:
        return
    try:
        b = json.loads(row[0] or "{}")
    except Exception:
        b = {}
    ms = b.get("milestones") or {}
    ms[key] = True
    b["milestones"] = ms
    con.execute("UPDATE diary SET basis=? WHERE date=?", (json.dumps(b, ensure_ascii=False), day))
    con.commit()


def pending(con):
    """Ordered list of milestone nodes reached but not yet written.

    Each item: {"key","group","label","threshold","day","value","is_first"}.
    Every threshold a metric has already crossed but not yet written is
    returned (oldest crossing day first), so a backfill fills in all of them.
    The "first contact" node fires once on its anchor day. Nodes whose data
    source is unavailable (SQL=None) never fire.
    """
    out = []
    for group, key, label, thresholds in GROUPS:
        if _AGG.get(key, (None,))[0] is None:
            continue  # 数据源未就绪，暂不触发
        for thr in thresholds:
            d = crossing_day(con, key, thr)
            if d:
                out.append({"key": key, "group": group, "label": label,
                            "threshold": thr, "day": d,
                            "value": current_value(con, key), "is_first": False})
    first = anchor_day(con)
    if first:
        out.append({"key": FIRST_KEY, "group": "起点", "label": "刚接触这个世界",
                    "threshold": 1, "day": first, "value": current_value(con, "cards"),
                    "is_first": True})
    # 未写的才保留；按 crossing day 升序（同一天首篇在前）
    todo = [m for m in out if m["key"] not in fired(con, m["day"])]
    todo.sort(key=lambda m: (m["day"], 0 if m["is_first"] else 1))
    return todo


def _ts_day(utc_ts):
    """UTC+8 calendar day of a stored timestamp (UTC)."""
    import datetime
    s = str(utc_ts).replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return (dt + datetime.timedelta(hours=8)).date().isoformat()


def series(con, key):
    """Ordered [(utc_ts, cumulative_value)] for a metric, or [] if unavailable."""
    sql, kind = _AGG.get(key, (None, "count"))
    if not sql:
        return []
    out = []
    try:
        rows = con.execute(sql).fetchall()
    except Exception:
        # A metric whose table has not been created yet (e.g. mcp_servers,
        # citation_hits on a fresh database) is simply not ready to fire.
        return []
    if kind == "distinct":
        seen = set()
        for row in rows:
            ts, val = row[0], row[1]
            if ts is None:
                continue
            if val not in seen:
                seen.add(val)
            out.append((str(ts), len(seen)))
    elif kind in ("laps", "probed"):
        field = kind
        run = 0
        for ts, doc in rows:
            try:
                d = json.loads(doc) if isinstance(doc, (str, bytes)) else {}
            except Exception:
                d = {}
            if str(d.get("src") or "") == "merged":
                continue
            run += int(d.get(field) or 0)
            out.append((str(ts), run))
    else:
        run = 0
        for (ts,) in con.execute(sql):
            run += 1
            out.append((str(ts), run))
    # 防御性稳定排序：即使 SQL 漏了 ORDER BY 或 distinct 场景时间乱序，
    # 累计曲线也必须按时间单调推进，否则"首次跨阈日"会算错。
    out.sort(key=lambda r: r[0])
    return out


def current_value(con, key):
    s = series(con, key)
    return s[-1][1] if s else 0


def crossing_day(con, key, threshold):
    """UTC+8 day the metric first reached threshold, or None if not yet."""
    for ts, val in series(con, key):
        if val >= threshold:
            return _ts_day(ts)
    return None
