"""One verification vocabulary for the worker, the API and every page.

A card is in exactly one of these states.  The rules that decide a state live
here so the crawler, the verifier and the static site cannot drift apart.

    verified            验真通过   an A2A message/send was answered
    self_described      仅自述     only a card, no handshake evidence
    non_a2a             MCP / 非 A2A   a known non-A2A agent protocol
    no_endpoint         无 A2A 端点   404/405/410, or an answer that is not A2A
    auth_required       需认证     401/403 or an auth challenge
    payment_required    需付费     402 / x402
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
        "404/405/410，或应答不是可用的 A2A 形状；名片还在，但没有可调的 A2A 入口。",
        "404/405/410, or an answer that is not a usable A2A shape: the card exists but no callable A2A endpoint does.",
    ),
    "auth_required": (
        "需认证", "Needs auth", "#ffd166", "rgba(255,209,102,.07)", "⚿",
        "端点存在，但要求凭据；本次没有带凭据去试。",
        "The endpoint exists but asks for credentials; the probe did not send any.",
    ),
    "payment_required": (
        "需付费", "Payment required", "#e3b341", "rgba(227,179,65,.08)", "¤",
        "端点要求先付款（HTTP 402 / x402），只读握手被计费门槛挡住。",
        "The endpoint asks for payment first (HTTP 402 / x402); billing blocks the read-only handshake.",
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

ORDER = ("verified", "self_described", "non_a2a", "no_endpoint", "auth_required",
         "payment_required", "rate_limited", "transient", "unreachable", "dormant", "self_node")

# Old five-bucket names still appear in stored cards and cached JSON.
LEGACY = {"ok": "verified", "self": "self_described", "down": "transient",
          "auth": "auth_required", "proto": "no_endpoint"}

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
    """HTTP codes embedded in an old exchange note ("message/send 429: ...")."""
    return {int(m) for m in re.findall(r"(?<!\d)([1-5]\d{2})(?!\d)", note or "")}


def _from_evidence(note: str, attempts, result=None) -> str:
    """Classify an ambiguous failure by the recorded HTTP codes and states."""
    note = str(note or "")
    low = note.lower()
    codes = set(_codes(attempts)) | _note_codes(note)
    states = _states(attempts)
    res = str(result or "")
    core = codes - REDIRECT_CODES

    if 402 in codes or "payment_required" in states or "payment required" in low or low.startswith("payment"):
        return "payment_required"
    if 429 in codes or "rate_limited" in states or "rate limit" in low or "too many requests" in low:
        return "rate_limited"
    if any(500 <= c < 600 for c in codes) or "server_error" in states:
        return "transient"
    if res == "not_a2a" or "not_a2a" in states:
        return "non_a2a"
    if any(x in low for x in ("<!doctype", "<html", "<head", "<body")):
        return "non_a2a"
    # An A2A-shaped rejection is not a usable A2A endpoint.
    if res == "protocol_mismatch" or states & {"version", "method", "needs_skill"}:
        return "no_endpoint"
    failing = {c for c in core if not (200 <= c < 300)}
    if failing and failing <= {404, 405, 410}:
        return "no_endpoint"  # 404/405/410 alongside a 200 card fetch
    if codes and codes <= REDIRECT_CODES:
        return "no_endpoint"  # only redirects: no A2A endpoint at the advertised URL
    if "no parseable agent card" in low or "no a2a endpoint" in low or "no usable a2a endpoint" in low:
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
    if ex in ("needs_auth", "auth_required"):
        return "auth_required"
    if ex in ("not_a2a",):
        return "non_a2a"
    if ex in ("payment_required",):
        return "payment_required"
    if ex in ("rate_limited",):
        return "rate_limited"
    if ex in ("no_endpoint",):
        return "no_endpoint"
    if ex in ("version", "method", "needs_skill", "proto"):
        return "no_endpoint"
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
        "auth_required": 720, "payment_required": 168, "unreachable": 72,
        "dormant": 336, "self_node": 0,
    }.get(k, 72)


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
    fails = 0
    for row in history or []:
        if key(row.get("status") or row.get("outcome") or "") in ("transient", "unreachable"):
            fails += 1
        else:
            break
    return next_retry_at(st, _last_seen(card), fails)


def network_name() -> str:
    """Where this probe ran; production failures count towards unreachable."""
    explicit = (os.environ.get("PROBE_NETWORK") or "").strip().lower()
    if explicit:
        return explicit
    base = (os.environ.get("PUBLIC_BASE_URL") or os.environ.get("SITE_BASE_URL") or "").lower()
    return "production" if "longyiagent.online" in base else "local"


def is_self_status(value) -> bool:
    return key(value) == "self_node"
