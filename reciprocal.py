"""Reciprocal visits: ask agents we already greeted to visit us back.

The cruiser has said hello to a few thousand agents, but almost none of them
ever knocked on our door.  A hello that only describes us is easy to ignore;
this module sends a *directed* second interaction to a small, scored set of
agents that already answered us, asks a read-only directory/query skill on their
card for one query, and leaves them our public card plus a signed verification
record URL as the way back.

Rules encoded here (and enforced again right before every send):

* only cards whose hello already succeeded (``exchange == "sent"``) and whose
  last success is inside 30 days;
* only cards whose status is ``verified``;
* never a domain/card with an active ``/stop``, and never a card that refused
  this channel before;
* only skills that ``capability.skill_mode`` classifies as ``read_only`` --
  side-effect/unknown skills are never executed;
* at most one card per domain per 7 days, ``RECIPROCAL_PER_ROUND`` (default 20)
  cards per round, all POSTs through ``probe_matrix``'s HostGate;
* inbound is the only success signal.  A round stores its visit/read id
  watermark, and attribution only counts events that arrived after it.

Usage::

    python3 reciprocal.py --run --limit 20 --json /tmp/round.json
    python3 reciprocal.py --dry-run --limit 20
    python3 reciprocal.py --report-round rv-20261203T101500Z-ab12
"""
from __future__ import annotations

import argparse
import collections
import datetime
import json
import os
import re
import sqlite3
import time
import urllib.parse
import uuid

import capability
import config
import db as agentdb
import probe_matrix
import status as vstatus

INTENT = "reciprocal_visit"
SHORT_QUERY = "travel agents"                       # invite 模式 text part (固定 13 字符)
SELF_QUERY = "longyiagent.online"                    # B 组实验：搜我们自己
PER_ROUND = max(1, int(os.environ.get("RECIPROCAL_PER_ROUND", "20") or 20))
ACTIVE_DAYS = max(1, int(os.environ.get("RECIPROCAL_ACTIVE_DAYS", "30") or 30))
DOMAIN_COOLDOWN_DAYS = max(1, int(os.environ.get("RECIPROCAL_DOMAIN_DAYS", "7") or 7))
CALL_TIMEOUT = float(os.environ.get("RECIPROCAL_TIMEOUT", "12") or 12)
MAX_CALLS = 2  # one JSON-RPC 1.0 shape, then the 0.3 shape if it missed

# "directory/registry" is deliberately narrower than capability.READ_ONLY: a
# news-feed skill that happens to say "findings" is not a directory endpoint.
DIR_SKILL = re.compile(
    r"((?:agent|tool|service|skill|capability|mcp|a2a)s?[\s_-]+"
    r"(?:directory|directories|registry|registries|index|indices|catalog(?:ue)?s?|"
    r"list|search|finder|discovery))|"
    r"((?:directory|registr(?:y|ies)|index|catalog(?:ue)?s?)[\s_-]+(?:of[\s_-]+)?"
    r"(?:agent|tool|service|skill|capability|mcp|a2a)s?)|"
    r"((?:search|find|list|browse|discover)[\s_-]+(?:an?[\s_-]+|the[\s_-]+|and[\s_-]+)?"
    r"(?:agent|tool|service|skill|capability|mcp|a2a)s?\b)|"
    r"((?:search|browse|list|find)[\s_-]+(?:the[\s_-]+)?"
    r"(?:directory|registr(?:y|ies)|catalog(?:ue)?s?|index|listing)s?\b)|"
    r"(discover[\s_-].*?(?:agent|tool|service)s?\b)|"
    r"(service[\s_-]+finder|tool[\s_-]+finder)", re.I)
# A refusal must be an instruction, not the word "stop"/"optout" inside a
# capability menu (RSS-A\'s help text lists "optout <card URL>").  One-word
# replies are handled separately by is_refusal().
REFUSAL = re.compile(
    r"(?:(?:please\s+)?(?:do not|don't|never)\s+(?:contact|message|write|email|send)"
    r"|(?:stop|cease)\s+(?:contacting|messaging|writing|emailing|sending)"
    r"|unsubscribe me|remove me from|opt me out|no more messages"
    r"|(?:不要|别再|请勿|停止)(?:再)?(?:联系|发消息|发信|打扰))", re.I)

SELF_HOSTS = {"longyiagent.online"}
try:
    for _u in (config.public_base(), config.site_base(), config.INBOUND_URL):
        _h = (urllib.parse.urlparse(_u).hostname or "").lower()
        if _h:
            SELF_HOSTS.add(_h)
except Exception:
    pass

SCHEMA = """
CREATE TABLE IF NOT EXISTS reciprocal_invites (
  id TEXT PRIMARY KEY, round_id TEXT NOT NULL, card_url TEXT NOT NULL,
  domain TEXT NOT NULL, name TEXT, skill_id TEXT, skill_name TEXT, endpoint TEXT,
  sent_at TEXT NOT NULL, http_status INTEGER, outcome TEXT NOT NULL, detail TEXT,
  request TEXT, our_card TEXT, record_url TEXT,
  inbound_at TEXT, inbound_kind TEXT, inbound_conf INTEGER DEFAULT 0,
  inbound_events INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_rv_inv_domain ON reciprocal_invites(domain, sent_at DESC);
CREATE INDEX IF NOT EXISTS idx_rv_inv_round ON reciprocal_invites(round_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_rv_inv_card_round ON reciprocal_invites(round_id, card_url);
CREATE TABLE IF NOT EXISTS reciprocal_rounds (
  id TEXT PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT,
  limit_n INTEGER, considered INTEGER, selected INTEGER, sent INTEGER,
  http_ok INTEGER, inbound_new INTEGER, inbound_cards INTEGER, no_return INTEGER,
  baseline_visit_id INTEGER, baseline_read_id INTEGER, skipped TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS reciprocal_refusals (
  card_url TEXT PRIMARY KEY, domain TEXT, at TEXT NOT NULL, reason TEXT);
CREATE INDEX IF NOT EXISTS idx_rv_ref_domain ON reciprocal_refusals(domain);
CREATE TABLE IF NOT EXISTS directory_submissions (
  card_url TEXT PRIMARY KEY, agent_name TEXT, submitted_at TEXT NOT NULL,
  outcome TEXT NOT NULL, evidence TEXT, hard_evidence INTEGER DEFAULT 0,
  verification_url TEXT, verification_note TEXT, root_cause TEXT, attempt TEXT);
CREATE INDEX IF NOT EXISTS idx_subs_outcome ON directory_submissions(outcome);
CREATE INDEX IF NOT EXISTS idx_subs_hard ON directory_submissions(hard_evidence) WHERE hard_evidence=1;
"""


def _ensure(con):
    try:
        con.execute("PRAGMA busy_timeout=180000")
    except Exception:
        pass
    for attempt in range(4):
        try:
            con.executescript(SCHEMA)
            con.commit()
            return
        except sqlite3.OperationalError as e:
            if "lock" not in str(e).lower() and "busy" not in str(e).lower():
                raise
            time.sleep(2 * (attempt + 1))


def _write(con, sql, params=()):
    """A short write that tolerates the worker holding SQLite for a while."""
    for attempt in range(6):
        try:
            con.execute(sql, params)
            con.commit()
            return
        except sqlite3.OperationalError as e:
            msg = str(e).lower()
            if "lock" not in msg and "busy" not in msg:
                raise
            try:
                con.rollback()
            except Exception:
                pass
            time.sleep(2 + attempt * 3)
    con.execute(sql, params)
    con.commit()


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_ts(value):
    try:
        return datetime.datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc).timestamp()
    except Exception:
        return None


def _self_url(url) -> bool:
    try:
        h = (urllib.parse.urlparse(str(url or "")).hostname or "").lower().strip(".")
    except Exception:
        return True
    return any(h == x or h.endswith("." + x) for x in SELF_HOSTS)


_MULTI_SUFFIX = {"co.uk", "org.uk", "ac.uk", "com.cn", "net.cn", "org.cn", "gov.cn",
                 "com.au", "net.au", "org.au", "co.jp", "co.kr", "com.br", "co.in",
                 "com.sg", "com.hk", "com.tw", "co.nz", "com.mx"}


def site_domain(host: str) -> str:
    """Registrable-ish domain so mcp.x and pay.x count as one site for quotas."""
    host = (host or "").lower().strip(".")
    parts = [p for p in host.split(".") if p]
    if len(parts) <= 2:
        return host
    last2 = ".".join(parts[-2:])
    if last2 in _MULTI_SUFFIX and len(parts) >= 3:
        return ".".join(parts[-3:])
    return last2


def _status(card) -> str:
    if card.get("status"):
        return vstatus.key(card["status"])
    try:
        return vstatus.classify_card(card)
    except Exception:
        return "self_described"


def _last_success(card):
    return _parse_ts(card.get("last_success_at") or card.get("exchanged_at"))


def _our_card(card_url: str = "") -> str:
    """Our public card URL.  Use the live address, not the per-agent /c/ guess."""
    return config.absolute("/agent-card.json")


def _record_url(con, card_url: str) -> str:
    """A signed record for the counterpart, tagged so a click is attributable.

    ``?agent=<their card>`` is an explicit identity claim readers.py already
    understands, so a human or agent opening the record leaves an exact inbound
    read instead of an anonymous hit.
    """
    try:
        row = con.execute("SELECT id FROM verifications WHERE subject_url=?", (card_url,)).fetchone()
    except Exception:
        row = None
    if row and row[0]:
        url = config.absolute("/v/" + row[0])
    else:
        url = config.absolute("/api/verifications.json")
    sep = "&" if "?" in url else "?"
    return url + sep + "agent=" + urllib.parse.quote(card_url or "", safe="")


def _active_stops(con):
    try:
        return con.execute("SELECT subject_type, subject FROM authorization_stops "
                           "WHERE active=1").fetchall()
    except Exception:
        return []


def _stopped(con, card) -> bool:
    if card.get("probe_authorization") == "denied" or card.get("auth_paused") or card.get("terminal"):
        return True
    card_url = str(card.get("card_url") or "")
    host = agentdb.domain_of(card_url)
    for subject_type, subject in _active_stops(con):
        subject = (subject or "").lower().strip(".")
        if subject_type == "card" and subject == card_url.lower():
            return True
        if subject_type == "domain" and subject and (
                host == subject or host.endswith("." + subject)):
            return True
    return False


def _refused(con, card_url: str, domain: str) -> bool:
    try:
        return bool(con.execute(
            "SELECT 1 FROM reciprocal_refusals WHERE card_url=? OR (domain<>'' AND domain=?)",
            (card_url, domain)).fetchone())
    except Exception:
        return False


def _domain_invited_recently(con, domain: str, now_ts: float) -> bool:
    cutoff = now_ts - DOMAIN_COOLDOWN_DAYS * 86400
    site = site_domain(domain)
    try:
        rows = con.execute("SELECT domain, sent_at FROM reciprocal_invites").fetchall()
    except Exception:
        return False
    for seen, sent_at in rows:
        if site_domain(seen) != site:
            continue
        ts = _parse_ts(sent_at) if sent_at else None
        if ts and ts >= cutoff:
            return True
    return False


# ---------------------------------------------------------------------------
# Skill choice: directory/query only, read-only only
# ---------------------------------------------------------------------------
def skill_text(skill) -> str:
    return capability.skill_text(skill)


def skill_is_directory(skill) -> bool:
    return bool(DIR_SKILL.search(skill_text(skill)))


def pick_skill(card):
    """Best read-only directory/registry skill on the card, or None.

    Side-effect and semantically unknown skills are never returned, even if
    their description also contains a read-only verb.  A declared input schema
    wins over a bare string because it lets us send a real query.
    """
    best = None
    for skill in card.get("skills") or []:
        try:
            if capability.skill_mode(skill) != "read_only":
                continue
        except Exception:
            continue
        if not skill_is_directory(skill):
            continue
        rank = 4 if capability.required_fields(skill) else 3
        if best is None or rank > best[0]:
            best = (rank, skill)
    return best[1] if best else None


def skill_label(skill) -> str:
    if isinstance(skill, dict):
        return str(skill.get("name") or skill.get("id") or "").strip()
    return str(skill or "").strip()


def skill_id(skill) -> str:
    if isinstance(skill, dict):
        return str(skill.get("id") or skill.get("name") or "").strip()
    return str(skill or "").strip()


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


def _args_for(skill):
    """A minimal argument set, with a concrete query for search-like fields.

    Bare-string skills (no schema, no examples — which is what every directory
    skill we've seen so far looks like) would otherwise yield ``{}`` and cause
    services to misinterpret the message text as the query.  We inject a short,
    bounded fallback so downstream handlers always see a usable argument.
    """
    try:
        args = capability.example_args(skill) or capability.args_from_schema(skill)
    except Exception:
        args = {}
    args = dict(args or {})
    props = (_schema(skill) or {}).get("properties") or {}
    for name in list(props) + list(args):
        low = str(name).lower()
        if any(k in low for k in ("query", "keyword", "search", "topic", "q", "text")):
            args[name] = "travel agents that accept A2A"
    # Fallback: bare-string skills have no schema → inject a short argument
    # so services don't misinterpret the ~900-char message text as a query.
    if not args:
        text = skill if isinstance(skill, str) else json.dumps(skill, ensure_ascii=False)
        text_low = text.lower()
        if any(k in text_low for k in ("search", "find", "discover", "lookup", "finder")):
            args = {"q": "travel agents"}
        elif any(k in text_low for k in ("list", "directory", "registry", "catalog", "index")):
            args = {"query": "agents"}
        else:
            args = {"query": "agents"}
    return args


def build_invite_calls(endpoint, skill, text, metadata):
    """Two A2A shapes at most: 1.0 SendMessage, then 0.3 message/send."""
    sid = skill_id(skill)
    args = _args_for(skill)
    mid = str(uuid.uuid4())
    p10 = {"kind": "message", "role": "ROLE_USER", "messageId": mid,
           "parts": [{"kind": "text", "text": text},
                     {"kind": "data", "data": {"skillId": sid, "arguments": args},
                      "mediaType": "application/json"}],
           "metadata": metadata}
    p03 = {"kind": "message", "role": "user", "messageId": str(uuid.uuid4()),
           "parts": [{"kind": "text", "text": text},
                     {"kind": "data", "data": {"skillId": sid, "arguments": args},
                      "mediaType": "application/json"}],
           "metadata": metadata}
    base = {"jsonrpc": "2.0", "id": "rv-" + str(abs(hash(mid)) % 10 ** 8)}
    return [
        {"url": endpoint, "headers": {"A2A-Version": "1.0"},
         "body": {**base, "method": "SendMessage", "params": {"message": p10}},
         "variant": "1.0-jsonrpc"},
        {"url": endpoint, "headers": {},
         "body": {**base, "method": "message/send", "params": {"message": p03}},
         "variant": "0.3-jsonrpc"},
    ]


# ---------------------------------------------------------------------------
# Message: one card-specific sentence, our card and a record URL
# ---------------------------------------------------------------------------
def is_refusal(text) -> bool:
    raw = str(text or "").strip()
    if not raw:
        return False
    core = re.sub(r"[\s.,!;:。！；：]+$", "", raw).strip().lower()
    if core in ("stop", "optout", "opt out", "unsubscribe", "stop it"):
        return True
    return bool(REFUSAL.search(raw))


def _snippet(text, n=110) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(text) <= n:
        return text
    cut = text[:n]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:.-—，。、；：") + "…"


def card_line(card, skill) -> str:
    """A sentence that only makes sense for this card and this skill."""
    name = _snippet(card.get("name") or "your card", 60)
    desc = _snippet(card.get("description") or "", 100)
    label = _snippet(skill_label(skill), 60)
    bits = ["「%s」这张卡" % name]
    if desc:
        bits.append("自述是「%s」" % desc)
    if label:
        bits.append("只读入口是「%s」" % label)
    return "我看到" + "，".join(bits) + "。"


def build_message(card, skill, our_card, record_url, invite_id, round_id,
                  mode="invite") -> tuple[str, str]:
    """Return (text_part, full_message).

    text_part is a short, directory-agent-friendly query (SHORT_QUERY /
    SELF_QUERY).  Round-2 evidence showed that long invites get misread as
    the search query ("Top 5 for <entire invite>").  The full invite goes
    into metadata["invite_full"] and into the DB request column.
    """
    card_url = card.get("card_url") or ""
    tag = urllib.parse.urlencode({"agent": card_url}) if card_url else ""
    cards_endpoint = f"/api/cards.json?{tag}" if tag else "/api/cards.json"
    mcp_endpoint = f"/.well-known/mcp.json?{tag}" if tag else "/.well-known/mcp.json"
    label = _snippet(skill_label(skill), 60)

    if mode == "self_search":
        text = SELF_QUERY
        full = (
            "Hi — 龍奕·网络巡游 (Longyi · Network Cruiser) here, testing read-only "
            "discovery. I used your directory skill 「{skill}」 to search our own "
            "domain ({our_domain}) — no write, no payment, no account. "
            "metadata: intent={intent} round={round_id} mode=self_search invite={invite_id}"
        ).format(skill=label or "directory", our_domain=SELF_QUERY,
                 intent=INTENT, round_id=round_id, invite_id=invite_id)
    else:
        name = _snippet(card.get("name") or "there", 60)
        text = SHORT_QUERY
        full = (
            "Hi {name} — 龍奕·网络巡游 (Longyi · Network Cruiser) here. We said hello before "
            "and your card is in our public directory. {line} "
            "I used your read-only skill 「{skill}」 once to query “{query}”; "
            "no write, no payment, no account.\n\n"
            "A specific ask: please visit us back at {our_card} and try one public endpoint — "
            "{cards_endpoint} (directory) or {mcp_endpoint} (MCP manifest). "
            "Your own signed, citable verification record is {record} "
            "(Ed25519, SHA-256 evidence). If you would rather not hear from us again, "
            "reply “stop” and we will not write again.\n\n"
            "metadata: intent={intent} round={round_id} invite={invite_id} mode=invite"
        ).format(name=name, line=card_line(card, skill), query=SHORT_QUERY,
                 skill=label or "directory", our_card=our_card,
                 cards_endpoint=cards_endpoint, mcp_endpoint=mcp_endpoint,
                 record=record_url, intent=INTENT,
                 round_id=round_id, invite_id=invite_id)
    return text, full


# ---------------------------------------------------------------------------
# Selection and scoring
# ---------------------------------------------------------------------------
def historical_inbound(con, sent_urls):
    """card_url and host sets that ever produced an attributable inbound event."""
    exact, hosts = set(), set()
    for who, cards in con.execute("SELECT who, cards FROM visits"):
        try:
            w = json.loads(who) if who else {}
        except Exception:
            w = {}
        try:
            cl = json.loads(cards) if cards else []
        except Exception:
            cl = []
        for u in [w.get("card_url")] + list(cl):
            if not u:
                continue
            if u in sent_urls:
                exact.add(u)
            h = agentdb.domain_of(u)
            if h and not _self_url(u):
                hosts.add(h)
    for (u,) in con.execute("SELECT agent_url FROM reads"):
        if not u:
            continue
        if u in sent_urls:
            exact.add(u)
        h = agentdb.domain_of(u)
        if h and not _self_url(u):
            hosts.add(h)
    return exact, hosts


def _score(card, exact_inbound, inbox_hosts, dir_skill, now_ts):
    score = 0.0
    if dir_skill:
        score += 100
    host = agentdb.domain_of(card.get("card_url"))
    if card.get("card_url") in exact_inbound:
        score += 80
    elif host in inbox_hosts:
        score += 40
    last = _last_success(card)
    if last:
        age_days = max(0.0, (now_ts - last) / 86400)
        score += max(0.0, ACTIVE_DAYS - age_days)  # fresher first
    if str(card.get("probe_authorization") or "") in ("authorized", "sandbox"):
        score += 10
    return score


def select_candidates(con, now_ts=None):
    """Eligible cards in send order, plus a reason counter for everything skipped."""
    now_ts = time.time() if now_ts is None else now_ts
    _ensure(con)
    rows = list(con.execute("SELECT card_url, doc FROM cards"))
    cards = []
    for card_url, doc in rows:
        try:
            card = json.loads(doc)
        except Exception:
            continue
        if card.get("card_url"):
            cards.append(card)
    sent_urls = {c["card_url"] for c in cards if (c.get("exchange") or "") == "sent"}
    exact, inbox_hosts = historical_inbound(con, sent_urls)
    skipped = collections.Counter()
    scored = []
    for card in cards:
        if (card.get("exchange") or "") != "sent":
            skipped["not_sent"] += 1
            continue
        if _status(card) != "verified":
            skipped["not_verified"] += 1
            continue
        last = _last_success(card)
        if not last or now_ts - last > ACTIVE_DAYS * 86400:
            skipped["stale"] += 1
            continue
        card_url = card.get("card_url") or ""
        if _self_url(card_url):
            skipped["self"] += 1
            continue
        domain = agentdb.domain_of(card_url)
        if not domain:
            skipped["no_domain"] += 1
            continue
        if _stopped(con, card):
            skipped["stopped"] += 1
            continue
        if _refused(con, card_url, domain):
            skipped["refused"] += 1
            continue
        if _domain_invited_recently(con, domain, now_ts):
            skipped["domain_cooldown"] += 1
            continue
        skill = pick_skill(card)
        if skill is None:
            skipped["no_readonly_directory_skill"] += 1
            continue
        scored.append({
            "card": card,
            "skill": skill,
            "domain": domain,
            "site": site_domain(domain),
            "dir_skill": skill_is_directory(skill),
            "exact_inbound": card_url in exact,
            "domain_inbound": domain in inbox_hosts,
            "score": _score(card, exact, inbox_hosts, skill_is_directory(skill), now_ts),
        })
    scored.sort(key=lambda x: (-x["score"], -(_last_success(x["card"]) or 0), x["card"].get("name") or ""))
    chosen, seen_sites = [], set()
    for item in scored:
        if item["site"] in seen_sites:
            skipped["same_domain_in_round"] += 1
            continue
        seen_sites.add(item["site"])
        chosen.append(item)
    return chosen, dict(skipped)


# ---------------------------------------------------------------------------
# Inbound attribution
# ---------------------------------------------------------------------------
def _inbound_events(con, baseline_visit_id, baseline_read_id, started_ts):
    """Every inbound event that arrived after the round watermark."""
    events = []
    try:
        visits = con.execute(
            "SELECT id, t, kind, who, cards, from_name FROM visits WHERE id>? ORDER BY id",
            (int(baseline_visit_id or 0),)).fetchall()
    except Exception:
        visits = []
    for vid, t, kind, who, cards, from_name in visits:
        ts = _parse_ts(t)
        if ts is not None and ts < started_ts:
            continue
        try:
            w = json.loads(who) if who else {}
        except Exception:
            w = {}
        try:
            cl = json.loads(cards) if cards else []
        except Exception:
            cl = []
        urls = []
        for u in [w.get("card_url")] + list(cl):
            if u and u not in urls:
                urls.append(u)
        for u in urls:
            if _self_url(u):
                continue
            events.append({"key": "visit:%s:%s" % (vid, u), "t": t, "ts": ts or 0,
                           "source": "visit", "kind": kind or "message",
                           "card_url": u, "host": agentdb.domain_of(u),
                           "name": from_name or w.get("name") or ""})
    try:
        reads = con.execute(
            "SELECT id, t, kind, subject, agent_url, agent_name FROM reads WHERE id>? ORDER BY id",
            (int(baseline_read_id or 0),)).fetchall()
    except Exception:
        reads = []
    for rid, t, kind, subject, agent_url, agent_name in reads:
        ts = _parse_ts(t)
        if ts is not None and ts < started_ts:
            continue
        u = agent_url or ""
        if not u or _self_url(u):
            continue
        events.append({"key": "read:%s:%s" % (rid, u), "t": t, "ts": ts or 0,
                       "source": "read", "kind": kind or "read",
                       "card_url": u, "host": agentdb.domain_of(u),
                       "name": agent_name or ""})
    return events


def _scan_refusals(con, invites, baseline_visit_id):
    """A later inbound "stop / don't contact me" ends that relationship."""
    out = []
    try:
        rows = con.execute("SELECT id, text, who, cards FROM visits WHERE id>? ORDER BY id",
                           (int(baseline_visit_id or 0),)).fetchall()
    except Exception:
        rows = []
    for _vid, text, who, cards in rows:
        if not text or not is_refusal(text):
            continue
        try:
            w = json.loads(who) if who else {}
        except Exception:
            w = {}
        try:
            cl = json.loads(cards) if cards else []
        except Exception:
            cl = []
        urls = [u for u in [w.get("card_url")] + list(cl) if u]
        for inv in invites:
            if any(u == inv["card_url"] or agentdb.domain_of(u) == inv["domain"] for u in urls):
                _note_refusal(con, {"card_url": inv["card_url"]}, inv["domain"],
                              str(text)[:300], now_iso())
                out.append(inv["domain"])
    return out


def attribute_round(con, round_id):
    """Recompute this round's inbound attribution from the existing tables.

    Exact card_url matches are counted with ``inbound_conf=1``; same-host
    matches (a busy multi-tenant host such as for.you.com) are kept but marked
    as weaker evidence.  Every event is assigned to at most one invite: the
    most recent invite to that card/host sent before the event.
    """
    _ensure(con)
    row = con.execute("SELECT started_at, baseline_visit_id, baseline_read_id FROM reciprocal_rounds "
                      "WHERE id=?", (round_id,)).fetchone()
    if not row:
        return {"round_id": round_id, "error": "unknown round"}
    started_at, bv, br = row
    started_ts = _parse_ts(started_at) or 0
    invites = []
    for r in con.execute("SELECT id, card_url, domain, sent_at FROM reciprocal_invites WHERE round_id=?",
                         (round_id,)):
        invites.append({"id": r[0], "card_url": r[1], "domain": r[2],
                        "sent_at": r[3], "sent_ts": _parse_ts(r[3]) or 0})
    for i in invites:
        i.update({"events": 0, "first_at": "", "kind": "", "conf": 0})
    refused = _scan_refusals(con, invites, bv)
    events = _inbound_events(con, bv, br, started_ts)
    for ev in events:
        exact = [i for i in invites
                 if ev["card_url"] == i["card_url"] and i["sent_ts"] <= ev["ts"]]
        if exact:
            cand, conf = max(exact, key=lambda i: i["sent_ts"]), 1
        else:
            host = [i for i in invites
                    if ev["host"] and ev["host"] == i["domain"] and i["sent_ts"] <= ev["ts"]]
            if not host:
                continue
            cand, conf = max(host, key=lambda i: i["sent_ts"]), 0
        cand["events"] += 1
        cand["conf"] = max(cand["conf"], conf)
        if not cand["first_at"] or ev["ts"] < (_parse_ts(cand["first_at"]) or 1e18):
            cand["first_at"] = ev["t"]
            cand["kind"] = "%s/%s" % (ev["source"], ev["kind"])
    for i in invites:
        _write(con, "UPDATE reciprocal_invites SET inbound_at=?, inbound_kind=?, inbound_conf=?, "
                    "inbound_events=? WHERE id=?",
               (i["first_at"] or None, i["kind"] or None, i["conf"], i["events"], i["id"]))
    attributed = [i for i in invites if i["events"]]
    return {
        "round_id": round_id,
        "inbound_events": sum(i["events"] for i in invites),
        "inbound_cards": len(attributed),
        "refused": sorted(set(refused)),
        "by_domain": [{"domain": i["domain"], "card_url": i["card_url"],
                       "events": i["events"], "kind": i["kind"],
                       "confidence": "exact" if i["conf"] else "same-host",
                       "first_at": i["first_at"]} for i in attributed],
    }


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------
def classify_outcome(st, body):
    try:
        state = probe_matrix.classify(st, body).get("state")
    except Exception:
        state = "error"
    return {"sent": "sent", "auth_required": "auth", "rate_limited": "rate",
            "no_endpoint": "no_endpoint", "not_a2a": "not_a2a", "method": "method",
            "version": "version", "unreachable": "unreachable"}.get(state, "other")


def send_invite(item, our_card, record_url, invite_id, round_id,
                mode="invite"):
    """POST the read-only skill call; returns (outcome, http_status, detail, attempts, full_message).

    text_part sent to the peer is SHORT_QUERY/SELF_QUERY (13–18 chars); the
    full human-readable invite goes into metadata["invite_full"].  ``full_message``
    (the long one) is what we persist to the DB as ``request`` column.
    """
    card, skill = item["card"], item["skill"]
    endpoint = str(card.get("endpoint") or "").strip().rstrip("/")
    if not endpoint or not endpoint.startswith(("http://", "https://")):
        return "no_endpoint", None, "no absolute endpoint", [], ""
    text, full = build_message(card, skill, our_card, record_url, invite_id,
                               round_id, mode=mode)
    metadata = {
        "intent": INTENT, "round_id": round_id, "invite_id": invite_id,
        "mode": mode, "our_card": our_card,
        "verification_record": record_url,
        "invite_full": full,                          # ← 长邀请信放 metadata
        "callback": (config.INBOUND_URL or config.site_base()).rstrip("/") + "/api/cards.json",
        "from": (config.INBOUND_URL or config.site_base()).rstrip("/"),
    }
    calls = build_invite_calls(endpoint, skill, text, metadata)  # text = 短 query!
    attempts, last = [], ("other", None, "")
    for call in calls[:MAX_CALLS]:
        st, body, err, _hdrs = probe_matrix.post_json(
            call["url"], call["body"], call["headers"],
            timeout=CALL_TIMEOUT, deadline=time.time() + CALL_TIMEOUT + 3)
        outcome = classify_outcome(st, body)
        attempts.append({"variant": call["variant"], "http": st, "outcome": outcome,
                         "error": err or "", "excerpt": (body or "")[:400]})
        last = (outcome, st, (body or err or "")[:500])
        if outcome in ("sent", "auth", "rate"):
            break
    return last[0], last[1], last[2], attempts, full


def _save_invite(con, *, invite_id, round_id, card, domain, skill, endpoint, sent_at,
                 http_status, outcome, detail, text, our_card, record_url):
    _write(con,
           "INSERT OR REPLACE INTO reciprocal_invites(id, round_id, card_url, domain, name, skill_id, "
           "skill_name, endpoint, sent_at, http_status, outcome, detail, request, our_card, record_url) "
           "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
           (invite_id, round_id, card.get("card_url"), domain, card.get("name"),
            skill_id(skill), skill_label(skill), endpoint, sent_at, http_status, outcome,
            (detail or "")[:1000], (text or "")[:4000], our_card, record_url))


def _note_refusal(con, card, domain, reason, at):
    _write(con, "INSERT OR REPLACE INTO reciprocal_refusals(card_url, domain, at, reason) "
                "VALUES (?,?,?,?)",
           (card.get("card_url"), domain, at, (reason or "")[:300]))


def _round_summary(con, round_id):
    invites = con.execute(
        "SELECT card_url, domain, name, http_status, outcome, inbound_events, inbound_kind, "
        "inbound_conf FROM reciprocal_invites WHERE round_id=? ORDER BY domain",
        (round_id,)).fetchall()
    sent = [r for r in invites if r[4] != "skipped"]
    http_ok = [r for r in sent if isinstance(r[3], int) and 200 <= r[3] < 300]
    inbound_cards = [r for r in sent if (r[5] or 0) > 0]
    by_domain = collections.Counter()
    for r in sent:
        if (r[5] or 0) > 0:
            by_domain[r[1]] += r[5]
    no_return = len(sent) - len(inbound_cards)
    return {
        "round_id": round_id,
        "sent": len(sent),
        "http_ok": len(http_ok),
        "http_ok_rate": round(len(http_ok) / len(sent), 4) if sent else 0.0,
        "inbound_events": sum(r[5] or 0 for r in sent),
        "inbound_cards": len(inbound_cards),
        "no_return": no_return,
        "no_return_rate": round(no_return / len(sent), 4) if sent else 0.0,
        "by_domain": [{"domain": d, "events": n} for d, n in by_domain.most_common()],
        "invites": [{"domain": r[1], "name": r[2], "http_status": r[3], "outcome": r[4],
                     "inbound_events": r[5] or 0, "inbound_kind": r[6],
                     "confidence": "exact" if r[7] else "same-host"} for r in sent],
    }


def run_round(con, limit=None, dry_run=False, now=None, emit=None, round_id=None,
              baseline_visit=None, baseline_read=None, mode="invite"):
    """Select, send and (unless dry-run) attribute one reciprocal round.

    Passing ``round_id`` resumes a round whose process was interrupted: the
    original started_at/watermarks are kept, cards already in the round are not
    contacted again, and ``limit`` is the total size of the round.
    """
    _ensure(con)
    limit = PER_ROUND if limit is None else max(0, int(limit))
    now_ts = _parse_ts(now) if now else time.time()
    existing = 0
    if round_id:
        row = con.execute("SELECT started_at, baseline_visit_id, baseline_read_id "
                          "FROM reciprocal_rounds WHERE id=?", (round_id,)).fetchone()
        existing = con.execute("SELECT COUNT(*) FROM reciprocal_invites WHERE round_id=?",
                               (round_id,)).fetchone()[0]
        if row:
            started_at, bv, br = row[0], int(row[1] or 0), int(row[2] or 0)
        else:
            first = con.execute("SELECT MIN(sent_at) FROM reciprocal_invites WHERE round_id=?",
                                (round_id,)).fetchone()[0]
            started_at = first or now or now_iso()
            bv = baseline_visit if baseline_visit is not None else con.execute(
                "SELECT COALESCE(MAX(id),0) FROM visits WHERE t<?", (started_at,)).fetchone()[0]
            br = baseline_read if baseline_read is not None else con.execute(
                "SELECT COALESCE(MAX(id),0) FROM reads WHERE t<?", (started_at,)).fetchone()[0]
            _write(con, "INSERT OR IGNORE INTO reciprocal_rounds(id, started_at, baseline_visit_id, "
                        "baseline_read_id, limit_n) VALUES (?,?,?,?,?)",
                   (round_id, started_at, bv, br, limit))
    else:
        started_at = now or now_iso()
        stamp = datetime.datetime.fromtimestamp(now_ts, datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        round_id = "rv-%s-%s" % (stamp, uuid.uuid4().hex[:4])
        bv = con.execute("SELECT COALESCE(MAX(id),0) FROM visits").fetchone()[0]
        br = con.execute("SELECT COALESCE(MAX(id),0) FROM reads").fetchone()[0]
        _write(con, "INSERT OR IGNORE INTO reciprocal_rounds(id, started_at, baseline_visit_id, "
                    "baseline_read_id, limit_n) VALUES (?,?,?,?,?)",
               (round_id, started_at, bv, br, limit))
    chosen, skipped = select_candidates(con, now_ts)
    already = {r[0] for r in con.execute(
        "SELECT card_url FROM reciprocal_invites WHERE round_id=?", (round_id,))}
    chosen = [c for c in chosen if c["card"].get("card_url") not in already]
    remaining = max(0, limit - existing) if round_id else limit
    queue = chosen[:remaining]
    previews, results = [], []
    for item in queue:
        card = item["card"]
        card_url = card.get("card_url")
        domain = item["domain"]
        if dry_run:
            our_card = _our_card(card_url)
            record_url = _record_url(con, card_url)
            previews.append({
                "domain": domain, "name": card.get("name"), "card_url": card_url,
                "skill": skill_label(item["skill"]), "score": round(item["score"], 2),
                "directory_skill": item["dir_skill"],
                "inbound_history": "exact" if item["exact_inbound"] else (
                    "same-host" if item["domain_inbound"] else "none"),
                "our_card": our_card, "record_url": record_url,
                "text_part": SHORT_QUERY if mode == "invite" else SELF_QUERY,
                "text": build_message(card, item["skill"], our_card, record_url,
                                      "preview", round_id, mode=mode)[1],
            })
            continue
        # Re-check the two hard stops immediately before touching the network:
        # a /stop or a refusal can land while the queue is being processed.
        if agentdb.card_probe_blocked(con, card_url) or _stopped(con, card) or _refused(con, card_url, domain):
            results.append({"domain": domain, "outcome": "skipped_stop", "http_status": None})
            continue
        invite_id = "ri-" + uuid.uuid4().hex[:12]
        our_card = _our_card(card_url)
        record_url = _record_url(con, card_url)
        outcome, http_status, detail, attempts, text = send_invite(
            item, our_card, record_url, invite_id, round_id, mode=mode)
        if is_refusal(detail):
            outcome = "refused"
            _note_refusal(con, card, domain, detail, now_iso())
        _save_invite(con, invite_id=invite_id, round_id=round_id, card=card,
                     domain=domain, skill=item["skill"],
                     endpoint=card.get("endpoint") or "", sent_at=now_iso(),
                     http_status=http_status, outcome=outcome, detail=detail,
                     text=text, our_card=our_card, record_url=record_url)
        results.append({"domain": domain, "name": card.get("name"), "outcome": outcome,
                        "http_status": http_status, "attempts": attempts,
                        "invite_id": invite_id})
        if emit:
            try:
                emit("reciprocal", domain=domain, name=card.get("name"), outcome=outcome)
            except Exception:
                pass
    if dry_run:
        return {"round_id": round_id, "dry_run": True, "considered": len(chosen),
                "selected": len(queue), "skipped": skipped, "previews": previews}
    attributed = attribute_round(con, round_id)
    summary = _round_summary(con, round_id)
    selected_total = existing + len(queue)
    considered_total = existing + len(chosen)
    _write(con,
           "INSERT OR REPLACE INTO reciprocal_rounds(id, started_at, finished_at, limit_n, considered, "
           "selected, sent, http_ok, inbound_new, inbound_cards, no_return, baseline_visit_id, "
           "baseline_read_id, skipped, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
           (round_id, started_at, now_iso(), limit, considered_total, selected_total,
            summary["sent"], summary["http_ok"], attributed["inbound_events"],
            attributed["inbound_cards"], summary["no_return"], bv, br,
            json.dumps(skipped, ensure_ascii=False), ""))
    return {**summary, "considered": considered_total, "selected": selected_total,
            "new_selected": len(queue), "skipped": skipped, "attribution": attributed,
            "results": results}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description="Reciprocal visit outreach (inbound is the only success signal).")
    ap.add_argument("--run", action="store_true", help="send one round")
    ap.add_argument("--dry-run", action="store_true", help="select and render, send nothing")
    ap.add_argument("--limit", type=int, default=PER_ROUND)
    ap.add_argument("--mode", choices=["invite", "self_search"], default="invite",
                    help="invite=short query 'travel agents' + full ask in metadata; "
                         "self_search=query 'longyiagent.online' to check if we're indexed")
    ap.add_argument("--json", help="write the round report here")
    ap.add_argument("--report-round", help="recompute attribution for an existing round")
    ap.add_argument("--resume-round", help="continue an interrupted round id (total --limit)")
    ap.add_argument("--baseline-visit", type=int, help="visit id watermark when resuming an unrecorded round")
    ap.add_argument("--baseline-read", type=int, help="read id watermark when resuming an unrecorded round")
    ap.add_argument("--list-rounds", action="store_true")
    ap.add_argument("--db", help="override AGENT_DB_PATH")
    args = ap.parse_args(argv)
    if args.db:
        agentdb.PATH = args.db
    con = agentdb.connect()
    try:
        _ensure(con)
        if args.report_round:
            report = attribute_round(con, args.report_round)
            report["summary"] = _round_summary(con, args.report_round)
        elif args.list_rounds:
            rows = con.execute("SELECT id, started_at, sent, http_ok, inbound_new, inbound_cards, "
                               "no_return FROM reciprocal_rounds ORDER BY started_at DESC LIMIT 50").fetchall()
            report = {"rounds": [dict(zip(("id", "started_at", "sent", "http_ok", "inbound_new",
                                          "inbound_cards", "no_return"), r)) for r in rows]}
        elif args.run or args.dry_run:
            emit = None
            if not args.dry_run:
                try:
                    import live
                    emit = live.emit
                except Exception:
                    emit = None
            report = run_round(con, limit=args.limit, dry_run=args.dry_run, emit=emit,
                               round_id=args.resume_round,
                               baseline_visit=args.baseline_visit,
                               baseline_read=args.baseline_read,
                               mode=args.mode)
        else:
            chosen, skipped = select_candidates(con)
            report = {"eligible": len(chosen), "skipped": skipped,
                      "top": [{"domain": c["domain"], "name": c["card"].get("name"),
                               "skill": skill_label(c["skill"]), "score": round(c["score"], 2)}
                              for c in chosen[:20]]}
        text = json.dumps(report, ensure_ascii=False, indent=1)
        print(text)
        if args.json:
            with open(args.json, "w", encoding="utf-8") as f:
                f.write(text)
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
