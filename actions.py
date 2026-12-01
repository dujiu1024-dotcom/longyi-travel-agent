"""Action list: the human to-do derived from intel, with follow-up and result write-back.

Intel says who is worth contacting and what to say; an action pins that to a
person, tracks whether it is open/doing/done, and stores the outcome so the next
round can see whether the contact actually moved.
"""
import json, time, uuid

import intel, verification

STATUSES = ("open", "doing", "done", "dropped")


def _ensure(con):
    con.execute("CREATE TABLE IF NOT EXISTS actions("
                "id TEXT PRIMARY KEY, created TEXT NOT NULL, updated TEXT NOT NULL, "
                "kind TEXT, title TEXT, body TEXT, target_url TEXT, target_name TEXT, "
                "priority TEXT, status TEXT DEFAULT 'open', result TEXT, due TEXT, "
                "source TEXT, meta TEXT)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_actions_status ON actions(status, updated DESC)")


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _row(r):
    keys = ("id", "created", "updated", "kind", "title", "body", "target_url",
            "target_name", "priority", "status", "result", "due", "source", "meta")
    d = dict(zip(keys, r))
    try:
        d["meta"] = json.loads(d["meta"]) if d["meta"] else None
    except Exception:
        pass
    return d


def create(con, title, body="", target_url="", target_name="", kind="contact",
           priority="P2", source="manual", due="", meta=None):
    if not title:
        return None
    _ensure(con)
    now = _now()
    aid = "act_" + time.strftime("%Y%m%d%H%M%S", time.gmtime()) + "_" + uuid.uuid4().hex[:6]
    con.execute("INSERT INTO actions(id, created, updated, kind, title, body, target_url, target_name, "
                "priority, status, result, due, source, meta) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (aid, now, now, kind, title[:200], body[:4000], target_url[:500], (target_name or "")[:200],
                 priority, "open", "", due, source, json.dumps(meta, ensure_ascii=False) if meta else None))
    con.commit()
    return get(con, aid)


def get(con, aid):
    _ensure(con)
    r = con.execute("SELECT id, created, updated, kind, title, body, target_url, target_name, priority, "
                    "status, result, due, source, meta FROM actions WHERE id=?", (aid,)).fetchone()
    return _row(r) if r else None


def update(con, aid, status=None, result=None):
    if not aid:
        return None, "id is required"
    if status is not None and status not in STATUSES:
        return None, "status must be one of " + ", ".join(STATUSES)
    _ensure(con)
    cur = get(con, aid)
    if not cur:
        return None, "action not found"
    sets, vals = ["updated=?"], [_now()]
    if status:
        sets.append("status=?")
        vals.append(status)
    if result is not None:
        sets.append("result=?")
        vals.append(str(result)[:2000])
    vals.append(aid)
    con.execute("UPDATE actions SET " + ", ".join(sets) + " WHERE id=?", vals)
    con.commit()
    return get(con, aid), ""


def seed(con, limit=10):
    """Turn the top intel candidates into contact actions (dedupe by target + kind)."""
    _ensure(con)
    doc = intel.build(con, limit=limit)
    created, skipped = 0, 0
    for c in doc.get("candidates") or []:
        url = c.get("url") or ""
        if not url:
            continue
        have = con.execute("SELECT 1 FROM actions WHERE kind='contact' AND target_url=?", (url,)).fetchone()
        if have:
            skipped += 1
            continue
        body = (c.get("say") or {}).get("zh", "") + "\n\n条件：" + (c.get("terms") or {}).get("zh", "")
        create(con, title="联系 " + (c.get("name") or c.get("host") or "an agent"),
               body=body, target_url=url, target_name=c.get("name") or c.get("host") or "",
               priority="P1" if c.get("reason_class") in ("warm", "unblock") else "P2",
               source="intel", meta={"candidate": c.get("id"), "score": c.get("score"),
                                     "reason_class": c.get("reason_class")})
        created += 1
    return {"created": created, "skipped": skipped}


def listing(con, status=None, page=1, per=20):
    _ensure(con)
    where, args = "", []
    if status in STATUSES:
        where, args = " WHERE status=?", [status]
    total = con.execute("SELECT COUNT(*) FROM actions" + where, args).fetchone()[0]
    pages = max(1, (total + per - 1) // per)
    page = max(1, min(page, pages))
    rows = con.execute("SELECT id, created, updated, kind, title, body, target_url, target_name, priority, "
                       "status, result, due, source, meta FROM actions" + where +
                       " ORDER BY CASE priority WHEN 'P0' THEN 0 WHEN 'P1' THEN 1 ELSE 2 END, "
                       "updated DESC LIMIT ? OFFSET ?", args + [per, (page - 1) * per]).fetchall()
    counts = dict(con.execute("SELECT status, COUNT(*) FROM actions GROUP BY status").fetchall())
    return {"updated": verification.now_iso(), "total": total, "page": page, "per": per, "pages": pages,
            "counts": {s: counts.get(s, 0) for s in STATUSES}, "items": [_row(r) for r in rows]}
