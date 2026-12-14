"""Published facts for the public pages: Agent Card version and card counts.

Every page used to write ``v1.2.2``, ``1,632`` or ``597`` by hand, so the footer
drifted three minor versions behind the Agent Card and the headline counts
disagreed with the API.  These helpers read the files that are actually served —
``agent-card.json`` (also ``/.well-known/agent-card.json``) and
``api/stats.json`` — and the static shells keep neutral ``—`` values plus
``data-*`` attributes until the build fills them in.
"""
import json
import os
import re

CARD = "agent-card.json"
WELL_KNOWN = os.path.join(".well-known", "agent-card.json")
STATS = os.path.join("api", "stats.json")


def _load(path):
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _int(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def version(root="."):
    """The published Agent Card version, or "" when no card can be read."""
    for rel in (CARD, WELL_KNOWN):
        doc = _load(os.path.join(root, rel))
        if doc and doc.get("version"):
            return str(doc["version"])
    return ""


def counts(root="."):
    """Counts from the served /api/stats.json, or None when it is not there yet."""
    doc = _load(os.path.join(root, STATS))
    if not doc:
        return None
    cards = _int(doc.get("cards"))
    verified = _int((doc.get("by_verify") or {}).get("verified"))
    return {"cards": cards, "verified": verified,
            "coverage": (100.0 * verified / cards) if cards else 0.0}


def facts(root="."):
    """Version plus counts for one directory tree."""
    out = dict(counts(root) or {})
    out["version"] = version(root)
    return out


def _human(n):
    try:
        return format(int(n), ",")
    except (TypeError, ValueError):
        return None


def _fill(page, attr, text):
    """Replace the text inside ``<tag data-attr>…</tag>``; leave it alone if unknown."""
    if text in (None, ""):
        return page
    return re.sub(r"(?<=%s>)[^<]*(?=<)" % re.escape(attr), lambda _: text, page)


def stamp(page, values):
    """Fill the neutral placeholders from ``values`` (see ``facts``)."""
    out = _fill(page, "data-cards", _human(values.get("cards")))
    out = _fill(out, "data-verified", _human(values.get("verified")))
    version_text = "v" + str(values["version"]) if values.get("version") else None
    return _fill(out, "data-site-version", version_text)
