"""Three-layer verification of an A2A skill.

L1  handshake          the endpoint answers an A2A hello (existing probe matrix)
L2  read-only call      a skill declared as read-only is really called once and
                        its answer is recorded (a real result, no side effects)
L3  validation only     a skill with side effects is never executed: we send a
                        structurally valid but incomplete request and accept a
                        parameter-validation error as proof that the skill and
                        its validator exist.  `skill_executed` stays false.

Conservative rules:
  * a skill whose semantics are unclear is treated as L3 (never L2);
  * a declared side-effect skill is only called for real (L2) when the card
    itself declares a sandbox / demo / testnet / staging environment;
  * at most 3 POST rounds per card, all through probe_matrix's HostGate;
  * every attempt and its evidence is appended to probe_history.

    python3 capability.py --source db --apply            # batch rescue (worker stopped)
    python3 capability.py --url https://host/card.json   # one card, print only
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import re
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import db as agentdb
import netguard
import probe_matrix as pm
import status as vstatus
import verification

AUTH_STATUSES = ("not_requested", "requested", "authorized", "denied", "sandbox")
MAX_ROUNDS = int(os.environ.get("CAPABILITY_ROUNDS", "3"))
CALL_TIMEOUT = float(os.environ.get("CAPABILITY_TIMEOUT", "6"))
CARD_DEADLINE = float(os.environ.get("CAPABILITY_DEADLINE", "42"))

READ_ONLY = re.compile(
    r"search|find|get|list|info|status|lookup|read|catalog|catalogue|discover|"
    r"price|quote|check|snapshot|front[_ -]?page|summary|describe|verify|resolve|"
    r"query|browse|fetch|show|detail|overview|evaluate|assess|calculate|compute|"
    r"convert|analy[sz]e|detect|score|estimate|translate|weather|forecast|look",
    re.I)
SIDE_EFFECT = re.compile(
    r"hire|pay|purchase|buy|order|register|create|delete|update|write|send|transfer|"
    r"cancel|subscribe|book|sign|deploy|mint|swap|stake|withdraw|deposit|post|publish|"
    r"submit|apply|upload|remove|insert|execute|run|start|stop|schedule|notify|invite|"
    r"join|claim|redeem|approve|revoke|grant|set|patch|put|modify|rename|move|copy|"
    r"generate|train|fine[- ]?tune|launch|email|e-mail|sms|push|webhook|broadcast|"
    r"newsletter|deliver|post_to|send_to", re.I)
DELIVERY = re.compile(
    r"send[_ -]?|notify|email|e-mail|sms|push|webhook|broadcast|newsletter|deliver|"
    r"post_to|post to|channel|group|broadcast", re.I)
SANDBOX = re.compile(
    r"\b(?:sandbox|testnet|staging|"
    r"demo[ _-]?(?:environment|mode|only|account|endpoint|server|instance|site)|"
    r"test[ _-]?(?:environment|mode|net|network|key|credential|credentials|token|"
    r"api[ _-]?key|server|instance)|"
    r"synthetic[ _-]?(?:data|input)|mock[ _-]?(?:environment|mode))\b", re.I)
VALIDATION = re.compile(
    r"invalid params|-32602|-32600|-32603|missing|required|fieldviolations?|"
    r"schema|expected|must include|provide one of|invalid_input|not recognized|"
    r"unknown field|data part|action and arguments|parameter", re.I)
NO_SKILL = re.compile(r"method not found|-32601|no such method|unknown skill|"
                      r"skill not found|unsupported method", re.I)

TIERS = {
    "L1": ("L1 握手通过", "L1 handshake",
           "只完成了 A2A 握手，没有调用技能。", "Handshake only; no skill was called."),
    "L2": ("L2 只读调用成功", "L2 read-only call succeeded",
           "按对方声明的只读技能真实调用了一次，拿到结果；没有副作用。",
           "A declared read-only skill was really called once and returned a result; no side effect."),
    "L3": ("L3 仅参数校验", "L3 parameter check only",
           "用不完整参数触发了对方的参数校验；只证明技能与校验存在，未执行、无副作用。",
           "An incomplete request triggered parameter validation; it proves the skill and its validator exist. Nothing was executed."),
    "unknown": ("层级未记录", "Tier not recorded",
                "历史记录或当前证据没有可核验的 L1/L2/L3 层级；不得按 L1 展示。",
                "No evidence records an L1/L2/L3 tier for this record; it must not be presented as L1."),
}


# --------------------------------------------------------------------------
# Pure helpers (unit-testable, no network)
# --------------------------------------------------------------------------
def skill_text(skill) -> str:
    if isinstance(skill, str):
        return skill.lower()
    if not isinstance(skill, dict):
        return ""
    parts = [skill.get("id"), skill.get("name"), skill.get("description")]
    parts += [str(x) for x in (skill.get("tags") or [])]
    return " ".join(str(p) for p in parts if p).lower()


def skill_mode(skill) -> str:
    """read_only | side_effect | unknown (unknown is handled as L3)."""
    text = skill_text(skill)
    if not text:
        return "unknown"
    side = bool(SIDE_EFFECT.search(text))
    read = bool(READ_ONLY.search(text))
    if side:
        return "side_effect"          # also when both match: conservative
    return "read_only" if read else "unknown"


def side_effect_reason(skill) -> str:
    text = skill_text(skill)
    if DELIVERY.search(text):
        return "技能会对外投递（邮件/短信/推送/第三方群组或频道/webhook），一调用就有真人收到东西且收不回来"
    return "技能会改变状态或产生业务副作用（下单/支付/写入/删除等）"


def sandbox_evidence(card) -> str:
    """The card's own words that declare a safe test environment, if any."""
    chunks = []
    for key in ("endpoint", "url", "description", "name"):
        if card.get(key):
            chunks.append(str(card[key]))
    if card.get("environment"):
        chunks.append(str(card["environment"]))
    if card.get("skills"):
        chunks.append(json.dumps(card["skills"], ensure_ascii=False))
    text = " ".join(chunks)
    m = SANDBOX.search(text)
    if not m:
        return ""
    start = max(0, m.start() - 40)
    return re.sub(r"\s+", " ", text[start:m.end() + 40]).strip()[:160]


def authorization(card, sandbox="") -> str:
    """Per-card probe authorization: only authorized/sandbox may make real calls."""
    v = str(card.get("probe_authorization") or "").lower()
    if v in AUTH_STATUSES:
        return v
    return "sandbox" if sandbox else "not_requested"


def skill_key(skill) -> str:
    sid = ""
    if isinstance(skill, dict):
        sid = str(skill.get("id") or skill.get("name") or "")
    else:
        sid = str(skill or "")
    return re.sub(r"[^a-z0-9]+", "-", sid.lower()).strip("-")[:80] or "skill"


def _schema(skill):
    if not isinstance(skill, dict):
        return {}
    for key in ("inputSchema", "input_schema", "parameters", "params", "input"):
        v = skill.get(key)
        if isinstance(v, str):
            try:
                v = json.loads(v)
            except Exception:
                continue
        if isinstance(v, dict):
            return v
    return {}


def required_fields(skill) -> list:
    req = _schema(skill).get("required") or []
    return [str(x) for x in req if str(x).strip()]


def _placeholder(prop, name=""):
    prop = prop if isinstance(prop, dict) else {}
    typ = prop.get("type")
    enum = prop.get("enum")
    if isinstance(enum, list) and enum:
        return enum[0]
    if isinstance(typ, list):
        typ = next((t for t in typ if t != "null"), "string")
    if typ == "integer" or typ == "number":
        return 1
    if typ == "boolean":
        return True
    if typ == "array":
        # A required array with minItems>0 needs one element or the call is
        # rejected before the skill ever runs.
        if prop.get("minItems"):
            return [_placeholder(prop.get("items") or {}, name)]
        return []
    if typ == "object":
        return {}
    low = str(name or "").lower()
    if "url" in low or "uri" in low:
        return "https://example.com"
    if any(k in low for k in ("query", "q", "search", "text", "keyword")):
        return "test"
    return "test"


def args_from_schema(skill) -> dict:
    """A minimal, safe request body generated from the declared schema."""
    schema = _schema(skill)
    props = schema.get("properties") or {}
    req = required_fields(skill)
    names = req[:4] if req else list(props)[:2]
    return {n: _placeholder(props.get(n), n) for n in names}


def example_args(skill) -> dict:
    """The card's own example payload, if it shows one."""
    if not isinstance(skill, dict):
        return {}
    for ex in skill.get("examples") or []:
        if isinstance(ex, str):
            try:
                ex = json.loads(ex)
            except Exception:
                continue
        if not isinstance(ex, dict):
            continue
        for key in ("arguments", "input", "params", "args"):
            if isinstance(ex.get(key), dict):
                return ex[key]
        if any(k not in ex for k in ("skill", "skillId", "tool", "action")):
            return ex
    return {}


def _rpc(t, msg, method="message/send", headers=None):
    body = {"jsonrpc": "2.0", "id": "cap-" + str(abs(hash(t)) % 10 ** 8),
            "method": method, "params": {"message": msg}}
    if method == "tasks/send":
        body["params"] = {"id": "cap-legacy", "message": msg}
    return {"url": t, "method": "JSONRPC %s + skill" % method,
            "variant": "1.0-jsonrpc" if method == "SendMessage" else "0.3-jsonrpc",
            "body": body, "headers": headers or {}}


def _data_part(payload):
    return {"kind": "data", "data": payload, "mediaType": "application/json"}


def build_skill_calls(endpoint, skill, tier, *, adapter=None):
    """One or two call shapes for this skill.  L3 always passes empty arguments."""
    sid = ""
    if isinstance(skill, dict):
        sid = str(skill.get("id") or skill.get("name") or "").strip()
    else:
        sid = str(skill or "").strip()
    if not sid or not endpoint:
        return []
    if isinstance(adapter, dict) and isinstance(adapter.get("template"), dict) and adapter["template"]:
        body = dict(adapter["template"])
        body["id"] = "cap-adapter"
        return [{"url": adapter.get("url") or endpoint, "method": "JSONRPC message/send + learned template",
                 "variant": adapter.get("variant") or "0.3-jsonrpc", "body": body,
                 "headers": adapter.get("headers") or {}}]
    args = {} if tier == "L3" else (example_args(skill) or args_from_schema(skill))
    t = _target(endpoint)
    p03 = {"kind": "message", "role": "user", "messageId": "cap-msg",
           "parts": [_data_part({"skillId": sid, "arguments": args})]}
    p10 = {"kind": "message", "role": "ROLE_USER", "messageId": "cap-msg",
           "parts": [_data_part({"skillId": sid, "arguments": args})]}
    # Three dialects, in order: A2A data part with nested arguments; the
    # REST-ish flat params many validators use; then A2A 1.0 SendMessage.
    flat = {"skillId": sid}
    flat.update({k: v for k, v in (args or {}).items()})
    flat_params = {"skill": sid}
    flat_params.update({k: v for k, v in (args or {}).items()})
    calls = [
        _rpc(t, p03, "message/send"),
        {"url": t, "method": "JSONRPC flat params + skill", "variant": "flat-params",
         "body": {"jsonrpc": "2.0", "id": "cap-flat", "method": "message/send",
                  "params": flat_params}, "headers": {}},
        _rpc(_target(endpoint), {"kind": "message", "role": "user", "messageId": "cap-data",
                                 "parts": [_data_part(flat)]}, "message/send"),
        _rpc(t, p10, "SendMessage", {"A2A-Version": "1.0"}),
    ]
    return calls[:3]


def _target(endpoint):
    ep = (endpoint or "").strip().rstrip("/")
    return ep or endpoint


def classify_skill_response(st, body, *, tier):
    """Return (outcome, summary, evidence).

    outcome: sent | validation | no_skill | auth | rate | unreachable | other
    """
    c = pm.classify(st, body)
    obj = pm._parse_body(body)
    err = obj.get("error") if isinstance(obj, dict) else None
    msg = ""
    code = None
    if isinstance(err, dict):
        code = err.get("code")
        msg = str(err.get("message") or json.dumps(err, ensure_ascii=False))
    elif err:
        msg = str(err)
    detail = " ".join(x for x in (msg, c.get("detail") or "") if x)
    if not err and isinstance(obj, dict) and obj.get("result") is not None and c["state"] != "sent":
        c["state"] = "sent"
    if c["state"] == "sent":
        if tier == "L3":
            # An "incomplete" request that still succeeded is a warning, not a pass.
            return "unexpected_success", str(c.get("detail") or "")[:240], detail[:300]
        return "sent", str(c.get("detail") or "")[:240], detail[:300]
    if c["state"] == "auth_required":
        return "auth", msg[:240], detail[:300]
    if c["state"] == "rate_limited":
        return "rate", msg[:240], detail[:300]
    if st is None:
        return "unreachable", c.get("detail") or "no response", detail[:300]
    if tier == "L3" and (NO_SKILL.search(detail) or NO_SKILL.search(str(code))):
        return "no_skill", msg[:240], detail[:300]
    if tier == "L3" and (VALIDATION.search(detail) or code in (-32602, -32600, -32603)):
        return "validation", msg[:240], detail[:300]
    if NO_SKILL.search(detail):
        return "no_skill", msg[:240], detail[:300]
    return "other", msg[:240] or (c.get("detail") or "")[:240], detail[:300]


# --------------------------------------------------------------------------
# Network probe
# --------------------------------------------------------------------------
def probe_card_skills(card, *, rounds=MAX_ROUNDS, timeout=CALL_TIMEOUT,
                      deadline_seconds=CARD_DEADLINE, con=None):
    """Fetch the card, then run L2/L3 over its declared skills (<= 3 rounds)."""
    url = (card.get("card_url") or card.get("url") or "").strip()
    started = time.time()
    deadline = started + deadline_seconds
    attempts = []
    if not url or not vstatus.is_http_url(url) or not netguard.is_public_url(url):
        return {"tier": "", "skill": "", "attempts": attempts, "blocked": [],
                "summary": "invalid card URL", "rounds": 0,
                "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started))}
    if con is not None and agentdb.card_probe_blocked(con, url):
        return {"tier": "", "skill": "", "attempts": attempts,
                "blocked": [{"skill": "", "mode": "", "executed": False,
                             "reason": "active card/domain authorization stop"}],
                "summary": "probe authorization denied", "rounds": 0,
                "authorization": "denied",
                "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started))}
    fresh, catt, raw, http_status, fetched_from = pm.discover_card(
        url, timeout=pm.CARD_READ_TIMEOUT, retries=pm.CARD_RETRIES,
        deadline=min(deadline, started + pm.CARD_DEADLINE))
    attempts += catt
    source = fresh or card
    sandbox = sandbox_evidence(source)
    # Authorization is our stored decision; the remote card only contributes
    # its own sandbox declaration.
    auth = authorization(card if card.get("probe_authorization") else source, sandbox)
    endpoint = pm._norm_endpoint(source)
    skills = (source.get("skill_specs") or source.get("skills")
              or card.get("skill_specs") or card.get("skills") or [])
    if not endpoint:
        return {"tier": "", "skill": "", "attempts": attempts, "blocked": [],
                "summary": "card advertises no endpoint", "rounds": 0,
                "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started))}
    if auth == "denied":
        return {"tier": "", "skill": "", "attempts": attempts,
                "blocked": [{"skill": "", "mode": "", "executed": False,
                             "reason": "对方已拒绝探测（已记录授权状态 = denied）", "sandbox": sandbox}],
                "summary": "probe authorization denied", "rounds": 0,
                "authorization": auth, "sandbox": sandbox,
                "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started))}
    can_call = auth in ("authorized", "sandbox")
    # Declared read-only skills first; then side-effect/unknown (L3).
    # When real calls are allowed, prefer a skill with declared required input
    # (a no-arg "list" probe is less likely to be the capability we want).
    if can_call:
        ordered = sorted(skills, key=lambda s: (0 if required_fields(s) else 1,
                                                0 if skill_mode(s) == "read_only" else 1))
    else:
        ordered = sorted(skills, key=lambda s: (0 if skill_mode(s) == "read_only" else 1,
                                                0 if required_fields(s) else 1))
    blocked, plan = [], []
    for s in ordered:
        mode = skill_mode(s)
        if can_call and mode in ("read_only", "side_effect"):
            plan.append(("L2", s))  # authorized, or the card declares a sandbox
        elif required_fields(s):
            plan.append(("L3", s))
        else:
            base = side_effect_reason(s) if mode == "side_effect" else "技能语义不明，保守归入 L3"
            reason = (base + "；未授权真实调用，且没有必填参数可做校验，需人工构造请求"
                      if not can_call else
                      base + "；无必填参数，无法在不执行的情况下证明校验存在，需人工构造请求")
            blocked.append({"skill": skill_key(s), "mode": mode, "executed": False,
                            "reason": reason, "sandbox": sandbox, "authorization": auth})
    used, made = set(), 0
    last = {"tier": "", "skill": "", "summary": ""}
    for tier, skill in plan:
        k = skill_key(skill)
        if k in used or made >= rounds:
            continue
        used.add(k)
        req = required_fields(skill)
        if tier == "L3" and not req:
            blocked.append({"skill": k, "mode": skill_mode(skill), "executed": False,
                            "reason": "无必填参数：只做参数校验会无法保证不执行，已拦下", "sandbox": sandbox})
            continue
        adapter = None
        if con is not None:
            try:
                adapter = agentdb.get_skill_adapter(con, k)
            except Exception:
                adapter = None
        calls = build_skill_calls(endpoint, skill, tier, adapter=adapter)
        per_skill = 0
        for call in calls[:2]:  # leave at least one round for another skill
            if made >= rounds or time.time() > deadline or per_skill >= 2:
                break
            per_skill += 1
            st, body, err, hdrs = pm.post_json(call["url"], call["body"], call["headers"],
                                               timeout=timeout, deadline=deadline)
            made += 1
            outcome, summary, evidence = classify_skill_response(st, body, tier=tier)
            at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            attempts.append({
                "phase": "capability", "url": call["url"], "method": call["method"],
                "variant": call.get("variant"), "http_status": st, "state": outcome,
                "protocol": ("A2A skill call") if tier == "L2" else "A2A skill validation",
                "note": (evidence or summary)[:220], "checked_at": at,
                "tier": tier, "skill": k, "executed": tier == "L2",
            })
            if outcome in ("sent", "validation"):
                last = {"tier": tier, "skill": k, "summary": summary,
                        "executed": tier == "L2", "mode": skill_mode(skill),
                        "reason": (side_effect_reason(skill) if skill_mode(skill) == "side_effect"
                                   else ("技能语义不明，仅做参数校验" if tier == "L3" else "")),
                        "sandbox": sandbox, "match": evidence}
                if con is not None and outcome == "sent" and tier == "L2":
                    # Only a real read-only success is a reusable call template;
                    # an L3 validation body must never become a "working" call.
                    try:
                        agentdb.save_skill_adapter(con, k, tier, call["body"], ok=True,
                                                   note=(evidence or summary))
                    except Exception:
                        pass
                break
            if outcome in ("rate", "auth", "unreachable"):
                break
        if last.get("tier"):
            break
    out = {
        "tier": last.get("tier", ""), "skill": last.get("skill", ""),
        "skill_mode": last.get("mode", ""), "executed": bool(last.get("executed")),
        "summary": last.get("summary", ""), "reason": last.get("reason", ""),
        "sandbox": sandbox, "authorization": auth,
        "attempts": attempts, "blocked": blocked, "rounds": made,
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
        "checked_at_end": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_ms": int((time.time() - started) * 1000),
    }
    return out


# --------------------------------------------------------------------------
# Persistence
# --------------------------------------------------------------------------
ATTEMPT_STATUS = {
    "sent": "verified", "validation": "protocol_mismatch", "unexpected_success": "verified",
    "no_skill": "method_mismatch", "auth": "auth_required", "rate": "rate_limited",
    "unreachable": "transient", "other": "protocol_mismatch",
}


def apply_capability(con, card, out):
    """Store outcome + every attempt.  Promote the card only for a real tier."""
    url = card.get("card_url") or ""
    if not url:
        return card, None
    row = con.execute("SELECT doc FROM cards WHERE card_url=?", (url,)).fetchone()
    doc = json.loads(row[0]) if row else dict(card)
    old_at = str(doc.get("exchanged_at") or "")
    auth = out.get("authorization") or authorization(doc, out.get("sandbox") or "")
    cap = {
        "tier": out.get("tier") or "", "skill": out.get("skill") or "",
        "mode": out.get("skill_mode") or "", "executed": bool(out.get("executed")),
        "summary": out.get("summary") or "", "reason": out.get("reason") or "",
        "sandbox": out.get("sandbox") or "",
        "authorization": auth,
        "rounds": int(out.get("rounds") or 0), "checked_at": out.get("checked_at") or "",
        "blocked": (out.get("blocked") or [])[:8],
    }
    # Every attempt is evidence, whether or not it promoted the card.
    for a in out.get("attempts") or []:
        if a.get("phase") != "capability":
            continue
        try:
            agentdb.add_probe_history(
                con, url, a.get("checked_at") or out.get("checked_at"),
                ATTEMPT_STATUS.get(str(a.get("state")), "protocol_mismatch"),
                network=vstatus.network_name(), http_status=a.get("http_status"),
                note=("capability %s %s: %s" % (a.get("tier"), a.get("skill"), a.get("note") or ""))[:500])
        except Exception:
            pass
    doc["capability"] = cap
    doc["capability_checked_at"] = out.get("checked_at") or ""
    doc["probe_authorization"] = auth
    if out.get("tier"):
        doc["verify_tier"] = out["tier"]
        doc["skill_checked"] = out.get("skill") or ""
        doc["skill_executed"] = bool(out.get("executed"))
        doc["skill_summary"] = (out.get("summary") or "")[:400]
        doc["skill_mode"] = out.get("skill_mode") or ""
        doc["exchange"] = "sent"
        doc["exchange_note"] = ("%s · skill %s: %s" % (out["tier"], out.get("skill"),
                                                        out.get("summary") or ""))[:1000]
        doc["exchanged_at"] = out.get("checked_at") or out.get("checked_at_end")
        doc["status"] = "verified"
        doc["protocol_actual"] = doc.get("protocol_actual") or "A2A (skill call)"
        doc["next_retry"] = vstatus.next_retry_from(doc)
        vstatus.apply_health(doc, "verified", doc["exchanged_at"], doc["exchange_note"])
        rec = verification.build_record(
            doc, checked_at=doc["exchanged_at"],
            method="a2a.skill.read_only" if out["tier"] == "L2" else "a2a.skill.validation",
            http_status=None, response_state="sent",
            latency_ms=out.get("elapsed_ms"),
            evidence_note=doc["exchange_note"], attempts=out.get("attempts"),
            endpoint_used=pm._norm_endpoint(doc), protocol=doc.get("protocol_actual"),
            blocked_step="")
    else:
        # No tier: keep the judged status, just record when we tried and push
        # the next attempt out by a day so a failed card is not hammered.
        doc["next_retry"] = vstatus.next_retry_at(
            doc.get("status") or doc.get("exchange") or "self_described",
            out.get("checked_at") or out.get("checked_at_end") or doc.get("exchanged_at"),
            fails=1)
        rec = None
    con.execute("UPDATE cards SET exchange=?, doc=? WHERE card_url=?",
                (doc.get("exchange") or "pending", json.dumps(doc, ensure_ascii=False), url))
    if rec is not None:
        verification.upsert(con, rec, force=True)
    con.commit()
    return doc, rec


def set_authorization(con, url, status, *, channel="", contact="", reply="", note="",
                      action="", actor="", ip="", user_agent="", token_id="", method="",
                      domain=""):
    """Record an authorization decision and re-sign the card's credential.

    This is the single write path for the five public authorization states:
    /authorize, /deny and /stop all land here, as does the CLI.
    """
    if status not in AUTH_STATUSES:
        raise SystemExit("bad status: %s (want %s)" % (status, ", ".join(AUTH_STATUSES)))
    row = con.execute("SELECT doc FROM cards WHERE card_url=?", (url,)).fetchone()
    if not row:
        raise SystemExit("unknown card: " + url)
    doc = json.loads(row[0])
    before = authorization(doc)
    doc["probe_authorization"] = status
    doc["authorization_updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    doc["authorization_source"] = (action or channel or "manual")[:32]
    if domain:
        doc["authorization_domain"] = domain
    if status == "denied":
        # A denied card is terminal for the roamer (no L1 handshake either)
        # until an explicit /authorize clears the pause.
        doc["auth_paused"] = True
        doc["terminal"] = True
    elif doc.get("auth_paused"):
        doc.pop("auth_paused", None)
        doc.pop("terminal", None)
    con.execute("UPDATE cards SET doc=? WHERE card_url=?", (json.dumps(doc, ensure_ascii=False), url))
    agentdb.set_probe_request(con, url, status=status, channel=channel or method, contact=contact,
                              reply=reply, note=note)
    rec = verification.build_record(
        doc, checked_at=doc.get("exchanged_at") or doc.get("last_seen") or doc.get("first_seen"),
        method="a2a.authorization", response_state=doc.get("exchange"),
        evidence_note=(doc.get("exchange_note") or "") +
                      (" | authorization=%s channel=%s reply=%s" % (status, channel, reply))[:300],
        attempts=(doc.get("probe") or {}).get("attempts"))
    verification.upsert(con, rec, force=True)
    try:
        agentdb.add_authorization_event(
            con, action=(action or status), subject_type="card", subject=url, card_url=url,
            domain=domain or agentdb.domain_of(url), status_before=before, status_after=status,
            actor=actor, ip=ip, user_agent=user_agent, token_id=token_id, method=method, note=note)
    except Exception:
        pass
    con.commit()
    return doc, rec


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
MISMATCH = set(vstatus.MISMATCH_STATUSES)


def select_cards(con, include_verified=False):
    cards = list(agentdb.load_cards(con).values())
    out = []
    for c in cards:
        st = vstatus.key(c["status"]) if c.get("status") else vstatus.classify_card(c)
        if st in MISMATCH:
            out.append(c)
        elif include_verified and st == "verified" and not c.get("verify_tier"):
            out.append(c)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="L2/L3 skill verification for A2A cards.")
    ap.add_argument("--source", default="db")
    ap.add_argument("--url", action="append", default=[])
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--rounds", type=int, default=MAX_ROUNDS)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--include-verified", action="store_true")
    ap.add_argument("--json", help="write the full report here")
    ap.add_argument("--set-auth", metavar="CARD_URL", help="record an authorization decision")
    ap.add_argument("--auth-status", default="requested")
    ap.add_argument("--channel", default="")
    ap.add_argument("--contact", default="")
    ap.add_argument("--reply", default="")
    ap.add_argument("--note", default="")
    ap.add_argument("--list-requests", action="store_true")
    args = ap.parse_args(argv)
    if args.set_auth or args.list_requests:
        con = agentdb.connect()
        try:
            if args.set_auth:
                doc, rec = set_authorization(
                    con, args.set_auth, args.auth_status, channel=args.channel,
                    contact=args.contact, reply=args.reply, note=args.note)
                print(json.dumps({"card_url": args.set_auth,
                                  "authorization": doc.get("probe_authorization"),
                                  "record": (rec or {}).get("id")},
                                 ensure_ascii=False, indent=1))
            if args.list_requests:
                print(json.dumps(agentdb.list_probe_requests(con), ensure_ascii=False, indent=1))
        finally:
            con.close()
        return 0
    con = agentdb.connect() if args.apply else None
    if args.url:
        cards = [{"name": u, "card_url": u, "endpoint": ""} for u in args.url]
    else:
        rd = agentdb.connect()
        try:
            cards = select_cards(rd, include_verified=args.include_verified)
        finally:
            rd.close()
    if args.limit:
        cards = cards[: args.limit]
    if not cards:
        print("nothing to verify", file=sys.stderr)
        return 0
    print("capability check: %d cards, %d workers, <=%d rounds/card" %
          (len(cards), args.workers, args.rounds), file=sys.stderr)
    results = [None] * len(cards)

    def one(i):
        try:
            results[i] = probe_card_skills(cards[i], rounds=args.rounds)
        except Exception as e:
            results[i] = {"tier": "", "skill": "", "attempts": [], "blocked": [],
                          "summary": "%s: %s" % (type(e).__name__, e), "rounds": 0,
                          "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        return results[i]

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        list(ex.map(one, range(len(cards))))
    if args.apply and con is not None:
        for c, out in zip(cards, results):
            apply_capability(con, c, out)
        con.commit()
    report = build_report(cards, results)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
        print("wrote " + args.json, file=sys.stderr)
    else:
        print(json.dumps({k: v for k, v in report.items() if k != "cards"},
                         ensure_ascii=False, indent=1))
    if con is not None:
        con.close()
    return 0


def build_report(cards, results):
    tiers = collections.Counter()
    auths = collections.Counter()
    rounds = []
    rate_hits = []
    blocked = []
    rows = []
    for c, o in zip(cards, results):
        tiers[o.get("tier") or "none"] += 1
        auths[o.get("authorization") or "not_requested"] += 1
        rounds.append(int(o.get("rounds") or 0))
        for a in o.get("attempts") or []:
            if a.get("phase") == "capability" and a.get("http_status") in (429, 503):
                rate_hits.append({"card": c.get("card_url"), "http": a.get("http_status")})
        for b in o.get("blocked") or []:
            blocked.append({"card": c.get("card_url"), "name": c.get("name"), **b})
        if o.get("tier") == "L3":
            blocked.append({"card": c.get("card_url"), "name": c.get("name"),
                            "skill": o.get("skill"), "mode": o.get("skill_mode"),
                            "executed": False,
                            "reason": ((o.get("reason") or "技能有副作用，未执行") +
                                       "；参数校验通过（未执行，无副作用）"),
                            "sandbox": o.get("sandbox") or ""})
        rows.append({"name": c.get("name"), "card_url": c.get("card_url"),
                     "tier": o.get("tier") or "", "skill": o.get("skill") or "",
                     "executed": bool(o.get("executed")), "summary": o.get("summary") or "",
                     "rounds": o.get("rounds"), "blocked": o.get("blocked") or [],
                     "attempts": o.get("attempts") or []})
    return {"count": len(cards), "by_tier": dict(tiers), "by_authorization": dict(auths),
            "max_rounds": max(rounds) if rounds else 0,
            "rate_limited_attempts": len(rate_hits), "rate_limited": rate_hits[:20],
            "blocked_not_executed": blocked, "cards": rows}


if __name__ == "__main__":
    raise SystemExit(main())
