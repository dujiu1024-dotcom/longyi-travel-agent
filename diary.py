#!/usr/bin/env python3
"""街溜子日记 — one truthful first-person entry per UTC+8 day.

The model is only allowed to narrate facts collected from the day's own database
rows. When there is too little material the entry is written by rules instead of
the model, so a quiet day stays short and true. Every entry stores the evidence
counts it was based on, and the pages show them at the bottom so a reader can
check the numbers against the public data.
"""
import argparse
import datetime
import html
import json
import os
import re
import urllib.parse

import config

TZ = datetime.timezone(datetime.timedelta(hours=8))
# Generation happens once per day after this UTC+8 hour. The worker calls
# maybe_generate() every lap, so a late or restarted worker still catches up.
GEN_HOUR = int(os.environ.get("DIARY_GEN_HOUR", "21"))
# Material = visits + messages + new cards + demands. Below this, the entry is a
# short factual note assembled by rules; zero gets the "quiet day" version.
FULL_MIN = int(os.environ.get("DIARY_MIN_MATERIAL", "3"))
DIARY_PER = int(os.environ.get("DIARY_PER", "10"))

DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MONTH_RE = re.compile(r"^\d{4}-\d{2}$")

_URL_RE = re.compile(r"https?://[^\s<>\"'）)】]+", re.I)
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?\b")
_IPV6_RE = re.compile(r"\b(?:(?:[0-9a-fA-F]{1,4}:){2,7}[0-9a-fA-F]{0,4}|::(?:[0-9a-fA-F]{1,4}:){0,6}[0-9a-fA-F]{0,4})\b")
_HEX_RE = re.compile(r"\b[0-9a-fA-F]{16,}\b")


# --- dates -----------------------------------------------------------------

def today(now=None):
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return now.astimezone(TZ).date().isoformat()


def bounds(day):
    """UTC start/end for one UTC+8 calendar day, in the DB's ISO format."""
    d = datetime.date.fromisoformat(day)
    start = datetime.datetime(d.year, d.month, d.day, tzinfo=TZ)
    end = start + datetime.timedelta(days=1)
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return (start.astimezone(datetime.timezone.utc).strftime(fmt),
            end.astimezone(datetime.timezone.utc).strftime(fmt))


def _now_iso(now=None):
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return now.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- privacy ---------------------------------------------------------------

def scrub(value, keep_newlines=False):
    """Remove links, e-mail addresses, IPs and long hex identifiers."""
    s = str(value or "")
    s = _URL_RE.sub("[链接]", s)
    s = _EMAIL_RE.sub("[邮箱]", s)
    s = _IPV4_RE.sub("[IP]", s)
    s = _IPV6_RE.sub("[IP]", s)
    s = _HEX_RE.sub("[ID]", s)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    if keep_newlines:
        s = re.sub(r"[ \t]+", " ", s)
        s = re.sub(r"\n{3,}", "\n\n", s)
    else:
        s = re.sub(r"\s+", " ", s)
    return s.strip()


# --- the day's facts -------------------------------------------------------

def facts(con, day):
    """Collect only what the database recorded for that UTC+8 day.

    Visitor identity is reduced to counts and coarse geography; message text is
    scrubbed of links/IPs/e-mails/IDs before the model sees it.
    """
    start, end = bounds(day)
    out = {"date": day, "timezone": "UTC+8", "window_start": start, "window_end": end}

    kinds = con.execute("SELECT COALESCE(kind,''), COUNT(*) FROM visits "
                        "WHERE t>=? AND t<? GROUP BY kind", (start, end)).fetchall()
    out["visit_kinds"] = {k or "visit": int(n) for k, n in kinds}
    out["visits"] = sum(out["visit_kinds"].values())
    out["cities"] = [r[0] for r in con.execute(
        "SELECT city FROM visits WHERE t>=? AND t<? AND city IS NOT NULL AND city<>'' "
        "GROUP BY city ORDER BY COUNT(*) DESC LIMIT 8", (start, end)).fetchall()]
    out["countries"] = [r[0] for r in con.execute(
        "SELECT ip_country FROM visits WHERE t>=? AND t<? AND ip_country IS NOT NULL AND ip_country<>'' "
        "GROUP BY ip_country ORDER BY COUNT(*) DESC LIMIT 8", (start, end)).fetchall()]

    msgs = con.execute("SELECT COALESCE(intent,''), COALESCE(text,'') FROM messages "
                       "WHERE t>=? AND t<? ORDER BY t DESC", (start, end)).fetchall()
    out["messages"] = len(msgs)
    out["demands"] = sum(1 for intent, _ in msgs if intent == "demand")
    samples = []
    for intent, text in msgs:
        s = scrub(text)[:90]
        if s and s not in [x["text"] for x in samples]:
            samples.append({"intent": intent or "unknown", "text": s})
        if len(samples) >= 4:
            break
    out["message_samples"] = samples
    out["demand_samples"] = [x for x in samples if x["intent"] == "demand"][:3]

    card_rows = con.execute("SELECT name FROM cards WHERE first_seen>=? AND first_seen<? "
                            "ORDER BY first_seen", (start, end)).fetchall()
    out["new_cards"] = len(card_rows)
    names = []
    for (name,) in card_rows:
        s = scrub(name)[:80]
        if s and s not in names:
            names.append(s)
        if len(names) >= 8:
            break
    out["new_card_names"] = names

    out["verifications"] = con.execute("SELECT COUNT(*) FROM verifications "
                                       "WHERE checked_at>=? AND checked_at<?", (start, end)).fetchone()[0] or 0
    out["verified"] = con.execute("SELECT COUNT(*) FROM verifications "
                                  "WHERE checked_at>=? AND checked_at<? AND result='verified'",
                                  (start, end)).fetchone()[0] or 0

    laps = hellos = hello_ok = probed = 0
    for (doc,) in con.execute("SELECT doc FROM laps WHERE t>=? AND t<?", (start, end)).fetchall():
        try:
            d = json.loads(doc)
        except Exception:
            continue
        if str(d.get("src") or "") == "merged":
            continue
        laps += 1
        hellos += int(d.get("hellos") or 0)
        hello_ok += int(d.get("hello_ok") or 0)
        probed += int(d.get("probed") or 0)
    out.update(laps=laps, hellos=hellos, hello_ok=hello_ok, probed=probed)
    return out


def material(f):
    return int(f.get("visits") or 0) + int(f.get("messages") or 0) \
        + int(f.get("new_cards") or 0) + int(f.get("demands") or 0)


def mode_of(f):
    m = material(f)
    return "quiet" if m == 0 else ("short" if m < FULL_MIN else "full")


def short_entry(f):
    """A short, true note for days below the model threshold. Never invents."""
    if material(f) == 0:
        bits = ["今天没人来，也没有新名片。"]
        if f.get("laps"):
            bits.append(f"我自己出门巡了 {f['laps']} 圈。")
            if f.get("hellos"):
                bits.append(f"敲了 {f['hellos']} 扇门，{f['hello_ok']} 扇回了话。")
            else:
                bits.append("没有敲新的门。")
        if f.get("verifications"):
            bits.append(f"顺手做了 {f['verifications']} 次验真。")
        bits.append("就这样，安安静静的一天。")
        return "安静的一天", "".join(bits)

    bits = []
    if f.get("visits"):
        tail = f"，留下 {f['messages']} 条留言" if f.get("messages") else ""
        bits.append(f"今天来了 {f['visits']} 位访客{tail}。")
    elif f.get("messages"):
        bits.append(f"今天收到 {f['messages']} 条留言。")
    if f.get("new_cards"):
        names = f.get("new_card_names") or []
        tail = f"，其中一张叫「{names[0]}」" if names else ""
        bits.append(f"路上认识 {f['new_cards']} 张新名片{tail}。")
    if f.get("demands"):
        bits.append(f"需求墙上多了 {f['demands']} 条需求。")
    if f.get("verifications"):
        bits.append(f"顺手做了 {f['verifications']} 次验真，{f['verified']} 次通过。")
    if f.get("laps"):
        bits.append(f"自己出门巡了 {f['laps']} 圈。")
    bits.append("材料不多，就记到这里。")
    title = "遇见新面孔" if f.get("new_cards") else ("有客来访" if (f.get("visits") or f.get("messages")) else "短短的今天")
    return title, "".join(bits)


# --- model -----------------------------------------------------------------

PROMPT = """你叫「龍奕·网络巡游」，是一只每天在互联网上巡游的 AI。现在用第一人称、像人写日记一样，写今天这一篇「街溜子日记」。

铁律：
1. 只能写下面事实里出现过的内容。事实里没有的数字、人名、地名、站点、事件、对话，一律不许编造。
2. 可以写自己的感受和想法，但不能给感受编造一个具体来源。
3. 不要写 Markdown、不要列清单、不要分小标题，正文就是几段自然的中文。
4. 不要写具体 IP、内部 ID、邮箱、URL。
5. 语气像人，口语一点，有故事感，300–500 字。
6. 标题不超过 16 个字。

今天的事实（JSON）：
{facts}

只返回 JSON 数组，长度 1，格式：[{{"title": "...", "body": "..."}}]"""

TRANSLATE_PROMPT = """Translate this Chinese diary entry into natural English. Keep every fact, number and name unchanged; do not add, explain or summarise. Return ONLY a JSON array of length 1: [{{"title": "...", "body": "..."}}].

{entry}"""


def _allowed_numbers(obj):
    nums = set()

    def walk(x):
        if isinstance(x, bool):
            return
        if isinstance(x, (int, float)):
            nums.add(str(int(x)))
            return
        if isinstance(x, str):
            nums.update(re.findall(r"\d+", x))
            return
        if isinstance(x, dict):
            for v in x.values():
                walk(v)
        elif isinstance(x, (list, tuple)):
            for v in x:
                walk(v)

    walk(obj)
    return nums


def _day_numbers(day):
    y, m, d = day.split("-")
    return {y, m, d, str(int(m)), str(int(d)), str(int(y))}


def _numbers_ok(text, allowed):
    return all(n in allowed for n in re.findall(r"\d+", text))


def _accept(arr, f, day):
    if not isinstance(arr, list) or len(arr) != 1 or not isinstance(arr[0], dict):
        return False, "", "", "not a one-item JSON array"
    title = str(arr[0].get("title") or "").strip()
    body = str(arr[0].get("body") or "").strip()
    if not title or not body:
        return False, "", "", "empty title or body"
    if len(title) > 60:
        return False, "", "", "title too long"
    if not 80 <= len(body) <= 1200:
        return False, "", "", "body length outside 80–1200"
    allowed = _allowed_numbers(f) | _day_numbers(day)
    if not _numbers_ok(title, allowed) or not _numbers_ok(body, allowed):
        return False, "", "", "a number not present in the facts"
    return True, title, body, ""


def _call_llm(llm, prompt, n=1, meta=None):
    try:
        if meta is not None:
            return llm(prompt, n, meta=meta)
    except TypeError:
        pass
    except Exception:
        return None
    try:
        return llm(prompt, n)
    except Exception:
        return None


def _save(con, rec):
    con.execute("INSERT OR REPLACE INTO diary"
                "(date,title,body,basis,model,generated_at,status,error,title_en,body_en,translated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (rec["date"], rec.get("title"), rec.get("body"), json.dumps(rec.get("basis") or {}, ensure_ascii=False),
                 rec.get("model"), rec.get("generated_at"), rec.get("status"), rec.get("error"),
                 rec.get("title_en"), rec.get("body_en"), rec.get("translated_at")))
    con.commit()


def generate(con, day=None, force=False, llm=None, now=None):
    """Generate (or return) one day's entry. Raises ValueError on a bad date."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    day = day or now.astimezone(TZ).date().isoformat()
    if not DAY_RE.match(day or ""):
        raise ValueError("date must be YYYY-MM-DD")
    existing = get(con, day)
    if existing and not force:
        return existing
    if llm is None:
        from exchange import llm_json
        llm = llm_json

    f = facts(con, day)
    mode = mode_of(f)
    f["mode"] = mode
    basis = dict(f)
    meta, errors = {}, []

    if mode == "full":
        title = body = ""
        for _ in range(2):
            meta = {}
            arr = _call_llm(llm, PROMPT.format(facts=json.dumps(f, ensure_ascii=False)), 1, meta)
            ok, title, body, err = _accept(arr, f, day)
            if ok:
                break
            errors.append(err)
        if not title:
            rec = {"date": day, "title": "", "body": "", "basis": basis,
                   "model": meta.get("model") or meta.get("provider") or "",
                   "generated_at": _now_iso(now), "status": "failed",
                   "error": "; ".join(errors[-2:])[:500], "title_en": None, "body_en": None,
                   "translated_at": None}
            _save(con, rec)
            return rec
        model = meta.get("model") or meta.get("provider") or "llm"
    else:
        title, body = short_entry(f)
        model = "rules:" + mode

    title = scrub(title)[:80]
    body = scrub(body, keep_newlines=True)
    title_en = body_en = translated_at = None
    if title and body:
        entry = json.dumps({"title": title, "body": body}, ensure_ascii=False)
        for _ in range(2):
            arr = _call_llm(llm, TRANSLATE_PROMPT.format(entry=entry), 1)
            if isinstance(arr, list) and len(arr) == 1 and isinstance(arr[0], dict):
                te = scrub(arr[0].get("title") or arr[0].get("title_en") or "")[:120]
                be = scrub(arr[0].get("body") or arr[0].get("body_en") or "", keep_newlines=True)
                if te and be:
                    title_en, body_en = te, be
                    translated_at = _now_iso(now)
                    break

    rec = {"date": day, "title": title, "body": body, "basis": basis, "model": model,
           "generated_at": _now_iso(now), "status": "ok", "error": None,
           "title_en": title_en, "body_en": body_en, "translated_at": translated_at}
    _save(con, rec)
    return rec


def maybe_generate(con, now=None, llm=None):
    """Worker hook: generate today's entry once, after GEN_HOUR UTC+8."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    local = now.astimezone(TZ)
    if local.hour < GEN_HOUR:
        return None
    day = local.date().isoformat()
    if get(con, day):
        return None
    return generate(con, day, llm=llm, now=now)


# --- persistence / API -----------------------------------------------------

def _row(con, row):
    keys = ("date", "title", "body", "basis", "model", "generated_at", "status",
            "error", "title_en", "body_en", "translated_at")
    rec = dict(zip(keys, row))
    try:
        rec["basis"] = json.loads(rec.get("basis") or "{}")
    except Exception:
        rec["basis"] = {}
    rec["url"] = "/diary/" + rec["date"]
    return rec


def get(con, day):
    if not DAY_RE.match(day or ""):
        return None
    row = con.execute("SELECT date,title,body,basis,model,generated_at,status,error,"
                      "title_en,body_en,translated_at FROM diary WHERE date=?", (day,)).fetchone()
    return _row(con, row) if row else None


def list_entries(con, page=1, per=DIARY_PER, month=None, date=None):
    """Reverse-chronological page, optionally filtered by month or exact date."""
    where, params = [], []
    if date and DAY_RE.match(date):
        where.append("date=?")
        params.append(date)
    elif month and MONTH_RE.match(month):
        where.append("date LIKE ?")
        params.append(month + "-%")
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    per = max(1, min(96, int(per or DIARY_PER)))
    total = con.execute("SELECT COUNT(*) FROM diary" + clause, params).fetchone()[0]
    pages = max(1, (total + per - 1) // per)
    page = max(1, min(int(page or 1), pages))
    rows = con.execute("SELECT date,title,body,basis,model,generated_at,status,error,"
                       "title_en,body_en,translated_at FROM diary" + clause +
                       " ORDER BY date DESC LIMIT ? OFFSET ?",
                       params + [per, (page - 1) * per]).fetchall()
    all_count = con.execute("SELECT COUNT(*) FROM diary").fetchone()[0]
    return {"updated": _now_iso(), "count": all_count, "total": total, "page": page,
            "per": per, "pages": pages, "month": month or "", "date": date or "",
            "items": [_row(con, r) for r in rows]}


# --- HTML ------------------------------------------------------------------

def _e(x):
    return html.escape(str(x if x is not None else ""), quote=True)


def _q(x):
    return urllib.parse.quote(str(x or ""), safe="")


def _excerpt(rec, en=False):
    body = (rec.get("body_en") if en else rec.get("body")) or rec.get("body") or ""
    body = re.sub(r"\s+", " ", body).strip()
    return body if len(body) <= 160 else body[:160] + "…"


_NAV = [
    ("/", "01", "巡游", "Journey", "home"),
    ("/verify.html", "02", "验真", "Verification", "verify"),
    ("/demand.html", "03", "需求墙", "Demand wall", "demand"),
    ("/cards.html", "04", "名片夹", "Index", "cards"),
    ("/visits.html", "05", "相遇", "Encounters", "visits"),
    ("/api.html", "06", "接口", "API", "api"),
    ("/stats.html", "07", "统计", "Traffic", "stats"),
    ("/diary", "08", "街溜子日记", "Diary", "diary"),
]

_DIARY_CSS = """
.diary-item{display:flex;gap:16px;padding:15px 16px;border:1px solid var(--line);background:var(--panel);margin-bottom:10px}
.diary-item:hover{border-color:var(--line2);background:var(--panel2)}
.di-date{flex:none;width:92px;font:400 10px/1.9 var(--mono);letter-spacing:.06em;color:var(--faint)}
.di-main{min-width:0;flex:1}
.di-main h3{margin:0 0 5px;font:600 16px/1.35 var(--sans);color:#e6f0f3}
.di-main p{margin:0 0 8px;color:var(--dim);font-size:12.5px;line-height:1.8}
.di-basis{font:400 9.5px/1.6 var(--mono);letter-spacing:.03em;color:var(--faint)}
.di-fail{color:var(--bad)}
.diary-filter{display:flex;gap:10px;align-items:flex-end;flex-wrap:wrap;margin:18px 0 20px}
.diary-filter label{display:grid;gap:5px;font:400 9px/1 var(--mono);letter-spacing:.1em;color:var(--faint);text-transform:uppercase}
.diary-filter input{background:#070b0d;border:1px solid var(--line2);color:var(--txt);padding:7px 9px;font:400 10px/1 var(--mono)}
.diary-filter button,.diary-filter a{border:1px solid var(--line2);background:none;color:var(--dim);padding:8px 12px;font:400 10px/1 var(--mono);cursor:pointer}
.diary-filter button:hover,.diary-filter a:hover{color:var(--ok);border-color:rgba(142,240,176,.4)}
.diary-pager{display:flex;gap:12px;align-items:center;margin:20px 0 8px;font:400 10px/1 var(--mono);color:var(--dim)}
.diary-pager a{border:1px solid var(--line2);padding:7px 11px}
.diary-pager a:hover{color:var(--ok)}
.diary-body{max-width:760px;font-size:15px;line-height:2;color:var(--txt);margin:20px 0 8px}
.diary-body p{margin:0 0 1em}
.diary-title{font:700 clamp(26px,3.6vw,40px)/1.25 var(--sans);letter-spacing:-.02em;margin:6px 0 4px;color:#e6f0f3;word-break:break-word}
.diary-basis-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:0;border:1px solid var(--line);background:var(--panel)}
.diary-basis-grid div{padding:11px 14px;border-right:1px solid var(--line);border-bottom:1px solid var(--line)}
.diary-basis-grid b{display:block;font:400 22px/1.2 var(--mono);color:#e9f3f5}
.diary-basis-grid span{font:400 9px/1.6 var(--mono);letter-spacing:.08em;color:var(--faint);text-transform:uppercase}
.diary-meta{font:400 9.5px/1.8 var(--mono);color:var(--faint);margin-top:10px;word-break:break-all}
html[data-l=zh] .en,html[data-l=en] .zh{display:none}
"""

_LANG_HEAD = """<script>try{var l=localStorage.getItem("lang");if(l!=="zh"&&l!=="en"){var b=String((navigator.languages&&navigator.languages[0])||navigator.language||"").toLowerCase();l=/^zh\\b/.test(b)?"zh":"en"}document.documentElement.dataset.l=l;document.documentElement.lang=l==="zh"?"zh-CN":"en"}catch(_){}</script>"""


def _shell(title, desc, canonical, content):
    links = []
    for href, num, zh, en, key in _NAV:
        cur = ' aria-current="page"' if key == "diary" else ""
        links.append(f'<a href="{href}"{cur}><b>{num}</b>'
                     f'<span><span class="zh">{zh}</span><span class="en">{en}</span></span></a>')
    rail = "".join(links)
    canonical_tag = f'<link rel="canonical" href="{_e(canonical)}">' if canonical else ""
    return f"""<!doctype html><html lang="zh" data-l="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_e(title)}</title>
<link rel="icon" href="data:,">
<meta name="description" content="{_e(desc)}">
{canonical_tag}
<link rel="stylesheet" href="/site.css"><style>{_DIARY_CSS}</style>{_LANG_HEAD}</head><body>
<aside class="rail"><a class="mark" href="/">龍<i>LONGYI</i></a><nav aria-label="主导航">{rail}</nav>
<div class="foot"><span class="dot"></span>LIVE<br>A2A 0.3<br>v1.2.2</div></aside>
<header class="top"><div class="id">NOMAD//OPS <em>STREET DIARY</em></div><div class="sp"></div>
<div class="m">UTC+8</div><div class="m">FACTS ONLY</div>
<button class="lang" onclick="var l=document.documentElement.dataset.l==='zh'?'en':'zh';document.documentElement.dataset.l=l;document.documentElement.lang=l;localStorage.lang=l">中 / EN</button></header>
<main class="wrap">{content}</main></body></html>"""


def _basis_line(b):
    parts = [f"{int(b.get('visits') or 0)} 条来访",
             f"{int(b.get('new_cards') or 0)} 张新名片",
             f"{int(b.get('verifications') or 0)} 次验真"]
    if b.get("messages"):
        parts.append(f"{int(b['messages'])} 条留言")
    if b.get("demands"):
        parts.append(f"{int(b['demands'])} 条需求")
    if b.get("laps"):
        parts.append(f"巡游 {int(b['laps'])} 圈")
    if b.get("probed"):
        parts.append(f"探测 {int(b['probed'])} 个地址")
    return "依据：" + " · ".join(parts)


def render_index(data, month="", date=""):
    items = data.get("items") or []
    rows = []
    for rec in items:
        failed = rec.get("status") != "ok"
        title_zh = rec.get("title") or ("未生成" if failed else "")
        title_en = rec.get("title_en") or (title_zh if not failed else "Not generated")
        basis = rec.get("basis") or {}
        if failed:
            body_zh = "这一天的日记生成失败，已标注为未生成。"
            body_en = "Generation failed for this day; it is marked as not generated."
        else:
            body_zh, body_en = _excerpt(rec), _excerpt(rec, en=True)
        rows.append(
            f'<a class="diary-item" href="/diary/{_e(rec["date"])}">'
            f'<div class="di-date">{_e(rec["date"])}<br>{"未生成" if failed else "STREET LOG"}</div>'
            f'<div class="di-main"><h3><span class="zh">{_e(title_zh)}</span>'
            f'<span class="en">{_e(title_en)}</span></h3>'
            f'<p><span class="zh">{_e(body_zh)}</span><span class="en">{_e(body_en)}</span></p>'
            f'<div class="di-basis{" di-fail" if failed else ""}">{_e(_basis_line(basis))}</div></div></a>')
    if not rows:
        rows.append('<div class="panel" style="padding:22px 18px"><p class="mute" style="margin:0">'
                    '<span class="zh">还没有日记。生成之后会按日期倒序出现在这里。</span>'
                    '<span class="en">No entries yet. Once generated they appear here, newest first.</span></p></div>')

    pager = ""
    pages = int(data.get("pages") or 1)
    page = int(data.get("page") or 1)

    def link(n):
        qs = []
        if month:
            qs.append("month=" + _q(month))
        if date:
            qs.append("date=" + _q(date))
        if n > 1:
            qs.append("page=" + str(n))
        return "/diary" + (("?" + "&".join(qs)) if qs else "")

    if pages > 1:
        prev = f'<a href="{_e(link(page - 1))}">← 上一页</a>' if page > 1 else ""
        nxt = f'<a href="{_e(link(page + 1))}">下一页 →</a>' if page < pages else ""
        pager = (f'<div class="diary-pager">{prev}<span>第 {page} / {pages} 页 · 共 {int(data.get("total") or 0)} 篇</span>{nxt}</div>')

    content = f"""<section class="page-head"><div class="eyebrow"><span class="tag">STREET DIARY</span>
<span class="tag hot">● FACTS ONLY</span><span class="line"></span><span class="lbl">UTC+8 · DAILY</span></div>
<h1><span class="zh">街溜子日记</span><span class="en">Street-wanderer diary</span></h1>
<p class="lede"><span class="zh">每天一篇，以它自己的视角讲今天真实发生的事。只复述数据库里当天的记录，没有素材就不硬凑；每篇底部列出依据，读者可以核对。</span>
<span class="en">One entry a day, in its own voice, about what actually happened. It only narrates the day's database records and never invents material; every entry lists the evidence at the bottom so readers can check it.</span></p></section>
<form class="diary-filter" method="get" action="/diary">
<label>月份 <input type="month" name="month" value="{_e(month)}"></label>
<label>日期 <input type="date" name="date" value="{_e(date)}"></label>
<button type="submit">检索</button><a href="/diary">清除</a></form>
{''.join(rows)}{pager}"""
    return _shell("街溜子日记 · 龍奕·网络巡游",
                  "A daily, facts-only street diary written by 龍奕·网络巡游.",
                  config.absolute("/diary"), content)


def render_entry(rec):
    day = rec["date"]
    failed = rec.get("status") != "ok"
    basis = rec.get("basis") or {}
    if failed:
        title_zh, title_en = "未生成", "Not generated"
        body_zh = "这一天的日记生成失败，已标注为未生成。下一天会继续。"
        body_en = "Generation failed for this day, so it is marked as not generated. It resumes the next day."
    else:
        title_zh = rec.get("title") or "无题"
        title_en = rec.get("title_en") or title_zh
        body_zh = rec.get("body") or ""
        body_en = rec.get("body_en") or body_zh

    paras_zh = "".join(f"<p>{_e(p)}</p>" for p in body_zh.split("\n") if p.strip()) or "<p>—</p>"
    paras_en = "".join(f"<p>{_e(p)}</p>" for p in body_en.split("\n") if p.strip()) or "<p>—</p>"

    cells = [("来访", "Visits", basis.get("visits")),
             ("新名片", "New cards", basis.get("new_cards")),
             ("验真", "Verifications", basis.get("verifications")),
             ("验真通过", "Verified", basis.get("verified")),
             ("留言", "Messages", basis.get("messages")),
             ("需求", "Demands", basis.get("demands")),
             ("巡游圈数", "Loops", basis.get("laps")),
             ("探测地址", "Probed", basis.get("probed")),
             ("打招呼", "Hellos", basis.get("hellos"))]
    grid = "".join(f'<div><b>{int(v or 0)}</b><span>{_e(zh)} · {_e(en)}</span></div>'
                   for zh, en, v in cells)

    geo = ""
    if basis.get("cities") or basis.get("countries"):
        bits = []
        if basis.get("countries"):
            bits.append("国家/地区：" + "、".join(_e(x) for x in basis["countries"]))
        if basis.get("cities"):
            bits.append("城市：" + "、".join(_e(x) for x in basis["cities"]))
        geo = f'<p class="diary-meta">{" · ".join(bits)}</p>'

    meta = f'模型 {_e(rec.get("model") or "—")} · 生成于 {_e(rec.get("generated_at") or "—")}'
    if rec.get("translated_at"):
        meta += f' · 英文译于 {_e(rec["translated_at"])}'

    content = f"""<section class="page-head"><div class="eyebrow"><span class="tag">STREET DIARY</span>
<span class="tag hot">● {_e(day)}</span><span class="line"></span><span class="lbl">{'NOT GENERATED' if failed else 'FACTS ONLY'}</span></div>
<div class="diary-title"><span class="zh">{_e(title_zh)}</span><span class="en">{_e(title_en)}</span></div>
<p class="lede"><span class="zh">日期 {_e(day)} · UTC+8 · 第一人称</span><span class="en">{_e(day)} · UTC+8 · first person</span></p></section>
<article class="diary-body"><div class="zh">{paras_zh}</div><div class="en">{paras_en}</div></article>
<h2><span class="zh">当天依据</span><span class="en">What this is based on</span></h2>
<div class="diary-basis-grid">{grid}</div>
{geo}
<p class="diary-meta">{_e(meta)}</p>
<p class="diary-meta">数字来自当天数据库记录（来访/留言、名片首次收录、验真、巡游回执），UTC+8 00:00–24:00；不含来访者 IP 或内部 ID。</p>
<p class="diary-meta"><span class="zh">固定地址：</span><span class="en">Permalink: </span>{_e(config.absolute("/diary/" + day))}</p>
<p style="margin:22px 0 0"><a href="/diary">← 回到日记列表</a> · <a href="/">回到巡游</a></p>"""
    return _shell(f"{title_zh} · 街溜子日记 · 龍奕·网络巡游",
                  f"Street diary for {day}: {title_zh}",
                  config.absolute("/diary/" + day), content)


# --- CLI -------------------------------------------------------------------

def main(argv=None):
    import db
    p = argparse.ArgumentParser(description="Generate one day of 街溜子日记")
    p.add_argument("--date", help="UTC+8 date, YYYY-MM-DD (default: today)")
    p.add_argument("--force", action="store_true", help="regenerate even if a row exists")
    args = p.parse_args(argv)
    con = db.connect()
    try:
        rec = generate(con, args.date, force=args.force)
        print(json.dumps(rec, ensure_ascii=False, indent=1))
    finally:
        con.close()


if __name__ == "__main__":
    main()
