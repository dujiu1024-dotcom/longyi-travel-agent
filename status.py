"""One verification vocabulary for the worker, the API and every page.

A card is in exactly one of these states.  The rules that decide a state live
here so the crawler, the verifier and the static site cannot drift apart.

    verified            验真通过   an A2A message/send was answered
    self_described      仅自述     only a card, no handshake evidence
    non_a2a             MCP / 非 A2A   a known non-A2A agent protocol
    no_endpoint         无 A2A 端点   404/405/410, or an answer that is not A2A
    protocol_mismatch   协议不符      it answered, but version/method/skill mismatch
    invalid_endpoint    无效地址      not an absolute http(s) URL: terminal, no retry
    auth_required       需认证     401/403 or an auth challenge
    payment_required    付费墙/非 A2A  402 / x402, not shown to be A2A
    rate_limited        被限流     429
    transient           临时故障   5xx or a timeout, but the host was alive
    unreachable         网络不可达 2-3 consecutive failures across time points,
                                  at least one from the production network
    dormant             休眠       only self-description and no A2A for a long time
    self_node           自家节点   one of our own addresses
"""
from __future__ import annotations

import os
import re
import urllib.parse
from datetime import datetime, timedelta, timezone

# zh, en, colour, background, icon, one-sentence explanation (zh, en)
STATUS = {
    "verified": (
        "验真通过", "Verified", "#8ef0b0", "rgba(142,240,176,.07)", "✓",
        "对方在 A2A message/send 上回了话；这只证明它活着并会说 A2A，不代表输出质量。",
        "It answered an A2A message/send; that proves it is alive and speaks A2A, not that its output is good.",
    ),
    "self_described": (
        "仅自述", "Self-described", "#9aa8af", "rgba(93,108,116,.08)", "»",
        "只拿到了它自己的名片，还没有通话证据。",
        "Only its own card was seen; there is no handshake evidence yet.",
    ),
    "non_a2a": (
        "MCP / 非 A2A", "MCP / non-A2A", "#7fd1e0", "rgba(127,209,224,.08)", "◇",
        "端点说的是另一种 agent 协议（如 MCP JSON-RPC），不是 A2A。",
        "The endpoint speaks another agent protocol (such as MCP JSON-RPC), not A2A.",
    ),
    "no_endpoint": (
        "无 A2A 端点", "No A2A endpoint", "#ff9f6b", "rgba(255,159,107,.08)", "⊘",
        "有 404/405/410 或非 A2A 形状的实证；名片还在，但没有可调的 A2A 入口。",
        "Backed by 404/405/410 or a non-A2A shape: the card exists but no callable A2A endpoint does.",
    ),
    "protocol_mismatch": (
        "协议不符", "Protocol mismatch", "#a795ff", "rgba(167,149,255,.08)", "≠",
        "连上了、也回了话，但 A2A 版本、方法或技能对不上；不是没有端点。",
        "It answered, but the A2A version, method or skill does not match; this is not a missing endpoint.",
    ),
    "invalid_endpoint": (
        "无效地址", "Invalid endpoint", "#7d8b94", "rgba(125,139,148,.08)", "!",
        "名片给出的地址不是绝对的 http(s) URL（相对路径、mailto: 等），终态，不再重试。",
        "The card gives something that is not an absolute http(s) URL (relative path, mailto:, ...); terminal, no retry.",
    ),
    "auth_required": (
        "需认证", "Needs auth", "#ffd166", "rgba(255,209,102,.07)", "⚿",
        "端点存在，但要求凭据；本次没有带凭据去试。",
        "The endpoint exists but asks for credentials; the probe did not send any.",
    ),
    "payment_required": (
        "付费墙 / 非 A2A", "Paywall / non-A2A", "#e3b341", "rgba(227,179,65,.08)", "¤",
        "返回了 HTTP 402 / x402 付费墙；这不等于它是一个可用的 A2A 端点。",
        "It returned an HTTP 402 / x402 paywall; that does not show it is a working A2A endpoint.",
    ),
    "rate_limited": (
        "被限流", "Rate limited", "#e88bd0", "rgba(232,139,208,.08)", "⏱",
        "对方返回 429；我们按 Retry-After 和退避节奏稍后再试，不硬闯。",
        "It returned 429; we wait for Retry-After and our backoff instead of forcing in.",
    ),
    "transient": (
        "临时故障", "Temporary failure", "#ffb86b", "rgba(255,184,107,.08)", "△",
        "5xx、超时或连接中断；之前还活着，先按临时故障退避重试。",
        "5xx, a timeout or a broken connection; it was alive before, so retry with backoff.",
    ),
    "unreachable": (
        "网络不可达", "Unreachable", "#ff7b72", "rgba(255,123,114,.07)", "✕",
        "连续 2–3 次、跨不同时间点、且至少一次从生产网络探测都失败，才判定不可达。",
        "Marked unreachable only after 2–3 consecutive failures at different times, at least one from the production network.",
    ),
    "dormant": (
        "休眠", "Dormant", "#8b9bb4", "rgba(139,155,180,.08)", "☾",
        "长期只有自述、没有任何 A2A 通话；先休眠，等它再出现时重新检查。",
        "Long-term self-description with no A2A call at all; dormant until it appears again.",
    ),
    "self_node": (
        "自家节点", "Our own node", "#5eb8ff", "rgba(94,184,255,.08)", "⌂",
        "这是我们自己的域名或镜像，不参与对外验真统计。",
        "This is our own domain or mirror; it is excluded from outward verification counts.",
    ),
}

ORDER = ("verified", "self_described", "non_a2a", "no_endpoint", "protocol_mismatch",
         "invalid_endpoint", "auth_required", "payment_required", "rate_limited",
         "transient", "unreachable", "dormant", "self_node")

# Old five-bucket names still appear in stored cards and cached JSON.
LEGACY = {"ok": "verified", "self": "self_described", "down": "transient",
          "auth": "auth_required", "proto": "protocol_mismatch"}

SELF_HOSTS = {
    "longyiagent.online", "longyi-travel-agent.netlify.app",
    "dujiu1024-dotcom.github.io", "longyi-travel-agent",
}
SELF_HOSTS |= {h.strip().lower() for h in os.environ.get("SELF_HOSTS", "").split(",") if h.strip()}

DORMANT_DAYS = int(os.environ.get("DORMANT_DAYS", "30"))
BACKOFF_HOURS = (1, 6, 24, 72)
CROSS_TIME_SECONDS = int(os.environ.get("UNREACHABLE_CROSS_SECONDS", "1800"))


def is_self_url(url) -> bool:
    try:
        host = (urllib.parse.urlparse(str(url or "")).hostname or "").lower()
    except Exception:
        return False
    return bool(host) and (host in SELF_HOSTS or any(host.endswith("." + h) for h in SELF_HOSTS))


def is_http_url(url) -> bool:
    """An absolute http(s) address is the only thing we can probe."""
    try:
        p = urllib.parse.urlparse(str(url or "").strip())
        return p.scheme.lower() in ("http", "https") and bool(p.netloc)
    except Exception:
        return False


def key(value) -> str:
    """Normalise a stored/legacy status value to a canonical key."""
    v = str(value or "").strip()
    if v in STATUS:
        return v
    return LEGACY.get(v, "self_described")


def meta(value) -> dict:
    k = key(value)
    zh, en, color, bg, icon, explain_zh, explain_en = STATUS[k]
    return {"key": k, "zh": zh, "en": en, "color": color, "bg": bg, "icon": icon,
            "explain_zh": explain_zh, "explain_en": explain_en}


_NET = re.compile(
    r"timed out|timeout|connection|refused|reset by peer|name or service|getaddrinfo|"
    r"ssl|certificate|unreachable|no route|urlopen error|remote end closed|eof occurred|"
    r"temporary failure|network is down|broken pipe", re.I)


def _codes(attempts) -> list:
    out = []
    for a in attempts or []:
        c = a.get("http_status")
        if isinstance(c, int):
            out.append(c)
    return out


def _states(attempts) -> set:
    return {str(a.get("state") or "") for a in (attempts or [])}


REDIRECT_CODES = {301, 302, 303, 307, 308}


def _note_codes(note: str) -> set:
    """HTTP codes from an HTTP context only.

    A bare three-digit number is not a status: `x402Version` must not look like
    a 402 response, and prices must not look like 404s.
    """
    pat = re.compile(
        r"(?:\bHTTP\b[^0-9]{0,10}"
        r"|\b(?:GET|POST|PUT|DELETE|HEAD|OPTIONS|REST|A2A|message/send)\b[^0-9]{0,12}"
        r"|\bstatus\b[^0-9]{0,8})([1-5]\d{2})\b", re.I)
    return {int(m) for m in pat.findall(note or "")}


def _from_evidence(note: str, attempts, result=None) -> str:
    """Classify an ambiguous failure by the recorded HTTP codes and states.

    Status code wins over response shape: an HTML page served with 404 is an
    error page, not a non-A2A agent.  A protocol mismatch needs positive A2A
    evidence (a 2xx answer or an explicit -32601/-32602/-32009/skill signal).
    """
    note = str(note or "")
    low = note.lower()
    # A card GET 200 is not an A2A answer: only handshake attempts decide the
    # HTTP codes that classify the endpoint.
    tries = [a for a in (attempts or []) if a.get("phase") != "card"] or list(attempts or [])
    codes = set(_codes(tries)) | _note_codes(note)
    states = _states(tries)
    res = str(result or "")
    core = codes - REDIRECT_CODES
    has_2xx = any(200 <= c < 300 for c in core)
    failing = {c for c in core if not (200 <= c < 300)}
    blocked_only = bool(failing) and not has_2xx and failing <= {404, 405, 410}
    html_like = any(x in low for x in ("<!doctype", "<html", "<head", "<body"))
    signal = any(x in low for x in ("method not found", "-32601", "-32602", "-32009", "-32001",
                                    "unsupported method", "version not supported",
                                    "skill id required", "invalid params",
                                    "exactly_one_json_data_part_required", "json_data_part_required",
                                    "data part carrying", "requires a structured"))

    if 402 in codes or "payment_required" in states or "payment required" in low or low.startswith("payment"):
        return "payment_required"
    if 429 in codes or "rate_limited" in states or "rate limit" in low or "too many requests" in low:
        return "rate_limited"
    if (401 in codes or 403 in codes or "auth_required" in states
            or "authentication" in low or "www-authenticate" in low):
        return "auth_required"
    if any(500 <= c < 600 for c in core) or "server_error" in states:
        return "transient"
    # Pure 404/405/410 is a missing endpoint even when the body is HTML.
    if blocked_only:
        return "no_endpoint"
    # A recognised non-A2A protocol (MCP) outranks its own -32601 rejection:
    # speaking MCP is not an A2A protocol mismatch.
    if (res == "not_a2a" or "not_a2a" in states) and (has_2xx or not core):
        return "non_a2a"
    # A protocol signal (400 + -32602/-32009/skill) outranks a guessed path that
    # only returned no_endpoint.  Otherwise a real A2A answer is swallowed by 404.
    if res == "protocol_mismatch" or states & {"version", "method", "needs_skill"} or signal:
        # A 2xx answer qualifies even if another guessed shape was 404/405;
        # pure error pages never do.
        if (has_2xx or signal) and not blocked_only:
            return "protocol_mismatch"
    if ("no_endpoint" in states or res == "no_endpoint") and not has_2xx:
        return "no_endpoint"
    if html_like:
        if has_2xx:
            return "non_a2a"
        # 4xx/5xx HTML is handled by its status code above; no code is not 2xx.
    if codes and codes <= REDIRECT_CODES:
        return "no_endpoint"  # only redirects: no A2A endpoint at the advertised URL
    if any(x in low for x in ("no parseable agent card", "no a2a endpoint", "no usable a2a endpoint",
                              "no reachable interface", "no interface advertised",
                              "card advertises no endpoint", "card has no endpoint")):
        return "no_endpoint"
    if low.startswith("blocked: not a public"):
        return "no_endpoint"
    if failing and failing <= {400, 406, 415, 421, 422}:
        return "no_endpoint"  # it answered, but rejected every A2A shape
    if res == "invalid_card":
        return "no_endpoint"
    if res == "unreachable" or _NET.search(note) or "unreachable" in states:
        return "transient"
    if core:
        return "no_endpoint"
    if res == "failed":
        return "transient"
    return "transient"


def status_from(card: dict) -> str:
    """Base state from one card's stored exchange/probe evidence."""
    if not isinstance(card, dict):
        return "self_described"
    url = card.get("card_url") or card.get("endpoint") or ""
    # Check both fields: a valid card_url with a relative / mailto endpoint is
    # still unprobeable and must not be retried every hour.
    for candidate in (card.get("card_url"), card.get("endpoint")):
        if isinstance(candidate, str) and candidate.strip() and not is_http_url(candidate):
            return "invalid_endpoint"
    if is_self_url(url) or is_self_url(card.get("endpoint")):
        return "self_node"
    ex = str(card.get("exchange") or "pending")
    probe = card.get("probe") or {}
    note = str(card.get("exchange_note") or "")
    attempts = probe.get("attempts") or card.get("attempts") or []
    result = probe.get("result") or card.get("_result")

    if ex in ("sent", "verified"):
        return "verified"
    if ex == "pending":
        return "self_described"
    if ex == "invalid_endpoint":
        return "invalid_endpoint"
    if ex in ("needs_auth", "auth_required"):
        return "auth_required"
    if ex in ("not_a2a",):
        # A 404/405 HTML error page is not a non-A2A agent: re-check the codes.
        if attempts or note:
            return _from_evidence(note, attempts, result or "not_a2a")
        return "non_a2a"
    if ex in ("payment_required",):
        return "payment_required"
    if ex in ("rate_limited",):
        return "rate_limited"
    if ex == "no_endpoint":
        # Never keep a blanket "no endpoint": it needs 404/405/410 or a non-A2A
        # shape in the stored evidence, otherwise it is a transient failure.
        return _from_evidence(note, attempts, result)
    if ex in ("version", "method", "needs_skill", "proto", "protocol_mismatch"):
        # It answered, but only a 2xx A2A reply (or an explicit -326xx/skill
        # signal) makes this a protocol mismatch rather than a missing endpoint.
        return _from_evidence(note, attempts, "protocol_mismatch")
    if ex == "transient":
        return "transient"
    if ex in ("unreachable", "down"):
        return _from_evidence(note, attempts, result)
    # "error" is the legacy catch-all: never call it unreachable from one sample.
    return _from_evidence(note, attempts, result)


def _age_days(value) -> float | None:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() / 86400
    except Exception:
        return None


def _last_seen(card: dict):
    return card.get("exchanged_at") or card.get("last_seen") or card.get("first_seen")


def _dormant(card: dict, base: str) -> bool:
    if base != "self_described":
        return False
    age = _age_days(_last_seen(card))
    return age is not None and age >= DORMANT_DAYS


def network_unreachable(history) -> bool:
    """2–3 consecutive failures, at different times, one from production.

    `history` is newest-first and may contain the current attempt.  A single
    timeout is transient; only a short streak across real time points promotes
    it to unreachable.
    """
    streak = []
    for row in history or []:
        st = key(row.get("status") or row.get("outcome") or "")
        if st not in ("transient", "unreachable"):
            break
        streak.append(row)
        if len(streak) >= 3:
            break
    if len(streak) < 2:
        return False
    stamps = sorted({str(r.get("checked_at") or "") for r in streak if r.get("checked_at")})
    if len(stamps) < 2:
        return False
    try:
        t0 = datetime.fromisoformat(stamps[0].replace("Z", "+00:00"))
        t1 = datetime.fromisoformat(stamps[-1].replace("Z", "+00:00"))
        if (t1 - t0).total_seconds() < CROSS_TIME_SECONDS:
            return False
    except Exception:
        return False
    return any(str(r.get("network") or "") == "production" for r in streak)


def classify_card(card: dict, history=None) -> str:
    """The one function every caller uses to name a card's state."""
    base = status_from(card)
    if base == "transient" and history and network_unreachable(history):
        return "unreachable"
    if _dormant(card, base):
        return "dormant"
    return base


def retry_hours(value, fails: int = 1) -> int:
    k = key(value)
    if k in ("rate_limited", "transient"):
        return BACKOFF_HOURS[max(0, min(len(BACKOFF_HOURS) - 1, int(fails) - 1))]
    return {
        "verified": 168, "self_described": 72, "non_a2a": 168, "no_endpoint": 168,
        "protocol_mismatch": 168, "invalid_endpoint": 0,
        "auth_required": 720, "payment_required": 720,
        "unreachable": 72, "dormant": 336, "self_node": 0,
    }.get(k, 72)


def leading_failures(history) -> int:
    """How many consecutive transient/unreachable checks sit at the head."""
    n = 0
    for row in history or []:
        if key(row.get("status") or row.get("outcome") or "") in ("transient", "unreachable"):
            n += 1
        else:
            break
    return n


_ERROR_CLASS = re.compile(r"last_error_class=([A-Za-z0-9_.:%+-]+)")


def error_class_from_note(note) -> str:
    """The exception class the probe recorded (TimeoutError, URLError, ...)."""
    m = _ERROR_CLASS.search(str(note or ""))
    return m.group(1)[:80] if m else ""


def apply_health(card: dict, status_value, checked_at: str, note=None, error_class: str = "") -> dict:
    """Keep success/failure counters in step with the judged status.

    Written from the same classification that produced the badge, so
    `last_success_at` and `consecutive_failures` never drift from `status`.
    """
    k = key(status_value)
    if k == "verified":
        card["last_success_at"] = checked_at
    if k in ("transient", "unreachable"):
        card["consecutive_failures"] = int(card.get("consecutive_failures") or 0) + 1
    else:
        card["consecutive_failures"] = 0
    ec = str(error_class or "").strip() or error_class_from_note(note)
    if ec:
        card["last_error_class"] = ec[:80]
    elif k == "verified":
        card["last_error_class"] = ""
    card["last_checked"] = checked_at
    return card


def next_retry_at(value, checked_at, fails: int = 1) -> str:
    k = key(value)
    hours = retry_hours(k, fails)
    if not hours or k == "self_node":
        return ""
    try:
        dt = datetime.fromisoformat(str(checked_at).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except Exception:
        dt = datetime.now(timezone.utc)
    return (dt + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def next_retry_from(card: dict, history=None) -> str:
    """Next check time. `history` should include the attempt just recorded."""
    st = classify_card(card, history)
    return next_retry_at(st, _last_seen(card), leading_failures(history))


def network_name() -> str:
    """Where this probe ran; production failures count towards unreachable."""
    explicit = (os.environ.get("PROBE_NETWORK") or "").strip().lower()
    if explicit:
        return explicit
    base = (os.environ.get("PUBLIC_BASE_URL") or os.environ.get("SITE_BASE_URL") or "").lower()
    return "production" if "longyiagent.online" in base else "local"


def is_self_status(value) -> bool:
    return key(value) == "self_node"
