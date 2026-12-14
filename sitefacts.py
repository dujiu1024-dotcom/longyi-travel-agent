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
    """Counts and definitions from served /api/stats.json; None if absent."""
    doc = _load(os.path.join(root, STATS))
    if not doc:
        return None
    cards = _int(doc.get("cards"))
    verified = _int((doc.get("by_verify") or {}).get("verified"))
    records = doc.get("verification_records")
    subjects = doc.get("subjects") or {}
    coverage = doc.get("coverage") or {}
    has_record_contract = isinstance(records, dict)
    records = records if has_record_contract else {}
    subject_count = records.get("current_subjects", subjects.get("verification"))
    return {
        "cards": cards,
        "verified": verified,
        # Missing fields mean "unknown", not zero: a pre-4b stats file must not
        # make the page claim there are no subjects or immutable versions.
        "verification_subjects": _int(subject_count) if subject_count is not None else None,
        "verification_records": (_int(records.get("immutable_versions"))
                                 if records.get("immutable_versions") is not None else None),
        "verification_rows": (_int(records.get("latest_rows"))
                              if records.get("latest_rows") is not None else None),
        "coverage": float(coverage.get("ratio", verified / cards if cards else 0.0)) * 100.0,
        "coverage_numerator": _int(coverage.get("verified", verified)),
        "coverage_denominator": _int(coverage.get("cards", cards)),
        "data_as_of": doc.get("data_as_of") or doc.get("updated") or "",
        "definitions": doc.get("definitions") or {},
        "versions": doc.get("versions") or {},
    }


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
    """Fill neutral ``data-*`` placeholders from the served facts."""
    out = page
    for attr, key in (
        ("data-cards", "cards"),
        ("data-verified", "verified"),
        ("data-verification-subjects", "verification_subjects"),
        ("data-verification-records", "verification_records"),
        ("data-coverage-numerator", "coverage_numerator"),
        ("data-coverage-denominator", "coverage_denominator"),
    ):
        if key in values:
            out = _fill(out, attr, _human(values.get(key)))
    if values.get("coverage") is not None:
        out = _fill(out, "data-coverage", "%.1f%%" % float(values["coverage"]))
    if values.get("data_as_of"):
        out = _fill(out, "data-as-of", str(values["data_as_of"]))
    version_text = "v" + str(values["version"]) if values.get("version") else None
    return _fill(out, "data-site-version", version_text)
