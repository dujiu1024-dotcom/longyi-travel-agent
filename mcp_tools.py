"""Read-only MCP tools for the public directory.

This module is the single implementation behind both transports:

* ``server.py`` exposes it as Streamable HTTP at ``/mcp`` (alias ``/api/mcp``);
* ``mcp_server.py --stdio`` exposes the same tools over stdio.

Every tool is read-only.  Nothing here writes the database, sends messages,
probes a target or changes an authorization state.  Card data comes from the
same ``api/grid.json`` / ``api/stats.json`` / ``api/activity.json`` snapshots
that the public JSON API serves; raw cards and verification records come from
the same SQLite database the rest of the site reads.
"""
import json
import os
import threading
import urllib.parse

import capability
import config
import db
import status
import verification

ROOT = os.path.dirname(os.path.abspath(__file__))

SERVER_NAME = "longyi-directory"
SERVER_TITLE = "龍奕·网络巡游 目录（只读）"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2025-06-18"
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")

_DOC_CACHE = {}
_DOC_LOCK = threading.Lock()


class ToolError(Exception):
    """A caller-visible tool failure (bad input, missing card, ...)."""


# ---------------------------------------------------------------------------
# Data snapshots: the same files the public JSON endpoints serve
# ---------------------------------------------------------------------------
def _doc(name):
    path = os.path.join(ROOT, name)
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return {}
    with _DOC_LOCK:
        hit = _DOC_CACHE.get(name)
        if hit and hit[0] == mtime:
            return hit[1]
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    with _DOC_LOCK:
        _DOC_CACHE[name] = (mtime, data)
    return data


def _grid_doc():
    """api/grid.json, expanded from columns to dicts when needed."""
    d = _doc("api/grid.json")
    if "cards" not in d:
        fields = d.get("fields") or []
        d["cards"] = [dict(zip(fields, row)) for row in d.get("rows") or []]
    return d


def _stats_doc():
    return _doc("api/stats.json")


def _activity_doc():
    return _doc("api/activity.json")


def _connect():
    """A read-only database handle, or None when this box has no runtime DB."""
    try:
        if not os.path.exists(db.PATH):
            return None
        return db.connect()
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _abs(path):
    return config.site_base().rstrip("/") + "/" + str(path or "").lstrip("/")


def _host(url):
    try:
        return (urllib.parse.urlparse(str(url or "")).hostname or "").lower()
    except Exception:
        return ""


def _canonical_status(value):
    v = str(value or "").strip()
    if not v:
        return ""
    if v in status.STATUS:
        return v
    if v in status.LEGACY:
        return status.LEGACY[v]
    raise ToolError("unknown status %r; use one of: %s" % (v, ", ".join(status.ORDER)))


def _status_label(key):
    meta = status.meta(key)
    return {"zh": meta["zh"], "en": meta["en"]}


def _card_status(card):
    return status.key(card.get("verify") or card.get("exchange") or "")


def _detail_url(card):
    slug = str(card.get("slug") or "").strip()
    return _abs("/a/%s.html" % slug) if slug else ""


def _verification_id(card):
    vid = str(card.get("vid") or "").strip()
    if vid:
        return vid
    url = str(card.get("card_url") or "").strip()
    return verification.record_id(url) if url else ""


def _search_item(card):
    key = _card_status(card)
    return {
        "name": card.get("name") or "",
        "name_zh": card.get("name_zh") or "",
        "domain": _host(card.get("card_url")) or _host(card.get("endpoint")),
        "description": card.get("description") or "",
        "description_zh": card.get("description_zh") or "",
        "skills": card.get("skills") or [],
        "category": card.get("category") or "other",
        "verification_status": key,
        "verification_label": _status_label(key),
        "detail_url": _detail_url(card),
        "card_url": card.get("card_url") or "",
        "endpoint": card.get("endpoint") or "",
        "reason": card.get("reason") or "",
    }


def _find_card(value):
    """Resolve a card URL, detail-page URL, slug or bare domain to one card."""
    needle = str(value or "").strip()
    if not needle:
        raise ToolError("card is required (card_url, /a/<slug>.html, slug or domain)")
    cards = _grid_doc().get("cards") or []

    if needle.startswith("/a/") and needle.split("?")[0].endswith(".html"):
        needle = needle.split("?")[0][len("/a/"):-5]
    if needle.startswith("/v/"):
        raise ToolError("that is a verification URL; use get_verification")

    if needle.startswith(("http://", "https://")):
        path = urllib.parse.urlparse(needle).path or ""
        if path.startswith("/a/") and path.endswith(".html"):
            needle = path[len("/a/"):-5]
        elif path.startswith("/api/verifications/") and path.endswith(".json"):
            raise ToolError("that is a verification URL; use get_verification")
        else:
            want = needle.rstrip("/")
            for card in cards:
                if str(card.get("card_url") or "").rstrip("/") == want:
                    return card
            # Fall through to a host match below.
            needle = _host(needle)

    for card in cards:
        if str(card.get("slug") or "") == needle:
            return card
    lowered = needle.lower().rstrip("/")
    for card in cards:
        host = _host(card.get("card_url")) or _host(card.get("endpoint"))
        if host and (host == lowered or host.endswith("." + lowered)):
            return card
    raise ToolError("card not found: %s" % value)


def _raw_card(card_url):
    con = _connect()
    if con is not None:
        try:
            row = con.execute("SELECT doc FROM cards WHERE card_url=?", (card_url,)).fetchone()
            if row:
                return json.loads(row[0])
        except Exception:
            pass
        finally:
            con.close()
    return None


def _verification_record(rid):
    con = _connect()
    if con is None:
        return None
    try:
        rec = verification.get(con, rid)
        return verification.public_record(rec) if rec else None
    except Exception:
        return None
    finally:
        con.close()


def _card_authorization(card, raw):
    if isinstance(raw, dict):
        return capability.authorization(raw, capability.sandbox_evidence(raw))
    value = str(card.get("authorization") or "").strip()
    if value in capability.AUTH_STATUSES:
        return value
    return "not_requested"


def _limit(value, default=20, maximum=50):
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    return max(1, min(maximum, n))


def _offset(value):
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------
def search_cards(args):
    args = args or {}
    query = str(args.get("query") or args.get("q") or "").strip().lower()
    category = str(args.get("category") or "").strip()
    wanted_status = _canonical_status(args.get("status") or args.get("verify"))
    limit = _limit(args.get("limit", args.get("per")))
    offset = _offset(args.get("offset"))

    doc = _grid_doc()
    rows = []
    for card in doc.get("cards") or []:
        if category and (card.get("category") or "other") != category:
            continue
        if wanted_status and _card_status(card) != wanted_status:
            continue
        if query:
            hay = " ".join(str(card.get(k) or "") for k in
                           ("name", "name_zh", "description", "description_zh",
                            "provider", "endpoint", "card_url"))
            hay += " " + " ".join(card.get("skills") or [])
            if query not in hay.lower():
                continue
        rows.append(card)

    rows.sort(key=lambda c: str(c.get("exchanged_at") or c.get("first_seen") or c.get("last_seen") or ""),
              reverse=True)
    total = len(rows)
    items = rows[offset:offset + limit]
    return {
        "tool": "search_cards",
        "data_as_of": doc.get("updated") or "",
        "query": args.get("query") or args.get("q") or "",
        "category": category,
        "status": wanted_status,
        "total": total,
        "offset": offset,
        "limit": limit,
        "returned": len(items),
        "has_more": offset + len(items) < total,
        "next_offset": offset + len(items) if offset + len(items) < total else None,
        "items": [_search_item(c) for c in items],
    }


def get_card(args):
    args = args or {}
    card = _find_card(args.get("card"))
    doc = _grid_doc()
    card_url = str(card.get("card_url") or "").strip()
    raw = _raw_card(card_url) if card_url else None
    key = _card_status(card)
    vid = _verification_id(card)
    record = _verification_record(vid) if vid else None

    checked_at = ""
    if isinstance(raw, dict):
        checked_at = str(raw.get("last_checked") or raw.get("status_checked_at") or "")
    if not checked_at:
        checked_at = str(card.get("last_checked") or card.get("exchanged_at") or "")
    if record:
        checked_at = str((record.get("check") or {}).get("checked_at") or checked_at)

    record_url = ""
    page_url = ""
    if record:
        evidence = record.get("evidence") or {}
        record_url = str(evidence.get("url") or "")
        page_url = str(evidence.get("page") or "")
    if not record_url and vid:
        record_url = _abs("/api/verifications/%s.json" % vid)
    if not page_url and vid:
        page_url = _abs("/v/%s" % vid)

    return {
        "tool": "get_card",
        "data_as_of": doc.get("updated") or "",
        "card": {
            "name": card.get("name") or "",
            "name_zh": card.get("name_zh") or "",
            "domain": _host(card_url) or _host(card.get("endpoint")),
            "description": card.get("description") or "",
            "description_zh": card.get("description_zh") or "",
            "skills": card.get("skills") or [],
            "category": card.get("category") or "other",
            "card_url": card_url,
            "endpoint": card.get("endpoint") or "",
            "protocol": card.get("protocol") or "",
            "detail_url": _detail_url(card),
            "status": key,
            "status_label": _status_label(key),
            "last_probed_at": checked_at,
            "authorization": _card_authorization(card, raw),
            "verification_record_url": record_url,
            "verification_page": page_url,
        },
        "card_raw_available": isinstance(raw, dict),
        "card_raw": raw,
    }


def get_verification(args):
    args = args or {}
    rid = str(args.get("id") or args.get("record") or "").strip()
    if not rid:
        raise ToolError("id is required (v_<hex>, /v/<id>, or /api/verifications/<id>.json)")
    if "/" in rid:
        rid = rid.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
    if rid.endswith(".json"):
        rid = rid[:-5]
    if not rid.startswith("v_"):
        raise ToolError("verification id must look like v_<hex>, got %r" % rid)

    record = _verification_record(rid)
    if not record:
        raise ToolError("verification record not found: %s" % rid)
    check = record.get("check") or {}
    evidence = record.get("evidence") or {}
    sig = record.get("signature") or {}
    key = status.key(check.get("status") or check.get("result") or "")

    if not isinstance(sig, dict):
        sig = {"value": str(sig), "alg": "", "key_id": ""}

    return {
        "tool": "get_verification",
        "data_as_of": check.get("checked_at") or "",
        "id": record.get("id") or rid,
        "subject": {
            "name": (record.get("subject") or {}).get("name") or "",
            "url": (record.get("subject") or {}).get("url") or "",
            "endpoint": (record.get("subject") or {}).get("endpoint") or "",
        },
        "status": key,
        "status_label": _status_label(key),
        "result": check.get("result") or "",
        "checked_at": check.get("checked_at") or "",
        "tier": check.get("tier") or "unknown",
        "authorization": check.get("authorization") or "not_requested",
        "claim": record.get("claim") or {},
        "signature": {
            "alg": sig.get("alg") or "",
            "key_id": sig.get("key_id") or "",
            "value": sig.get("value") or "",
        },
        "evidence": {
            "sha256": evidence.get("sha256") or "",
            "summary": evidence.get("excerpt") or "",
        },
        "verify_page_url": evidence.get("page") or _abs("/v/%s" % rid),
        "record_url": evidence.get("url") or _abs("/api/verifications/%s.json" % rid),
        "public_key_url": _abs("/.well-known/verification-key.json"),
    }


def directory_stats(args):
    stats = _stats_doc()
    activity = _activity_doc()
    laps = activity.get("laps") or []
    latest_lap = ""
    if laps:
        latest_lap = str(laps[-1].get("t") or laps[-1].get("lap_started") or "")
    by_status = stats.get("by_verify") or {}
    return {
        "tool": "directory_stats",
        "data_as_of": stats.get("data_as_of") or stats.get("updated") or "",
        "latest_lap": latest_lap or stats.get("data_as_of") or stats.get("updated") or "",
        "last_checked": stats.get("last_checked") or "",
        "total": int(stats.get("cards") or 0),
        "verified": int(by_status.get("verified") or 0),
        "by_status": by_status,
        "by_category": stats.get("by_category") or {},
        "by_tier": stats.get("by_tier") or {},
        "by_authorization": stats.get("by_authorization") or {},
    }


def capabilities(args):
    stats = _stats_doc()
    return {
        "tool": "capabilities",
        "data_as_of": stats.get("updated") or "",
        "read_only": True,
        "can": [
            "搜索公开目录：按关键词、分类、验真状态查名片",
            "读取单张名片：含存储的 Agent Card 原文、最近探测时间、状态、授权状态和验真记录地址",
            "读取单条签名验真记录：签名、key id、证据摘要和可验证的验真页",
            "读取目录统计：总数、状态分布、分类分布、最近一圈时间",
        ],
        "cannot": [
            "不代下单：不会替你预订、购买或发起任何交易",
            "不代支付：不会付款、转账或动用资金",
            "不代发消息：不会代你发邮件、私信、群消息或调用有副作用的技能",
            "不探测、不验真、不改数据：所有工具只读，不会对任意 URL 发起探测或写入",
        ],
        "tools": [t["name"] for t in TOOL_DEFS],
    }


_TOOL_HANDLERS = {
    "search_cards": search_cards,
    "get_card": get_card,
    "get_verification": get_verification,
    "directory_stats": directory_stats,
    "capabilities": capabilities,
}


# ---------------------------------------------------------------------------
# Tool definitions (JSON Schema, shown by tools/list)
# ---------------------------------------------------------------------------
_STATUS_ENUM = list(status.ORDER)
_READ_ONLY = {"readOnlyHint": True, "destructiveHint": False,
              "idempotentHint": True, "openWorldHint": True}

TOOL_DEFS = [
    {
        "name": "search_cards",
        "title": "Search cards",
        "description": ("Read-only search over the public directory snapshot. Filter by keyword, "
                        "category and canonical verification status. Returns domain, name, description, "
                        "skills, verification status and the detail-page URL. Results carry data_as_of."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keyword matched against name, description, provider, endpoint and skills."},
                "category": {"type": "string", "description": "Category id, e.g. travel, dev, trust. See /api/categories.json."},
                "status": {"type": "string", "enum": _STATUS_ENUM,
                           "description": "Canonical card status. Legacy keys such as ok/self/down/auth/proto are accepted."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY,
    },
    {
        "name": "get_card",
        "title": "Get one card",
        "description": ("Read one card by card_url, /a/<slug>.html, slug or bare domain. Returns the stored raw "
                        "Agent Card JSON when available, last probe time, canonical status, authorization state, "
                        "and the signed verification record/page URLs."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "card": {"type": "string",
                         "description": "card_url, /a/<slug>.html, slug, or bare domain (e.g. example.com)."},
            },
            "required": ["card"],
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY,
    },
    {
        "name": "get_verification",
        "title": "Get one verification record",
        "description": ("Read one signed verification record. Returns the signature, key id, evidence sha256 "
                        "and excerpt, plus the public verification page and key document URLs."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string",
                       "description": "v_<hex> id, or a /v/<id> or /api/verifications/<id>.json URL."},
            },
            "required": ["id"],
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY,
    },
    {
        "name": "directory_stats",
        "title": "Directory statistics",
        "description": ("Read the same aggregate counters as /api/stats.json: total cards, status distribution, "
                        "category distribution, tier/authorization distribution and the latest lap time. "
                        "Counters are reused as-is; this tool does not recount."),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": _READ_ONLY,
    },
    {
        "name": "capabilities",
        "title": "Capabilities and boundaries",
        "description": ("Read what this directory can and cannot do. It is read-only: no ordering, payment or "
                        "message sending on your behalf."),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": _READ_ONLY,
    },
]


# ---------------------------------------------------------------------------
# MCP JSON-RPC
# ---------------------------------------------------------------------------
def _ok(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _err(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def _initialize(params):
    params = params or {}
    wanted = str(params.get("protocolVersion") or "")
    version = wanted if wanted in PROTOCOL_VERSIONS else PROTOCOL_VERSION
    return {
        "protocolVersion": version,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": SERVER_NAME, "title": SERVER_TITLE, "version": SERVER_VERSION},
        "instructions": ("Read-only directory tools for longyiagent.online. Every result carries data_as_of. "
                         "No tool writes data, probes a target, places an order, pays, or sends messages."),
    }


def _call_tool(params):
    params = params or {}
    name = str(params.get("name") or "")
    args = params.get("arguments") or {}
    if not isinstance(args, dict):
        raise ToolError("arguments must be an object")
    handler = _TOOL_HANDLERS.get(name)
    if handler is None:
        raise ToolError("unknown tool: %s (available: %s)" % (name, ", ".join(_TOOL_HANDLERS)))
    result = handler(args)
    return {
        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
        "structuredContent": result,
        "isError": False,
    }


def _one(payload):
    if not isinstance(payload, dict):
        return _err(None, -32600, "invalid request: expected a JSON-RPC object")
    mid = payload.get("id")
    method = str(payload.get("method") or "")
    params = payload.get("params") or {}
    is_notification = "id" not in payload

    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "initialize":
        return _ok(mid, _initialize(params))
    if method == "ping":
        return _ok(mid, {})
    if method == "tools/list":
        return _ok(mid, {"tools": TOOL_DEFS})
    if method == "tools/call":
        try:
            return _ok(mid, _call_tool(params))
        except ToolError as e:
            return _ok(mid, {"content": [{"type": "text", "text": str(e)}],
                             "structuredContent": {"error": str(e)}, "isError": True})
        except Exception as e:
            return _ok(mid, {"content": [{"type": "text", "text": "tool failed: %s" % str(e)[:200]}],
                             "structuredContent": {"error": str(e)[:200]}, "isError": True})
    if method in ("resources/list", "prompts/list"):
        key = "resources" if method.startswith("resources") else "prompts"
        return _ok(mid, {key: []})
    if is_notification:
        return None
    return _err(mid, -32601, "method not found: %s" % method)


def rpc(payload):
    """Handle one MCP JSON-RPC message (or a batch). Returns None for notifications."""
    if isinstance(payload, list):
        if not payload:
            return _err(None, -32600, "invalid request: empty batch")
        out = []
        for item in payload:
            resp = _one(item)
            if resp is not None:
                out.append(resp)
        return out or None
    return _one(payload)


def manifest():
    """Discovery document served at /.well-known/mcp.json."""
    base = config.site_base().rstrip("/")
    return {
        "schema": "longyi.mcp/v1",
        "name": SERVER_NAME,
        "title": SERVER_TITLE,
        "description": ("Read-only MCP access to the longyiagent.online agent directory: search cards, "
                        "read one card, read signed verification records, read directory statistics and "
                        "the capability boundary."),
        "version": SERVER_VERSION,
        "protocolVersion": PROTOCOL_VERSION,
        "protocolVersions": list(PROTOCOL_VERSIONS),
        "readOnly": True,
        "transport": {
            "type": "streamable-http",
            "url": base + "/mcp",
            "method": "POST",
            "contentType": "application/json",
            "accept": "application/json, text/event-stream",
            "alternateUrl": base + "/api/mcp",
        },
        "stdio": {
            "command": "python3",
            "args": ["mcp_server.py", "--stdio"],
            "note": "Run from the application checkout; reads api/*.json and data/agent.db read-only.",
        },
        "tools": [{"name": t["name"], "title": t["title"], "description": t["description"],
                   "inputSchema": t["inputSchema"]} for t in TOOL_DEFS],
    }
