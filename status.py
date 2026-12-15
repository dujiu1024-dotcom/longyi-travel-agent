"""One verification vocabulary for the worker, the API and every page.

A card is in exactly one of these states.  The rules that decide a state live
here so the crawler, the verifier and the static site cannot drift apart.

    verified            验真通过   an A2A message/send was answered
    self_described      仅自述     only a card, no handshake evidence
    non_a2a             MCP / 非 A2A   a known non-A2A agent protocol
    no_endpoint         无 A2A 端点   404/405/410, or an answer that is not A2A
    protocol_mismatch   未完成握手    it answered, but our call shape did not match
                                  (version/method/skill); the target is reachable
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
    "mcp_endpoint": (
        "MCP 服务（有效）", "MCP service (live)", "#7fd1e0", "rgba(127,209,224,.08)", "◇",
        "MCP initialize + tools/list 成功；它是有效的 MCP 服务，不是 A2A agent。",
        "MCP initialize + tools/list succeeded; it is a live MCP service, not an A2A agent.",
    ),
    "non_a2a": (
        "非 A2A 端点", "Non-A2A endpoint", "#9aa8af", "rgba(93,108,116,.08)", "⊘",
        "端点不适用 A2A（404/202、SSE、认证或无工具），也不是可用的 MCP 服务。",
        "The endpoint is not usable A2A (404/202, SSE, auth or no tools) and not a usable MCP service.",
    ),
    "no_endpoint": (
        "无 A2A 端点", "No A2A endpoint", "#ff9f6b", "rgba(255,159,107,.08)", "⊘",
        "有 404/405/410 或非 A2A 形状的实证；名片还在，但没有可调的 A2A 入口。",
        "Backed by 404/405/410 or a non-A2A shape: the card exists but no callable A2A endpoint does.",
    ),
    "version_mismatch": (
        "可达·版本未对上", "Reachable · version not matched", "#b39dff", "rgba(179,157,255,.08)", "⇄",
        "对方是活的 A2A，只接受另一个 A2A 版本（如只认 A2A-Version: 1.0）；是我们没敲对门，不代表对方坏了。",
        "The target is a live A2A agent that only accepts another A2A version (for example A2A-Version: 1.0); our call did not match its door, not that the target is broken.",
    ),
    "method_mismatch": (
        "可达·方法未对上", "Reachable · method not matched", "#a795ff", "rgba(167,149,255,.08)", "≠",
        "对方是活的 A2A，只是方法名属于另一种方言（message/send 与 tasks/send）；我们没敲对门。",
        "The target is a live A2A agent; its method name is simply another dialect (message/send vs tasks/send). Our call did not match its door.",
    ),
    "input_shape_mismatch": (
        "可达·入参未对上", "Reachable · input shape not matched", "#d0a0ff", "rgba(208,160,255,.08)", "⌁",
        "对方是活的 A2A，只要求按它声明的字段/负载调用（如 data part、action）；我们没敲对门。",
        "The target is a live A2A agent that requires the fields/payload it declares (for example a data part or action). Our call did not match its door.",
    ),
    "needs_skill": (
        "可达·需指定技能", "Reachable · needs a skill", "#c792ea", "rgba(199,146,234,.08)", "⌘",
        "对方是活的 A2A，只是要求先指定技能 id（skill id / capabilityId / tool）；接口本身正常。",
        "The target is a live A2A agent that only asks for a skill id (skill id / capabilityId / tool); the endpoint itself is healthy.",
    ),
    "protocol_mismatch": (
        "可达·未完成握手", "Reachable · handshake not completed", "#8f86c9", "rgba(143,134,201,.08)", "≠",
        "对方有正常应答（2xx / JSON-RPC），只是这次调用没按它的入口或格式对上；责任在我们这边，不代表对方不可用。只有「验真通过」才表示握手成功。",
        "The target answered normally (2xx / JSON-RPC); our call simply did not match its entry or format. The gap is on our side and does not mean the target is unusable. Only Verified means a completed handshake.",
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
    "denied": (
        "已拒绝验真", "Verification denied", "#ff7b72", "rgba(255,123,114,.07)", "⊘",
        "对方或运营策略明确拒绝探测；这不是“仅自述”，也不是网络故障。",
        "The target or operator explicitly denied probing; this is neither self-description nor a network failure.",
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

ORDER = ("verified", "self_described", "mcp_endpoint", "non_a2a", "no_endpoint",
         "version_mismatch", "method_mismatch", "input_shape_mismatch", "needs_skill",
         "protocol_mismatch", "invalid_endpoint", "auth_required", "denied", "payment_required",
         "rate_limited", "transient", "unreachable", "dormant", "self_node")

# Old five-bucket names still appear in stored cards and cached JSON.
LEGACY = {"ok": "verified", "self": "self_described", "down": "transient",
          "auth": "auth_required", "proto": "protocol_mismatch",
          "version": "version_mismatch", "method": "method_mismatch"}

MISMATCH_STATUSES = ("version_mismatch", "method_mismatch", "input_shape_mismatch",
                     "needs_skill", "protocol_mismatch")


SELF_HOSTS = {
    "longyiagent.online", "longyi-travel-agent.netlify.app",
    "dujiu1024-dotcom.github.io", "longyi-travel-agent",
}
SELF_HOSTS |= {h.strip().lower() for h in os.environ.get("SELF_HOSTS", "").split(",") if h.strip()}

DORMANT_DAYS = int(os.environ.get("DORMANT_DAYS", "30"))
# transient = a 5xx / read timeout on a host that was otherwise alive, i.e. the
# cheapest verification win available.  The old ladder (1,6,24,72) left ~113
# recoverable cards stranded for up to three days, so re-probe sooner: 15m, 1h,
# 6h, then a day.  Real outages still fall through to `unreachable` (72h) after
# the ladder is exhausted, so this does not hammer dead hosts.
BACKOFF_HOURS = (1, 6, 24, 72)
# transient is the cheapest re-check in the whole ladder: a hiccup / 5xx / DNS blip
# often clears in minutes, so its first retry comes 15 minutes later instead of
# idling 1h+ and pinning ~113 cards for up to 3 days. Kept separate from
# BACKOFF_HOURS so the aggressive first step does NOT accelerate rate_limited cards
# (a 429 host must not be re-polled every 15 minutes).
TRANSIENT_BACKOFF_HOURS = (0.25, 1, 6, 24)
# A daily quota is not a burst limit: start at 6h and grow to a day.
BACKOFF_DAILY = (6, 12, 24)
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
        r"|\b(?:GET|POST|PUT|DELETE|HEAD|OPTIONS|REST|A2A|SendMessage|message/send|tasks/send)\b[^0-9]{0,12}"
        r"|\bstatus\b[^0-9]{0,8})([1-5]\d{2})\b", re.I)
    return {int(m) for m in pat.findall(note or "")}


SKILL_SIGNAL = re.compile(
    r"\bskill\s*id\b|\bskillid\b|\bskill\b|capability\s*id|capabilityid|"
    r"no skill selected", re.I)
VERSION_SIGNAL = re.compile(
    r"\ba2a[- ]version\b|version not supported|unsupported[^|\n]{0,40}version|"
    r"protocol version|version_not_supported|-32009|"
    r"a2a_extension_version_refused|extension[^|\n]{0,30}version[^|\n]{0,20}refused", re.I)
METHOD_NAME = re.compile(
    r"method not found|-32601|unsupported method|no such method|method not allowed", re.I)
SHAPE_SIGNAL = re.compile(
    r"-32602|-32600|-32603|invalid params|invalid (?:score|message|request|input)|"
    r"invalid_input|internal error|request shape|structured|data part|json object|json task object|"
    r"exactly_one_json_data_part_required|json_data_part_required|"
    r"action and arguments|field named|must include|provide one of|source_url|"
    r"\brequired\b|not recognized|formats?:", re.I)
# Kept for callers that only need "some protocol signal".
METHOD_SIGNAL = re.compile(METHOD_NAME.pattern + "|" + SHAPE_SIGNAL.pattern, re.I)
NON_A2A_TEXT = re.compile(
    r"\bmcp\b|non-a2a|model context protocol|does not speak a2a|connect over mcp", re.I)
DAILY_LIMIT = re.compile(
    r"daily limit|daily budget|daily quota|per day|per-day|日配额|每日限额|每日配额|"
    r"budget is used up|resets? (?:at|in)", re.I)


def _response_text(note: str) -> str:
    """Drop our own probe labels so `(A2A-Version 0.3)` in a label is not evidence.

    Notes look like `method: JSONRPC message/send (A2A-Version 0.3) rejected
    https://host/a2a: {"code": -32601, ...}`; only the response body is the
    target's answer.
    """
    out = []
    for seg in re.split(r"\s\|\s", str(note or "")):
        seg = re.sub(r"^.*?rejected\s+https?://\S+:\s*", "", seg, flags=re.S | re.I)
        m = re.search(r"\{|\[|<!doctype|<html", seg, re.I)
        out.append(seg[m.start():] if m else seg)
    return " ".join(out)


def mismatch_kind(note: str, attempts=None, result="", exchange="") -> str:
    """Split one blanket protocol mismatch into the reason the target gave.

    Evidence order: redirects and non-A2A protocols first, then an explicit
    skill gate, a version gate, a stateful session gate and a server-internal
    error (none of these is our payload being wrong), then a method-name
    mismatch, and finally a payload/schema rejection.
    """
    blob = [_response_text(note)]
    urls = []
    for a in attempts or []:
        urls.append(str(a.get("url") or ""))
    # The note is the probe's chosen summary of the latest round.  Only when it
    # carries no signal at all do we fall back to the last attempt; older shapes
    # (tasks/send 404 etc.) must not re-label a newer answer.
    base = " ".join(blob)
    if not (SKILL_SIGNAL.search(base) or VERSION_SIGNAL.search(base) or METHOD_SIGNAL.search(base)):
        tail = [a for a in (attempts or []) if a.get("note")]
        if tail:
            blob.append(_response_text(str(tail[-1].get("note") or "")))
    text = " ".join(blob)
    if str(result or "") == "not_a2a" or NON_A2A_TEXT.search(text):
        return "non_a2a"
    # An SSE-only answer is not an A2A handshake.
    if re.search(r"event:\s*message|text/event-stream", text, re.I):
        return "non_a2a"
    # A redirect is not a payload rejection: the advertised URL is not the A2A
    # endpoint.  Check before the shape signals so a hostname such as
    # structured-output-agent.example cannot look like a schema rejection.
    if re.search(r"\bHTTP\s+30[12378]\b", text, re.I) or re.search(r"\bredirect\b", text, re.I):
        return "no_endpoint"
    # An MCP-looking **path** that rejects A2A methods is an MCP endpoint.  A
    # hostname such as x402-mcp.onrender.com must not trigger this: its path
    # still answers A2A with a skill gate.
    paths = [urllib.parse.urlparse(u).path.lower() for u in urls]
    if any("mcp" in p for p in paths) and (METHOD_SIGNAL.search(text)
                                           or re.search(r"\b(?:404|202)\b", text)):
        return "non_a2a"
    if SKILL_SIGNAL.search(text) and not re.search(r"skill\s+or\s+method", text, re.I):
        return "needs_skill"
    if VERSION_SIGNAL.search(text):
        return "version_mismatch"
    # A stateful session handshake is a missing precondition, not a field or
    # schema mismatch: the endpoint answered, but our call did not complete.
    if re.search(r"missing session(?:\s+id)?", text, re.I):
        return "protocol_mismatch"
    # -32603 is the target failing internally, not our payload being wrong.
    if re.search(r"-32603|internal error", text, re.I):
        return "transient"
    if METHOD_NAME.search(text):
        return "method_mismatch"
    if SHAPE_SIGNAL.search(text):
        return "input_shape_mismatch"
    # Not enough evidence to separate the three; say so instead of guessing.
    return "protocol_mismatch"


def _from_evidence(note: str, attempts, result=None) -> str:
    """Classify a failure from the **latest** evidence, using history only as context.

    A 429 recorded hours ago must not keep a card rate-limited after a newer
    attempt got a 200 with a protocol error.  So: if the note carries a 2xx
    protocol answer, that answer wins; otherwise the last handshake attempt
    wins.  A protocol mismatch needs positive A2A evidence.
    """
    note = str(note or "")
    low = note.lower()
    # A card GET 200 is not an A2A answer: only handshake attempts decide the
    # HTTP codes that classify the endpoint.
    tries = [a for a in (attempts or []) if a.get("phase") != "card"] or list(attempts or [])
    if re.search(r"event:\s*message|text/event-stream", low):
        return "non_a2a"
    # An /mcp path that answers REST 404/202 is an MCP endpoint, not a missing
    # A2A endpoint; do not let the generic 404 rule swallow it.
    mcp_paths = [urllib.parse.urlparse(str(a.get("url") or "")).path.lower() for a in tries]
    if any("mcp" in p for p in mcp_paths) and re.search(r"\b(?:404|202)\b|rest", low):
        return "non_a2a"
    note_codes = _note_codes(note)
    signal = bool(SKILL_SIGNAL.search(note) or VERSION_SIGNAL.search(note)
                  or METHOD_SIGNAL.search(note)
                  or any(x in low for x in ("-32601", "-32602", "-32603", "-32009", "-32001", "-32004", "-32005",
                                            "exactly_one_json_data_part_required", "json_data_part_required",
                                            "data part carrying", "requires a structured")))
    # A real protocol answer names a JSON-RPC code or a version/skill gate; a
    # 405 HTML page that happens to contain "method not allowed" does not.
    strong = bool(SKILL_SIGNAL.search(note) or VERSION_SIGNAL.search(note)
                  or re.search(r"-32\d{3}", note)
                  or re.search(r"structured data|data part|invalid params|no field named|invalid_input|"
                               r"exactly_one_json_data_part_required|json_data_part_required|"
                               r"action and arguments|provide one of", note, re.I))
    latest = next((a for a in reversed(tries) if a.get("http_status") is not None), None)
    fresh = any(200 <= c < 300 for c in note_codes) and signal
    # A fresh 2xx that answered with a protocol error outranks an older 429.
    if fresh:
        codes = set(note_codes)
    else:
        codes = {int(latest["http_status"])} if latest else set(note_codes)
    states = _states(tries)
    latest_state = str((latest or {}).get("state") or "") if latest else ""
    res = str(result or "")
    core = codes - REDIRECT_CODES
    has_2xx = any(200 <= c < 300 for c in core)
    failing = {c for c in core if not (200 <= c < 300)}
    blocked_only = bool(failing) and not has_2xx and failing <= {404, 405, 410}
    html_like = any(x in low for x in ("<!doctype", "<html", "<head", "<body"))

    x402_body = re.search(r'"x402Version"|"payTo"|"maxTimeoutSeconds"|"accepts"\s*:', note)
    if (402 in codes or (latest_state == "payment_required" and not fresh)
            or "payment required" in low or low.startswith("payment") or x402_body):
        return "payment_required"
    if (429 in codes or (latest_state == "rate_limited" and not fresh) or "rate limit" in low
            or "too many requests" in low or re.search(r"\b429\b", note)
            or DAILY_LIMIT.search(note)):
        return "rate_limited"
    if (401 in codes or 403 in codes or (latest_state == "auth_required" and not fresh)
            or "authentication" in low or "www-authenticate" in low):
        return "auth_required"
    if any(500 <= c < 600 for c in core) or (latest_state == "server_error" and not fresh):
        return "transient"
    # Pure 404/405/410 is a missing endpoint even when the body is HTML.
    # An explicit protocol answer in the note (version/skill/schema) outranks a
    # 404 from one guessed path; that 404 is a shape we tried, not the target.
    if blocked_only and not strong:
        return "no_endpoint"
    # A newer "no response" note outranks an older 200 in the attempt history.
    if not strong and ("no response from the endpoint" in low or "timed out" in low
                       or "timeout" in low):
        return "transient"
    # A recognised non-A2A protocol (MCP) outranks its own -32601 rejection:
    # speaking MCP is not an A2A protocol mismatch.
    if (res == "not_a2a" or latest_state == "not_a2a") and (has_2xx or not core):
        return "non_a2a"
    # A protocol signal (400 + -32602/-32009/skill) outranks a guessed path that
    # only returned no_endpoint.  Otherwise a real A2A answer is swallowed by 404.
    if res == "protocol_mismatch" or latest_state in ("version", "method", "needs_skill") or signal:
        # A 2xx answer qualifies even if another guessed shape was 404/405;
        # pure error pages never do.
        if (has_2xx or strong or signal):
            return mismatch_kind(note, tries, res)
    if (latest_state == "no_endpoint" or res == "no_endpoint") and not has_2xx:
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
    if not attempts and (card.get("endpoint") or card.get("card_url")):
        # Stored cards often have no attempt list; keep the advertised endpoint
        # so /mcp and SSE endpoints can still be told apart from A2A.
        attempts = [{"url": card.get("endpoint") or card.get("card_url")}]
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
        # The latest attempt decides: an old 429 must not outlive a newer 200
        # that answered with a protocol error.
        if attempts or note:
            return _from_evidence(note, attempts, result)
        return "rate_limited"
    if ex == "no_endpoint":
        # Never keep a blanket "no endpoint": it needs 404/405/410 or a non-A2A
        # shape in the stored evidence, otherwise it is a transient failure.
        return _from_evidence(note, attempts, result)
    if ex in ("version", "method", "needs_skill", "proto", "protocol_mismatch",
              "version_mismatch", "method_mismatch", "input_shape_mismatch"):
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
    # Remote card fields are untrusted and not guaranteed to match our schema;
    # some publishers use a string `mcp` member. Only a mapping can assert ok.
    mcp = card.get("mcp")
    if isinstance(mcp, dict) and mcp.get("ok"):
        return "mcp_endpoint"
    # A card whose observed protocol is MCP (or another non-A2A) never answers
    # A2A message/send; keep it apart from A2A cards so it cannot dilute them.
    pp = (card.get("protocol_actual") or "").lower()
    if "mcp" in pp or "non-a2a" in pp:
        return "mcp_endpoint"
    base = status_from(card)
    if base == "transient" and history and network_unreachable(history):
        return "unreachable"
    if _dormant(card, base):
        return "dormant"
    return base


def retry_hours(value, fails: int = 1, daily: bool = False, retry_after: float = 0) -> float:
    # Returns hours and MAY be fractional: BACKOFF_HOURS[0] is 0.25 (15 minutes) so
    # transient failures get one cheap same-round retry. Both callers handle floats
    # (next_retry_at -> timedelta(hours=...); due_epoch -> * 3600), so never int()-truncate.
    k = key(value)
    if k == "rate_limited":
        # A daily quota starts at 6h and grows to a day; a Retry-After we could
        # parse always wins.
        if retry_after and retry_after > 0:
            return max(1, int(round(float(retry_after) / 3600.0)))
        table = BACKOFF_DAILY if daily else BACKOFF_HOURS
        return table[max(0, min(len(table) - 1, int(fails) - 1))]
    if k == "transient":
        return TRANSIENT_BACKOFF_HOURS[max(0, min(len(TRANSIENT_BACKOFF_HOURS) - 1, int(fails) - 1))]
    return {
        "verified": 168, "self_described": 72, "non_a2a": 168, "no_endpoint": 168,
        "version_mismatch": 168, "method_mismatch": 168, "input_shape_mismatch": 168,
        "needs_skill": 168,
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


def leading_rate_limits(history) -> int:
    """Consecutive 429 checks at the head of the trail; drives the backoff step."""
    n = 0
    for row in history or []:
        if key(row.get("status") or row.get("outcome") or "") == "rate_limited":
            n += 1
        else:
            break
    return n


def is_daily_limit(note) -> bool:
    """A day-quota 429 needs a daily cadence, not a one-hour retry."""
    return bool(DAILY_LIMIT.search(str(note or "")))


def secondary_cause(note, attempts, primary) -> str:
    """A second, independent reason worth showing next to the primary one.

    TableCharts is both rate-limited and rejecting the request shape; the badge
    should say so instead of hiding the shape error behind "429".
    """
    if primary not in ("rate_limited", "transient"):
        return ""
    text = " ".join([str(note or "")] + [
        " ".join(str(a.get(k) or "") for k in ("method", "note", "protocol"))
        for a in (attempts or [])])
    if not (SKILL_SIGNAL.search(text) or VERSION_SIGNAL.search(text) or METHOD_SIGNAL.search(text)):
        return ""
    k = mismatch_kind(note, attempts, "")
    return k if k != primary else ""


def causes(card: dict, history=None) -> list:
    """Primary status plus an optional second cause, for the badge and record."""
    primary = classify_card(card, history)
    probe = card.get("probe") or {}
    attempts = probe.get("attempts") or card.get("attempts") or []
    sec = str(card.get("secondary_status") or "") or secondary_cause(
        card.get("exchange_note"), attempts, primary)
    out = [primary]
    if sec and key(sec) != primary:
        out.append(key(sec))
    return out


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
    if k in ("transient", "unreachable", "rate_limited"):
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


def next_retry_at(value, checked_at, fails: int = 1, daily: bool = False,
                  retry_after: float = 0) -> str:
    k = key(value)
    hours = retry_hours(k, fails, daily=daily, retry_after=retry_after)
    if not hours or k == "self_node":
        return ""
    try:
        dt = datetime.fromisoformat(str(checked_at).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except Exception:
        dt = datetime.now(timezone.utc)
    return (dt + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _note_retry_after(note) -> float:
    """Pull a wait from a stored 429 body when the header was never recorded."""
    m = re.search(r'"?retry[_-]?after(?:_seconds|_ms)?"?\s*[:=]\s*(\d+)', str(note or ""), re.I)
    if not m:
        return 0.0
    val = float(m.group(1))
    return val / 1000.0 if "_ms" in m.group(0).lower() else val


def next_retry_from(card: dict, history=None) -> str:
    """Next check time. `history` should include the attempt just recorded."""
    st = classify_card(card, history)
    if st == "rate_limited":
        fails = max(1, leading_rate_limits(history))
        note = card.get("exchange_note")
        try:
            retry_after = float(card.get("retry_after_seconds") or 0)
        except (TypeError, ValueError):
            retry_after = 0.0
        retry_after = retry_after or _note_retry_after(note)
        if not retry_after:
            for a in ((card.get("probe") or {}).get("attempts") or []):
                retry_after = _note_retry_after(a.get("note"))
                if retry_after:
                    break
        return next_retry_at(st, _last_seen(card), fails,
                             daily=is_daily_limit(note), retry_after=retry_after)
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
