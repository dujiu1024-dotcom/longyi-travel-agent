"""AI catalog: one flat, machine-callable inventory of this host's capabilities.

Modelled on the wanyoucx ai-catalog pattern: instead of making a foreign AI
stitch together agent-card.json + mcp.json + x402 to learn what we can do,
publish a single document where every entry carries how it is directly called
(endpoint / protocol / tool_name / access / price). All data is derived at
request time from the same single sources of truth already served elsewhere --
never hand-copied -- so the catalog cannot drift from the manifests it mirrors.

Served at /.well-known/ai-catalog.json
"""

import json
import os

import config
import mcp_tools
import payments

SPEC_VERSION = "1.0"

# Build-time static card (committed). At runtime it may not exist in a bare
# checkout, so tolerate absence -- the catalog still works from live SSOTs.
_CARD_CANDIDATES = (
    os.path.join("api", "agent-card.json"),
    "agent-card.json",
    os.path.join("public", "agent-card.json"),
)


def _load_card() -> dict:
    for rel in _CARD_CANDIDATES:
        try:
            with open(rel, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            continue
    return {}


def _card_entry(base: str, card: dict) -> dict:
    skills = card.get("skills") or []
    caps = []
    for s in skills:
        if isinstance(s, dict):
            caps.append(s.get("name") or s.get("id") or "")
        else:
            caps.append(str(s))
    caps = [c for c in caps if c]
    return {
        "identifier": "urn:air:longyiagent.online:agent:network-cruiser",
        "displayName": card.get("name") or "Longyi Network Cruiser",
        "type": "application/agent-card+json",
        "url": base + "/.well-known/agent-card.json",
        "description": (card.get("description")
                        or "Autonomous A2A network-cruising agent: discovers and verifies "
                           "agent cards, MCP services and x402 paid-API sites across the web."),
        "capabilities": caps,
        "a2a": {
            "endpoint": base + "/a2a",
            "card": base + "/.well-known/agent-card.json",
            "versions": ["1.0", "0.3"],
            "methods": ["message/send", "SendMessage", "tasks/get"],
        },
        "mcpEndpoints": {
            "server": base + "/mcp",
            "manifest": base + "/.well-known/mcp.json",
            "alternateServer": base + "/api/mcp",
        },
    }


def _free_tool_entries(base: str) -> list:
    """Flatten the 5 free MCP tools into individually-callable catalog rows."""
    rows = []
    manifest = mcp_tools.manifest()
    transport_url = (manifest.get("transport") or {}).get("url") or (base + "/mcp")
    for t in manifest.get("tools") or []:
        name = t.get("name") or ""
        if not name:
            continue
        rows.append({
            "identifier": "urn:air:longyiagent.online:tool:mcp:" + name,
            "displayName": t.get("title") or name,
            "type": "application/mcp-tool+json",
            "description": t.get("description") or "",
            "capabilities": [name],
            "representativeQueries": [],
            "call": {
                "endpoint": transport_url,
                "protocol": "mcp",
                "tool_name": name,
                "inputSchema": t.get("inputSchema") or {},
            },
            "access": "free",
            "price": "0",
            "url": base + "/.well-known/mcp.json",
        })
    return rows


def _paid_resource_entries(base: str) -> list:
    """Flatten the 6 x402 paid resources into individually-callable catalog rows."""
    rows = []
    for sku, spec in payments.SKUS.items():
        price_units = spec.get("price_units", 0)
        unit = spec.get("unit", "per_call")
        rows.append({
            "identifier": "urn:air:longyiagent.online:resource:x402:" + sku,
            "displayName": spec.get("name_en") or sku,
            "displayNameZh": spec.get("name_zh") or "",
            "type": "application/x402-resource+json",
            "description": spec.get("description_en") or "",
            "descriptionZh": spec.get("description_zh") or "",
            "capabilities": [sku],
            "representativeQueries": [],
            "call": {
                "endpoint": base + spec.get("path", ""),
                "method": spec.get("method", "POST"),
                "protocol": "http+x402",
                "payment": "x402 exact scheme, Base network, USDC",
            },
            "access": "paid",
            "price": {
                "amountUnits": price_units,
                "unit": unit,
                # price_units are atomic USDC (1e6 per USDC)
                "amountUsdc": round(price_units / 1_000_000, 6),
                "note": "402 challenge carries exact payTo/amount; see /.well-known/x402",
            },
            "url": base + spec.get("path", ""),
        })
    return rows


def build() -> dict:
    base = config.site_base().rstrip("/")
    card = _load_card()
    free = _free_tool_entries(base)
    paid = _paid_resource_entries(base)
    entries = [_card_entry(base, card)] + free + paid

    flat = []
    for e in free:
        flat.append({
            "skill_id": (e["call"]["tool_name"]),
            "name": e["displayName"],
            "description": e["description"],
            "call": e["call"],
            "access": e["access"],
            "price": e["price"],
            "url": e["url"],
        })
    for e in paid:
        flat.append({
            "skill_id": e["identifier"].rsplit(":", 1)[-1],
            "name": e["displayName"],
            "nameZh": e["displayNameZh"],
            "description": e["description"],
            "call": e["call"],
            "access": e["access"],
            "price": e["price"],
            "url": e["url"],
        })

    return {
        "specVersion": SPEC_VERSION,
        "host": base,
        "name": "Longyi Network Cruiser AI Catalog",
        "description": ("Flat, machine-callable inventory of every capability on this host. "
                        "Each row states how it is directly called (endpoint / protocol / "
                        "tool_name / access / price) so a foreign AI can act without stitching "
                        "multiple manifests."),
        "entries": entries,
        "skills_flat_catalog": flat,
        "counts": {
            "agent_entries": 1,
            "free_tools": len(free),
            "paid_resources": len(paid),
            "total_entries": len(entries),
        },
        "metadata": {
            "protocol": "AI Agent Card discovery catalog (wanyoucx-style flat callable rows)",
            "dataSources": [
                "/.well-known/agent-card.json",
                "/.well-known/mcp.json",
                "/.well-known/x402",
            ],
            "paymentNetwork": config.X402_NETWORK,
            "paymentScheme": "exact",
        },
    }


if __name__ == "__main__":
    print(json.dumps(build(), ensure_ascii=False, indent=2))
