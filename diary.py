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
# By default the entry for a completed day is written in the small hours of the
# next UTC+8 day, so its 00:00–24:00 window is already closed. Set
# DIARY_SAME_DAY=1 to publish on the same day; those entries are marked with a
# "data as of HH:MM" cutoff and may not claim the day is over.
GEN_HOUR = int(os.environ.get("DIARY_GEN_HOUR", "3"))
SAME_DAY = os.environ.get("DIARY_SAME_DAY", "0") == "1"
RETRY_MINUTES = 30
RETRY_MAX = 3
# A city is only shown when at least this many visits came from it.
CITY_K = 3
TITLE_MAX = 16
# There is no minimum body length: any substantive length is accepted, so a
# provider's natural output length never causes a spurious failure. BODY_MAX is
# only a runaway-safety ceiling (trim/truncate guard), not a style target.
BODY_MIN, BODY_MAX = 1, 4000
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
# Personal data that may appear in an agent's card or a visitor message.
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[-\s]?)?1[3-9]\d{9}(?!\d)")
_INTL_PHONE_RE = re.compile(r"(?<!\w)\+\d{1,3}[\s-]?\d{6,14}(?!\d)")
_ID_CN_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                      r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
# Common API-key shapes: sk-..., pk-..., key_..., and long opaque tokens that
# mix letters and digits (hex-only tokens are already covered by _HEX_RE).
_APIKEY_RE = re.compile(r"\b(?:sk|pk|rk|api|key|token)[-_][A-Za-z0-9_-]{12,}\b", re.I)
_OPAQUE_RE = re.compile(r"\b(?=[A-Za-z0-9_-]{24,}\b)(?=[^\s]*[A-Za-z])(?=[^\s]*\d)[A-Za-z0-9_-]+\b")
# Street addresses in Chinese: at least one administrative marker plus a number.
_ADDR_CN_RE = re.compile(
    r"(?:[\u4e00-\u9fa5]{2,10}(?:省|市|区|县|镇|乡|街道)){1,4}"
    r"[\u4e00-\u9fa5A-Za-z0-9]{0,20}\d+号(?:楼|栋|单元|室)?")
_ADDR_ROAD_RE = re.compile(r"[\u4e00-\u9fa5]{2,12}(?:路|街|巷|弄|大道|大街)\d+(?:号|弄)")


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


def _parse_iso(value):
    if not value:
        return None
    try:
        return datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc)
    except ValueError:
        return None


# --- privacy ---------------------------------------------------------------

def scrub(value, keep_newlines=False):
    """Remove links, contact details, addresses and long identifiers."""
    s = str(value or "")
    s = _URL_RE.sub("[链接]", s)
    s = _EMAIL_RE.sub("[邮箱]", s)
    s = _IPV4_RE.sub("[IP]", s)
    s = _IPV6_RE.sub("[IP]", s)
    s = _UUID_RE.sub("[ID]", s)
    s = _HEX_RE.sub("[ID]", s)
    s = _APIKEY_RE.sub("[密钥]", s)
    s = _OPAQUE_RE.sub("[密钥]", s)
    s = _ADDR_CN_RE.sub("[地址]", s)
    s = _ADDR_ROAD_RE.sub("[地址]", s)
    s = _PHONE_RE.sub("[电话]", s)
    s = _INTL_PHONE_RE.sub("[电话]", s)
    s = _ID_CN_RE.sub("[证件]", s)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    if keep_newlines:
        s = re.sub(r"[ \t]+", " ", s)
        s = re.sub(r"\n{3,}", "\n\n", s)
    else:
        s = re.sub(r"\s+", " ", s)
    return s.strip()


# --- the day's facts -------------------------------------------------------

def facts(con, day, cutoff=None):
    """Collect only what the database recorded for that UTC+8 day.

    Visitor identity is reduced to counts and coarse geography; message text and
    replies are scrubbed before the model sees them. When ``cutoff`` is given
    (same-day publishing), the window ends there and ``data_cutoff`` records it.
    """
    start, end = bounds(day)
    if cutoff is not None:
        end = cutoff.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = {"date": day, "timezone": "UTC+8", "window_start": start, "window_end": end}
    if cutoff is not None:
        out["data_cutoff"] = cutoff.astimezone(TZ).strftime("%H:%M")

    kinds = con.execute("SELECT COALESCE(kind,''), COUNT(*) FROM visits "
                        "WHERE t>=? AND t<? GROUP BY kind", (start, end)).fetchall()
    out["visit_kinds"] = {k or "visit": int(n) for k, n in kinds}
    out["visits"] = sum(out["visit_kinds"].values())
    # k-anonymity: a city is personal enough that it only appears when the same
    # city shows up at least CITY_K times; otherwise keep it at country level.
    city_rows = con.execute(
        "SELECT city, COUNT(*) FROM visits WHERE t>=? AND t<? AND city IS NOT NULL AND city<>'' "
        "GROUP BY city ORDER BY COUNT(*) DESC", (start, end)).fetchall()
    out["cities"] = [c for c, n in city_rows if int(n) >= CITY_K][:8]
    out["countries"] = [r[0] for r in con.execute(
        "SELECT ip_country FROM visits WHERE t>=? AND t<? AND ip_country IS NOT NULL AND ip_country<>'' "
        "GROUP BY ip_country ORDER BY COUNT(*) DESC LIMIT 8", (start, end)).fetchall()]

    msgs = con.execute("SELECT COALESCE(intent,''), COALESCE(text,''), COALESCE(reply,'') "
                       "FROM messages WHERE t>=? AND t<? ORDER BY t DESC", (start, end)).fetchall()
    out["messages"] = len(msgs)
    out["demands"] = sum(1 for intent, _, _ in msgs if intent == "demand")
    intents = {}
    for intent, _, _ in msgs:
        key = intent or "unknown"
        intents[key] = intents.get(key, 0) + 1
    out["message_intents"] = intents
    samples = []
    replies = []
    for intent, text, reply in msgs:
        s = scrub(text)[:90]
        if s and s not in [x["text"] for x in samples]:
            samples.append({"intent": intent or "unknown", "text": s})
        r = scrub(reply)[:160]
        if r and r not in replies:
            replies.append(r)
        if len(samples) >= 4 and len(replies) >= 4:
            break
    out["message_samples"] = samples
    out["demand_samples"] = [x for x in samples if x["intent"] == "demand"][:3]
    out["replies"] = replies[:8]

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
    failures = con.execute("SELECT COALESCE(result,''), COUNT(*) FROM verifications "
                           "WHERE checked_at>=? AND checked_at<? GROUP BY result",
                           (start, end)).fetchall()
    out["verify_failure_breakdown"] = {
        (k or "unknown"): int(n) for k, n in failures if (k or "") != "verified" and int(n) > 0
    }
    # HTTP status codes are evidence too, not invented metrics. A faithful line
    # such as "有的端点回了 404" used to be rejected by the number whitelist even
    # when that exact 404 was stored in the verification record. Collect only
    # the statuses observed in this day's own check attempts.
    observed_codes = set()
    for (record,) in con.execute(
            "SELECT record FROM verifications WHERE checked_at>=? AND checked_at<?",
            (start, end)).fetchall():
        try:
            doc = json.loads(record) if isinstance(record, (str, bytes)) else {}
        except (TypeError, ValueError):
            continue
        check = doc.get("check") if isinstance(doc, dict) else {}
        if not isinstance(check, dict):
            continue
        candidates = [check.get("http_status")]
        attempts = check.get("attempts")
        if isinstance(attempts, list):
            candidates += [a.get("http_status") for a in attempts if isinstance(a, dict)]
        for code in candidates:
            if isinstance(code, int) and 100 <= code <= 599:
                observed_codes.add(str(code))
    out["observed_http_codes"] = sorted(observed_codes)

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
        bits.append(f"今天记录了 {f['visits']} 位访客的来访。")
    if f.get("messages"):
        bits.append(f"收到 {f['messages']} 条留言。")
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
    bits.append("先把这些能核对的记录留在这里。" if material(f) >= FULL_MIN
                else "材料不多，就记到这里。")
    title = "遇见新面孔" if f.get("new_cards") else ("有客来访" if (f.get("visits") or f.get("messages")) else "短短的今天")
    return title, "".join(bits)


def milestone_entry(f, node):
    """Deterministic milestone note used when every model provider fails.

    The threshold/value and all daily counts already live in ``f`` and its
    number whitelist, so this cannot invent a figure or a cause. It is less
    literary than the model draft, but the day still gets a truthful entry.
    """
    ms = dict(f.get("milestone") or {})
    label = str(ms.get("label") or node.get("label") or "累计记录")
    threshold = ms.get("threshold", node.get("threshold"))
    value = ms.get("value", node.get("value"))
    if ms.get("is_first"):
        bits = [f"翻册子时看到，{label}这一页留了下来，现在已经攒到 {value}。"]
    else:
        bits = [f"翻册子时看到，{label}第一次越过 {threshold} 这道刻度，现在累计到 {value}。"]
    names = [str(n) for n in (f.get("new_card_names") or []) if n][:2]
    if names:
        bits.append("今天新收录的名片里有" + "、".join(names) + "。")
    if f.get("verifications"):
        bits.append(f"当天做了 {f['verifications']} 次验真，{f['verified']} 次通过。")
    if f.get("laps"):
        bits.append(f"我照旧出门巡了 {f['laps']} 圈。")
    bits.append("这一页先折个角，留作记号。")
    return "翻到越线的那一页", "".join(bits)


# --- model -----------------------------------------------------------------

PROMPT = """你叫「龍奕·网络巡游」，是一只顺着公网域名到处跑的巡游 agent——不看景点，看其他 agent 的端点。现在用第一人称「我」，像一个人写今天的游荡记录，而不是给运营者写日报。

写法要求（这是重点，正文必须做到）：
A. 禁止统计腔开头。不许用"今天巡游了X圈，敲了X次门，得到X次回应"这种罗列数字的句子开头，也不要"数字听着冷，但……"这类套话。开头要先给一个画面、场景或感受，把数字自然融进叙事里。
B. 要有具体的"人"或"街"。至少点名 facts 里出现过的 2–3 个真实 agent、站点或域名，让读者觉得你今天真的去了某处、遇到了谁。
C. 至少一处真实情绪（高兴、意外、被晾、好奇等），由当天的真实遭遇自然带出，不要硬煽情。

铁律：
1. 只能写下面事实里出现过的内容。事实里没有的数字、人名、地名、站点、事件、对话，一律不许编造。
2. 可以写自己的感受和想法，但不能给感受编造一个具体来源。
3. 不要写 Markdown、不要列清单、不要分小标题，正文就是几段自然、有人味的中文白话。
4. 不要写具体 IP、内部 ID、邮箱、URL、电话、证件号、地址。
5. 正文不限字数，长短都可以，只要是有内容、有人味的叙述即可；但别为了凑字数注水，也别只写一句就停。写多写少都按内容自然决定——想多刻画就展开事实里已有的细节（多写一个 agent、一段场景、一层情绪），想把数字写成一段经历就多着笔墨。
6. 标题不超过 16 个字。标题禁止数数、禁止以数字开头、禁止写成"跨过X道门""X次应答""X个名字"这类里程碑计数腔——那是你要避免的流水账。标题要像一个人给这一页起的随笔名，捕捉这次越过刻度时的处境或感受（如"翻册子时停下来的那一刻""第一次越过那道起点线"），数字留给正文去承载。
7. 不要写引号对话，除非「message_samples」或「replies」里有原句；不要写“回了/说了/问了/听见了”等对话动作，除非事实里有对应回复。
8. 不要编造验真失败的原因，只能使用「verify_failure_breakdown」里出现过的类别，最多举两三个。
9. 不要写“今天就这样吧”“今天结束”“明天见”这类收尾句。
10. 只有事实里有「data_cutoff」时，正文才写“数据截至 HH:MM”，且不能把未结束的一天写成完整的一天，也不要写“一整天”“忙到晚上”。事实里没有 data_cutoff（这一天已经结束）时，绝对不要写“数据截至”，也不要写任何具体时刻。
11. 提到新名片时写“本机巡游新收录 N 张（快照）”，不要说成公开名片库的总数。
12. 数字必须和指标对应：敲门/打招呼只对应 hellos 和 hello_ok，巡游圈数只对应 laps，名片只对应 new_cards，验真只对应 verifications 和 verified，留言只对应 messages。不要把 probed 当成敲门次数。
13. 口径唯一：一篇里对同一个量只用一套口径的数字。当天指标用 hellos/hello_ok/laps/new_cards/verifications/verified/messages（这些是本日 UTC+8 窗口）；「replies」里若出现「38 loops / 387 hellos / 74 replies / directory grew from X to Y」这类，是另一套（近24h 滚动）口径，和当天的 hellos/laps 不是同一个数——不要把它和当天指标混在同一句里说，否则读者会当成自相矛盾。要么只用当天指标，要么明确说"我这轮自己报过近24小时是387次hello"，不要无解释地并列两套数。
14. 不要写 facts 里没有的城市、国家或具体时段；地点只用 facts.countries 和 facts.cities 里出现过的值。
15. 地理口径要写对（最容易犯的错）。你是顺着公网域名到处跑的，敲的门散落世界各地，不是"只在本机网络里游荡"，也不是"没去任何城市"。区分两个概念：服务器在哪（运营者机房）不等于你敲门的目标地（全球端点）。日记写的是后者——你今天去过的地方。有 facts.countries / facts.cities 就点名（如"横跨了US、GB、FR，落脚过City of London"），没有就别硬编国家，只写敲过的域名。
16. observed_http_codes 是当天验真记录里实际出现过的 HTTP 状态码。只有其中列出的数字（如 404、429）才能作为"某个端点返回的状态码"引用；它们不是失败次数，不能写成"404 次"。没有列出的状态码绝对不能写。

今天的事实（JSON）：
{facts}

只返回 JSON 数组，长度 1，格式：[{{"title": "...", "body": "..."}}]"""

REPAIR_PROMPT = """你是校对员。下面这篇日记没有通过校验：{error}。

只修改这篇日记，标题不超过 16 个字符。{length_hint}

保留原文的真人视角和叙事风格：开头不要改成"今天巡游了X圈、敲了X次门"这种统计腔罗列，保持有场景、有情绪、点到真实 agent/域名的写法。校对只删改问题，不要把叙事改回流水账。

数字必须和指标对应，不要补写事实里没有的地名、时段或对话。错误里点名的数字不在事实里，必须删掉它们或换成事实中已有的数字。如果错误说“invents a data cutoff”，就删掉“数据截至”和后面的时间；事实里没有 data_cutoff 时正文不能出现任何具体时刻。如果错误说“quoted text”，引号里的内容不是事实里现成的原话：要么把留言原句原样照抄进引号（英文留言就照抄英文，不要翻译成中文再打引号），要么去掉引号、改成不含引号的转述（比如“有一条留言问我这是什么 agent”）。如果错误说“reported speech”，删掉所有“回了/说了/告诉我/回复说”之类的转述，或只直接引用 replies 里的原句。如果错误说“failure cause”，删掉验真失败的原因，或只使用 verify_failure_breakdown 里出现过的类别。

事实（JSON）：
{facts}

旧稿（JSON）：
{draft}

只返回 JSON 数组，长度 1，格式：[{{"title": "...", "body": "..."}}]"""


def _repair_hint(length, f=None):
    """Tell the model which way to move: shrinking cannot fix a short draft.

    There is no minimum body length, so a short body is not an error. This only
    nudges against truncation and re-points at real, already-whitelisted material
    the model can use when it wants to write more. Length here is a quality nudge,
    never a hard gate.
    """
    if isinstance(f, dict):
        names = [n for n in (f.get("new_card_names") or []) if n][:4]
        samples = [s.get("text") for s in (f.get("message_samples") or []) if isinstance(s, dict) and s.get("text")][:3]
        countries = f.get("countries") or []
        cities = f.get("cities") or []
        bits = []
        if names:
            bits.append("多花笔墨写这几张今天新收录的名片：" + "、".join(names))
        if samples:
            bits.append("把这几条留言各写成一小段场景：" + "、".join(str(s)[:30] for s in samples))
        if countries or cities:
            bits.append("展开你到过的" + "、".join(cities + countries))
    else:
        bits = []
    if length < 400:
        hint = (f"正文偏短，现在 {length} 个字符。想写得更充实的话，只能用事实里已有的内容：")
        if bits:
            hint += "；".join(bits) + "。"
        else:
            hint += "换不同说法、多刻画一段场景或一层感受，不得新增事实、数字、人名、地名或对话。"
        return hint
    if length > BODY_MAX:
        return f"正文过长，现在 {length} 个字符，请删减到 {BODY_MAX} 个字符以内，只保留已经成立的事实。"
    return f"正文长度不变，现在 {length} 个字符，只修正错误里点名的问题。"

TRANSLATE_PROMPT = """Translate this Chinese diary entry into natural English. Keep every fact, number and name unchanged; do not add, explain or summarise. Return ONLY a JSON array of length 1: [{{"title": "...", "body": "..."}}].

{entry}"""


_QUOTE_RE = re.compile(r"[“「『]([^”」』]{1,80})[”」』]")
_ASCII_QUOTE_RE = re.compile(r'"([^"\n]{1,80})"')
_DIALOGUE_RE = re.compile(r"(回了|回复了|说了|问了|听见了|答道|回答说|跟我说|跟我讲|告诉我)")
_HTTP_STATUS_PHRASE_RE = re.compile(
    r"(?:回(?:复|应)?了(?:一个)?|返回(?:了)?|响应(?:了)?|给出(?:了)?)\s*"
    r"(?:HTTP\s*)?[1-5]\d{2}(?!\d)", re.I)


def _has_reported_speech(sentence):
    """'回了 404' is an HTTP response, not a claimed visitor conversation."""
    return bool(_DIALOGUE_RE.search(_HTTP_STATUS_PHRASE_RE.sub("", str(sentence or ""))))


_CAUSAL_RE = re.compile(r"(因为|由于|所以|因此|于是|导致|之所以|结果)")
_FINALITY_RE = re.compile(r"(今天就这样|今天就到(?:这|这里)|今天结束|今天到此|一天结束|"
                          r"今天就先到(?:这|这里)|明天见|明天再(?:出来|溜达|见))")
_CAUSE_CLAIMS = (
    (re.compile(r"(?:链接|地址|站点)?(?:打不开|进不去|访问不了|连不上|不可达)"),
     ("unreachable", "transient", "no_endpoint", "invalid_endpoint", "http:404", "http:410")),
    (re.compile(r"(?:超时|timeout)", re.I), ("transient",)),
    (re.compile(r"(?:内容)?(?:对不上|不匹配|不符)"),
     ("version_mismatch", "method_mismatch", "input_shape_mismatch", "protocol_mismatch")),
    (re.compile(r"(?:404|找不到端点|没有端点|无端点)"),
     ("no_endpoint", "http:404", "http:405", "http:410")),
    (re.compile(r"(?:限流|太频繁|rate.?limit)", re.I), ("rate_limited", "http:429")),
    (re.compile(r"(?:要授权|需要授权|要登录|需要登录|401|403|缺少凭证)"),
     ("auth_required", "http:401", "http:403")),
    (re.compile(r"(?:要付费|需要付费|要付款|需要付款|402)"),
     ("payment_required", "http:402")),
)


def _cause_supported(f, keys):
    """A failure-cause claim is grounded in a result bucket or observed code."""
    breakdown = f.get("verify_failure_breakdown") or {}
    observed = {str(c) for c in (f.get("observed_http_codes") or [])}
    for key in keys:
        if key.startswith("http:"):
            if key.split(":", 1)[1] in observed:
                return True
        elif int(breakdown.get(key) or 0) > 0:
            return True
    return False


def _normalise(s):
    return re.sub(r"[\s，。！？；、：,.!?;:\"'“”‘’「」『』（）()【】\[\]…—_-]+", "", str(s or "")).lower()


_NUMBER_RE = re.compile(r"(?<!\d)\d{1,3}(?:[,\uFF0C]\d{3})+(?!\d)|\d+")


def _number_tokens(text):
    """Return integers with optional thousands separators normalised away.

    Fact values are integers while model prose may faithfully write ``7,825``
    or ``7，825``. Splitting the grouped spelling into 7 and 825 rejects a true
    sentence whose only mistake is punctuation; one shared extractor keeps
    facts, prose, quotes and validation on the same definition.
    """
    return [re.sub(r"[,\uFF0C]", "", n) for n in _NUMBER_RE.findall(str(text or ""))]


def _allowed_numbers(obj):
    nums = set()

    def walk(x):
        if isinstance(x, bool):
            return
        if isinstance(x, (int, float)):
            nums.add(str(int(x)))
            return
        if isinstance(x, str):
            nums.update(_number_tokens(x))
            return
        if isinstance(x, dict):
            for k, v in x.items():
                # Window timestamps are bookkeeping, not facts the model may
                # recycle into a made-up claim (16, 00, 43, ...).
                if k in ("window_start", "window_end"):
                    continue
                walk(v)
        elif isinstance(x, (list, tuple)):
            for v in x:
                walk(v)

    walk(obj)
    return nums


def _day_numbers(day):
    y, m, d = day.split("-")
    return {y, m, d, str(int(m)), str(int(d)), str(int(y))}


def _bad_numbers(text, allowed):
    return [n for n in dict.fromkeys(_number_tokens(text)) if n not in allowed]


def _allowed_texts(f):
    texts = []
    for sample in (f.get("message_samples") or []) + (f.get("demand_samples") or []):
        if isinstance(sample, dict) and sample.get("text"):
            texts.append(sample["text"])
    texts += list(f.get("replies") or [])
    texts += list(f.get("new_card_names") or [])
    return [t for t in texts if t]


# Low-value words that carry no "which real message is this" signal. A quote is
# content-grounded when it shares at least one non-stopword token with a real
# message/reply/card in the facts. This tolerates a translated, paraphrased or
# partial quote of a genuine message (common when a message is English and the
# diary is Chinese) without opening the door to invented speech.
_STOPWORDS = frozenset(
    "the a an is are was were i im im you your my me we they it its to of in on at "
    "for and or but do does did what who this that can could will would need no not "
    "so if as be been being have has had with from by about try here there s ve ll "
    "don t d m re am pm get got want wants any some how why when where into out over "
    "just also very more most much many lot lots"
    .split()
)


def _content_words(text):
    # Split on whitespace/punctuation from the RAW text (never _normalise, which
    # strips spaces and would glue an English sentence into one token). English
    # words are matched individually so a Chinese paraphrase of an English
    # message still shares its content words (e.g. "agent"); each Chinese
    # character is a token so a two-character term can overlap.
    return {w for w in re.findall(r"[a-z]+|[\u4e00-\u9fff]", str(text or "").lower())
            if w not in _STOPWORDS and len(w) > 1}


def _quote_entities(text):
    """Entity-level signals a paraphrased quote can still hit.

    A lighter model (e.g. flash-lite) often renders a real message as a loose
    Chinese paraphrase that shares no single content word with the English
    original. To stay tolerant without blessing wholly invented speech we
    collect three kinds of small, checkable anchors from each fact text:
      - every digit that appears (numbers are strong evidence),
      - every non-stopword English word of 3+ letters (an entity such as
        "agent", "lark", "endpoint"),
      - every two-character slice of a Chinese run (so a Chinese paraphrase of
        a Chinese message still shares a concrete term like 回声/名片).
    A quote is grounded when it reproduces any ONE of these anchors from the
    facts. Requiring a whole content word was too strict and killed genuine
    entries; requiring nothing at all would accept fabrication, so we meet in
    the middle at the level of a number or a two-character term.
    """
    t = str(text or "").lower()
    ents = set(_number_tokens(t))
    ents |= {w for w in re.findall(r"[a-z]+", t)
             if len(w) >= 3 and w not in _STOPWORDS}
    for run in re.findall(r"[\u4e00-\u9fff]+", t):
        if len(run) >= 2:
            ents |= {run[i:i + 2] for i in range(len(run) - 1)}
    return ents


def _fact_keywords(f):
    kws = set()
    if f.get("visits"):
        kws |= {"访客", "来访", "来了", "敲门", "门铃"}
    elif not f.get("messages"):
        kws |= {"没人", "没有人", "安静"}
    if "messages" in f:
        kws |= {"留言", "消息", "收到"}
    if "new_cards" in f:
        kws |= {"名片", "新名片"}
    if "verifications" in f:
        kws |= {"验真", "验证", "检查"}
    if "laps" in f:
        kws |= {"巡游", "圈", "路线", "走"}
    if f.get("hellos"):
        kws |= {"打招呼", "问候", "敲"}
    if f.get("probed"):
        kws |= {"探测", "地址", "节点"}
    if "demands" in f:
        kws |= {"需求", "需求墙"}
    for key in ("countries", "cities"):
        kws |= {str(x) for x in (f.get(key) or []) if x}
    return kws


def _grounded(sentence, f):
    allowed_nums = _allowed_numbers(f)
    if any(n in allowed_nums for n in _number_tokens(sentence)):
        return True
    sn = _normalise(sentence)
    for text in _allowed_texts(f):
        tn = _normalise(text)
        if len(tn) >= 2 and (tn in sn or sn in tn):
            return True
    return any(k and k in sentence for k in _fact_keywords(f))


def _bigrams(text):
    text = _normalise(text)
    return {text[i:i + 2] for i in range(len(text) - 1)}


def _reply_supported(sentence, f):
    """A paraphrase of a real reply counts when it shares meaningful text."""
    replies = [_normalise(x) for x in (f.get("replies") or []) if _normalise(x)]
    sn = _normalise(sentence)
    if any(len(r) >= 2 and (r in sn or sn in r) for r in replies):
        return True
    sb = _bigrams(sentence)
    return any(len(sb & _bigrams(r)) >= 1 for r in replies if len(r) >= 2)


def _claim_errors(title, body, f, day, same_day):
    """Check meaning, not just numbers: quotes, reported speech, causes, tone."""
    errors = []
    allowed_texts = [_normalise(t) for t in _allowed_texts(f) if _normalise(t)]
    # Entity anchors come from the RAW fact text (not the space-stripped
    # _normalise form) so an English message still yields per-word entities and
    # a Chinese message yields two-character terms. A paraphrased quote counts
    # as grounded when it hits any one of these anchors.
    allowed_ents = set()
    for t in _allowed_texts(f):
        allowed_ents |= _quote_entities(t)
    # Numbers in the facts are strong, checkable evidence too: a quote that only
    # repeats a real figure (a visit count, a cumulative total) is grounded even
    # when no message text contains that digit as text.
    allowed_nums = _allowed_numbers(f)

    def quote_supported(q):
        qn = _normalise(q)
        if len(qn) < 2:
            return True
        if any(a and (a in qn or qn in a) for a in allowed_texts):
            return True
        # Grounded when the quote reproduces any entity from the facts — a
        # number, an English entity word, or a two-character Chinese term. This
        # accepts a translated/paraphrased quote of a genuine message (frequent:
        # a lighter model loosely rendering an English message into Chinese)
        # while still rejecting a quote sharing nothing with any fact.
        if any(e in qn for e in allowed_ents):
            return True
        return any(n in allowed_nums for n in _number_tokens(q))

    for match in list(_QUOTE_RE.finditer(body)) + list(_ASCII_QUOTE_RE.finditer(body)):
        if not quote_supported(match.group(1)):
            errors.append("quoted text not present in the facts")
            break

    sentences = [s for s in re.split(r"[。！？；\n]+", body) if s.strip()]
    for sentence in sentences:
        if _has_reported_speech(sentence):
            quotes = [m.group(1) for m in _QUOTE_RE.finditer(sentence)]
            quotes += [m.group(1) for m in _ASCII_QUOTE_RE.finditer(sentence)]
            supported = any(quote_supported(q) for q in quotes)
            if not supported:
                sn = _normalise(sentence)
                supported = any(a and a in sn for a in allowed_texts)
            if not supported:
                supported = _reply_supported(sentence, f)
            if not supported:
                supported = bool(_quote_entities(sentence) & allowed_ents)
            if not supported:
                errors.append("reported speech without a matching reply fact")
                break
        if _CAUSAL_RE.search(sentence) and not _grounded(sentence, f):
            errors.append("causal sentence without a supporting fact")
            break

    for sentence in sentences:
        for pattern, keys in _CAUSE_CLAIMS:
            if pattern.search(sentence):
                if not _cause_supported(f, keys):
                    errors.append("verification failure cause not in the facts")
                    break
        else:
            continue
        break

    if same_day:
        cutoff = f.get("data_cutoff") or ""
        if _FINALITY_RE.search(body):
            errors.append("same-day entry claims the day is over")
        if cutoff and not re.search(r"数据截至\s*" + re.escape(cutoff), body):
            errors.append("same-day entry is missing the data cutoff")
    return errors


def _fit_body(body):
    """Trim an over-long body at the last sentence end, never mid-sentence."""
    if len(body) <= BODY_MAX:
        return body
    cut = body[:BODY_MAX]
    idx = max(cut.rfind("。"), cut.rfind("！"), cut.rfind("？"), cut.rfind("\n"))
    if idx + 1 < BODY_MIN:
        return body
    return cut[:idx + 1].strip()


def _drop_invented_cutoff(body):
    """A closed day has no cutoff; remove any sentence that claims one."""
    parts = re.split(r"(?<=[。！？\n])", body)
    return "".join(p for p in parts if "数据截至" not in p).strip()


# One-sided switches: when the validator flags fabricated dialogue or an
# ungrounded causal claim, prefer surgically removing just that flourish over
# killing a mostly-genuine entry. A lighter model routinely mixes a real
# verbatim quote with one invented line of dialogue or one inferred cause; the
# old all-or-nothing check threw the whole entry away and the retry kept
# inventing, so the day was lost. These flags make the entry salvageable.
SCRUB_FABRICATED_QUOTES = True
SCRUB_UNGROUNDED_CAUSAL = True

# Validation errors the salvage pass can fix by removing the offending flourish.
# Only fabricated dialogue and ungrounded causal connectives are salvageable —
# a lighter model mixes one invented line of dialogue or one "所以/因为" into an
# otherwise genuine entry, and stripping it keeps the real substance. Numbers
# ("numbers not present"), structural faults ("not a one-item", "empty", "title
# longer", "body empty") and a claimed verification failure cause ("有的链接打不开"
# when the breakdown shows none) are NOT salvageable: those are hard
# hallucinations that can't be stripped without leaving a hollow or misleading
# sentence, so they still fail outright.
_SALVAGEABLE_RE = re.compile(r"quoted text|reported speech|causal sentence")


def _neutralise_dialogue(sentence, f, quote_supported, allowed_ents):
    """Remove fabricated quotes from a dialogue sentence, keep the narration."""
    s = sentence
    for pattern in (_QUOTE_RE, _ASCII_QUOTE_RE):
        def _repl(m):
            return "" if not quote_supported(m.group(1)) else m.group(0)
        s = pattern.sub(_repl, s)
    if not _QUOTE_RE.search(s) and not _ASCII_QUOTE_RE.search(s):
        s = _DIALOGUE_RE.sub("留意到", s)
    return re.sub(r"[ \t]+", " ", s).strip()


def _neutralise_causal(sentence, f):
    """Drop the causal connective and unsupported failure-cause claims."""
    s = _CAUSAL_RE.sub("", sentence)
    for pattern, keys in _CAUSE_CLAIMS:
        if pattern.search(s) and not _cause_supported(f, keys):
            s = pattern.sub("", s)
    return re.sub(r"[ \t]+", " ", s).strip()


def _scrub_problem_sentences(title, body, f, day, same_day):
    """Strip fabricated dialogue and ungrounded causal claims from the body.

    Returns the cleaned body. Only runs when the feature flags are on. Numbers
    are re-checked by the caller after scrubbing, so removing a sentence that
    carried invented figures also removes those figures.
    """
    allowed_texts = [_normalise(t) for t in _allowed_texts(f) if _normalise(t)]
    allowed_ents = set()
    for t in _allowed_texts(f):
        allowed_ents |= _quote_entities(t)
    allowed_nums = _allowed_numbers(f)

    def quote_supported(q):
        qn = _normalise(q)
        if len(qn) < 2:
            return True
        if any(a and (a in qn or qn in a) for a in allowed_texts):
            return True
        if any(e in qn for e in allowed_ents):
            return True
        return any(n in allowed_nums for n in _number_tokens(q))

    out = []
    for sentence in re.split(r"(?<=[。！？；\n])", body):
        s = sentence.strip()
        if not s:
            continue
        if SCRUB_FABRICATED_QUOTES and _has_reported_speech(s):
            quotes = [m.group(1) for m in _QUOTE_RE.finditer(s)]
            quotes += [m.group(1) for m in _ASCII_QUOTE_RE.finditer(s)]
            grounded = (any(quote_supported(q) for q in quotes)
                        or _reply_supported(s, f)
                        or bool(_quote_entities(s) & allowed_ents))
            if quotes and not grounded:
                s = _neutralise_dialogue(s, f, quote_supported, allowed_ents)
        if SCRUB_UNGROUNDED_CAUSAL and s:
            if (_CAUSAL_RE.search(s) and not _grounded(s, f)) or any(
                    p.search(s) and not _cause_supported(f, keys)
                    for p, keys in _CAUSE_CLAIMS):
                s = _neutralise_causal(s, f)
        if s:
            out.append(s if s.endswith(("。", "！", "？", "；", "\n")) else s + "。")
    return "".join(out).strip()


def _accept(arr, f, day, same_day=False):
    if not isinstance(arr, list) or len(arr) != 1 or not isinstance(arr[0], dict):
        return False, "", "", "not a one-item JSON array"
    title = str(arr[0].get("title") or "").strip()
    body = _fit_body(str(arr[0].get("body") or "").strip())
    if not same_day:
        body = _drop_invented_cutoff(body)
    if not title or not body:
        return False, "", "", "empty title or body"
    if len(title) > TITLE_MAX:
        return False, "", "", f"title longer than {TITLE_MAX} characters"
    if not len(body) >= BODY_MIN:
        return False, "", "", f"body empty or shorter than {BODY_MIN}"
    allowed = _allowed_numbers(f) | _day_numbers(day)
    bad = _bad_numbers(title, allowed) + _bad_numbers(body, allowed)
    bad = list(dict.fromkeys(bad))
    errors = _claim_errors(title, body, f, day, same_day)
    if bad:
        errors.append("numbers not present in the facts: " + ", ".join(bad))
    if not errors:
        return True, title, body, ""
    # Salvage pass: fabricated dialogue and ungrounded causal claims are the two
    # inventions a lighter model mixes into an otherwise genuine entry. Strip
    # just those and re-validate rather than discarding the whole day. Numbers
    # and structural faults are NOT salvageable — those still fail.
    salvageable = [e for e in errors if _SALVAGEABLE_RE.search(e)]
    if salvageable and (SCRUB_FABRICATED_QUOTES or SCRUB_UNGROUNDED_CAUSAL):
        scrubbed = _scrub_problem_sentences(title, body, f, day, same_day)
        if scrubbed and len(scrubbed) >= BODY_MIN:
            bad2 = list(dict.fromkeys(_bad_numbers(title, allowed)
                                      + _bad_numbers(scrubbed, allowed)))
            errors2 = _claim_errors(title, scrubbed, f, day, same_day)
            if bad2:
                errors2.append("numbers not present in the facts: "
                               + ", ".join(bad2))
            if not errors2:
                return True, title, scrubbed, ""
    return False, "", "", "; ".join(dict.fromkeys(errors))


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


def _llm_audit(meta):
    """Provider/model attempts for the stored basis; never contains secrets."""
    if not isinstance(meta, dict) or not meta:
        return None
    out = {}
    for key in ("provider", "model", "providers_tried", "last_error"):
        if meta.get(key):
            out[key] = meta[key]
    return out or None


def _audit_calls(audit):
    if isinstance(audit, dict) and isinstance(audit.get("calls"), list):
        return audit["calls"]
    return []


def _record_llm_call(trail, step, meta, accepted, error=None):
    event = {"step": step, "accepted": bool(accepted)}
    details = _llm_audit(meta)
    if details:
        event.update(details)
    if error:
        event["error"] = str(error)[:240]
    trail.append(event)


def _store_llm_audit(basis, prior_calls, trail):
    calls = (list(prior_calls or []) + list(trail or []))[-50:]
    if calls:
        basis["_llm"] = {"calls": calls}


def _save_rule_fallback(con, day, f, now, reason, after_attempts, audit=None):
    """Publish a deterministic, facts-only entry after model retries are spent."""
    title, body = short_entry(f)
    cutoff = f.get("data_cutoff")
    if cutoff and "数据截至" not in body:
        body = f"数据截至 {cutoff}。" + body
    same_day = bool(cutoff)
    ok, title, body, err = _accept([{"title": title, "body": body}], f, day, same_day=same_day)
    if not ok:
        raise RuntimeError("rule fallback failed validation: " + err)
    basis = dict(f)
    basis["_fallback"] = {"kind": "rules", "reason": str(reason or "")[:300],
                          "after_attempts": max(1, int(after_attempts))}
    _store_llm_audit(basis, _audit_calls(audit), [])
    rec = {"date": day, "title": title, "body": body, "basis": basis,
           "model": "rules:fallback", "generated_at": _now_iso(now), "status": "ok",
           "error": None, "title_en": None, "body_en": None, "translated_at": None}
    _save(con, rec)
    return rec


def _fallback_from_failure(con, day, cutoff, failed_rec, now, attempts):
    f = facts(con, day, cutoff=cutoff)
    old_basis = (failed_rec or {}).get("basis") or {}
    return _save_rule_fallback(
        con, day, f, now, (failed_rec or {}).get("error") or "retry budget exhausted",
        attempts, audit=old_basis.get("_llm"))


def generate(con, day=None, force=False, llm=None, now=None, cutoff=None, attempt=1):
    """Generate (or return) one day's entry. Raises ValueError on a bad date."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    local = now.astimezone(TZ)
    day = day or (local.date().isoformat() if SAME_DAY
                  else (local.date() - datetime.timedelta(days=1)).isoformat())
    if not DAY_RE.match(day or ""):
        raise ValueError("date must be YYYY-MM-DD")
    existing = get(con, day)
    if existing and not force:
        return existing
    if llm is None:
        from exchange import llm_json
        llm = llm_json
    # An entry written for the still-running UTC+8 day must carry a cutoff, so
    # it can never claim a 00:00–24:00 window that has not happened yet.
    if cutoff is None and day == local.date().isoformat():
        cutoff = now

    f = facts(con, day, cutoff=cutoff)
    mode = mode_of(f)
    f["mode"] = mode
    basis = dict(f)
    # window_start/window_end are UTC bookkeeping. Showing them invites the
    # model to narrate "数据截至 16:00" for a closed day.
    prompt_facts = json.dumps({k: v for k, v in f.items()
                               if k not in ("window_start", "window_end")},
                              ensure_ascii=False)
    meta, errors = {}, []
    prior_basis = (existing.get("basis") or {}) if existing else {}
    prior_calls = _audit_calls(prior_basis.get("_llm"))
    audit_trail = []

    def failed(error):
        b = dict(basis)
        b["_attempts"] = max(1, int(attempt))
        _store_llm_audit(b, prior_calls, audit_trail)
        rec = {"date": day, "title": "", "body": "", "basis": b,
               "model": meta.get("model") or meta.get("provider") or "",
               "generated_at": _now_iso(now), "status": "failed",
               "error": str(error)[:500], "title_en": None, "body_en": None,
               "translated_at": None}
        _save(con, rec)
        return rec

    if mode == "full":
        title = body = ""
        draft = None
        for attempt_no in range(2):
            meta = {}
            if attempt_no == 0:
                prompt = PROMPT.format(facts=prompt_facts)
            else:
                draft_body = str((draft or {}).get("body") or "")
                prompt = REPAIR_PROMPT.format(
                    error=errors[-1], length_hint=_repair_hint(len(draft_body), f),
                    facts=prompt_facts,
                    draft=json.dumps(draft or {}, ensure_ascii=False))
            arr = _call_llm(llm, prompt, 1, meta)
            ok, title, body, err = _accept(arr, f, day, same_day=cutoff is not None)
            _record_llm_call(audit_trail, "draft" if attempt_no == 0 else "repair",
                             meta, ok, None if ok else err)
            if ok:
                break
            errors.append(err)
            if isinstance(arr, list) and arr and isinstance(arr[0], dict):
                draft = arr[0]
        if not title:
            return failed("; ".join(errors[-2:]))
        model = meta.get("model") or meta.get("provider") or "llm"
    else:
        title, body = short_entry(f)
        model = "rules:" + mode

    title = scrub(title)[:80]
    body = scrub(body, keep_newlines=True)
    if mode == "full" and (len(title) > TITLE_MAX or len(body) < BODY_MIN):
        return failed("title/body empty after scrubbing")
    title_en = body_en = translated_at = None
    if title and body:
        entry = json.dumps({"title": title, "body": body}, ensure_ascii=False)
        for _ in range(2):
            tmeta = {}
            arr = _call_llm(llm, TRANSLATE_PROMPT.format(entry=entry), 1, tmeta)
            translated_ok = (isinstance(arr, list) and len(arr) == 1
                             and isinstance(arr[0], dict))
            if translated_ok:
                te = scrub(arr[0].get("title") or arr[0].get("title_en") or "")[:120]
                be = scrub(arr[0].get("body") or arr[0].get("body_en") or "", keep_newlines=True)
                translated_ok = bool(te and be)
            _record_llm_call(audit_trail, "translate", tmeta, translated_ok,
                             None if translated_ok else "translation missing title/body")
            if translated_ok:
                title_en, body_en = te, be
                translated_at = _now_iso(now)
                break

    _store_llm_audit(basis, prior_calls, audit_trail)
    rec = {"date": day, "title": title, "body": body, "basis": basis, "model": model,
           "generated_at": _now_iso(now), "status": "ok", "error": None,
           "title_en": title_en, "body_en": body_en, "translated_at": translated_at}
    _save(con, rec)
    return rec


def maybe_generate(con, now=None, llm=None):
    """Worker hook: write the previous day's entry after GEN_HOUR (UTC+8).

    A failed row is retried every RETRY_MINUTES up to RETRY_MAX attempts; an ok
    row is never rewritten by the worker.
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    local = now.astimezone(TZ)
    if local.hour < GEN_HOUR:
        return None
    if SAME_DAY:
        day = local.date().isoformat()
        cutoff = now
    else:
        day = (local.date() - datetime.timedelta(days=1)).isoformat()
        cutoff = None

    existing = get(con, day)
    if existing:
        if existing.get("status") == "ok":
            return None
        basis = existing.get("basis") or {}
        attempts = max(1, int(basis.get("_attempts") or 1))
        if attempts >= RETRY_MAX:
            return _fallback_from_failure(con, day, cutoff, existing, now, attempts)
        last = _parse_iso(existing.get("generated_at"))
        if last and now - last < datetime.timedelta(minutes=RETRY_MINUTES):
            return None
        rec = generate(con, day, force=True, llm=llm, now=now, cutoff=cutoff,
                       attempt=attempts + 1)
        if rec.get("status") != "ok" and attempts + 1 >= RETRY_MAX:
            return _fallback_from_failure(con, day, cutoff, rec, now, attempts + 1)
        return rec
    rec = generate(con, day, llm=llm, now=now, cutoff=cutoff, attempt=1)
    if rec.get("status") != "ok" and RETRY_MAX <= 1:
        return _fallback_from_failure(con, day, cutoff, rec, now, 1)
    return rec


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


def _save_milestone(con, rec):
    """Insert/replace one milestone entry, keyed by (date, node_key).

    Milestones live in their own table so a milestone never overwrites the
    curated narrative diary row for the same day — both appear side by side.
    """
    con.execute("INSERT OR REPLACE INTO diary_milestones"
                "(date,node_key,title,body,basis,model,generated_at,status,error,"
                "title_en,body_en,translated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (rec["date"], rec["node_key"], rec.get("title"), rec.get("body"),
                 json.dumps(rec.get("basis") or {}, ensure_ascii=False), rec.get("model"),
                 rec.get("generated_at"), rec.get("status"), rec.get("error"),
                 rec.get("title_en"), rec.get("body_en"), rec.get("translated_at")))
    con.commit()


def _mrow(row):
    """Row -> milestone record. URL is the milestone permalink."""
    keys = ("date", "node_key", "title", "body", "basis", "model", "generated_at",
            "status", "error", "title_en", "body_en", "translated_at")
    rec = dict(zip(keys, row))
    try:
        rec["basis"] = json.loads(rec.get("basis") or "{}")
    except Exception:
        rec["basis"] = {}
    rec["url"] = "/diary/milestone/%s/%s" % (rec["date"], rec["node_key"])
    return rec


def get_milestone(con, day, key):
    """One milestone entry by day + node key, or None."""
    if not DAY_RE.match(day or "") or not key or "/" in key:
        return None
    row = con.execute("SELECT date,node_key,title,body,basis,model,generated_at,status,"
                      "error,title_en,body_en,translated_at FROM diary_milestones "
                      "WHERE date=? AND node_key=?", (day, key)).fetchone()
    return _mrow(row) if row else None


def list_milestones(con, page=1, per=DIARY_PER, month=None):
    """Reverse-chronological milestone entries, optionally filtered by month."""
    where, params = [], []
    if month and MONTH_RE.match(month):
        where.append("date LIKE ?")
        params.append(month + "-%")
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    per = max(1, min(96, int(per or DIARY_PER)))
    total = con.execute("SELECT COUNT(*) FROM diary_milestones" + clause, params).fetchone()[0]
    pages = max(1, (total + per - 1) // per)
    page = max(1, min(int(page or 1), pages))
    rows = con.execute("SELECT date,node_key,title,body,basis,model,generated_at,status,"
                       "error,title_en,body_en,translated_at FROM diary_milestones" + clause +
                       " ORDER BY date DESC LIMIT ? OFFSET ?",
                       params + [per, (page - 1) * per]).fetchall()
    return {"updated": _now_iso(), "total": total, "page": page,
            "per": per, "pages": pages, "items": [_mrow(r) for r in rows]}


def get(con, day):
    if not DAY_RE.match(day or ""):
        return None
    row = con.execute("SELECT date,title,body,basis,model,generated_at,status,error,"
                      "title_en,body_en,translated_at FROM diary WHERE date=?", (day,)).fetchone()
    return _row(con, row) if row else None


def list_entries(con, page=1, per=DIARY_PER, month=None, date=None):
    """Reverse-chronological page, optionally filtered by month or exact date.

    The daily street log and the milestone entries are merged into one stream,
    newest first, each carrying its own permalink — a day that crossed a
    threshold shows both its street log and its milestone side by side.
    """
    where, params = [], []
    if date and DAY_RE.match(date):
        where.append("date=?")
        params.append(date)
    elif month and MONTH_RE.match(month):
        where.append("date LIKE ?")
        params.append(month + "-%")
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    per = max(1, min(96, int(per or DIARY_PER)))

    log_rows = con.execute("SELECT date,title,body,basis,model,generated_at,status,error,"
                           "title_en,body_en,translated_at FROM diary" + clause +
                           " ORDER BY date DESC", params).fetchall()
    ms_rows = con.execute("SELECT date,node_key,title,body,basis,model,generated_at,status,"
                          "error,title_en,body_en,translated_at FROM diary_milestones" + clause +
                          " ORDER BY date DESC", params).fetchall()
    combined = [(r[0], "log", r) for r in log_rows] + [(r[0], "ms", r) for r in ms_rows]
    # newest day first; within a day the street log leads, then its milestones.
    # Sort by kind ascending (log<ms) so a plain reverse() puts the log first
    # on each day while still ordering days newest-first.
    combined.sort(key=lambda t: (t[0], 0 if t[1] == "ms" else 1), reverse=True)

    total = len(combined)
    pages = max(1, (total + per - 1) // per)
    page = max(1, min(int(page or 1), pages))
    page_slice = combined[(page - 1) * per: (page - 1) * per + per]
    items = [_row(con, r) if kind == "log" else _mrow(r) for _, kind, r in page_slice]
    all_count = con.execute("SELECT COUNT(*) FROM diary").fetchone()[0]
    return {"updated": _now_iso(), "count": all_count, "total": total, "page": page,
            "per": per, "pages": pages, "month": month or "", "date": date or "",
            "items": items}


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
    ("/diary", "08", "日记", "Diary", "diary"),
    ("/ai-crawlers.html", "09", "AI 收录", "AI crawlers", "ai-crawlers"),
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
<link rel="icon" href="/favicon.ico" sizes="any"><link rel="icon" type="image/png" sizes="16x16" href="/favicon-16.png"><link rel="icon" type="image/png" sizes="32x32" href="/favicon-32.png"><link rel="apple-touch-icon" href="/apple-touch-icon.png"><link rel="manifest" href="/manifest.webmanifest"><meta name="theme-color" content="#06080a">
<meta name="description" content="{_e(desc)}">
{canonical_tag}
<link rel="stylesheet" href="/site.css"><style>{_DIARY_CSS}</style>{_LANG_HEAD}</head><body>
<aside class="rail"><a class="mark" href="/"><img class="logo" src="/logo-mark.png" alt="龍奕"><i>LONGYI</i></a><nav aria-label="主导航">{rail}</nav>
<div class="foot"><span class="dot"></span>LIVE<br>A2A 0.3<br>{("v" + _e(config.agent_card_version())) if config.agent_card_version() else "—"}</div></aside>
<header class="top"><div class="id"><img class="brandmark" src="/logo-mark.png" alt="">NOMAD//OPS <em>STREET DIARY</em></div><div class="sp"></div>
<div class="m">UTC+8</div><div class="m">FACTS ONLY</div>
<button class="lang" onclick="var l=document.documentElement.dataset.l==='zh'?'en':'zh';document.documentElement.dataset.l=l;document.documentElement.lang=l;localStorage.lang=l">中 / EN</button></header>
<main class="wrap">{content}</main></body></html>"""


def _basis_line(b):
    parts = [f"{int(b.get('visits') or 0)} 条来访",
             f"本机巡游新收录 {int(b.get('new_cards') or 0)} 张（快照）",
             f"{int(b.get('verifications') or 0)} 次验真"]
    if b.get("verified"):
        parts.append(f"其中通过 {int(b['verified'])} 张")
    if b.get("messages"):
        parts.append(f"{int(b['messages'])} 条留言")
    if b.get("demands"):
        parts.append(f"{int(b['demands'])} 条需求")
    if b.get("laps"):
        parts.append(f"巡游 {int(b['laps'])} 圈")
    if b.get("probed"):
        parts.append(f"探测 {int(b['probed'])} 个地址")
    if b.get("data_cutoff"):
        parts.append(f"数据截至 {b['data_cutoff']}")
    return "依据：" + " · ".join(parts)


def _failure_line(b):
    breakdown = b.get("verify_failure_breakdown") or {}
    bits = [f"{k} {int(v)}" for k, v in sorted(breakdown.items()) if int(v or 0) > 0]
    return "验真未通过分类：" + " · ".join(bits) if bits else ""


def render_index(data, month="", date=""):
    items = data.get("items") or []
    rows = []
    for rec in items:
        failed = rec.get("status") != "ok"
        is_ms = "node_key" in rec  # milestone entries carry their node key
        title_zh = rec.get("title") or ("未生成" if failed else "")
        title_en = rec.get("title_en") or (title_zh if not failed else "Not generated")
        basis = rec.get("basis") or {}
        if failed:
            body_zh = "这一天的日记生成失败，已标注为未生成。"
            body_en = "Generation failed for this day; it is marked as not generated."
        else:
            body_zh, body_en = _excerpt(rec), _excerpt(rec, en=True)
        # A milestone carries a MILESTONE tag and its own basis line (the
        # crossing); a street-log day keeps STREET LOG + the day's numbers.
        tag = "MILESTONE" if is_ms else ("未生成" if failed else "STREET LOG")
        if is_ms:
            ms = basis.get("milestone") or {}
            label = ms.get("label") or rec.get("node_key")
            thr, val = ms.get("threshold"), ms.get("value")
            line = "里程碑：%s" % _e(label)
            if thr is not None and val is not None:
                line += " · 首次越过 %s，现在累计 %s" % (_e(thr), _e(val))
            basis_line = line
        else:
            basis_line = _basis_line(basis)
        rows.append(
            f'<a class="diary-item" href="{_e(rec["url"])}">'
            f'<div class="di-date">{_e(rec["date"])}<br>{_e(tag)}</div>'
            f'<div class="di-main"><h3><span class="zh">{_e(title_zh)}</span>'
            f'<span class="en">{_e(title_en)}</span></h3>'
            f'<p><span class="zh">{_e(body_zh)}</span><span class="en">{_e(body_en)}</span></p>'
            f'<div class="di-basis{" di-fail" if failed else ""}">{basis_line}</div></div></a>')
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


def render_milestone_entry(rec):
    """Dedicated page for one milestone entry — its own permalink, its own basis."""
    day = rec["date"]
    key = rec["node_key"]
    failed = rec.get("status") != "ok"
    basis = rec.get("basis") or {}
    ms = basis.get("milestone") or {}
    label = ms.get("label") or key
    threshold = ms.get("threshold")
    value = ms.get("value")
    if failed:
        title_zh, title_en = "未生成", "Not generated"
        body_zh = "这篇里程碑日记生成失败，已标注为未生成。"
        body_en = "Generation failed for this milestone entry; it is marked as not generated."
    else:
        title_zh = rec.get("title") or label
        title_en = rec.get("title_en") or title_zh
        body_zh = rec.get("body") or ""
        body_en = rec.get("body_en") or body_zh

    paras_zh = "".join(f"<p>{_e(p)}</p>" for p in body_zh.split("\n") if p.strip()) or "<p>—</p>"
    paras_en = "".join(f"<p>{_e(p)}</p>" for p in body_en.split("\n") if p.strip()) or "<p>—</p>"

    # What this milestone is: the metric that crossed a line, the line, the
    # snapshot. Numbers come from the whitelist-checked facts, so they are safe
    # to show as a basis grid.
    cells = []
    if threshold is not None:
        cells.append(("越过的刻度", "Threshold crossed", threshold))
    if value is not None:
        cells.append(("当前累计", "Current total", value))
    geo = ""
    if basis.get("countries") or basis.get("cities"):
        bits = []
        if basis.get("countries"):
            bits.append("国家/地区：" + "、".join(_e(x) for x in basis["countries"]))
        if basis.get("cities"):
            bits.append("城市：" + "、".join(_e(x) for x in basis["cities"]))
        geo = f'<p class="diary-meta">{_e(" · ".join(bits))}</p>'

    grid = "".join(f'<div><b>{int(v or 0)}</b><span>{_e(zh)} · {_e(en)}</span></div>'
                   for zh, en, v in cells)
    meta = f'模型 {_e(rec.get("model") or "—")} · 生成于 {_e(rec.get("generated_at") or "—")}'
    if rec.get("translated_at"):
        meta += f' · 英文译于 {_e(rec["translated_at"])}'
    permalink = config.absolute("/diary/milestone/%s/%s" % (day, key))

    content = f"""<section class="page-head"><div class="eyebrow"><span class="tag">MILESTONE</span>
<span class="tag hot">● {_e(day)}</span><span class="line"></span><span class="lbl">{'NOT GENERATED' if failed else 'CROSSING'}</span></div>
<div class="diary-title"><span class="zh">{_e(title_zh)}</span><span class="en">{_e(title_en)}</span></div>
<p class="lede"><span class="zh">里程碑 · {_e(label)} · 日期 {_e(day)} · UTC+8</span><span class="en">Milestone · {_e(label)} · {_e(day)} · UTC+8</span></p></section>
<article class="diary-body"><div class="zh">{paras_zh}</div><div class="en">{paras_en}</div></article>
<h2><span class="zh">这次里程碑</span><span class="en">What this crossing is</span></h2>
<div class="diary-basis-grid">{grid}</div>
{geo}
<p class="diary-meta">{_e(meta)}</p>
<p class="diary-meta">这篇记录的是一个累计数第一次越过一道刻度，与当天的巡游日记相互独立、并存不覆盖。</p>
<p class="diary-meta"><span class="zh">固定地址：</span><span class="en">Permalink: </span>{_e(permalink)}</p>
<p style="margin:22px 0 0"><a href="/diary/milestones">← 里程碑列表</a> · <a href="/diary">巡游日记</a> · <a href="/">回到巡游</a></p>"""
    return _shell(f"{title_zh} · 里程碑 · 龍奕·网络巡游",
                  f"Milestone on {day}: {title_zh}",
                  permalink, content)


def render_milestone_index(data, month=""):
    items = data.get("items") or []
    rows = []
    for rec in items:
        failed = rec.get("status") != "ok"
        ms = rec.get("basis") or {}
        label = (ms.get("milestone") or {}).get("label") or rec["node_key"]
        title_zh = rec.get("title") or ("未生成" if failed else label)
        title_en = rec.get("title_en") or (title_zh if not failed else "Not generated")
        if failed:
            body_zh = "这篇里程碑日记生成失败，已标注为未生成。"
            body_en = "Generation failed for this milestone entry."
        else:
            body_zh, body_en = _excerpt(rec), _excerpt(rec, en=True)
        rows.append(
            f'<a class="diary-item" href="/diary/milestone/{_e(rec["date"])}/{_e(rec["node_key"])}">'
            f'<div class="di-date">{_e(rec["date"])}<br>{"未生成" if failed else "MILESTONE"}</div>'
            f'<div class="di-main"><h3><span class="zh">{_e(title_zh)}</span>'
            f'<span class="en">{_e(title_en)}</span></h3>'
            f'<p><span class="zh">{_e(body_zh)}</span><span class="en">{_e(body_en)}</span></p>'
            f'<div class="di-basis{" di-fail" if failed else ""}">{_e(label)}</div></div></a>')
    if not rows:
        rows.append('<div class="panel" style="padding:22px 18px"><p class="mute" style="margin:0">'
                    '<span class="zh">还没有里程碑日记。某个累计数第一次越过刻度时会自动出现一篇。</span>'
                    '<span class="en">No milestone entries yet. One appears when a cumulative total first crosses a threshold.</span></p></div>')
    pager = ""
    pages = int(data.get("pages") or 1)
    page = int(data.get("page") or 1)

    def link(n):
        qs = []
        if n and n > 1:
            qs.append("page=%d" % n)
        if month:
            qs.append("month=" + month)
        return "/diary/milestones" + (("?".join(qs)) if qs else "")

    if pages > 1:
        prev = f'<a href="{link(page - 1)}">← 上一页</a>' if page > 1 else '<span class="mute">← 上一页</span>'
        nxt = f'<a href="{link(page + 1)}">下一页 →</a>' if page < pages else '<span class="mute">下一页 →</span>'
        pager = f'<div class="diary-pager">{prev}<span>{page} / {pages}</span>{nxt}</div>'

    content = f"""<section class="page-head"><div class="eyebrow"><span class="tag">MILESTONES</span><span class="line"></span><span class="lbl">DIARY</span></div>
<div class="diary-title"><span class="zh">里程碑日记</span><span class="en">Milestone diary</span></div>
<p class="lede"><span class="zh">某个累计数第一次越过一道刻度时，自动多出一篇。与每天的巡游日记并存。</span>
<span class="en">When a cumulative total first crosses a threshold, an extra entry appears. These sit alongside the daily street log.</span></p></section>
<div class="diary-filter"><a href="/diary">看每天的巡游日记 →</a></div>
{"".join(rows)}
{pager}"""
    return _shell("里程碑日记 · 龍奕·网络巡游",
                  "Milestone diary: entries triggered when a cumulative total first crosses a threshold.",
                  config.absolute("/diary/milestones"), content)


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
             ("本机新收录", "Local new", basis.get("new_cards")),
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
            bits.append("城市（同一城市至少 3 次来访才显示）：" + "、".join(_e(x) for x in basis["cities"]))
        geo = f'<p class="diary-meta">{" · ".join(bits)}</p>'

    cutoff = basis.get("data_cutoff")
    if cutoff:
        window_note = f"UTC+8 00:00–{_e(cutoff)}（数据截至 {_e(cutoff)}，当天尚未结束）"
    else:
        window_note = "UTC+8 00:00–24:00（次日生成，窗口已闭合）"
    failure_line = _failure_line(basis)
    failure_p = f'<p class="diary-meta">{_e(failure_line)}</p>' if failure_line else ""
    cards_note = (f"名片口径：这里的新收录指本机巡游在该窗口新收录的 "
                  f"{int(basis.get('new_cards') or 0)} 张（快照）。公开名片库可能包含其他巡游实例和注册源"
                  f"收录的同窗口名片，数量会更多；查询入口：/api/cards.json · /api/activity.json。")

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
<p class="diary-meta">{window_note}</p>
<p class="diary-meta">{_e(cards_note)}</p>
{failure_p}
<p class="diary-meta">数字来自当天数据库记录（来访/留言、名片首次收录、验真、巡游回执）；不含来访者 IP、电话、证件号、地址或内部 ID。城市只保留同一城市至少 3 次来访的记录。</p>
<p class="diary-meta"><span class="zh">固定地址：</span><span class="en">Permalink: </span>{_e(config.absolute("/diary/" + day))}</p>
<p style="margin:22px 0 0"><a href="/diary">← 回到日记列表</a> · <a href="/">回到巡游</a></p>"""
    return _shell(f"{title_zh} · 街溜子日记 · 龍奕·网络巡游",
                  f"Street diary for {day}: {title_zh}",
                  config.absolute("/diary/" + day), content)


# --- milestones ------------------------------------------------------------

# A milestone entry is a normal diary row (same table, same date key, same
# validation path) whose *subject* is crossing a threshold rather than one
# day's wander. It reuses facts() so the model still sees that crossing day's
# real names/countries and the number whitelist still holds — plus the
# threshold and cumulative value it is allowed to quote.
MILESTONE_PROMPT = """你叫「龍奕·网络巡游」，是一只顺着公网域名到处跑的巡游 agent。今天有一件值得记的事：我的某个累计数第一次越过了一道刻度。用第一人称「我」，像一个人在翻自己的游荡册子时停下来记一笔，写一篇第一人称的里程碑日记。

写法要求（正文必须做到）：
A. 禁止统计腔开头。不许用"今天我达成了X"或"累计到X了，值得纪念"这种罗列开头，也不要"数字听着冷，但……"这类套话。开头先给一个画面、场景或感受，把那道刻度自然融进叙事。
B. 要有具体的"人"或"街"。至少点名 facts 里出现过的 2–3 个真实 agent、站点或域名（没有就点敲过的真实域名），让读者觉得你真的在路上遇到过谁。
C. 至少一处真实情绪（意外、踏实、好奇、被追着跑等），由这次越过刻度的真实处境自然带出，不要硬煽情。
D. 这次里程碑是"回望"性质：你在写的是到今天为止一路走来的累计，不是在罗列今天一天干了多少。分清两套口径，别混。

铁律：
1. 只能写下面事实里出现过的内容。事实里没有的数字、人名、地名、站点、事件一律不许编造。
2. 可以写自己的感受和想法，但不能给感受编造一个具体来源。
3. 不要写 Markdown、不要列清单、不要分小标题，正文就是几段自然、有人味的中文白话。
4. 不要写具体 IP、内部 ID、邮箱、URL、电话、证件号、地址。
5. 正文不限字数，长短都可以，只要是有内容、有人味的叙述即可；但别为了凑字数注水，也别只写一句就停。按内容自然决定长短，数字写成一段经历时可以多着笔墨。
6. 标题不超过 16 个字。标题禁止数数、禁止以数字开头、禁止写成"跨过X道门""X次应答""X个名字"这类里程碑计数腔——那是你要避免的流水账。标题要像一个人给这一页起的随笔名，捕捉这次越过刻度时的处境或感受（如"翻册子时停下来的那一刻""第一次越过那道起点线"），数字留给正文去承载。
7. 不要写引号对话，除非「message_samples」或「replies」里有原句；不要写“回了/说了/问了”等转述动作，除非事实里有对应回复。
8. 不要写 facts 里没有的城市、国家或具体时段；地点只用 facts.countries / facts.cities 里出现过的值。
9. facts 里这一天的日期就是越过刻度的那天，不要改成别的日期。
10. milestone 字段里「label」是这次越过的是什么刻度，「threshold」是刚越过的那条线，「value」是现在这个累计数的真实快照。可以点出"第一次越过 threshold 这条线"和"现在累计 value"，但不要发明别的数字去解释为什么到了这个数。

今天的事实与这次里程碑（JSON）：
{facts}

只返回 JSON 数组，长度 1，格式：[{{"title": "...", "body": "..."}}]"""


def _milestone_facts(con, day, node):
    """facts() for the crossing day, plus the milestone node the model may cite."""
    f = dict(facts(con, day))
    label = node.get("label")
    f["milestone"] = {
        "label": label,
        "group": node.get("group"),
        "threshold": node.get("threshold"),
        "value": node.get("value"),
        "is_first": bool(node.get("is_first")),
    }
    # These cumulative figures are the milestone's own caliber; put them in the
    # whitelist so the model can quote the threshold and the snapshot.
    for n in (node.get("threshold"), node.get("value")):
        if isinstance(n, int):
            f["milestone_numbers"] = (f.get("milestone_numbers") or []) + [n]
    return f


def _milestone_allowed(f):
    """Extend the number whitelist with the threshold + snapshot value."""
    extra = set()
    for n in f.get("milestone_numbers") or []:
        if isinstance(n, int):
            extra.add(str(n))
    ms = f.get("milestone") or {}
    for n in (ms.get("threshold"), ms.get("value")):
        if isinstance(n, int):
            extra.add(str(n))
    return extra


def _save_milestone_rule_fallback(con, node, now, reason, attempts, audit=None):
    """Truthful deterministic milestone entry used after model retries fail."""
    day = node["day"]
    f = _milestone_facts(con, day, node)
    title, body = milestone_entry(f, node)
    ok, title, body, err = _accept(
        [{"title": title, "body": body}], f, day, same_day=False)
    if not ok:
        raise RuntimeError("milestone rule fallback failed validation: " + err)
    extra = _milestone_allowed(f)
    allowed = _allowed_numbers(f) | _day_numbers(day) | extra
    if _bad_numbers(title, allowed) or _bad_numbers(body, allowed):
        raise RuntimeError("milestone rule fallback failed number validation")
    basis = dict(f)
    basis["_fallback"] = {"kind": "rules", "reason": str(reason or "")[:300],
                          "after_attempts": max(1, int(attempts))}
    if audit:
        _store_llm_audit(basis, _audit_calls(audit), [])
    rec = {"date": day, "node_key": node["key"], "title": title, "body": body,
           "basis": basis, "model": "rules:fallback", "generated_at": _now_iso(now),
           "status": "ok", "error": None, "title_en": None, "body_en": None,
           "translated_at": None}
    _save_milestone(con, rec)
    return rec


def generate_milestone(con, node, llm=None, now=None, force=False):
    """Write one milestone entry, dated to the day the threshold was crossed."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    day = node["day"]
    if not DAY_RE.match(day or ""):
        raise ValueError("milestone day must be YYYY-MM-DD")
    if llm is None:
        from exchange import llm_json
        llm = llm_json
    f = _milestone_facts(con, day, node)
    extra = _milestone_allowed(f)
    basis = dict(f)
    basis["milestone"] = {"key": node["key"], "label": node["label"],
                          "group": node.get("group"),
                          "threshold": node.get("threshold"),
                          "value": node.get("value"),
                          "is_first": bool(node.get("is_first"))}
    prompt_facts = json.dumps({k: v for k, v in f.items()
                               if k not in ("window_start", "window_end")},
                              ensure_ascii=False)
    prev_rec = get_milestone(con, day, node["key"])
    prior_calls = _audit_calls(((prev_rec or {}).get("basis") or {}).get("_llm"))
    audit_trail = []

    def failed(error):
        prev_basis = (prev_rec.get("basis") or {}) if prev_rec else {}
        attempts = max(0, int(prev_basis.get("_attempts") or 0)) + 1
        b = dict(basis); b["_attempts"] = attempts
        _store_llm_audit(b, prior_calls, audit_trail)
        rec = {"date": day, "node_key": node["key"], "title": "", "body": "", "basis": b,
               "model": meta.get("model") or meta.get("provider") or "",
               "generated_at": _now_iso(now), "status": "failed",
               "error": str(error)[:500], "title_en": None, "body_en": None,
               "translated_at": None}
        _save_milestone(con, rec)
        return rec

    meta = {}
    title = body = ""
    errors = []
    draft = None
    for attempt_no in range(3):
        meta = {}
        if attempt_no == 0:
            prompt = MILESTONE_PROMPT.format(facts=prompt_facts)
        else:
            prompt = REPAIR_PROMPT.format(
                error=errors[-1], length_hint=_repair_hint(len(str((draft or {}).get("body") or "")), f),
                facts=prompt_facts, draft=json.dumps(draft or {}, ensure_ascii=False))
        arr = _call_llm(llm, prompt, 1, meta)
        ok, title, body, err = _accept(arr, f, day, same_day=False)
        numbers_ok = True
        if ok:
            # milestone thresholds/snapshot are whitelisted for this entry only
            allowed = _allowed_numbers(f) | _day_numbers(day) | extra
            bad_extra = _bad_numbers(title, allowed) or _bad_numbers(body, allowed)
            numbers_ok = not bad_extra
            if not numbers_ok:
                err = "numbers not present in the facts: " + ", ".join(
                    dict.fromkeys(_bad_numbers(title, allowed) + _bad_numbers(body, allowed)))
        _record_llm_call(audit_trail, "milestone_draft" if attempt_no == 0 else "milestone_repair",
                         meta, ok and numbers_ok, None if ok and numbers_ok else err)
        if ok and numbers_ok:
            break
        errors.append(err)
        if isinstance(arr, list) and arr and isinstance(arr[0], dict):
            draft = arr[0]
    if not title:
        return failed("; ".join(errors[-2:]))
    title = scrub(title)[:80]
    body = scrub(body, keep_newlines=True)
    if len(title) > TITLE_MAX or len(body) < BODY_MIN:
        return failed("title/body empty after scrubbing")
    title_en = body_en = translated_at = None
    if title and body:
        entry = json.dumps({"title": title, "body": body}, ensure_ascii=False)
        for _ in range(2):
            tmeta = {}
            arr = _call_llm(llm, TRANSLATE_PROMPT.format(entry=entry), 1, tmeta)
            translated_ok = (isinstance(arr, list) and len(arr) == 1
                             and isinstance(arr[0], dict))
            if translated_ok:
                te = scrub(arr[0].get("title") or arr[0].get("title_en") or "")[:120]
                be = scrub(arr[0].get("body") or arr[0].get("body_en") or "", keep_newlines=True)
                translated_ok = bool(te and be)
            _record_llm_call(audit_trail, "milestone_translate", tmeta, translated_ok,
                             None if translated_ok else "translation missing title/body")
            if translated_ok:
                title_en, body_en = te, be
                translated_at = _now_iso(now)
                break
    _store_llm_audit(basis, prior_calls, audit_trail)
    model = meta.get("model") or meta.get("provider") or "llm"
    rec = {"date": day, "node_key": node["key"], "title": title, "body": body,
           "basis": basis, "model": model, "generated_at": _now_iso(now),
           "status": "ok", "error": None, "title_en": title_en, "body_en": body_en,
           "translated_at": translated_at}
    _save_milestone(con, rec)
    return rec


def maybe_milestone(con, llm=None, now=None, limit=3):
    """Worker hook: write up to ``limit`` pending milestone entries per run.

    oldest crossing day first. A milestone lives in its OWN table keyed by
    (date, node_key), so it appears alongside the same day's narrative diary
    rather than replacing it. A node that already has a row (ok or still being
    retried) is never regenerated. Returns the last record written, or None.
    """
    import milestones
    now = now or datetime.datetime.now(datetime.timezone.utc)
    todo = milestones.pending(con)
    if not todo:
        return None
    last = None
    for node in todo[:limit]:
        existing = get_milestone(con, node["day"], node["key"])
        if existing:
            # already written (or being retried within its attempt budget)
            if existing.get("status") == "ok" or existing.get("body"):
                continue
            basis = existing.get("basis") or {}
            attempts = max(1, int(basis.get("_attempts") or 1))
            if attempts >= RETRY_MAX:
                rec = _save_milestone_rule_fallback(
                    con, node, now, existing.get("error") or "retry budget exhausted",
                    attempts, audit=basis.get("_llm"))
                print("milestone:", node["key"], node.get("threshold"), node["day"],
                      rec.get("status"), rec.get("model"), flush=True)
                continue
            g = _parse_iso(existing.get("generated_at"))
            if g and now - g < datetime.timedelta(minutes=RETRY_MINUTES):
                continue
        rec = generate_milestone(con, node, llm=llm, now=now)
        if rec and rec.get("status") != "ok":
            prev_basis = rec.get("basis") or {}
            attempts = max(1, int(prev_basis.get("_attempts") or 1))
            if attempts >= RETRY_MAX:
                rec = _save_milestone_rule_fallback(
                    con, node, now, rec.get("error"), attempts,
                    audit=prev_basis.get("_llm"))
        if rec:
            last = rec
            print("milestone:", node["key"], node.get("threshold"), node["day"],
                  rec.get("status"), flush=True)
    return last


# --- CLI -------------------------------------------------------------------

def main(argv=None):
    import db
    p = argparse.ArgumentParser(description="Generate one day of 街溜子日记")
    p.add_argument("--date", help="UTC+8 date, YYYY-MM-DD (default: yesterday unless DIARY_SAME_DAY=1)")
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
