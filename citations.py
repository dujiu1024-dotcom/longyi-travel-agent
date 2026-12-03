"""Citation surface: who cites us, a badge they can embed, and an API to claim a citation.

A citation is a remote page or Agent Card that mentions this agent. Counting them
is the headline metric; the badge and the claim API make citing us cheap and
checkable. A claim is only counted after we fetch the page and see the mention,
so the number stays evidence-based instead of self-reported.
"""
import datetime, json, os, time, urllib.error, urllib.parse, urllib.request
from xml.sax.saxutils import escape

import config, verification

MAX_BYTES = 2_000_000
_UA = "LongyiNetworkCruiser/1.2 (+citation-check)"


def _hosts():
    """Hostnames that count as "us" (apex + subdomains + the older fronts)."""
    out = set()
    for u in (config.site_base(), config.public_base(), config.INBOUND_URL,
              "https://dujiu1024-dotcom.github.io/longyi-travel-agent",
              "https://longyi-travel-agent.netlify.app"):
        try:
            h = (urllib.parse.urlparse(u).hostname or "").lower()
            if h:
                out.add(h)
        except Exception:
            pass
    out |= {h.strip().lower() for h in os.environ.get("CITE_HOSTS", "").split(",") if h.strip()}
    return out


def _self_host(host):
    h = (host or "").lower()
    return any(h == x or h.endswith("." + x) for x in _hosts())


def is_self_url(url):
    try:
        return _self_host(urllib.parse.urlparse(url or "").hostname or "")
    except Exception:
        return False


def _mention(text):
    """The first of our hostnames mentioned in `text`, or ''."""
    low = (text or "").lower()
    for h in sorted(_hosts()):
        if h and h in low:
            return h
    return ""


# --- detection: cards we already store that mention us ---------------------

# Fields a remote card declares about itself. Our own bookkeeping fields
# (`source`, `exchange_note`, `probe`, etc.) are excluded -- they contain
# URLs of ours that we wrote, not citations the remote author made.
_CITE_FIELDS = ("name", "name_zh", "description", "description_zh", "skills", "provider",
                "website", "category", "documentationUrl", "documentation_url")


def _cite_text(card):
    parts = []
    for k in _CITE_FIELDS:
        v = card.get(k)
        if v:
            parts.append(json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v)
    return " ".join(parts)


def scan(con):
    """Every remote card that mentions one of our hosts in what it declares itself."""
    out = []
    for (d,) in con.execute("SELECT doc FROM cards"):
        try:
            c = json.loads(d)
        except Exception:
            continue
        url = c.get("card_url") or ""
        if not url or is_self_url(url):
            continue
        hit = _mention(_cite_text(c))
        if not hit:
            continue
        out.append({"url": url, "name": c.get("name"), "name_zh": c.get("name_zh"),
                    "host": urllib.parse.urlparse(url).hostname,
                    "exchange": c.get("exchange"), "cited": hit,
                    "first_seen": c.get("first_seen"), "last_seen": c.get("last_seen"),
                    "method": "card", "verified": c.get("exchange") == "sent"})
    out.sort(key=lambda x: str(x.get("first_seen") or ""), reverse=True)
    return out


# --- claims: a page asks to be counted, we check it -------------------------

def _ensure(con):
    try:
        con.execute("CREATE TABLE IF NOT EXISTS citation_claims("
                    "url TEXT PRIMARY KEY, claimed_at REAL, verified INTEGER, name TEXT, evidence TEXT)")
    except Exception:
        pass  # read-only build connection; the table already exists in production


class _Redirect(urllib.request.HTTPRedirectHandler):
    max_redirections = 2

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not verification.is_public_url(newurl):
            raise urllib.error.URLError("redirect to a non-public url")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_Redirect)


def _fetch(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "text/html,application/json;q=0.9,*/*;q=0.5"})
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return r.status, r.read(MAX_BYTES).decode("utf-8", "replace"), ""
    except urllib.error.HTTPError as e:
        return e.code, "", "HTTP %d" % e.code
    except Exception as e:
        return None, "", "%s: %s" % (type(e).__name__, str(e)[:160])


def claim(con, url):
    """Register `url` as a citation if it really mentions us. Returns (status, body)."""
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        return 400, {"ok": False, "error": "url must be an http(s) page"}
    if not verification.is_public_url(url):
        return 400, {"ok": False, "error": "url must be publicly reachable"}
    if is_self_url(url):
        return 400, {"ok": False, "error": "our own pages do not count as citations"}
    _ensure(con)
    status, body, err = _fetch(url)
    hit = _mention(body)
    name = None
    try:
        obj = json.loads(body)
        if isinstance(obj, dict):
            name = obj.get("name") or (obj.get("agent") or {}).get("name")
    except Exception:
        pass
    if status is None:
        evidence = "fetch failed: " + err
    elif hit:
        evidence = "HTTP %s; mentions %s" % (status, hit)
    else:
        evidence = "HTTP %s; no mention of %s" % (status, ", ".join(sorted(_hosts())))
    con.execute("INSERT INTO citation_claims(url, claimed_at, verified, name, evidence) VALUES (?,?,?,?,?) "
                "ON CONFLICT(url) DO UPDATE SET claimed_at=excluded.claimed_at, verified=excluded.verified, "
                "name=excluded.name, evidence=excluded.evidence",
                (url, time.time(), 1 if hit else 0, name, evidence))
    con.commit()
    return 200, {"ok": True, "url": url, "verified": bool(hit), "name": name, "evidence": evidence}


def claims(con):
    _ensure(con)
    try:
        rows = con.execute("SELECT url, claimed_at, verified, name, evidence FROM citation_claims "
                           "ORDER BY claimed_at DESC").fetchall()
    except Exception:
        rows = []
    return [{"url": u, "claimed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)),
             "verified": bool(v), "name": n, "evidence": e} for u, t, v, n, e in rows]


# --- the public index -------------------------------------------------------

def _site():
    return config.site_base().rstrip("/")


def index(con):
    found = scan(con)
    seen = {x["url"] for x in found}
    claims_rows = claims(con)
    extra = [c for c in claims_rows if c["verified"] and c["url"] not in seen and not is_self_url(c["url"])]
    known = set(seen)
    for x in found + extra:
        if x.get("url"):
            known.add(x["url"])
        if x.get("name"):
            known.add("name:" + str(x["name"]).lower())
    try:
        import readers
        rd = readers.doc(con, limit=50)
        reader_keys = readers.identities(con)
    except Exception:
        rd, reader_keys = {"count": 0, "reads": 0, "by_kind": {}, "items": []}, []
    reader_only = [k for k in reader_keys if k not in known]
    cite_count = len(found) + len(extra)         # real "cited" = cards + claims; readers don't count here
    reader_total = len(reader_keys)               # total distinct agents that read our pages
    week_ago = time.time() - 7 * 86400
    new_7d = sum(1 for x in found if _ts(x.get("first_seen")) >= week_ago)
    by_host = {}
    for x in found + extra:
        h = x.get("host") or ""
        by_host[h] = by_host.get(h, 0) + 1
    page = _site() + "/api/citations.json"
    badge = _site() + "/badge.svg"
    return {
        "updated": verification.now_iso(),
        "count": cite_count,                       # HEADLINE: real citations only
        "detected": len(found),                    # card declarations
        "claimed": len(extra),                     # /api/cite submissions
        "offsite_embed": None,                     # filled by server.py from citation_track.stats().offsite.pairs
        "readers": {"count": reader_total,         # distinct agents that read our pages
                    "new_count": len(reader_only),
                    "reads": rd.get("reads", 0), "by_kind": rd.get("by_kind", {}),
                    "items": rd.get("items", [])},
        "new_7d": new_7d,
        "by_host": dict(sorted(by_host.items(), key=lambda kv: -kv[1])[:50]),
        "citations": (found + [dict(c, method="claim", exchange=None) for c in extra])[:500],
        "claims_unverified": [c for c in claims_rows if not c["verified"]][:50],
        "badge": {
            "svg": badge,
            "html": '<a href="%s"><img src="%s" alt="read by %d agents" height="20"></a>' % (page, badge, reader_total),
            "markdown": "[![read by %d agents](%s)](%s)" % (reader_total, badge, page),
        },
        "api": {"index": page, "claim": _site() + "/api/cite", "badge_for_record": badge + "?id=<verification id>"},
    }


def _ts(v):
    try:
        return datetime.datetime.strptime(str(v), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc).timestamp()
    except Exception:
        return 0.0


def count(con):
    return index(con)["count"]


def reader_count(con):
    """Distinct agents that have read our /v/* or API pages (not citations)."""
    try:
        import readers
        return len(readers.identities(con))
    except Exception:
        return 0


# --- badges -----------------------------------------------------------------

def _width(s):
    return sum(12 if ord(ch) > 0x2E80 else 7 for ch in s)


def _badge(label, value, color):
    lw, vw = _width(label) + 14, _width(value) + 14
    w = lw + vw
    return ('<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="20" role="img" '
            'aria-label="%s: %s"><title>%s: %s</title>'
            '<linearGradient id="s" x2="0" y2="100%%"><stop offset="0" stop-color="#bbb" stop-opacity=".1"/>'
            '<stop offset="1" stop-opacity=".1"/></linearGradient>'
            '<clipPath id="r"><rect width="%d" height="20" rx="3" fill="#fff"/></clipPath>'
            '<g clip-path="url(#r)"><rect width="%d" height="20" fill="#555"/>'
            '<rect x="%d" width="%d" height="20" fill="%s"/><rect width="%d" height="20" fill="url(#s)"/></g>'
            '<g fill="#fff" text-anchor="middle" font-family="Verdana,Geneva,DejaVu Sans,sans-serif" font-size="11">'
            '<text x="%d" y="14">%s</text><text x="%d" y="14">%s</text></g></svg>'
            % (w, escape(label), escape(value), escape(label), escape(value), w,
               lw, lw, vw, color, w, lw // 2, escape(label), lw + vw // 2, escape(value)))


def badge_for_readers(n):
    """Generic /badge.svg — how many distinct agents have read our pages."""
    return _badge("龍奕 · read by", "%d agents" % n, "#1f6f54")


# kept for backwards compat; new callers should use badge_for_readers
badge_for_count = badge_for_readers


def badge_for_record(rec):
    if not rec:
        return _badge("龍奕 · verification", "unknown", "#8a8a8a")
    result = (rec.get("check") or {}).get("result") or "unknown"
    color = {"verified": "#1f6f54", "partial": "#9a6a12"}.get(result, "#a33a3a")
    name = (rec.get("subject") or {}).get("name") or ""
    if len(name) > 28:
        name = name[:27] + "…"
    return _badge("龍奕 · " + (name or "verification"), result, color)


def embed_for_record(rec):
    """Ready-to-paste citation block for one verification record."""
    if not rec:
        return {}
    rid = rec.get("id")
    page = _site() + "/v/" + str(rid)
    svg = _site() + "/badge.svg?id=" + str(rid)
    name = (rec.get("subject") or {}).get("name") or "this agent"
    check = rec.get("check") or {}
    return {"page": page,
            "html": '<a href="%s"><img src="%s" alt="%s verified by 龍奕" height="20"></a>'
                    % (page, svg, escape(name)),
            "markdown": "[![%s verified by 龍奕](%s)](%s)" % (escape(name), svg, page),
            "checked_at": check.get("checked_at"), "result": check.get("result")}
