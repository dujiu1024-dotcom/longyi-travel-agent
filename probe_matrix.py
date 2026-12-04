"""A reusable A2A probe matrix.

One card, many ways to say hello. This module exists because an endpoint that
answers "method not found" or "version not supported" is not necessarily a
non-A2A agent: it may speak an older/newer A2A dialect, a REST binding, a
different path, or ask for auth/skill metadata. The matrix tries the sensible
shapes, records every attempt, and classifies the response *shape* (not just
the HTTP status) so a protocol mismatch is evidence instead of a verdict.

It is used by verification.verify_card() and exchange.recheck(), and can also
be run directly:

    python3 probe_matrix.py --source cards.json --out reports/proto.json
    python3 probe_matrix.py --source db --apply            # on the VPS, worker stopped
    python3 probe_matrix.py --url https://example.com/.well-known/agent-card.json

No third-party dependencies.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import netguard
import status as vstatus
from polite import HostGate

HERE = os.path.dirname(os.path.abspath(__file__))
UA = "LongyiNetworkCruiser/1.3 (+verification; probe-matrix)"
PROBE_MIN_INTERVAL = float(os.environ.get("PROBE_MIN_INTERVAL", "2"))
CARD_CONNECT_TIMEOUT = float(os.environ.get("PROBE_CONNECT_TIMEOUT", "5"))
CARD_READ_TIMEOUT = float(os.environ.get("PROBE_READ_TIMEOUT", "15"))
CARD_RETRIES = int(os.environ.get("PROBE_CARD_RETRIES", "2"))
CARD_DEADLINE = float(os.environ.get("PROBE_CARD_DEADLINE", "30"))

# Common places an Agent Card lives. The advertised URL is always tried first.
CARD_PATHS = (
    "/.well-known/agent-card.json",
    "/.well-known/agent.json",
    "/agent-card.json",
    "/.well-known/a2a/agent-card.json",
    "/.well-known/a2a.json",
)
CHECK_TEXT = "What can you do? Reply briefly; do not make changes."

# A protocol mismatch is only interesting when the target actually answered.
MISMATCH_STATES = ("version", "method", "needs_skill")
_MISMATCH_EXCHANGE = {"version", "method", "needs_skill", "proto", "protocol_mismatch",
                      "version_mismatch", "method_mismatch", "input_shape_mismatch"}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect automatically: the caller must re-validate the
    target through netguard first, so an internal Location cannot be reached."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _ConnectReadTimeout:
    """5s to connect, 15s for each read, as required for card GETs."""

    connect_timeout = CARD_CONNECT_TIMEOUT
    read_timeout = CARD_READ_TIMEOUT

    def connect(self):
        self.timeout = self.connect_timeout
        super().connect()
        try:
            self.sock.settimeout(self.read_timeout)
        except Exception:
            pass


class _HTTPConnection(_ConnectReadTimeout, netguard.PinnedHTTPConnection):
    pass


class _HTTPSConnection(_ConnectReadTimeout, netguard.PinnedHTTPSConnection):
    pass


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_HTTPConnection, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_HTTPSConnection, req, context=self._context)


_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler(), _NoRedirect, _HTTPHandler(), _HTTPSHandler()
)
_PROBE_GATE = HostGate(interval=PROBE_MIN_INTERVAL, concurrency=1)


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------
def _retry_after_body(body) -> float:
    """Some 429s put the wait in the JSON body (`retry_after_seconds`)."""
    try:
        d = json.loads(str(body or ""))
    except Exception:
        return 0.0
    if not isinstance(d, dict):
        return 0.0
    for k in ("retry_after_seconds", "retry_after", "retryAfter", "retry_after_ms"):
        v = d.get(k)
        if v is None:
            continue
        try:
            f = float(v)
            return f / 1000.0 if "ms" in k else f
        except (TypeError, ValueError):
            continue
    return 0.0


def _retry_after(headers) -> float:
    h = {str(k).lower(): v for k, v in (headers or {}).items()}
    val = h.get("retry-after")
    if not val:
        return 0.0
    try:
        return max(0.0, float(val))
    except (TypeError, ValueError):
        try:
            import email.utils
            when = email.utils.parsedate_to_datetime(val).timestamp()
            return max(0.0, when - time.time())
        except Exception:
            return 0.0


def _request(u, *, data=None, headers=None, timeout=CARD_READ_TIMEOUT, method=None, retries=1,
             deadline=None):
    # Re-validate at send time, not only when the URL was first accepted: a
    # hostname may resolve differently now, and every redirect hop lands here.
    if not netguard.is_public_url(u, pin_address=True):
        return None, "", "blocked: non-public or disallowed URL", {}
    host = (urllib.parse.urlparse(u).hostname or "").lower()
    if deadline is not None:
        remaining = deadline - time.time()
        if remaining <= 0:
            return None, "", "deadline exhausted", {}
        timeout = max(0.5, min(timeout, remaining))
    h = {"User-Agent": UA, "Accept": "application/json, text/event-stream"}
    h.update(headers or {})
    req = urllib.request.Request(u, data=data, headers=h, method=method)
    last = None
    for attempt in range(retries + 1):
        try:
            # One in-flight request per host; requests to the same host are
            # spaced by PROBE_MIN_INTERVAL (2s) so a probe cannot bunch up.
            with _PROBE_GATE.slot(host, min_interval=PROBE_MIN_INTERVAL):
                with _OPENER.open(req, timeout=timeout) as r:
                    return r.status, r.read(400000).decode("utf-8", "replace"), "", dict(r.headers or {})
        except urllib.error.HTTPError as e:
            try:
                detail = e.read(6000).decode("utf-8", "replace")
            except Exception:
                detail = ""
            hdrs = dict(e.headers or {})
            if e.code in (429, 503):
                wait = min(60.0, _retry_after(hdrs) or 30.0)
                _PROBE_GATE.cool(host, wait)
                if attempt < retries and deadline is not None and time.time() + wait < deadline:
                    time.sleep(wait)
                    continue
            return e.code, detail, "HTTP %s" % e.code, hdrs
        except Exception as e:
            last = e
            if attempt < retries:
                remaining = (deadline - time.time()) if deadline is not None else 1.0
                if remaining <= 0.5:
                    break
                time.sleep(min(0.5, remaining))
    return None, "", "%s: %s" % (type(last).__name__, last), {}


def fetch_json(u, timeout=CARD_READ_TIMEOUT, deadline=None, retries=CARD_RETRIES):
    st, body, err, hdrs = _request(u, headers={"Accept": "application/json"}, timeout=timeout,
                                   retries=retries, deadline=deadline)
    return st, body, err, hdrs


def post_json(u, payload, headers, timeout=CARD_READ_TIMEOUT, deadline=None):
    h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    h.update(headers or {})
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    # No retry: a duplicated handshake can repeat side effects and doubles the
    # unsolicited traffic we send to a third-party host.
    st, body, err, hdrs = _request(u, data=data, headers=h, timeout=timeout, method="POST",
                                   retries=0, deadline=deadline)
    return st, body, err, hdrs


def is_card(obj):
    return isinstance(obj, dict) and bool(obj.get("name")) and bool(
        obj.get("url") or obj.get("endpoint") or obj.get("skills") or obj.get("description")
    )


def _origin(u):
    try:
        p = urllib.parse.urlparse(u or "")
        if p.scheme in ("http", "https") and p.netloc:
            return "%s://%s" % (p.scheme, p.netloc)
    except Exception:
        pass
    return ""


def card_candidates(url):
    """The given URL first, then common well-known locations on the same origin."""
    url = (url or "").strip()
    out = [url] if url else []
    origin = _origin(url)
    if origin:
        for path in CARD_PATHS:
            c = origin + path
            if c not in out:
                out.append(c)
    return [c for c in out if c.startswith("http")][:6]


def discover_card(url, *, timeout=CARD_READ_TIMEOUT, deadline=None, retries=CARD_RETRIES):
    """Fetch a fresh Agent Card. Returns (card, attempts, raw, status, fetched_from).

    Connect timeout 5s, read timeout 15s, two retries, one 30s card budget.
    """
    attempts = []
    for cu in card_candidates(url):
        if deadline and time.time() > deadline:
            attempts.append({"phase": "card", "url": cu, "method": "GET", "http_status": None,
                             "state": "skipped", "note": "card fetch budget exhausted"})
            break
        st, txt, err, hdrs = fetch_json(cu, timeout=timeout, deadline=deadline, retries=retries)
        if st in netguard.REDIRECT_CODES:
            loc = {str(k).lower(): v for k, v in (hdrs or {}).items()}.get("location", "")
            nurl = netguard.redirect_target(cu, loc)
            if not nurl:
                attempts.append({"phase": "card", "url": cu, "method": "GET", "http_status": st,
                                 "state": "blocked", "note": "redirect target is not public"})
                continue
            st, txt, err, hdrs = fetch_json(nurl, timeout=timeout, deadline=deadline)
        obj = None
        if st and 200 <= st < 300:
            try:
                obj = json.loads(txt)
            except Exception:
                err = "not JSON"
        if is_card(obj):
            attempts.append({"phase": "card", "url": cu, "method": "GET", "http_status": st, "state": "ok"})
            return obj, attempts, txt[:20000], st, cu
        attempts.append({"phase": "card", "url": cu, "method": "GET", "http_status": st,
                         "state": "failed", "note": (err or "not an Agent Card")[:180]})
    return None, attempts, None, attempts[-1].get("http_status") if attempts else None, ""


# Real registries do not all agree on the shape of an interface field: the A2A
# spec says a string, but cards in the wild ship objects such as
# {"type": "JSONRPC"} or {"version": "1.0"}.  Extract the intended text from
# those objects and reject genuinely malformed values instead of coercing them
# silently (str(dict).upper() used to turn a dict into nonsense).
_BINDING_KEYS = ("protocolBinding", "binding", "transport", "type", "protocol", "name", "id")
_VERSION_KEYS = ("protocolVersion", "version", "id")


def _nested_text(value, keys, what):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for k in keys:
            if k in value:
                return _nested_text(value[k], keys, what)
        raise TypeError("%s object has no text field: keys=%s"
                        % (what, ",".join(sorted(map(str, value)))[:120]))
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    raise TypeError("%s must be a string or object, got %s" % (what, type(value).__name__))


def binding_text(value, default=None):
    """Normalise a protocol binding: string or nested object -> uppercase text."""
    if value is None or value == "":
        if default is None:
            raise TypeError("protocol binding is missing")
        return default
    return _nested_text(value, _BINDING_KEYS, "protocol binding").upper()


def version_text(value, default=""):
    """Normalise an advertised protocol version: string or nested object -> text."""
    if value is None or value == "":
        return default
    return _nested_text(value, _VERSION_KEYS, "protocol version")


def interface_items(card):
    """The card's advertised interfaces as a list of objects.

    Accepts a list (the spec) and also a single object or a name->object map,
    because some registries serialise `supportedInterfaces` that way.
    """
    if not isinstance(card, dict):
        raise TypeError("agent card must be an object, got %s" % type(card).__name__)
    items = []
    for key in ("supportedInterfaces", "additionalInterfaces"):
        value = card.get(key)
        if value is None:
            continue
        if isinstance(value, dict):
            if any(k in value for k in ("url", "protocolBinding", "transport")):
                items.append(value)
            else:
                items.extend(v for v in value.values() if isinstance(v, dict))
        elif isinstance(value, (list, tuple)):
            items.extend(value)
        else:
            raise TypeError("%s must be a list or object, got %s" % (key, type(value).__name__))
    return items


def advertised_endpoints(card):
    """Every endpoint the card itself advertises, JSON-RPC/HTTP first."""
    out = []
    for i in interface_items(card):
        if isinstance(i, dict) and str(i.get("url", "")).startswith("http"):
            out.append((str(i["url"]), binding_text(i.get("protocolBinding") or i.get("transport"), "JSONRPC"),
                        version_text(i.get("protocolVersion") or card.get("protocolVersion"), "")))
    if str(card.get("url", "")).startswith("http"):
        out.append((str(card["url"]), binding_text(card.get("preferredTransport"), "JSONRPC"),
                    version_text(card.get("protocolVersion"), "")))
    seen, uniq = set(), []
    for u, binding, ver in sorted(out, key=lambda x: (x[1] != "JSONRPC", not x[2].startswith("1"))):
        if (u, binding, ver[:1]) not in seen:
            seen.add((u, binding, ver[:1]))
            uniq.append((u, binding, ver))
    return uniq


def _target_variants(endpoint):
    """The advertised path plus the usual /a2a, /a2a/v1 and parent-path siblings."""
    ep = (endpoint or "").strip().rstrip("/")
    if not ep.startswith("http"):
        return []
    targets = [ep]
    p = urllib.parse.urlparse(ep)
    path = p.path.rstrip("/")
    extra = []

    def add(u):
        u = (u or "").rstrip("/")
        if u and u.startswith("http") and u not in targets:
            extra.append(u)

    if path.endswith("/a2a/v1"):
        add(ep[:-3])
    elif path.endswith("/a2a"):
        add(ep + "/v1")
    elif path.endswith("/jsonrpc"):
        add(ep[: -len("/jsonrpc")])
    elif path.endswith("/v1"):
        add(ep[:-3])
        add(ep[:-3] + "/a2a")
    elif not path:
        add(ep + "/a2a")
        add(ep + "/a2a/v1")
    return (targets + extra)[:3]


def _messages(text, metadata=None):
    mid = "probe-matrix"
    # A2A 0.3 requires kind:"message"; A2A 1.0 accepts the same Message shape.
    m03 = {"kind": "message", "role": "user", "messageId": mid,
           "parts": [{"kind": "text", "text": text}]}
    m1 = {"kind": "message", "role": "ROLE_USER", "messageId": mid,
          "parts": [{"kind": "text", "text": text}]}
    if metadata:
        m03["metadata"] = dict(metadata)
        m1["metadata"] = dict(metadata)
    return m03, m1


def _skill_items(card_or_skills):
    """Prefer the structured declarations kept by exchange.summarize()."""
    if isinstance(card_or_skills, (list, tuple)):
        return card_or_skills
    if not isinstance(card_or_skills, dict):
        return []
    return card_or_skills.get("skill_specs") or card_or_skills.get("skills") or []


def _skill_ids(card_or_skills):
    out = []
    items = _skill_items(card_or_skills)
    for s in items:
        if isinstance(s, dict):
            sid = str(s.get("id") or s.get("name") or "").strip()
        else:
            sid = str(s or "").strip()
        if sid and sid not in out:
            out.append(sid)
    return out


# Skills that read or look things up; never auto-invoke hire/pay/register/write.
_READ_ONLY_SKILL = re.compile(
    r"search|find|get|list|info|status|lookup|read|catalog|catalogue|discover|"
    r"price|quote|check|snapshot|front[_ -]?page|summary|describe|verify|resolve|"
    r"query|browse|fetch|show|detail|overview", re.I)
_MUTATING_SKILL = re.compile(
    r"hire|pay|purchase|buy|order|register|create|delete|update|write|send|transfer|"
    r"cancel|subscribe|book|sign|deploy|mint|swap|stake|withdraw|deposit", re.I)


def safe_skills(card_or_skills, limit=2):
    """Declared skills we may call read-only, most read-like first.

    Returns the skill objects (id, name, examples) so the probe can reuse the
    card's own example payload instead of guessing fields.
    """
    items = _skill_items(card_or_skills)
    objs = []
    for s in items:
        if isinstance(s, dict):
            sid = str(s.get("id") or s.get("name") or "").strip()
            if sid:
                objs.append(dict(s, id=sid))
        elif str(s or "").strip():
            objs.append({"id": str(s).strip(), "name": str(s).strip()})
    good = [s for s in objs if _READ_ONLY_SKILL.search(s["id"] + " " + str(s.get("name") or ""))
            and not _MUTATING_SKILL.search(s["id"] + " " + str(s.get("name") or ""))]
    return (good or [s for s in objs if not _MUTATING_SKILL.search(s["id"])])[:limit]


def _example_payloads(skill):
    """Payloads the card itself shows, so we never invent required fields."""
    out = []
    for ex in (skill.get("examples") or [])[:4]:
        if isinstance(ex, str):
            try:
                ex = json.loads(ex)
            except Exception:
                continue
        if isinstance(ex, dict) and any(k in ex for k in
                                        ("skill", "skillId", "tool", "action", "params", "input", "arguments")):
            out.append(ex)
    text = str(skill.get("description") or "")
    for m in re.findall(r"\{[^{}]{2,400}\}", text)[:2]:
        try:
            obj = json.loads(m)
        except Exception:
            continue
        if isinstance(obj, dict) and obj:
            out.append(obj)
    return out


def _data_part(payload):
    return {"kind": "data", "data": payload, "mediaType": "application/json"}


def _skill_bodies(t, skill):
    """One skill, the card's own example payload first, then minimal envelopes."""
    sid = str(skill.get("id") or skill.get("name") or "").strip()
    if not sid:
        return []
    payloads = _example_payloads(skill) or [
        {"skillId": sid, "arguments": {}},
        {"skill": sid, "input": {}},
        {"skill": sid, "params": {}},
        {"skill": sid},
        {"tool": sid},
        {"task": sid},
    ]
    out = []
    for p in payloads[:4]:
        for method, variant, role, hdr in (
                ("message/send", "0.3-jsonrpc", "user", {}),
                ("SendMessage", "1.0-jsonrpc", "ROLE_USER", {"A2A-Version": "1.0"}),
                ("tasks/send", "0.2-jsonrpc", "user", {})):
            msg = {"kind": "message", "role": role, "messageId": "probe-skill",
                   "parts": [_data_part(p)]}
            body = {"jsonrpc": "2.0", "id": "probe-skill", "method": method,
                    "params": {"message": msg}}
            if method == "tasks/send":
                body["params"] = {"id": "probe-skill", "message": msg}
            out.append({"url": t, "method": "JSONRPC %s + skill %s" % (method, sid[:40]),
                        "variant": variant, "body": body, "headers": dict(hdr)})
    # Some servers name the skill in metadata, or accept a text part holding only the id.
    out.append({"url": t, "method": "JSONRPC message/send + skill metadata", "variant": "0.3-jsonrpc",
                "body": {"jsonrpc": "2.0", "id": "probe-skill", "method": "message/send",
                         "params": {"message": {"kind": "message", "role": "user", "messageId": "probe-skill",
                                                "metadata": {"skill": sid, "kognai.skill": sid},
                                                "parts": [{"kind": "text", "text": sid}]}}},
                "headers": {}})
    return out


# Bounded skill retry (P1) -- default off
#
# When a hello is rejected with a self-describing error ("a data part carrying
# {skill, input} is required", "allowed_tools: [...]", "action=..."), retry at
# most once with the card's own skill id/example and a read-only skill.  The
# switch is deliberately opt-in:
#
#   SKILL_RETRY_MODE=off      no change (default)
#   SKILL_RETRY_MODE=shadow   send the one retry, log it, never change status
#   SKILL_RETRY_MODE=on       send the one retry and accept a success
# --------------------------------------------------------------------------
def skill_retry_mode():
    # Default `shadow`: the retry is well-guarded (read-only skill only, stops on
    # 402/429/5xx, at most one attempt) and the only way to learn how many of the
    # `needs_skill` / `method` cards are actually rescuable is to send it and log.
    # shadow changes no card status, so it is safe to run in production while we
    # inspect data/skill-retry-shadow.jsonl; flip to `on` once the rescue rate and
    # stop reasons look right.
    return (os.environ.get("SKILL_RETRY_MODE") or "shadow").strip().lower()


def skill_retry_enabled():
    return skill_retry_mode() in ("shadow", "on")


_READ_ONLY_RETRY = re.compile(
    r"search|find|get|list|info|status|lookup|read|catalog|catalogue|discover|"
    r"price|quote|check|snapshot|summary|describe|verify|resolve|query|browse|fetch|"
    r"show|detail|overview|preflight|observe|conformance|readiness|assess|explain|"
    r"signal|feed|leaderboard|market|momentum|velocity|block|nonce|balance|capabilit|"
    r"taxonomy|journal|polic|framework|filter|property|evidence|example|estimate|finding|"
    r"convert|conversion|weather|document|extract",
    re.I)
_MUTATING_RETRY = re.compile(
    r"hire|pay|purchase|buy|order|register|create|delete|update|write|send|transfer|"
    r"cancel|subscribe|book|\bsign(?:ing|ed|ature)?\b|deploy|mint|swap|stake|withdraw|"
    r"deposit|(?:^|[_\s-])open(?:$|[_\s-])|wake|issue|generate|presence|earn|approv|"
    r"submit|\brequest(?:s|ed|ing)?\b|invite|join|record|publish|deliver|dispute|accept|"
    r"close|remove|\bset(?:ting|tings)?\b|\badd(?:ing|ed)?\b|edit|patch|"
    r"\bpost(?:s|ed|ing)?\b|reply",
    re.I)


def _retry_skills(card):
    """Read-only skills, most specific first; never a write/pay/register skill."""
    if not isinstance(card, dict):
        return []
    out = []
    for s in _skill_items(card):
        if isinstance(s, dict):
            sid = str(s.get("id") or s.get("name") or "").strip()
            name = str(s.get("name") or "")
            obj = dict(s, id=sid) if sid else None
        else:
            sid = str(s or "").strip()
            name, obj = sid, ({"id": sid, "name": sid} if sid else None)
        if not obj:
            continue
        label = sid + " " + name
        if not _READ_ONLY_RETRY.search(label) or _MUTATING_RETRY.search(label):
            continue
        # A paid skill is not a safe hello probe even when it reads.  x402 in a
        # name is not enough: an endpoint-readiness skill can mention it and
        # still be a free read-only lookup.
        if re.search(r"paid|payment|charge|purchase", label, re.I):
            continue
        out.append(obj)
    out.sort(key=lambda s: (0 if (s.get("examples") or s.get("inputSchema") or s.get("input_schema")) else 1))
    return out


def _json_objects(text):
    """Extract balanced JSON objects from an error note (examples, allowed_tools)."""
    out, depth, start, in_str, esc = [], 0, None, False, False
    for i, ch in enumerate(text or ""):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0 and start is not None:
                try:
                    out.append(json.loads(text[start:i + 1]))
                except Exception:
                    pass
                start = None
    return out


def _note_hints(note):
    hints = {"allowed": [], "skills": [], "tasks": [], "example": None, "action": ""}
    for obj in _json_objects(note):
        if not isinstance(obj, dict):
            continue
        pools = [obj]
        for key in ("error", "data"):
            if isinstance(obj.get(key), dict):
                pools.append(obj[key])
                if isinstance(obj[key].get("data"), dict):
                    pools.append(obj[key]["data"])
        for p in pools:
            if isinstance(p.get("allowed_tools"), list):
                hints["allowed"] += [str(x) for x in p["allowed_tools"]]
            if isinstance(p.get("skills"), list):
                hints["skills"] += [str(x) for x in p["skills"]]
            if isinstance(p.get("tasks"), list):
                hints["tasks"] += [str(x) for x in p["tasks"]]
            if isinstance(p.get("example"), dict):
                hints["example"] = p["example"]
            if isinstance(p.get("action"), str):
                hints["action"] = p["action"]
    m = re.search(r"action\s*=\s*([A-Za-z0-9_.:-]+)", note or "")
    if m and not hints["action"]:
        hints["action"] = m.group(1)
    # Notes are sometimes truncated mid-JSON; recover the list heads anyway.
    if not hints["allowed"]:
        m = re.search(r'"allowed_tools"\s*:\s*\[([^\]]*)', note or "")
        if m:
            hints["allowed"] = re.findall(r'"([^"]+)"', m.group(1))
    if not hints["tasks"]:
        m = re.search(r'"tasks"\s*:\s*\[([^\]]*)', note or "")
        if m:
            hints["tasks"] = re.findall(r'"([^"]+)"', m.group(1))
    return hints


def _norm_id(value):
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def _pick_retry_skill(card, hints, note):
    skills = _retry_skills(card)
    if not skills:
        return None
    wanted = [_norm_id(x) for x in (hints["allowed"] + hints["skills"]) if _norm_id(x)]
    example = hints["example"] or {}
    for key in ("tool", "skill", "skillId", "capabilityId", "action"):
        if isinstance(example, dict) and example.get(key):
            wanted.append(_norm_id(example[key]))
    for want in wanted:
        for s in skills:
            if _norm_id(s["id"]) == want or want in _norm_id(s["id"]):
                return s
    # Then a skill named in the error text, then the first read-only one.
    low = (note or "").lower()
    for s in skills:
        if _norm_id(s["id"]) and _norm_id(s["id"]) in _norm_id(low):
            return s
    return skills[0]


def _schema_input(skill):
    """Minimal object for required fields; only benign, card-declared values."""
    schema = skill.get("inputSchema") or skill.get("input_schema") or {}
    if not isinstance(schema, dict):
        return {}
    req = schema.get("required") or []
    props = schema.get("properties") or {}
    if not isinstance(req, list):
        return {}
    out = {}
    for field in req:
        if not isinstance(field, str):
            continue
        spec = props.get(field) if isinstance(props, dict) else {}
        if not isinstance(spec, dict):
            spec = {}
        if "default" in spec:
            out[field] = spec["default"]
        elif spec.get("enum"):
            out[field] = spec["enum"][0]
        elif spec.get("type") == "number" or spec.get("type") == "integer":
            out[field] = 0
        elif spec.get("type") == "boolean":
            out[field] = False
        elif spec.get("type") == "array":
            out[field] = []
        elif spec.get("type") == "object":
            out[field] = {}
        elif "url" in field.lower() or "uri" in field.lower():
            out[field] = "https://example.com"
        elif "description" in field.lower():
            out[field] = "A2A read-only probe"
        elif "host" in field.lower() or "domain" in field.lower():
            out[field] = "example.com"
        else:
            out[field] = "probe"
    return out


def _retry_payload(skill, hints, note):
    """One payload, strictly from the card example / error example / schema."""
    sid = str(skill.get("id") or skill.get("name") or "").strip()
    if not sid:
        return None, None
    # The error's allowed_tools is the wire name (often underscores) and wins
    # over the card's display id (often hyphens).
    wire = sid
    for allowed in hints.get("allowed") or []:
        if _norm_id(allowed) == _norm_id(sid) or _norm_id(sid) in _norm_id(allowed):
            wire = allowed
            break
    originals = list(skill.get("examples") or [])
    has_dict_example = any(isinstance(e, dict) for e in originals)
    raw_json_string_example = None
    for e in originals:
        if isinstance(e, str):
            try:
                if isinstance(json.loads(e), dict):
                    raw_json_string_example = e.strip()
                    break
            except Exception:
                pass
    raw_text_example = next((str(e).strip() for e in originals
                             if isinstance(e, str) and str(e).strip()), None)
    examples = []
    for ex in (skill.get("examples") or [])[:4]:
        if isinstance(ex, str):
            try:
                ex = json.loads(ex)
            except Exception:
                pass
        if ex not in (None, "", [], {}):
            examples.append(ex)
    example = hints["example"] if isinstance(hints["example"], dict) else None
    if example is None:
        example = next((e for e in examples if isinstance(e, dict)), None)
    text_example = next((e for e in examples if isinstance(e, str) and e.strip()), None)

    # An error-provided full JSON-RPC example is the strongest evidence.
    if isinstance(example, dict) and example.get("jsonrpc") and example.get("method"):
        return "full", example

    envelope = None
    low = (note or "").lower()
    if "capabilityid" in low:
        envelope = "capability"
    elif "gaip_tool" in low:
        envelope = "gaip"
    elif "metadata" in low and "skill" in low:
        envelope = "metadata"
    elif hints["action"] or "action=" in low:
        envelope = "action"
    elif hints["tasks"] or "unknown task" in low or "task object" in low:
        envelope = "task"
    elif "skillid" in low:
        envelope = "skillId"
    elif "arguments" in low or "arguments" in json.dumps(example or {}, ensure_ascii=False).lower():
        envelope = "arguments"
    elif "{skill" in low and "input" in low:
        envelope = "input"
    elif "allowed_tools" in low or "tool" in low:
        envelope = "tool"
    elif text_example:
        envelope = "text"

    schema_in = _schema_input(skill)
    # A card whose examples are prose (C2MD) expects the prose, even when the
    # error names a schema field.
    if schema_in and text_example and not example and any(str(k).lower() in low for k in schema_in):
        return "text", text_example
    # A 1.0 card's example is often a JSON *string*; send it as text, not a
    # parsed data object (Pakish/Chucho).  A real object example always wins,
    # and a JSON string that is already a {skill,input} envelope stays data.
    parsed_raw = None
    if raw_json_string_example:
        try:
            parsed_raw = json.loads(raw_json_string_example)
        except Exception:
            parsed_raw = None
    has_skill_envelope = isinstance(parsed_raw, dict) and (
        any(k in parsed_raw for k in ("skill", "skillId", "capabilityId"))
        or ("input" in parsed_raw and "tool" not in parsed_raw))
    if raw_json_string_example and not has_dict_example and not has_skill_envelope and \
            re.search(r"sendmessage|supported versions?: 1\.0|a2a-version:\s*1\.0", low):
        return "text", raw_json_string_example
    if isinstance(example, dict):
        # Already an envelope? Use it as the payload.
        if any(k in example for k in ("skill", "skillId", "tool", "capabilityId", "action", "task")):
            return "envelope", example
        inner = example.get("input") if isinstance(example.get("input"), dict) else (
            example.get("arguments") if isinstance(example.get("arguments"), dict) else example)
    else:
        inner = schema_in
    if not isinstance(inner, dict):
        inner = {}
    # A required-field error is stronger evidence than a prose example.
    if schema_in and not any(k in (example or {}) for k in ("skill", "tool", "action", "task", "capabilityId")):
        if any(str(k).lower() in low for k in schema_in) or "required" in low:
            inner = schema_in
            # "Invalid params: 'agent_description' must be ..." means the data
            # part is the object itself, not a {skill, input} wrapper.
            if "{skill" not in low and "allowed_tools" not in low:
                return "envelope", inner
            if envelope in (None, "text"):
                envelope = "input" if ("input" in low or "data part" in low) else "arguments"

    if envelope == "full":
        return "full", example
    if envelope == "capability":
        return "envelope", {"capabilityId": wire, "input": inner, "predicate": {}}
    if envelope == "gaip":
        return "gaip", inner
    if envelope == "metadata":
        return "metadata", (text_example if text_example and not inner else inner)
    if envelope == "action":
        return "envelope", {"action": hints["action"] or inner.get("action") or wire, **inner}
    if envelope == "task":
        task = (hints["tasks"][0] if hints["tasks"] else inner.get("task") or wire)
        return "envelope", {"task": task, **inner}
    if envelope == "skillId":
        return "envelope", {"skillId": wire, "arguments": inner}
    if envelope == "input":
        return "envelope", {"skill": wire, "input": inner}
    if envelope == "arguments":
        return "envelope", {"skill": wire, "arguments": inner}
    if envelope == "tool":
        return "envelope", {"tool": wire, "arguments": inner}
    if envelope == "text" and text_example:
        # A "skill id required" error outranks a prose example.
        if "skill id" in low or "skill is required" in low:
            return "envelope", {"skill": wire}
        if "skill" in low or "required" in low:
            return "envelope", {"skill": wire, "arguments": inner}
        return "text", text_example
    if "skill id" in low and not inner:
        return "metadata", wire
    return "envelope", {"skill": wire, "arguments": inner}


def _retry_item(card, endpoint, note):
    """One request at most: the best read-only skill envelope for this error."""
    low = (note or "").lower()
    if not endpoint or "rest " in low and "not a json-rpc" in low:
        return None
    hints = _note_hints(note)
    skill = _pick_retry_skill(card, hints, note)
    if not skill:
        return None
    kind, payload = _retry_payload(skill, hints, note)
    if kind is None:
        return None
    sid = str(skill.get("id") or skill.get("name") or "").strip()
    wire = sid
    for allowed in hints.get("allowed") or []:
        if _norm_id(allowed) == _norm_id(sid) or _norm_id(sid) in _norm_id(allowed):
            wire = allowed
            break
    # The error decides the method; the card's protocolVersion alone is often
    # wrong (e.g. a 1.0 card that only implements message/send).
    want_send = bool(re.search(r"only\s+(?:supports\s+)?sendmessage|supported versions?:?\s*1\.0|"
                               r"a2a-version:\s*1\.0|sendmessage\s+is\s+the\s+only", low))
    if re.search(r"expected[^|]*message/send|method\s+message/send", low):
        want_send = False
    method = "SendMessage" if want_send else "message/send"
    role = "ROLE_USER" if method == "SendMessage" else "user"
    headers = {"A2A-Version": "1.0"} if method == "SendMessage" else {}
    # A full JSON-RPC example in the error is the server's exact recipe.
    if kind == "full" and isinstance(payload, dict) and payload.get("method"):
        m = str(payload["method"])
        return {"url": endpoint, "method": "JSONRPC %s + skill %s (server example)" % (m, wire[:40]),
                "variant": "1.0-jsonrpc" if m == "SendMessage" else "0.3-jsonrpc",
                "body": payload, "headers": {"A2A-Version": "1.0"} if m == "SendMessage" else {},
                "skill": wire, "envelope": "full"}
    if "command not recognized" in low:
        part = {"kind": "text", "text": "List tasks"}
    elif kind == "text" or (kind == "metadata" and isinstance(payload, str)):
        part = {"kind": "text", "text": str(payload)}
    else:
        part = _data_part(payload)
    msg = {"kind": "message", "role": role, "messageId": "probe-retry", "parts": [part]}
    if kind == "metadata":
        msg["metadata"] = {"skill": wire, "kognai.skill": wire}
    elif kind == "gaip":
        msg["metadata"] = {"gaip_tool": wire}
    body = {"jsonrpc": "2.0", "id": "probe-retry", "method": method,
            "params": {"message": msg}}
    return {"url": endpoint, "method": "JSONRPC %s + skill %s" % (method, wire[:40]),
            "variant": "1.0-jsonrpc" if method == "SendMessage" else "0.3-jsonrpc",
            "body": body, "headers": headers, "skill": wire, "envelope": kind}


def _error_code(body):
    try:
        obj = json.loads(body) if isinstance(body, str) else body
        err = obj.get("error") if isinstance(obj, dict) else None
        return err.get("code") if isinstance(err, dict) else None
    except Exception:
        return None


def bounded_skill_retry(card, endpoint, note, *, timeout=8, log_path=None):
    """Send at most one skill-shaped retry; never mutate a card or call a writer.

    Returns {outcome, skill, envelope, http, code, detail}; outcome is
    rescued | stopped | failed | skipped.  `shadow` mode only logs.
    """
    mode = skill_retry_mode()
    if mode not in ("shadow", "on"):
        return {"outcome": "skipped", "reason": "disabled"}
    if not isinstance(card, dict):
        return {"outcome": "skipped", "reason": "no live card"}
    item = _retry_item(card, endpoint, note)
    if not item:
        return {"outcome": "skipped", "reason": "no safe self-described skill"}
    st, resp, err, hdrs = post_json(item["url"], item["body"], item["headers"], timeout=timeout)
    c = classify(st, resp, variant=item.get("variant", ""), method=item["method"],
                 url=item["url"], headers=hdrs, err=err)
    code = _error_code(resp)
    stop = st is None or st in (402, 429) or (isinstance(st, int) and st >= 500) or code == -32601
    outcome = "rescued" if c.get("ok") else ("stopped" if stop else "failed")
    result = {"outcome": outcome, "skill": item.get("skill"), "envelope": item.get("envelope"),
              "http": st, "code": code, "state": c.get("state"),
              "detail": (c.get("detail") or "")[:300], "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    if mode == "shadow" or log_path:
        path = log_path or os.path.join(HERE, "data", "skill-retry-shadow.jsonl")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(result, ensure_ascii=False) + "\n")
        except Exception:
            pass
    return result



def build_plan(endpoint, *, text=CHECK_TEXT, metadata=None, include_legacy=True, cap=20,
               skills=None):
    """Every sensible read-only call shape: A2A 0.3, 0.2, 1.0 JSON-RPC and REST.

    Version order follows the user-visible convention: 0.3 `message/send`
    first, then 0.2 `tasks/send`, then 1.0 `SendMessage`, then REST.  When the
    card declares skills, the common data-part envelopes are appended.
    """
    m03, m1 = _messages(text, metadata)
    plan = []
    targets = _target_variants(endpoint)
    for t in (targets[:2] if skills else targets):
        def rpc(method, msg):
            return {"jsonrpc": "2.0", "id": "probe-" + str(abs(hash(t)) % 10 ** 8),
                    "method": method, "params": {"message": msg}}

        plan += [
            # A2A 0.3: message/send, kind:"text" parts.
            {"url": t, "method": "JSONRPC message/send", "variant": "0.3-jsonrpc",
             "body": rpc("message/send", m03), "headers": {}},
            {"url": t, "method": "JSONRPC message/send (A2A-Version 0.3)", "variant": "0.3-jsonrpc",
             "body": rpc("message/send", m03), "headers": {"A2A-Version": "0.3"}},
            {"url": t, "method": "JSONRPC message/send (A2A-Version 0.3.0)", "variant": "0.3-jsonrpc",
             "body": rpc("message/send", m03), "headers": {"A2A-Version": "0.3.0"}},
            # A2A 0.2: tasks/send.
            {"url": t, "method": "JSONRPC tasks/send", "variant": "0.2-jsonrpc",
             "body": {"jsonrpc": "2.0", "id": "probe-legacy", "method": "tasks/send",
                      "params": {"id": "probe-legacy", "message": m03}}, "headers": {}},
            # A2A 1.0: SendMessage, ROLE_* enums, version header.
            {"url": t, "method": "JSONRPC SendMessage", "variant": "1.0-jsonrpc",
             "body": rpc("SendMessage", m1), "headers": {"A2A-Version": "1.0"}},
            # A2A 1.0 REST binding.
            {"url": t + "/message:send", "method": "REST message:send", "variant": "1.0-rest",
             "body": {"message": m1}, "headers": {"A2A-Version": "1.0"}},
            # A2A 0.3 REST binding.
            {"url": t + "/v1/message:send", "method": "REST v1/message:send", "variant": "0.3-rest",
             "body": {"message": m03}, "headers": {}},
        ]
    if skills:
        t = _target_variants(endpoint)[0]
        for skill in skills:
            plan += _skill_bodies(t, skill)
    return plan[:cap]


# --------------------------------------------------------------------------
# Response-shape classification
# --------------------------------------------------------------------------
def _parse_body(body):
    """JSON, or the first JSON object in an SSE stream."""
    text = body or ""
    try:
        return json.loads(text)
    except Exception:
        pass
    m = re.search(r"data:\s*(\{.*\})", text, re.S)
    if m:
        try:
            return json.loads(m.group(1))
        except Exception:
            return None
    return None


def _harvest(node, out, depth=0):
    """Collect A2A-looking text/state/role/parts anywhere in a result object."""
    if depth > 5 or not isinstance(node, (dict, list)):
        return
    if isinstance(node, list):
        for x in node:
            _harvest(x, out, depth + 1)
        return
    st = node.get("state")
    if isinstance(st, str) and st:
        out["states"].append(st)
    role = node.get("role")
    if isinstance(role, str) and role:
        out["roles"].add(role)
    parts = node.get("parts")
    if isinstance(parts, list):
        out["saw_parts"] = True
        for p in parts:
            if not isinstance(p, dict):
                continue
            kind = p.get("kind")
            if isinstance(kind, str):
                out["kinds"].add(kind)
            if isinstance(p.get("text"), str) and p["text"].strip():
                out["texts"].append(p["text"].strip())
            data = p.get("data")
            if isinstance(data, dict) and data:
                out["saw_data"] = True
                for key in ("text", "message", "content"):
                    if isinstance(data.get(key), str) and data[key].strip():
                        out["texts"].append(data[key].strip())
    for k, v in node.items():
        if k in ("parts", "text", "data"):
            continue
        _harvest(v, out, depth + 1)


def _harvest_result(obj):
    out = {"texts": [], "states": [], "roles": set(), "kinds": set(), "saw_parts": False, "saw_data": False}
    if isinstance(obj, dict):
        _harvest(obj.get("result") if "result" in obj else obj, out)
    return out


def _state_state(state):
    return str(state or "").lower().replace("task_state_", "").replace("-", "_")


def _state_ok(state):
    return _state_state(state) in ("completed", "succeeded", "working", "submitted", "input_required")


def _protocol_label(variant, method="", obj=None, url=""):
    labels = {
        "1.0-jsonrpc": "A2A 1.0 (JSON-RPC SendMessage)",
        "0.3-jsonrpc": "A2A 0.3 (JSON-RPC message/send)",
        "0.2-jsonrpc": "A2A 0.2 (JSON-RPC tasks/send)",
        "1.0-rest": "A2A 1.0 (REST message:send)",
        "0.3-rest": "A2A 0.3 (REST v1/message:send)",
    }
    if variant in labels:
        return labels[variant]
    # The advertised method was unconvincing; infer from the response enums.
    if obj is not None:
        h = _harvest_result(obj)
        if any(r.startswith("ROLE_") for r in h["roles"]) or any(s.upper().startswith("TASK_STATE_") for s in h["states"]):
            return "A2A 1.0 (JSON-RPC)"
        if h["kinds"] & {"text", "data"}:
            return "A2A 0.3 (JSON-RPC)"
    if "tasks/send" in (method or ""):
        return "A2A 0.2 (JSON-RPC tasks/send)"
    return "A2A JSON-RPC (version unclear)"


def _looks_html(body):
    b = (body or "").lstrip().lower()
    return b.startswith("<!doctype") or b.startswith("<html") or b.startswith("<")


def _snippet(body, n=200):
    return re.sub(r"\s+", " ", (body or ""))[:n]


def _non_a2a_protocol(obj, body, url=""):
    if isinstance(obj, dict):
        if "choices" in obj:
            return "OpenAI Chat Completions (non-A2A)"
        result = obj.get("result")
        if isinstance(result, dict):
            if isinstance(result.get("content"), list):
                return "MCP JSON-RPC (non-A2A)"
            if result.get("tools") or result.get("serverInfo"):
                return "MCP JSON-RPC (non-A2A)"
        if isinstance(result, list):
            return "JSON array (non-A2A)"
    if "/mcp" in (url or "").lower():
        return "MCP JSON-RPC (non-A2A)"
    txt = body if isinstance(body, str) else ""
    low = txt.lower()
    if "-32601" in txt or "method not found" in low or "unsupported method" in low:
        return "MCP JSON-RPC (non-A2A)"
    if _looks_html(body):
        return "HTML page (non-A2A)"
    return "non-A2A response"


def classify(st, body, *, variant="", method="", url="", headers=None, err=""):
    """Classify one probe attempt by response shape, not only by status code.

    Returns a dict: state, ok, protocol, detail, http_status.
    States: sent | auth_required | needs_skill | version | method | not_a2a |
            no_endpoint | error | unreachable.
    """
    headers = {str(k).lower(): v for k, v in (headers or {}).items()}
    if st is None:
        return {"state": "unreachable", "ok": False, "protocol": "unknown (no response)",
                "detail": err or "no response", "http_status": None}
    if st in (401, 403):
        challenge = headers.get("www-authenticate") or _snippet(body, 120) or "HTTP %s" % st
        return {"state": "auth_required", "ok": False, "protocol": "A2A (auth required)",
                "detail": "authentication: %s" % challenge, "http_status": st}
    if st in (404, 405, 410):
        return {"state": "no_endpoint", "ok": False, "protocol": "unknown (no A2A endpoint)",
                "detail": "HTTP %s at %s" % (st, url), "http_status": st}
    if 500 <= st < 600:
        return {"state": "server_error", "ok": False, "protocol": "HTTP %s (temporary failure)" % st,
                "detail": "server error: HTTP %s %s" % (st, _snippet(body, 220)), "http_status": st}

    if 200 <= st < 300:
        obj = _parse_body(body)
        if obj is None:
            return {"state": "not_a2a", "ok": False, "protocol": _non_a2a_protocol(None, body, url),
                    "detail": "HTTP %s: %s" % (st, _snippet(body) or "empty body"), "http_status": st}
        if isinstance(obj, dict) and obj.get("error"):
            err_obj = obj["error"]
            msg = json.dumps(err_obj, ensure_ascii=False)[:300]
            low = msg.lower()
            if ("does not speak a2a" in low or "does not take json-rpc" in low
                    or "connect over mcp" in low or "not an a2a" in low):
                return {"state": "not_a2a", "ok": False, "protocol": "MCP JSON-RPC (non-A2A)",
                        "detail": "response: %s" % msg, "http_status": st}
            if "version" in low or "-32009" in msg or "-32600" in msg or "a2a-version" in low:
                return {"state": "version", "ok": False, "protocol": "A2A (version gate)",
                        "detail": "version negotiation: %s" % msg, "http_status": st}
            if "skill" in low:
                return {"state": "needs_skill", "ok": False, "protocol": "A2A (needs skill id)",
                        "detail": "request shape: skill id required: %s" % msg, "http_status": st}
            if ("-32601" in msg or "method not found" in low or "unsupported method" in low):
                # A2A requires message/send. A server that answers method not found
                # for it does not speak A2A -- that is the MCP/other-protocol
                # signature, whatever the URL says. Shape errors (-32602/-32600)
                # below stay as A2A request-shape problems.
                return {"state": "not_a2a", "ok": False, "protocol": "MCP JSON-RPC (non-A2A)",
                        "detail": "method: %s not implemented (MCP/other protocol): %s" % (method or "request", msg),
                        "http_status": st}
            if ("-32602" in msg or "-32600" in msg or "invalid params" in low):
                return {"state": "method", "ok": False, "protocol": "A2A JSON-RPC (request shape rejected)",
                        "detail": "request shape: %s" % msg, "http_status": st}
            if any(w in low for w in ("auth", "credential", "unauthorized", "forbidden", "api key", "token")):
                return {"state": "auth_required", "ok": False, "protocol": "A2A (auth required)",
                        "detail": "authentication: %s" % msg, "http_status": st}
            if "payment required" in low:
                return {"state": "payment_required", "ok": False, "protocol": "A2A (payment required)",
                        "detail": "payment: %s" % msg, "http_status": st}
            if "rate limit" in low:
                return {"state": "rate_limited", "ok": False, "protocol": "A2A (rate limited)",
                        "detail": "rate limit: %s" % msg, "http_status": st}
            if any(w in low for w in ("data part", "required", "missing", "parameter", "schema")):
                return {"state": "method", "ok": False, "protocol": "A2A JSON-RPC (request shape rejected)",
                        "detail": "request shape: %s" % msg, "http_status": st}
            return {"state": "error", "ok": False, "protocol": "JSON-RPC error (non-success)",
                    "detail": "server error: %s" % msg, "http_status": st}
        h = _harvest_result(obj)
        texts, state = h["texts"], (h["states"][0] if h["states"] else "")
        if texts or h["saw_data"] or _state_ok(state):
            detail = texts[0] if texts else ("structured data part" if h["saw_data"] else "state %s" % state)
            return {"state": "sent", "ok": True,
                    "protocol": _protocol_label(variant, method, obj, url),
                    "detail": detail[:300], "http_status": st}
        # A JSON-RPC success without an A2A message is still a protocol mismatch.
        proto = _non_a2a_protocol(obj, body, url)
        return {"state": "not_a2a", "ok": False, "protocol": proto,
                "detail": "HTTP %s JSON-RPC result without an A2A message: %s" % (st, _snippet(body, 160)),
                "http_status": st}

    text = _snippet(body, 220)
    low = text.lower()
    if st == 402:
        return {"state": "payment_required", "ok": False, "protocol": "A2A (payment required)",
                "detail": "payment: HTTP 402 %s" % text, "http_status": st}
    if st == 429:
        return {"state": "rate_limited", "ok": False, "protocol": "A2A (rate limited)",
                "detail": "rate limit: HTTP 429 %s" % text, "http_status": st}
    if st in (301, 302, 303, 307, 308):
        loc = headers.get("location") or ""
        return {"state": "redirect", "ok": False, "protocol": "HTTP %s redirect" % st,
                "detail": "redirect: HTTP %s -> %s" % (st, loc or "(no Location)"),
                "location": loc, "http_status": st}
    if ("does not speak a2a" in low or "does not take json-rpc" in low
            or "connect over mcp" in low or "not an a2a" in low):
        return {"state": "not_a2a", "ok": False, "protocol": "MCP JSON-RPC (non-A2A)",
                "detail": "response: HTTP %s %s" % (st, text), "http_status": st}
    if "version" in low or "-32009" in text:
        return {"state": "version", "ok": False, "protocol": "A2A (version gate)",
                "detail": "version negotiation: HTTP %s %s" % (st, text), "http_status": st}
    if ("-32601" in text or "method not found" in low or "unsupported method" in low):
        return {"state": "not_a2a", "ok": False, "protocol": "MCP JSON-RPC (non-A2A)",
                "detail": "method: HTTP %s %s" % (st, text), "http_status": st}
    if ("-32602" in text or "-32600" in text or "invalid params" in low):
        return {"state": "method", "ok": False, "protocol": "A2A JSON-RPC (request shape rejected)",
                "detail": "request shape: HTTP %s %s" % (st, text), "http_status": st}
    if "skill" in low:
        return {"state": "needs_skill", "ok": False, "protocol": "A2A (needs skill id)",
                "detail": "request shape: skill id required: HTTP %s %s" % (st, text), "http_status": st}
    if any(w in low for w in ("auth", "credential", "unauthorized", "forbidden", "api key")):
        return {"state": "auth_required", "ok": False, "protocol": "A2A (auth required)",
                "detail": "authentication: HTTP %s %s" % (st, text), "http_status": st}
    return {"state": "error", "ok": False, "protocol": "HTTP %s (server error)" % st,
            "detail": "server error: HTTP %s %s" % (st, text), "http_status": st}


# --------------------------------------------------------------------------
# Probing
# --------------------------------------------------------------------------
def auth_variants():
    """Optional credentials supplied by the operator; never guessed from the target."""
    out = []
    bearer = (os.environ.get("VERIFY_BEARER") or "").strip()
    api_key = (os.environ.get("VERIFY_API_KEY") or "").strip()
    if bearer:
        out.append({"Authorization": "Bearer " + bearer})
    if api_key:
        out += [{"x-api-key": api_key}, {"X-A2A-Key": api_key}]
        if not bearer:
            out.append({"Authorization": "Bearer " + api_key})
    return out


def _data_variant(item, text):
    """Some A2A servers reject a text-only hello and ask for a structured data part."""
    v = item.get("variant") or ""
    part = {"kind": "data", "data": {"text": text}, "mediaType": "application/json"}
    if v == "1.0-jsonrpc":
        msg = {"kind": "message", "role": "ROLE_USER", "messageId": "probe-data", "parts": [part]}
        return {"url": item["url"], "method": item["method"] + " + data part", "variant": v,
                "body": {"jsonrpc": "2.0", "id": "probe-data", "method": "SendMessage",
                         "params": {"message": msg}}, "headers": item.get("headers") or {}}
    if v == "0.3-jsonrpc":
        msg = {"kind": "message", "role": "user", "messageId": "probe-data", "parts": [part]}
        return {"url": item["url"], "method": item["method"] + " + data part", "variant": v,
                "body": {"jsonrpc": "2.0", "id": "probe-data", "method": "message/send",
                         "params": {"message": msg}}, "headers": item.get("headers") or {}}
    if v == "1.0-rest":
        msg = {"kind": "message", "role": "ROLE_USER", "messageId": "probe-data", "parts": [part]}
        return {"url": item["url"], "method": item["method"] + " + data part", "variant": v,
                "body": {"message": msg}, "headers": item.get("headers") or {}}
    if v == "0.3-rest":
        msg = {"kind": "message", "role": "user", "messageId": "probe-data", "parts": [part]}
        return {"url": item["url"], "method": item["method"] + " + data part", "variant": v,
                "body": {"message": msg}, "headers": item.get("headers") or {}}
    return None


def _shape_error(detail):
    low = (detail or "").lower()
    return any(k in low for k in ("data part", "structured", "invalid params", "fieldviolations",
                                  "request shape"))


def _supported_versions(detail):
    """Versions an endpoint says it accepts, parsed from its own error text.

    Endpoints advertise this as {"supportedVersions":["1.0"]} or a message like
    "Version 0.3 is not supported; use 1.0" / "Supported A2A version: 1.0".
    """
    d = detail or ""
    out = []
    m = re.search(r'"supportedVersions"\s*:\s*\[([^\]]*)\]', d)
    if m:
        out += re.findall(r'"([0-9][0-9.]*)"', m.group(1))
    if not out:
        out = re.findall(r'(?:use|supported(?:\s+A2A\s+version)?(?:\s+is)?|only)\s*:?\s*"?([0-9]+\.[0-9]+(?:\.[0-9]+)?)"?', d, re.I)
    seen = set()
    uniq = []
    for v in out:
        if v and v not in seen:
            seen.add(v)
            uniq.append(v)
    return uniq


def _version_variant(item, want, skill=None):
    """Rebuild the call for the version the endpoint asked for.

    A2A 1.0 speaks `SendMessage` (+ROLE_USER); 0.x speaks `message/send`
    (+user).  When the endpoint also demands a skill id, carry it as the data
    part (the common reason a version-correct call still gets -32602).
    Returns a reshaped call, or None if we cannot map the version.
    """
    v = (want or "").strip()
    major = v.split(".")[0]
    base = item["url"]
    hdrs = dict(item.get("headers") or {})
    hdrs["A2A-Version"] = v
    mid = "probe-ver"
    if major == "1":
        role, method = "ROLE_USER", "SendMessage"
    elif major == "0":
        role, method = "user", "message/send"
    else:
        return None
    if skill:
        # Version-correct call that also satisfies a skill-id gate.
        sid = str(skill.get("id") or skill.get("name") or "").strip()
        data = {"skillId": sid, "arguments": {}}
        part = {"kind": "data", "data": data, "mediaType": "application/json"}
        body = {"kind": "message", "role": role, "messageId": mid, "parts": [part]}
        return {"url": base, "method": "JSONRPC %s + skill (adapted %s)" % (method, v),
                "variant": "1.0-jsonrpc" if major == "1" else "0.3-jsonrpc",
                "body": {"jsonrpc": "2.0", "id": mid, "method": method,
                         "params": {"message": body}}, "headers": hdrs}
    text_part = {"kind": "text", "text": CHECK_TEXT}
    body = {"kind": "message", "role": role, "messageId": mid, "parts": [text_part]}
    return {"url": base, "method": "JSONRPC %s (adapted %s)" % (method, v),
            "variant": "1.0-jsonrpc" if major == "1" else "0.3-jsonrpc",
            "body": {"jsonrpc": "2.0", "id": mid, "method": method,
                     "params": {"message": body}}, "headers": hdrs}


_STATE_RANK = {"needs_skill": 5, "version": 4, "method": 3, "not_a2a": 3, "error": 2,
               "server_error": 2, "payment_required": 2, "rate_limited": 2, "redirect": 1,
               "no_endpoint": 1, "unreachable": 0}


def _failure_score(c):
    """Prefer the most specific reason over the last one seen."""
    score = _STATE_RANK.get(c.get("state"), 0)
    low = (c.get("detail") or "").lower()
    for k in ("skill", "data part", "structured", "version"):
        if k in low:
            score += 2
    return score


def _non_a2a(c):
    """An endpoint that answered as MCP (or another non-A2A protocol) is not a
    protocol mismatch; the shape is known, we just do not speak it."""
    p = (c.get("protocol") or "").lower()
    return "mcp" in p or "non-a2a" in p


def probe_endpoint(endpoint, *, timeout=6, deadline=None, text=CHECK_TEXT, metadata=None,
                   include_legacy=True, skills=None):
    """Try the matrix against one endpoint. Returns a dict with attempts + verdict."""
    started = time.time()
    if not netguard.is_public_url(endpoint):
        c = {"state": "blocked", "protocol": "unknown (blocked target)",
             "detail": "blocked: endpoint is not a public http(s) URL on an allowed port"}
        return _verdict("invalid_endpoint", c, {"url": endpoint, "method": "a2a.probe.matrix"},
                        [], started)
    plan = build_plan(endpoint, text=text, metadata=metadata, include_legacy=include_legacy,
                      skills=skills, cap=30 if skills else 20)
    attempts = []
    best = None
    any_reply = False
    any_auth = False
    network_fail = 0
    for item in plan:
        if deadline and time.time() > deadline:
            attempts.append({"phase": "handshake", "url": item["url"], "method": item["method"],
                             "variant": item.get("variant"), "http_status": None, "state": "skipped",
                             "note": "budget exhausted"})
            break
        st, body, err, hdrs = post_json(item["url"], item["body"], item["headers"], timeout=timeout,
                                        deadline=deadline)
        c = classify(st, body, variant=item.get("variant", ""), method=item["method"],
                     url=item["url"], headers=hdrs, err=err)
        attempts.append({"phase": "handshake", "url": item["url"], "method": item["method"],
                         "variant": item.get("variant"), "http_status": st, "state": c["state"],
                         "protocol": c["protocol"], "note": (c["detail"] or "")[:220],
                         "retry_after": int(max(_retry_after(hdrs), _retry_after_body(body))) if st == 429 else 0})
        if st is None:
            network_fail += 1
            if network_fail >= 4:
                break  # host is down; do not burn the whole budget
            continue
        network_fail = 0
        any_reply = True
        if c["state"] == "auth_required":
            any_auth = True
            for h in auth_variants():
                st2, body2, err2, hdrs2 = post_json(item["url"], item["body"], {**item["headers"], **h},
                                                    timeout=timeout, deadline=deadline)
                c2 = classify(st2, body2, variant=item.get("variant", ""), method=item["method"],
                              url=item["url"], headers=hdrs2, err=err2)
                label = item["method"] + " + " + next(iter(h))
                attempts.append({"phase": "handshake", "url": item["url"], "method": label,
                                 "variant": item.get("variant"), "http_status": st2, "state": c2["state"],
                                 "protocol": c2["protocol"], "note": (c2["detail"] or "")[:220]})
                if c2["ok"]:
                    return _verdict("verified", c2, item, attempts, started)
        if c["state"] == "redirect" and c.get("location"):
            nurl = netguard.redirect_target(item["url"], c["location"])
            if not nurl:
                attempts.append({"phase": "handshake", "url": item["url"],
                                 "method": item["method"] + " + redirect", "http_status": st,
                                 "state": "blocked",
                                 "note": "redirect target is not a public http(s) URL on an allowed port"})
            elif nurl != item["url"]:
                st4, body4, err4, hdrs4 = post_json(nurl, item["body"], item["headers"], timeout=timeout,
                                                    deadline=deadline)
                c4 = classify(st4, body4, variant=item.get("variant", ""),
                              method=item["method"] + " + redirect", url=nurl, headers=hdrs4, err=err4)
                # A redirect target is often the interesting internal address an
                # attacker is probing for; never copy its response body into the
                # public record.  State/protocol is enough evidence.
                safe_note = "redirect target: %s (%s)" % (c4["state"], c4.get("protocol") or "unknown")
                attempts.append({"phase": "handshake", "url": nurl, "method": item["method"] + " + redirect",
                                 "variant": item.get("variant"), "http_status": st4, "state": c4["state"],
                                 "protocol": c4["protocol"], "note": safe_note})
                if c4["ok"]:
                    return _verdict("verified", {**c4, "detail": safe_note},
                                    {**item, "url": nurl, "method": item["method"] + " + redirect"},
                                    attempts, started)
                if best is None or _failure_score(c4) > _failure_score(best):
                    best = {**c4, "detail": safe_note}
        if c["state"] == "method" and _shape_error(c["detail"]):
            dv = _data_variant(item, text)
            if dv:
                st3, body3, err3, hdrs3 = post_json(dv["url"], dv["body"], dv["headers"], timeout=timeout,
                                                    deadline=deadline)
                c3 = classify(st3, body3, variant=dv["variant"], method=dv["method"],
                              url=dv["url"], headers=hdrs3, err=err3)
                attempts.append({"phase": "handshake", "url": dv["url"], "method": dv["method"],
                                 "variant": dv["variant"], "http_status": st3, "state": c3["state"],
                                 "protocol": c3["protocol"], "note": (c3["detail"] or "")[:220]})
                if c3["ok"]:
                    return _verdict("verified", c3, dv, attempts, started)
                if c3["state"] in ("version", "needs_skill", "method", "not_a2a"):
                    if best is None or _failure_score(c3) > _failure_score(best):
                        best = c3
        # Version self-negotiation: when the endpoint names the versions it
        # accepts, retry the call reshaped for that version (method name +
        # ROLE_* + A2A-Version header). Many 1.0-only runners reject the 0.x
        # `message/send` name and tell us exactly which version to use. If the
        # endpoint also gates on a skill id, retry once more carrying the
        # card's skill as the data part — a version-correct call can still be
        # rejected with -32602 until it names a supported skill.
        if c["state"] == "version":
            for want in _supported_versions(c["detail"])[:2]:
                vv = _version_variant(item, want)
                if not vv:
                    continue
                st5, body5, err5, hdrs5 = post_json(vv["url"], vv["body"], vv["headers"],
                                                    timeout=timeout, deadline=deadline)
                c5 = classify(st5, body5, variant=vv["variant"], method=vv["method"],
                              url=vv["url"], headers=hdrs5, err=err5)
                attempts.append({"phase": "handshake", "url": vv["url"], "method": vv["method"],
                                 "variant": vv["variant"], "http_status": st5, "state": c5["state"],
                                 "protocol": c5["protocol"], "note": (c5["detail"] or "")[:220]})
                if c5["ok"]:
                    return _verdict("verified", c5, vv, attempts, started)
                if best is None or _failure_score(c5) > _failure_score(best):
                    best = c5
                # version right but still gated on a skill -> retry with skill
                if c5["state"] in ("needs_skill", "method") and skills:
                    for sk in skills[:1]:
                        vs = _version_variant(item, want, skill=sk)
                        if not vs:
                            continue
                        st6, body6, err6, hdrs6 = post_json(vs["url"], vs["body"], vs["headers"],
                                                            timeout=timeout, deadline=deadline)
                        c6 = classify(st6, body6, variant=vs["variant"], method=vs["method"],
                                      url=vs["url"], headers=hdrs6, err=err6)
                        attempts.append({"phase": "handshake", "url": vs["url"],
                                         "method": vs["method"], "variant": vs["variant"],
                                         "http_status": st6, "state": c6["state"],
                                         "protocol": c6["protocol"],
                                         "note": (c6["detail"] or "")[:220]})
                        if c6["ok"]:
                            return _verdict("verified", c6, vs, attempts, started)
                        if best is None or _failure_score(c6) > _failure_score(best):
                            best = c6
        # needs_skill fallback: a skill-id gate is sometimes satisfied only when
        # the id rides on a specific binding (SendMessage vs message/send). The
        # plan already tried the plain skill bodies; retry the advertised skill
        # over the version the endpoint asked for if it stated one.
        if c["state"] == "needs_skill" and skills:
            want = (_supported_versions(c["detail"]) or ["1.0"])[0]
            for sk in skills[:1]:
                vs = _version_variant(item, want, skill=sk)
                if not vs:
                    continue
                st7, body7, err7, hdrs7 = post_json(vs["url"], vs["body"], vs["headers"],
                                                    timeout=timeout, deadline=deadline)
                c7 = classify(st7, body7, variant=vs["variant"], method=vs["method"],
                              url=vs["url"], headers=hdrs7, err=err7)
                attempts.append({"phase": "handshake", "url": vs["url"], "method": vs["method"],
                                 "variant": vs["variant"], "http_status": st7, "state": c7["state"],
                                 "protocol": c7["protocol"], "note": (c7["detail"] or "")[:220]})
                if c7["ok"]:
                    return _verdict("verified", c7, vs, attempts, started)
                if best is None or _failure_score(c7) > _failure_score(best):
                    best = c7
        if c["ok"]:
            return _verdict("verified", c, item, attempts, started)
        # Keep the most specific failure, not simply the last one.
        if best is None or _failure_score(c) > _failure_score(best):
            best = c
    if any_auth and not any(c.get("state") == "sent" for c in attempts):
        c = best if best and best["state"] == "auth_required" else {
            "state": "auth_required", "protocol": "A2A (auth required)",
            "detail": "authentication: endpoint requires credentials on every shape tried"}
        return _verdict("auth_required", c, None, attempts, started)
    if any_reply:
        c = best or {"state": "no_endpoint", "protocol": "unknown (no A2A endpoint)",
                     "detail": "every advertised path returned 404/405/410"}
        # Payment/rate/404 are operational facts, not protocol mismatches.
        if _non_a2a(c):
            return _verdict("not_a2a", c, None, attempts, started)
        if c["state"] == "not_a2a":
            return _verdict("not_a2a", c, None, attempts, started)
        mapped = {
            "payment_required": "payment_required",
            "rate_limited": "rate_limited",
            "server_error": "transient",
            "error": "transient",
            "no_endpoint": "no_endpoint",
            "redirect": "no_endpoint",
            "unreachable": "transient",
        }.get(c["state"])
        if mapped:
            return _verdict(mapped, c, None, attempts, started)
        return _verdict("protocol_mismatch", c, None, attempts, started)
    c = best or {"state": "unreachable", "protocol": "unknown (no response)",
                 "detail": "no response from the endpoint"}
    return _verdict("unreachable", c, None, attempts, started)


def _verdict(result, c, item, attempts, started):
    return {
        "result": result,
        "state": c.get("state"),
        "protocol": c.get("protocol") or "unknown",
        "blocked_step": "" if result == "verified" else (c.get("detail") or ""),
        "detail": c.get("detail") or "",
        "method": (item or {}).get("method", ""),
        "endpoint_used": (item or {}).get("url", ""),
        "attempts": attempts,
        "retry_after": max([int(a.get("retry_after") or 0) for a in attempts] or [0]),
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
        "elapsed_ms": int((time.time() - started) * 1000),
    }


def _norm_endpoint(card):
    ep = (card.get("url") or card.get("endpoint") or "").strip()
    if ep:
        return ep
    for u, _, _ in advertised_endpoints(card):
        return u
    return ""


def retest(card, *, timeout=CARD_READ_TIMEOUT, card_timeout=CARD_READ_TIMEOUT, deadline_seconds=45):
    """Refresh the card, then try every endpoint it advertises. Returns an outcome."""
    url = (card.get("card_url") or card.get("url") or "").strip()
    started = time.time()
    deadline = started + deadline_seconds
    attempts = []
    if not vstatus.is_http_url(url) or not netguard.is_public_url(url):
        return {
            "result": "invalid_endpoint", "state": "blocked",
            "protocol": "unknown (invalid address)",
            "blocked_step": "invalid address: not a public absolute http(s) URL: %s" % url[:200],
            "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
            "method": "card.get", "endpoint_used": "", "attempts": attempts,
            "elapsed_ms": int((time.time() - started) * 1000), "card_refreshed": False,
            "card_source": "",
        }
    # Card GET has its own 30s budget (connect 5s / read 15s, two retries);
    # the endpoint probe still runs when the card URL is slow or gone.
    card_deadline = started + min(CARD_DEADLINE, max(10, deadline_seconds * 0.6))
    fresh, catt, raw, http_status, fresh_from = discover_card(url, timeout=card_timeout, deadline=card_deadline)
    attempts += catt
    endpoint = _norm_endpoint(fresh) if fresh else _norm_endpoint(card)
    if fresh and fresh.get("protocolVersion"):
        card = {**card, "advertised_protocol": fresh.get("protocolVersion")}
    endpoints = []
    if fresh:
        endpoints = [u for u, binding, _ in advertised_endpoints(fresh) if binding in ("JSONRPC", "HTTP+JSON", "HTTP")][:2]
    if endpoint and endpoint not in endpoints:
        endpoints.insert(0, endpoint)
    if not endpoints:
        codes = {a.get("http_status") for a in attempts if isinstance(a.get("http_status"), int)}
        net_fail = any(a.get("http_status") is None and a.get("state") not in ("skipped",) for a in attempts)
        if fresh is None:
            result = "transient" if (net_fail or any(c >= 500 for c in codes)) else "no_endpoint"
            state = "unreachable" if net_fail else "no_endpoint"
        else:
            result, state = "no_endpoint", "no_endpoint"
        return {
            "result": result,
            "state": state,
            "protocol": "unknown (card has no endpoint)",
            "blocked_step": "discovery: no parseable Agent Card with an endpoint at %s" % url,
            "method": "card.get", "endpoint_used": "", "attempts": attempts,
            "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
            "elapsed_ms": int((time.time() - started) * 1000), "card_refreshed": fresh is not None,
            "card_source": fresh_from,
        }
    last = None
    skills = safe_skills(fresh or card)
    for ep in endpoints:
        out = probe_endpoint(ep, timeout=timeout, deadline=deadline, skills=skills)
        attempts += out["attempts"]
        last = out
        if out["result"] in ("verified", "auth_required"):
            break
    out = dict(last)
    out["attempts"] = attempts
    out["elapsed_ms"] = int((time.time() - started) * 1000)
    out["card_refreshed"] = fresh is not None
    out["card_source"] = fresh_from
    out["endpoint_used"] = out.get("endpoint_used") or endpoints[0]
    out["http_status"] = fresh_from and http_status
    return out


# --------------------------------------------------------------------------
# Card selection / persistence
# --------------------------------------------------------------------------
def is_protocol_mismatch(card):
    st = card.get("exchange") or "pending"
    note = str(card.get("exchange_note") or "")
    if st in _MISMATCH_EXCHANGE:
        return True
    # A JSON-RPC reply that is not a completed call is also a protocol mismatch.
    return st == "error" and '"jsonrpc"' in note


EXCHANGE_FOR_RESULT = {
    "verified": "sent",
    "auth_required": "needs_auth",
    "protocol_mismatch": "version",
    "not_a2a": "not_a2a",
    "no_endpoint": "no_endpoint",
    "invalid_endpoint": "invalid_endpoint",
    "payment_required": "payment_required",
    "rate_limited": "rate_limited",
    "transient": "transient",
    "failed": "transient",
    "unreachable": "unreachable",
    "invalid_card": "error",
}
RESULT_LEVEL = {
    "verified": "endpoint_answered", "auth_required": "endpoint_auth",
    "protocol_mismatch": "endpoint_answered", "not_a2a": "endpoint_answered",
    "no_endpoint": "endpoint_answered", "invalid_endpoint": "card_invalid",
    "payment_required": "endpoint_answered",
    "rate_limited": "endpoint_answered", "transient": "endpoint_error",
    "failed": "endpoint_error",
    "unreachable": "endpoint_down", "invalid_card": "card_invalid",
}
RESULT_CONFIDENCE = {
    "verified": 0.8, "auth_required": 0.6, "protocol_mismatch": 0.6, "not_a2a": 0.55,
    "no_endpoint": 0.6, "invalid_endpoint": 0.9,
    "payment_required": 0.6, "rate_limited": 0.55,
    "transient": 0.5, "failed": 0.55, "unreachable": 0.5, "invalid_card": 0.4,
}


def _short_note(outcome):
    protocol = outcome.get("protocol") or "unknown"
    if outcome["result"] == "verified":
        return "%s %s: %s" % (outcome.get("method") or "A2A", outcome.get("endpoint_used") or "",
                              str(outcome.get("detail") or "")[:240])
    return "%s: %s" % (protocol, outcome.get("blocked_step") or "")


def _card_for_record(card, outcome):
    """The stored card, with the fields verification.build_record() expects."""
    out = dict(card)
    exchange = EXCHANGE_FOR_RESULT.get(outcome["result"], "error")
    # Keep the more specific mismatch state so the UI can explain it.
    if outcome["result"] == "protocol_mismatch" and outcome.get("state") in _MISMATCH_EXCHANGE:
        exchange = outcome["state"]
    out["exchange"] = exchange
    out["exchange_note"] = _short_note(outcome)[:1000]
    # The sample time (probe start), not the write time: it is the ordering key
    # for checked_at guards and must not move later while a batch is in flight.
    out["exchanged_at"] = outcome.get("checked_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    out["protocol_actual"] = outcome.get("protocol") or "unknown"
    out["blocked_step"] = outcome.get("blocked_step") or ""
    out["probe"] = {
        "result": outcome["result"],
        "protocol": outcome.get("protocol"),
        "blocked_step": outcome.get("blocked_step"),
        "endpoint_used": outcome.get("endpoint_used"),
        "method": outcome.get("method"),
        "tries": len(outcome.get("attempts") or []),
        "attempts": (outcome.get("attempts") or [])[-14:],
        "checked_at": outcome.get("checked_at"),
        "retry_after": int(outcome.get("retry_after") or 0),
    }
    if outcome.get("retry_after"):
        out["retry_after_seconds"] = int(outcome["retry_after"])
    else:
        out.pop("retry_after_seconds", None)
    out["_result"] = outcome["result"]
    out["_level"] = RESULT_LEVEL.get(outcome["result"], "endpoint_error")
    out["_confidence"] = RESULT_CONFIDENCE.get(outcome["result"], 0.5)
    return out


def apply_outcome(con, card, outcome):
    """Write the corrected card + signed verification record into the local DB.

    A batch that started earlier may finish after a newer probe.  `checked_at`
    is the ordering guard: a stale outcome never overwrites fresher evidence.
    """
    import verification  # local import: signing/key config lives there

    rec_card = _card_for_record(card, outcome)
    url = card.get("card_url") or ""
    new_at = rec_card["exchanged_at"]
    row = con.execute("SELECT doc FROM cards WHERE card_url=?", (url,)).fetchone()
    if row:
        try:
            current = json.loads(row[0])
        except Exception:
            current = {}
        old_at = str(current.get("exchanged_at") or "")
        if old_at and old_at >= new_at:
            return current, None  # newer (or same-second) evidence already stored
    hist = []
    try:
        import db as _db
        hist = _db.probe_history(con, url)
    except Exception:
        hist = []
    rec_card["status"] = vstatus.classify_card(rec_card, hist)
    trail = [{"checked_at": rec_card["exchanged_at"], "network": vstatus.network_name(),
              "status": rec_card["status"]}] + hist
    rec_card["status"] = vstatus.classify_card(rec_card, trail)
    rec_card["next_retry"] = vstatus.next_retry_from(rec_card, trail)
    sec = vstatus.secondary_cause(rec_card.get("exchange_note"),
                                  (rec_card.get("probe") or {}).get("attempts"),
                                  rec_card["status"])
    if sec:
        rec_card["secondary_status"] = sec
    else:
        rec_card.pop("secondary_status", None)
    error_class = outcome.get("state") if outcome["result"] in ("transient", "unreachable", "failed") else ""
    vstatus.apply_health(rec_card, rec_card["status"], rec_card["exchanged_at"],
                         rec_card.get("exchange_note"), error_class=error_class)
    stored = {k: v for k, v in rec_card.items() if not k.startswith("_")}
    con.execute(
        "UPDATE cards SET exchange=?, doc=? WHERE card_url=?",
        (rec_card["exchange"], json.dumps(stored, ensure_ascii=False), url),
    )
    # Sign only after the canonical status is final: the record must never
    # disagree with the page.
    record = verification.build_record(
        rec_card,
        checked_at=rec_card["exchanged_at"],
        method=outcome.get("method") or "a2a.probe.matrix",
        http_status=None,
        response_state=rec_card["exchange"],
        latency_ms=outcome.get("elapsed_ms"),
        evidence_note=rec_card["exchange_note"],
        attempts=outcome.get("attempts"),
        endpoint_used=outcome.get("endpoint_used"),
        protocol=outcome.get("protocol"),
        blocked_step=outcome.get("blocked_step") or "",
    )
    try:
        import db as _db
        _db.add_probe_history(con, url, rec_card["exchanged_at"], rec_card["status"],
                              network=vstatus.network_name(), http_status=None,
                              note=rec_card.get("exchange_note"),
                              retry_after=outcome.get("retry_after"))
    except Exception:
        pass
    verification.upsert(con, record)
    con.commit()
    return rec_card, record


def load_cards(source):
    if source == "db":
        import db
        con = db.connect()
        try:
            return list(db.load_cards(con).values()), con
        except Exception:
            con.close()
            raise
    with open(source, encoding="utf-8") as f:
        d = json.load(f)
    return d.get("cards") or [], None


def run(cards, *, workers=12, timeout=6, deadline=28, progress=None):
    """Probe a list of cards in parallel, preserving order."""
    results = [None] * len(cards)

    def one(i):
        try:
            out = retest(cards[i], timeout=timeout, deadline_seconds=deadline)
        except Exception as e:
            out = {"result": "failed", "state": "error", "protocol": "unknown (probe error)",
                   "blocked_step": "%s: %s" % (type(e).__name__, e), "attempts": [],
                   "method": "", "endpoint_used": cards[i].get("endpoint") or "", "elapsed_ms": 0}
        results[i] = out
        if progress:
            progress(i, cards[i], out)
        return out

    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        list(ex.map(one, range(len(cards))))
    return results


def report(cards, outcomes, *, generated_at=None):
    rows = []
    counts = {}
    for c, o in zip(cards, outcomes):
        counts[o["result"]] = counts.get(o["result"], 0) + 1
        rows.append({
            "name": c.get("name"), "card_url": c.get("card_url"), "endpoint": c.get("endpoint"),
            "previous_exchange": c.get("exchange"),
            "previous_note": (c.get("exchange_note") or "")[:300],
            "result": o["result"], "state": o.get("state"),
            "protocol": o.get("protocol"), "blocked_step": o.get("blocked_step"),
            "method": o.get("method"), "endpoint_used": o.get("endpoint_used"),
            "attempts": o.get("attempts") or [], "elapsed_ms": o.get("elapsed_ms"),
        })
    return {
        "generated_at": generated_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "count": len(rows), "counts": counts, "results": rows,
    }


def render_markdown(rep, *, limit=None):
    """Summary + every result; the JSON next to it carries the full attempt trail."""
    rows = rep["results"]
    ok = [r for r in rows if r["result"] == "verified"]
    bad = [r for r in rows if r["result"] != "verified"]
    lines = [
        "# 协议不符复测报告 / Protocol-mismatch retest",
        "",
        "生成时间：%s · 复测 %d 张 · 结果：%s" % (
            rep["generated_at"], rep["count"],
            "，".join("%s %d" % (k, v) for k, v in sorted(rep["counts"].items()))),
        "",
        "## 已能通的 %d 张（记录已按对方实际协议修正）" % len(ok),
        "",
        "| # | 名片 | 对方协议 | 入口 / 调用 |",
        "|---|------|---------|-------------|",
    ]
    for i, r in enumerate(ok, 1):
        lines.append("| %d | [%s](%s) | %s | %s %s |" % (
            i, (r.get("name") or "").replace("|", "/"), r.get("card_url") or "",
            (r.get("protocol") or "").replace("|", "/"),
            (r.get("method") or "").replace("|", "/"), (r.get("endpoint_used") or "").replace("|", "/")))
    lines += [
        "",
        "## 仍不通的 %d 张（写明对方实际协议与卡点）" % len(bad),
        "",
        "| # | 名片 | 状态 | 对方协议 | 卡在哪一步 | 试过 |",
        "|---|------|------|---------|-----------|------|",
    ]
    for i, r in enumerate(bad[:limit] if limit else bad, 1):
        tries = "；".join(
            "%s → %s%s" % (a.get("method") or "?", a.get("state") or "?",
                           " HTTP %s" % a.get("http_status") if a.get("http_status") else "")
            for a in (r.get("attempts") or [])[-6:])
        lines.append("| %d | [%s](%s) | %s | %s | %s | %s |" % (
            i, (r.get("name") or "").replace("|", "/"), r.get("card_url") or "",
            r["result"], (r.get("protocol") or "").replace("|", "/"),
            (r.get("blocked_step") or "").replace("|", "/")[:200],
            tries.replace("|", "/")[:300]))
    if limit and len(bad) > limit:
        lines.append("")
        lines.append("其余 %d 张见同名 JSON。" % (len(bad) - limit))
    return "\n".join(lines) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description="Re-test protocol-mismatch Agent Cards with a reusable A2A probe matrix.")
    ap.add_argument("--source", default="cards.json", help="cards.json path, or 'db' to use data/agent.db")
    ap.add_argument("--url", action="append", default=[], help="probe one card URL (repeatable)")
    ap.add_argument("--all", action="store_true", help="probe every card, not only protocol mismatches")
    ap.add_argument("--limit", type=int, default=0, help="max cards to probe")
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--timeout", type=float, default=6, help="seconds per call shape")
    ap.add_argument("--deadline", type=float, default=28, help="seconds per card")
    ap.add_argument("--retry-report",
                    help="re-probe only failed/unreachable rows from an earlier JSON report")
    ap.add_argument("--out", help="write the JSON report here")
    ap.add_argument("--md", help="write a Markdown report here")
    ap.add_argument("--apply", action="store_true", help="write corrected cards + signed records to data/agent.db")
    args = ap.parse_args(argv)

    con = None
    if args.url:
        cards = [{"name": u, "card_url": u, "endpoint": "", "exchange": "pending"} for u in args.url]
    else:
        cards, con = load_cards(args.source)
    if not args.all and not args.url:
        cards = [c for c in cards if is_protocol_mismatch(c)]
    if args.retry_report:
        with open(args.retry_report, encoding="utf-8") as f:
            prev = json.load(f)
        wanted = {r.get("card_url") for r in prev.get("results") or []
                  if r.get("result") in ("failed", "unreachable")}
        cards = [c for c in cards if c.get("card_url") in wanted]
    if args.limit:
        cards = cards[: args.limit]
    if not cards:
        print("nothing to probe", file=sys.stderr)
        return 0
    if args.apply and con is None:
        print("--apply requires --source db", file=sys.stderr)
        return 2

    print("probing %d cards with %d workers" % (len(cards), args.workers), file=sys.stderr)
    t0 = time.time()
    done = [0]

    def progress(i, card, out):
        done[0] += 1
        print("[%d/%d] %-42s %-18s %s" % (
            done[0], len(cards), (card.get("name") or "")[:42], out["result"],
            (out.get("protocol") or "")[:78]), file=sys.stderr, flush=True)

    outcomes = run(cards, workers=args.workers, timeout=args.timeout,
                   deadline=args.deadline, progress=progress)
    if args.apply:
        for card, out in zip(cards, outcomes):
            apply_outcome(con, card, out)
        print("applied %d corrections to data/agent.db" % len(outcomes), file=sys.stderr)

    rep = report(cards, outcomes)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(rep, f, ensure_ascii=False, indent=1)
        print("wrote " + args.out, file=sys.stderr)
    if args.md:
        os.makedirs(os.path.dirname(os.path.abspath(args.md)), exist_ok=True)
        with open(args.md, "w", encoding="utf-8") as f:
            f.write(render_markdown(rep))
        print("wrote " + args.md, file=sys.stderr)
    if not args.out and not args.md:
        json.dump(rep, sys.stdout, ensure_ascii=False, indent=1)
    print("done in %.1fs: %s" % (time.time() - t0, rep["counts"]), file=sys.stderr)
    if con is not None:
        con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
