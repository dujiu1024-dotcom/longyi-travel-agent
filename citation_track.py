"""Embeddable verification badges and the off-site citation counter.

The headline metric is the number of *off-site* pages that really embed one of
our badges, not the number of people who clicked it.  The badge resource is
served by us, so each render is one observation: the request's Referer is the
embedding page.  We only count a citation when that Referer is a real http(s)
page on a different registrable host than the verified card.  Same-host embeds,
embedders on our own site, script user agents and requests without a Referer are
recorded in separate buckets and never enter the headline.

Deduplication: one (day, referring domain, card) row per bucket.  A page that
renders the badge repeatedly on the same day increments `hits` but does not
create another citation.
"""
import datetime
import json
import re
import time
import urllib.parse
from xml.sax.saxutils import escape

import citations
import config
import verification

BUCKETS = ("offsite", "same_domain", "self", "script", "no_referer")

# Explicit script/automation user agents.  A browser that merely contains
# "bot" in an extension name is not caught here; the rule is deliberately
# narrow so a real browser is never silently classified as a script.
_SCRIPT_UA = re.compile(
    r"(?:^|[^a-z])(curl|wget|python-requests|python-urllib|aiohttp|httpx|requests|"
    r"httpie|go-http-client|java/|okhttp|libwww-perl|node-fetch|axios|undici|"
    r"scrapy|headlesschrome|phantomjs|playwright|puppeteer|selenium|"
    r"bot|crawler|spider)(?:[^a-z]|$)", re.I)

_DOMAIN_RX = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$")


# --- small helpers ----------------------------------------------------------

def _now(ts=None):
    return float(ts) if ts is not None else time.time()


def _day(ts):
    """Deduplication day in UTC+8, the site's public clock."""
    return time.strftime("%Y-%m-%d", time.gmtime(_now(ts) + 8 * 3600))


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(_now(ts)))


def normalize_domain(value):
    """Lowercase host without port / trailing dot / a leading `www.`."""
    host = (value or "").strip().lower().rstrip(".")
    if host.startswith("["):
        return ""
    if ":" in host:
        host = host.split(":", 1)[0]
    if host.startswith("www."):
        host = host[4:]
    return host


def valid_domain(value):
    return bool(_DOMAIN_RX.match(normalize_domain(value)))


def _origin(referer):
    """(host, scheme://host) for a real http(s) Referer, else ('', '')."""
    try:
        p = urllib.parse.urlparse((referer or "").strip())
    except Exception:
        return "", ""
    if p.scheme not in ("http", "https") or not p.hostname:
        return "", ""
    host = normalize_domain(p.hostname)
    if not host or not valid_domain(host):
        return "", ""
    return host, "%s://%s" % (p.scheme, host)


def is_script_ua(ua):
    ua = (ua or "").strip()
    if not ua:
        return True  # no UA at all is automation, never a browser render
    return bool(_SCRIPT_UA.search(ua))


def is_self_host(host):
    return citations._self_host(host)


def classify(referer, ua, card_domain, headers=None):
    """Bucket one badge render.  Only `offsite` enters the headline metric."""
    host, _ = _origin(referer)
    if not host:
        return "no_referer"
    if is_script_ua(ua):
        return "script"
    # Modern browsers send Sec-Fetch-Dest on subresource loads.  When it is
    # present and is not an image request, the "embed" was not rendered by an
    # <img> tag, so it cannot be a genuine badge view.
    dest = str((headers or {}).get("Sec-Fetch-Dest") or "").strip().lower()
    if dest and dest not in ("image", "empty"):
        return "script"
    if is_self_host(host):
        return "self"
    if card_domain and host == normalize_domain(card_domain):
        return "same_domain"
    return "offsite"


def _ensure(con):
    try:
        con.execute("CREATE TABLE IF NOT EXISTS citation_hits("
                    "day TEXT NOT NULL, domain TEXT NOT NULL, card_id TEXT NOT NULL, "
                    "bucket TEXT NOT NULL, first_ts REAL NOT NULL, last_ts REAL NOT NULL, "
                    "hits INTEGER NOT NULL DEFAULT 1, referer TEXT, ua TEXT, "
                    "PRIMARY KEY(day, domain, card_id, bucket))")
        con.execute("CREATE INDEX IF NOT EXISTS idx_citation_hits_ts "
                    "ON citation_hits(last_ts DESC)")
    except Exception:
        pass  # read-only build connection; the table already exists in production


# --- recording --------------------------------------------------------------

def record(con, card_id, card_domain, referer, ua, headers=None, ts=None):
    """Record one badge render.  Returns the bucket, or None when unusable."""
    card_id = str(card_id or "").strip()
    if not card_id:
        return None
    host, origin = _origin(referer)
    bucket = classify(referer, ua, card_domain, headers)
    _ensure(con)
    stamp = _now(ts)
    day = _day(stamp)
    domain = host or ""
    con.execute(
        "INSERT INTO citation_hits(day, domain, card_id, bucket, first_ts, last_ts, hits, referer, ua) "
        "VALUES (?,?,?,?,?,?,1,?,?) "
        "ON CONFLICT(day, domain, card_id, bucket) DO UPDATE SET "
        "last_ts=excluded.last_ts, hits=citation_hits.hits+1",
        (day, domain, card_id[:200], bucket, stamp, stamp, origin[:200], (ua or "")[:240]))
    con.commit()
    return bucket


# --- stats ------------------------------------------------------------------

def stats(con, recent=20):
    """Aggregate the counter.  `offsite.pairs` is the headline metric."""
    _ensure(con)
    try:
        rows = con.execute("SELECT day, domain, card_id, bucket, first_ts, last_ts, hits "
                           "FROM citation_hits").fetchall()
    except Exception:
        rows = []
    empty = lambda: {"pairs": set(), "domains": set(), "hits": 0}
    agg = {b: empty() for b in BUCKETS}
    off_hosts = {}
    latest = []
    card_domains = {}
    for day, domain, card_id, bucket, first_ts, last_ts, hits in rows:
        b = bucket if bucket in agg else "script"
        # Apply current self-host policy to historical aggregate rows.  Removing
        # a mistakenly broad host must not leave genuine off-site citations
        # hidden in `self` forever.  Raw hits are preserved and re-bucketed only
        # in this read model, so repeated stats calls cannot double-count them.
        if domain and b in ("self", "offsite", "same_domain"):
            self_now = is_self_host(domain)
            if self_now:
                b = "self"
            elif b == "self":
                if card_id not in card_domains:
                    if str(card_id).startswith("domain:"):
                        card_domains[card_id] = normalize_domain(str(card_id)[7:])
                    else:
                        try:
                            row = con.execute(
                                "SELECT subject_url FROM verifications WHERE id=?",
                                (card_id,)).fetchone()
                            url = row[0] if row else ""
                            card_domains[card_id] = normalize_domain(
                                urllib.parse.urlparse(url or "").hostname or "")
                        except Exception:
                            card_domains[card_id] = ""
                b = ("same_domain" if card_domains[card_id] == domain else "offsite")
        agg[b]["pairs"].add((domain, card_id))
        if domain:
            agg[b]["domains"].add(domain)
        agg[b]["hits"] += int(hits or 0)
        if b == "offsite" and domain:
            h = off_hosts.setdefault(domain, {"domain": domain, "cards": set(),
                                              "hits": 0, "last": 0.0})
            h["cards"].add(card_id)
            h["hits"] += int(hits or 0)
            h["last"] = max(h["last"], float(last_ts or 0))
        latest.append((float(last_ts or 0), day, domain, card_id, b, int(hits or 0)))
    latest.sort(reverse=True)
    buckets = {b: {"pairs": len(agg[b]["pairs"]), "domains": len(agg[b]["domains"]),
                   "hits": agg[b]["hits"]} for b in BUCKETS}
    by_domain = sorted(
        ({"domain": d, "cards": len(v["cards"]), "hits": v["hits"],
          "last": _iso(v["last"])} for d, v in off_hosts.items()),
        key=lambda x: (-x["hits"], x["domain"]))[:100]
    return {
        "updated": verification.now_iso(),
        "metric": {"key": "offsite_embed_citations",
                   "value": buckets["offsite"]["pairs"],
                   "unit": "distinct referring domain + card"},
        "offsite": buckets["offsite"],
        "by_domain": by_domain,
        "buckets": buckets,
        "recent": [{"ts": _iso(t), "day": day, "domain": domain, "card": card_id,
                    "bucket": b, "hits": n} for t, day, domain, card_id, b, n in latest[:recent]],
        "rules": {
            "counted": "Referer is an http(s) page whose host differs from the card's host",
            "same_domain": "embedder and card share a host; shown, not counted",
            "self": "referrer is a longyiagent.online host; shown, not counted",
            "script": "automation user agent or non-image Sec-Fetch-Dest; shown, not counted",
            "no_referer": "empty / unparseable Referer (e.g. referrerpolicy=no-referrer); shown, not counted",
            "dedupe": "one row per UTC+8 day per referring domain per card per bucket",
        },
    }


# --- SVG badge --------------------------------------------------------------

_COLOR = {"verified": "#8ef0b0", "partial": "#ffd166", "failed": "#ff7b72"}


def _tw(text, size=9.5):
    """Rough monospace advance width, enough for a fixed-size SVG."""
    return sum(size * (1.0 if ord(ch) > 0x2E80 else 0.6) for ch in text)


def _svg(label, value, color, title):
    pad, gap = 8.0, 5.0
    w = pad + 7 + gap + _tw(label) + gap + _tw(value) + pad
    w = int(round(w))
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="20" role="img" '
        'aria-label="%s"><title>%s</title>'
        '<rect x="0.5" y="0.5" width="%d" height="19" rx="3" fill="#0a0e11" stroke="#25343c"/>'
        '<circle cx="%0.1f" cy="10" r="3" fill="%s"/>'
        '<text x="%0.1f" y="13.4" font-family="ui-monospace,Menlo,Consolas,monospace" '
        'font-size="9.5" fill="#73868f">%s</text>'
        '<text x="%0.1f" y="13.4" font-family="ui-monospace,Menlo,Consolas,monospace" '
        'font-size="9.5" fill="%s">%s</text></svg>'
        % (w, escape(title), escape(title), w - 1, pad + 1, color,
           pad + 6 + gap, escape(label), pad + 6 + gap + _tw(label) + gap, color, escape(value)))


def _result_color(rec):
    result = ((rec or {}).get("check") or {}).get("result") or ""
    return _COLOR.get(result, "#73868f")


def _result_word(rec):
    result = ((rec or {}).get("check") or {}).get("result") or "unknown"
    return {"verified": "verified", "partial": "partial", "failed": "failed"}.get(result, result)


def badge_for_record(rec, domain=None):
    if not rec:
        return _svg("longyiagent.online", "unknown", "#73868f",
                    "Unknown verification: longyiagent.online")
    name = (rec.get("subject") or {}).get("name") or (domain or "agent")
    rid = rec.get("id") or ""
    return _svg("longyiagent.online", _result_word(rec), _result_color(rec),
                "%s — %s by longyiagent.online" % (name, _result_word(rec)))


def badge_for_domain(records, domain):
    if not records:
        return _svg("longyiagent.online", "unknown", "#73868f",
                    "No verified card for %s" % domain)
    word = "verified" if any((r.get("check") or {}).get("result") == "verified" for r in records) \
        else _result_word(records[0])
    color = "#8ef0b0" if word == "verified" else _COLOR.get(word, "#73868f")
    return _svg("longyiagent.online", word, color,
                "%s — %d card(s) verified by longyiagent.online" % (domain, len(records)))


# --- snippets ---------------------------------------------------------------

def _site():
    return config.site_base().rstrip("/")


def embed_for_record(rec, version_id=None):
    """Ready-to-paste snippet for one record or one immutable version."""
    if not rec:
        return {}
    rid = str(rec.get("id") or "")
    if not rid:
        return {}
    # The subject id is the latest alias.  A permanent version page/badge must
    # keep addressing the version payload instead of silently moving to latest.
    target = str(version_id or rid)
    page = _site() + "/v/" + target
    svg = _site() + "/badge.svg?id=" + target
    meta = _site() + "/api/badge.json?card=" + target
    name = (rec.get("subject") or {}).get("name") or "this agent"
    alt = "Verified by longyiagent.online"
    return {
        "page": page,
        "html": '<a href="%s" rel="noopener" target="_blank"><img src="%s" alt="%s" height="20" '
                'loading="lazy" referrerpolicy="origin"></a>' % (page, svg, alt),
        "markdown": "[![%s](%s)](%s)" % (alt, svg, page),
        "json": meta,
        "badge": svg,
        "referrerpolicy": "origin",
        "result": (rec.get("check") or {}).get("result"),
        "checked_at": (rec.get("check") or {}).get("checked_at"),
        "key_id": (rec.get("signature") or {}).get("key_id"),
        "evidence_sha256": (rec.get("evidence") or {}).get("sha256"),
        "note": "Keep referrerpolicy=origin (or another policy that sends the embedding origin); "
                "it is what proves the off-site embed.",
    }


def embed_for_domain(domain):
    domain = normalize_domain(domain)
    if not valid_domain(domain):
        return {}
    page = _site() + "/cards.html?q=" + urllib.parse.quote(domain)
    svg = _site() + "/badge.svg?domain=" + urllib.parse.quote(domain)
    meta = _site() + "/api/badge.json?domain=" + urllib.parse.quote(domain)
    alt = "Verified by longyiagent.online"
    return {
        "page": page,
        "html": '<a href="%s" rel="noopener" target="_blank"><img src="%s" alt="%s" height="20" '
                'loading="lazy" referrerpolicy="origin"></a>' % (page, svg, alt),
        "markdown": "[![%s](%s)](%s)" % (alt, svg, page),
        "json": meta,
        "badge": svg,
        "referrerpolicy": "origin",
        "domain": domain,
        "note": "Counts once per referring domain per card per day; keep referrerpolicy=origin. "
                "The badge points at all cards on this domain.",
    }


# --- request helpers used by server.py --------------------------------------

def records_for_domain(con, domain):
    """Public verification records whose subject host matches `domain`."""
    want = normalize_domain(domain)
    if not valid_domain(want):
        return []
    out = []
    try:
        rows = con.execute("SELECT record FROM verifications").fetchall()
    except Exception:
        rows = []
    for (doc,) in rows:
        try:
            rec = json.loads(doc)
        except Exception:
            continue
        url = (rec.get("subject") or {}).get("url") or ""
        host = normalize_domain(urllib.parse.urlparse(url).hostname or "")
        if host == want:
            out.append(verification.public_record(rec))
    out.sort(key=lambda r: str((r.get("check") or {}).get("checked_at") or ""), reverse=True)
    return out


def card_domain(rec):
    url = ((rec or {}).get("subject") or {}).get("url") or ""
    return normalize_domain(urllib.parse.urlparse(url).hostname or "")


def badge_request(con, query, headers, ts=None):
    """Serve /badge.svg: pick the badge, count the render, return (svg, cache)."""
    params = urllib.parse.parse_qs(query or "")
    rid = (params.get("id") or params.get("card") or [""])[0].strip()
    domain = (params.get("domain") or [""])[0].strip()
    ua = headers.get("User-Agent") or "" if headers else ""
    referer = headers.get("Referer") or "" if headers else ""
    if rid:
        # Free surface: the badge must describe the same delayed snapshot the
        # page and the JSON publish, or the badge leaks the fresh status.
        rec = verification.published(con, rid)[0]
        if not rec:
            return badge_for_record(None), "no-store"
        try:
            # Keep per-version embed observations distinct from the latest alias.
            record(con, rid, card_domain(rec), referer, ua, headers, ts=ts)
        except Exception:
            pass
        return badge_for_record(rec), "public, max-age=300"
    if domain:
        domain = normalize_domain(domain)
        if not valid_domain(domain):
            return badge_for_domain([], domain), "no-store"
        recs = records_for_domain(con, domain)
        try:
            record(con, "domain:" + domain, domain, referer, ua, headers, ts=ts)
        except Exception:
            pass
        return badge_for_domain(recs, domain), "public, max-age=300"
    return citations.badge_for_readers(citations.reader_count(con)), "public, max-age=600"


def summary_doc(con, card=None, domain=None):
    """Machine-readable verification summary for /api/badge.json."""
    if card:
        rec = verification.published(con, str(card))[0]
        if not rec:
            return {"ok": False, "error": "verification not found", "card": card}
        rec = verification.public_record(rec)
        version_id = None
        try:
            row = con.execute("SELECT 1 FROM verifications WHERE id=?", (str(card),)).fetchone()
            if not row:
                import credential_versions
                meta = credential_versions.version_meta(con, str(card))
                version_id = (meta or {}).get("version_id")
        except Exception:
            pass
        check = rec.get("check") or {}
        sig = rec.get("signature") or {}
        out = {
            "ok": True,
            "type": "card",
            "id": rec.get("id"),
            "name": (rec.get("subject") or {}).get("name"),
            "url": (rec.get("subject") or {}).get("url"),
            "domain": card_domain(rec),
            "verified": check.get("result") == "verified",
            "status": check.get("status"),
            "result": check.get("result"),
            "level": check.get("level"),
            "checked_at": check.get("checked_at"),
            "next_check_at": rec.get("next_check_at"),
            "key_id": sig.get("key_id"),
            "signature_alg": sig.get("alg"),
            "evidence_sha256": (rec.get("evidence") or {}).get("sha256"),
            "page": (rec.get("evidence") or {}).get("page"),
            "embed": embed_for_record(rec, version_id=version_id),
        }
        return out
    if domain:
        dom = normalize_domain(domain)
        recs = records_for_domain(con, dom)
        results = [(r.get("check") or {}).get("result") for r in recs]
        latest = (recs[0].get("check") or {}) if recs else {}
        top = "verified" if "verified" in results else (results[0] if results else "unknown")
        return {
            "ok": bool(recs),
            "type": "domain",
            "domain": dom,
            "verified": top == "verified",
            "result": top,
            "cards": len(recs),
            "verified_cards": sum(1 for r in results if r == "verified"),
            "checked_at": latest.get("checked_at"),
            "page": _site() + "/cards.html?q=" + urllib.parse.quote(dom),
            "embed": embed_for_domain(dom),
            "records": [{"id": r.get("id"), "name": (r.get("subject") or {}).get("name"),
                         "result": (r.get("check") or {}).get("result"),
                         "checked_at": (r.get("check") or {}).get("checked_at"),
                         "key_id": (r.get("signature") or {}).get("key_id"),
                         "evidence_sha256": (r.get("evidence") or {}).get("sha256"),
                         "page": (r.get("evidence") or {}).get("page")}
                        for r in recs[:100]],
        }
    # No card/domain: serve a site-wide verification overview (HTTP 200) instead of a
    # bare 404, so directory probes that hit /api/badge.json without params still get a
    # valid machine-readable summary. Hint tells callers how to scope to one record.
    recs = verification.list_records(con)
    results = [(r.get("check") or {}).get("result") for r in recs]
    results = [r for r in results if r]
    latest = (recs[0].get("check") or {}) if recs else {}
    site = _site()
    return {
        "ok": True,
        "type": "site",
        "site": site,
        "verifications": len(results),
        "verified": sum(1 for r in results if r == "verified"),
        "partial": sum(1 for r in results if r == "partial"),
        "failed": sum(1 for r in results if r in ("failed", "unreachable")),
        "last_checked_at": latest.get("checked_at"),
        "page": site + "/cards.html",
        "badge": site + "/badge.svg",
        "hint": "pass ?card=<verification id> or ?domain=<host> for a single record",
    }

