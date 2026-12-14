"""Single source of the machine-facing vocabulary.

Every AI-readable document (llms.txt, llms-full.txt, ai.txt, for-ai.md,
openapi.json, agent-card.json) and every anti-drift test reads its status
enumerations, verification tiers, authorization states and field names from
here.  The verification engine remains the implementation source:

* card statuses come from ``status.STATUS`` / ``status.ORDER``;
* tiers and authorization states come from ``capability.TIERS`` /
  ``capability.AUTH_STATUSES``.

This module only adds the presentation/API layer on top; it never invents a
second enum.  ``tests/test_docs_consistency.py`` fails the build when a
document disagrees with these constants.
"""
from __future__ import annotations

import capability
import status

# ---------------------------------------------------------------------------
# API version
# ---------------------------------------------------------------------------
# Bump when an external client can observe a change.  Breaking means old
# values stop being emitted; additive changes keep the major version.
API_VERSION = "2.0.0"
STATUS_VOCABULARY_VERSION = "2026.12.02"
API_VERSION_HEADER = "X-Longyi-API-Version"

# ---------------------------------------------------------------------------
# Card statuses: one canonical set, 17 values
# ---------------------------------------------------------------------------
STATUS = status.STATUS
STATUS_ORDER = tuple(status.ORDER)
STATUS_KEYS = frozenset(STATUS)
# check.result is the probe result vocabulary, not the card-status vocabulary.
# Keep this in sync with verification.STATUS_RESULT/_result_of without importing
# verification (which would create a module cycle); the test compares both.
CHECK_RESULT_ORDER = (
    "verified", "self_described", "not_a2a", "no_endpoint",
    "version_mismatch", "method_mismatch", "input_shape_mismatch",
    "needs_skill", "protocol_mismatch", "invalid_endpoint", "auth_required",
    "denied", "payment_required", "rate_limited", "transient", "failed",
    "unreachable",
)
LEGACY_STATUS = dict(status.LEGACY)
MISMATCH_STATUSES = tuple(status.MISMATCH_STATUSES)

# Old client-facing names.  Presentation changed; the canonical keys are new.
STATUS_RENAMES = {
    "ok": ("verified", "旧 `ok` 桶；现在直接使用 17 个规范状态。", "legacy bucket `ok`; use the 17 canonical statuses."),
    "self": ("self_described", "旧 `self` 桶。", "legacy bucket `self`."),
    "down": ("transient", "旧 `down` 桶；真正不可达才用 `unreachable`。", "legacy bucket `down`; `unreachable` has a stricter rule."),
    "auth": ("auth_required", "旧 `auth` 桶。", "legacy bucket `auth`."),
    "proto": ("protocol_mismatch", "旧 `proto` 桶；现在先拆版本/方法/入参/技能，拆不出才留在未完成握手。",
              "legacy bucket `proto`; now split into version/method/input-shape/skill, with the remainder kept here."),
    "version": ("version_mismatch", "旧 `version` 桶。", "legacy bucket `version`."),
    "method": ("method_mismatch", "旧 `method` 桶。", "legacy bucket `method`."),
    "协议不符": ("protocol_mismatch", "旧总称已拆开；「协议不符」不再作为归因，只说「可达·未完成握手」。",
                 "The old blanket label was split; it is no longer a cause, only `Reachable · handshake not completed`."),
    "协议不符（未细分）": ("protocol_mismatch", "已更名。", "Renamed."),
    "版本不符": ("version_mismatch", "已更名；表示对方可达、只是版本没对上。", "Renamed; reachable, version did not match."),
    "方法不符": ("method_mismatch", "已更名；表示对方可达、只是方法名没对上。", "Renamed; reachable, method did not match."),
    "输入形状不符": ("input_shape_mismatch", "已更名；表示对方可达、只是入参没对上。", "Renamed; reachable, input shape did not match."),
    "需指定技能": ("needs_skill", "已更名；表示对方可达、只需指定技能。", "Renamed; reachable, only needs a skill id."),
}

# Old storage buckets still appear in cards.json `exchange`.  Documented so a
# client can read an old snapshot without guessing.
LEGACY_EXCHANGE = {
    "sent": "verified",
    "pending": "self_described",
    "needs_auth": "auth_required",
    "not_a2a": "non_a2a",
    "version": "version_mismatch",
    "method": "method_mismatch",
    "needs_skill": "needs_skill",
    "proto": "protocol_mismatch",
    "no_endpoint": "no_endpoint",
    "payment_required": "payment_required",
    "rate_limited": "rate_limited",
    "transient": "transient",
    "unreachable": "unreachable",
    "invalid_endpoint": "invalid_endpoint",
    "error": "transient or no_endpoint (evidence decides)",
}

# ---------------------------------------------------------------------------
# Verification tiers: L1 handshake / L2 read-only real call / L3 validation
# ---------------------------------------------------------------------------
VERIFICATION_LAYERS = {
    "L1": {
        "id": "L1",
        "key": "handshake",
        "zh": capability.TIERS["L1"][0],
        "en": capability.TIERS["L1"][1],
        "executes_task": False,
        "side_effects": False,
        "what": capability.TIERS["L1"][2],
        "what_en": capability.TIERS["L1"][3],
    },
    "L2": {
        "id": "L2",
        "key": "read_only_call",
        "zh": capability.TIERS["L2"][0],
        "en": capability.TIERS["L2"][1],
        "executes_task": True,
        "side_effects": False,
        "what": capability.TIERS["L2"][2],
        "what_en": capability.TIERS["L2"][3],
    },
    "L3": {
        "id": "L3",
        "key": "parameter_validation",
        "zh": capability.TIERS["L3"][0],
        "en": capability.TIERS["L3"][1],
        "executes_task": False,
        "side_effects": False,
        "what": capability.TIERS["L3"][2],
        "what_en": capability.TIERS["L3"][3],
    },
    "unknown": {
        "id": "unknown",
        "key": "not_recorded",
        "zh": capability.TIERS["unknown"][0],
        "en": capability.TIERS["unknown"][1],
        "executes_task": False,
        "side_effects": False,
        "what": capability.TIERS["unknown"][2],
        "what_en": capability.TIERS["unknown"][3],
    },
}
TIER_ORDER = tuple(VERIFICATION_LAYERS)

# ---------------------------------------------------------------------------
# Authorization state of a probe (new field)
# ---------------------------------------------------------------------------
AUTH_STATUSES = tuple(capability.AUTH_STATUSES)
AUTH_LABELS = {
    "not_requested": ("未申请", "Not requested", "默认值；对方没有声明沙盒，我们也没有拿到授权。"),
    "requested": ("已申请", "Requested", "已向对方发出探测授权申请，等待回复。"),
    "authorized": ("已授权", "Authorized", "对方明确允许只读探测；只有此时才会做 L2 真实调用。"),
    "denied": ("已拒绝", "Denied", "对方拒绝探测；不再发起技能调用。"),
    "sandbox": ("对方声明沙盒", "Declared sandbox", "对方名片自述 sandbox/staging/testnet；按只读方式做 L2。"),
}

# ---------------------------------------------------------------------------
# Field dictionary
# ---------------------------------------------------------------------------
# name, JSON type, where it appears, meaning
CARD_FIELDS = (
    ("name", "string", "cards", "English name."),
    ("name_zh", "string", "cards", "Chinese name."),
    ("description", "string", "cards", "English description, truncated in grid."),
    ("description_zh", "string", "cards", "Chinese description, truncated in grid."),
    ("category", "string", "cards", "Category id; see /api/categories.json."),
    ("country", ["string", "null"], "cards", "ISO 3166-1 alpha-2, inferred; null = unknown."),
    ("country_basis", ["string", "null"], "cards", "domain | content | language | null."),
    ("provider", "string", "cards", "Provider / organisation."),
    ("endpoint", "string", "cards", "The agent's callable A2A endpoint (may be empty)."),
    ("website", "string", "cards", "Human website."),
    ("provider_site", ["string", "null"], "cards", "Hostname of the platform hosting the card, when different from website; null otherwise."),
    ("skills", "array", "cards", "Declared skill names (strings); full schema stays on the card."),
    ("card_url", "string", "cards", "The original Agent Card URL."),
    ("protocol", "string", "cards", "Declared A2A protocol version, e.g. 0.3 / 1.0."),
    ("exchange", "string", "cards", "Legacy worker bucket; use `verify` for the canonical state. See LEGACY_EXCHANGE."),
    ("first_seen", "string", "cards", "First collection time (UTC ISO-8601)."),
    ("last_seen", "string", "cards", "Last time the card was seen."),
    ("source", "string", "cards", "Discovery source label."),
    ("company", ["string", "null"], "cards", "Company, when known."),
    ("slug", "string", "cards", "Stable detail-page id: /a/{slug}.html."),
    ("verify", "string", "cards", "Canonical card status, one of the 17 values below."),
    ("reason", "string", "cards", "Human-readable reason for the current status."),
    ("exchanged_at", "string", "cards", "Last A2A interaction time."),
    ("causes", "array", "cards", "Primary plus secondary causes (canonical status keys)."),
    ("secondary_status", "string", "cards", "Second cause, or empty."),
    ("last_checked", "string", "cards", "Last verification time."),
    ("content_updated_at", "string", "cards", "Date used for sitemap lastmod; advances only when indexable profile/status content changes, not on every probe."),
    ("next_retry", "string", "cards", "Next scheduled retry, or empty for terminal states."),
    ("retry_after_seconds", "integer", "cards", "Retry-After supplied by the target, when any."),
    ("price", "any", "cards", "Known price hint; null when unknown."),
    ("strategy", "string", "cards", "How it was discovered (registry/crawl/search/...)."),
    ("via", "string", "cards", "Discovery intermediary."),
    ("hop", "integer", "cards", "Discovery hop count."),
    ("protocol_actual", "string", "cards", "Protocol shape actually observed."),
    ("blocked_step", "string", "cards", "The step that blocked the check, when any."),
    ("tries", "integer", "cards", "Number of probe attempts in the last check."),
    ("exchange_reply", "string", "cards", "Short target reply kept for display."),
    ("verify_tier", "string", "cards", "L1 | L2 | L3 | unknown; missing evidence is unknown, never inferred L1."),
    ("tier", "string", "cards/grid", "L1 | L2 | L3 | unknown; public enriched field."),
    ("skill_checked", "string", "cards", "Skill id used for L2/L3, or empty."),
    ("skill_executed", ["boolean", "null"], "cards", "true only for a real L2 call, false for L3/validation."),
    ("skill_summary", "string", "cards", "Short result of the L2 call or L3 validation."),
    ("probe_authorization", "string", "cards", "Authorization state stored on the card. Internal field."),
    ("authorization", "string", "cards/grid", "Public authorization state (5 values)."),
    ("capability", ["object", "null"], "cards", "Latest capability probe record (tier, skill, attempts, blocked)."),
    ("vid", "string", "cards", "Stable verification record id: /v/{vid}."),
    ("country_zh", "string", "paged", "Chinese country name, only in /api/cards items."),
)

GRID_FIELDS = (
    "name", "name_zh", "category", "country", "provider", "endpoint", "card_url",
    "website", "protocol", "exchange", "first_seen", "slug", "verify", "reason",
    "price", "strategy", "via", "hop", "exchanged_at", "last_checked", "content_updated_at", "next_retry",
    "description", "description_zh", "skills", "vid", "protocol_actual",
    "blocked_step", "tries", "exchange_reply", "tier", "skill_checked",
    "skill_executed", "skill_summary", "authorization",
)

VERIFICATION_FIELDS = (
    ("schema", "string", "longyi.verification/v1"),
    ("id", "string", "v_<16 hex>"),
    ("issuer", "object", "name + card"),
    ("subject", "object", "type, url, name, endpoint"),
    ("check.checked_at", "string", "UTC ISO-8601"),
    ("check.method", "string", "A2A call shape used"),
    ("check.http_status", ["integer", "null"], "HTTP status when one exists"),
    ("check.response_state", "string", "Worker response state"),
    ("check.result", "string", " | ".join(CHECK_RESULT_ORDER)),
    ("check.level", "string", "endpoint_answered | endpoint_auth | endpoint_error | endpoint_down | card_ok | card_invalid | probe_denied"),
    ("check.status", "string", "Canonical card status (19 values, including denied)"),
    ("check.tier", "string", "L1 | L2 | L3 | unknown"),
    ("check.skill", "string", "Skill id used, when any"),
    ("check.skill_executed", "boolean", "true only for a real L2 call"),
    ("check.skill_summary", "string", "Short skill result"),
    ("check.authorization", "string", "not_requested | requested | authorized | denied | sandbox"),
    ("check.attempts", "array", "Every call shape tried"),
    ("claim", "object", "zh + en one-sentence claim"),
    ("confidence", "number", "0..1"),
    ("ttl_hours", "integer", "168 verified / 72 otherwise"),
    ("evidence.sha256", "string", "SHA-256 of the record without signature"),
    ("evidence.excerpt", "string", "Truncated evidence note"),
    ("signature", "object", "alg, key_id, value"),
)

# ---------------------------------------------------------------------------
# Machine entry points
# ---------------------------------------------------------------------------
MACHINE_ENTRIES = (
    {"path": "/llms.txt", "role": "AI entry index (this vocabulary + links)", "implemented": True},
    {"path": "/llms-full.txt", "role": "Navigation page for models; links, not a data dump", "implemented": True},
    {"path": "/ai.txt", "role": "Community proposal for AI crawlers; not a consensus standard", "implemented": True},
    {"path": "/robots.txt", "role": "Crawler rules and sitemap pointer", "implemented": True},
    {"path": "/sitemap.xml", "role": "Card, page and API sitemap", "implemented": True},
    {"path": "/sitemap-diary.xml", "role": "Diary sitemap", "implemented": True},
    {"path": "/openapi.json", "role": "OpenAPI 3.1 contract with schema and enums", "implemented": True},
    {"path": "/agent-card.json", "role": "Our A2A Agent Card (also /.well-known/agent-card.json)", "implemented": True},
    {"path": "/mcp", "role": "Read-only MCP tools (Streamable HTTP POST; manifest at /.well-known/mcp.json)", "implemented": True},
)

# ---------------------------------------------------------------------------
# Change log a client can diff
# ---------------------------------------------------------------------------
API_CHANGELOG = (
    {
        "version": "2.0.0",
        "date": "2026-12-02",
        "breaking": True,
        "changes": (
            ("cards[].verify", "ok|self|down|auth|proto", "17 canonical statuses", "switch on the new enum; map unknown values to self_described"),
            ("cards[].verify label", "协议不符 / 版本不符 / 方法不符", "可达·未完成握手 / 可达·版本未对上 / 可达·方法未对上", "display-only; keys are unchanged"),
            ("check.result", "protocol_mismatch for every mismatch", "version_mismatch | method_mismatch | input_shape_mismatch | needs_skill | protocol_mismatch", "handle all five values; old records keep working"),
            ("check.tier / cards[].tier", "absent (L1 was incorrectly inferred)", "L1 | L2 | L3 | unknown", "absent evidence is explicitly unknown; never infer L1"),
            ("check.authorization / cards[].authorization", "absent", "not_requested | requested | authorized | denied | sandbox", "treat an absent value as not_requested"),
            ("cards[].verify / check.status", "transient or unreachable for a malformed URL", "invalid_endpoint", "terminal; stop retrying"),
            ("API version", "1.0.0", "2.0.0", "send X-Longyi-API-Version: 2.0.0 when you cache responses"),
        ),
    },
)


def status_keys() -> tuple:
    return STATUS_ORDER


def status_meta(key: str) -> dict:
    """Canonical metadata for one status key."""
    k = status.key(key)
    zh, en, color, bg, icon, explain_zh, explain_en = STATUS[k]
    return {"key": k, "zh": zh, "en": en, "color": color, "bg": bg, "icon": icon,
            "explain_zh": explain_zh, "explain_en": explain_en}
