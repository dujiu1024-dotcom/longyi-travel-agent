"""Who reads us: identify the external agent behind a read, not just its UA.

Identity comes from an explicit claim: an AgentCard URL in an A2A message or a
`X-Agent-Card` header / `?agent=` parameter. Claims are checked against cards we
already hold; otherwise the card is fetched once and cached. If the card carries
an Ed25519 JWS signature we verify it. Anonymous reads are never guessed into an
identity and are not counted.

The `reads` table keeps one row per identifiable read. `doc()` is the view used
by /api/reads.json and the stats page; `identities()` feeds the citation count.
"""
import base64
import hashlib
import json
import os
import threading
import time
import urllib.parse

import config
import netguard
import polite

_CACHE = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 3600
_FAIL_TTL = 600
_MAX_BYTES = 256_000
_UA = "LongyiNetworkCruiser/1.2 (+reader-identity)"

_CARD_HEADERS = ("X-Agent-Card", "A2A-Agent-Card", "X-Agent-Url", "Agent-Card", "X-Agent-URL")
_NAME_HEADERS = ("X-Agent-Name", "X-Agent", "X-Provider")
_CARD_QUERY = ("agent_card", "agent", "card", "from_agent")
_NAME_QUERY = ("agent_name", "name")


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _self_hosts():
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


def _self_url(url):
    try:
        h = (urllib.parse.urlparse(url or "").hostname or "").lower()
    except Exception:
        return True
    return any(h == x or h.endswith("." + x) for x in _self_hosts())


def _clean_url(u):
    u = str(u or "").strip()
    if not u.startswith(("http://", "https://")):
        return ""
    return u.split("#")[0][:500]


def _header(headers, name):
    try:
        return (headers.get(name) or "").strip()
    except Exception:
        return ""


def _query(query, keys):
    try:
        q = query if isinstance(query, dict) else urllib.parse.parse_qs(query or "")
        for k in keys:
            v = (q.get(k) or [""])
            v = v[0] if isinstance(v, list) else v
            if v:
                return str(v).strip()
    except Exception:
        pass
    return ""


def claimed(headers=None, query="", payload=None):
    """Extract an explicit identity claim from headers, query or an A2A payload."""
    url = name = provider = ""
    for h in _CARD_HEADERS:
        v = _clean_url(_header(headers, h))
        if v:
            url = v
            break
    if not url:
        url = _clean_url(_query(query, _CARD_QUERY))
    if not name:
        for h in _NAME_HEADERS:
            v = _header(headers, h)
            if v:
                name = v[:160]
                break
    if not name:
        name = _query(query, _NAME_QUERY)[:160]
    try:
        ref = _header(headers, "Referer")
        if not url and ref:
            p = urllib.parse.urlparse(ref)
            if p.path.endswith(("agent-card.json", ".well-known/agent.json")):
                url = _clean_url(ref.split("?")[0])
    except Exception:
        pass
    if payload:
        try:
            msg = ((payload.get("params") or {}).get("message") or {})
            meta = msg.get("metadata") or (payload.get("params") or {}).get("metadata") or {}
            v = meta.get("agentCard") or meta.get("agent_card") or meta.get("agentCardUrl") or ""
            if isinstance(v, dict):
                v = v.get("url") or v.get("card_url") or ""
            if v and not url:
                url = _clean_url(v)
            agent = meta.get("agent") if isinstance(meta.get("agent"), dict) else {}
            name = name or str(agent.get("name") or meta.get("agentName") or "")[:160]
            provider = provider or str(agent.get("provider") or meta.get("provider") or "")[:160]
        except Exception:
            pass
    if url and _self_url(url):
        url = ""  # our own card is never a foreign identity
    if not url and not name:
        return None
    return {"url": url, "name": name, "provider": provider}


def _b64d(s):
    s = str(s or "")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _b64e(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _verify_card_signature(card):
    """Best-effort Ed25519 JWS verification of an Agent Card."""
    sigs = card.get("signatures") if isinstance(card, dict) else None
    if not sigs:
        return False, "no signature"
    if isinstance(sigs, dict):
        sigs = [sigs]
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except Exception:
        return False, "signature present; verifier unavailable"
    payload = json.dumps({k: v for k, v in card.items() if k != "signatures"},
                         ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    last = "signature present; unsupported"
    for sig in sigs if isinstance(sigs, list) else []:
        try:
            protected = sig.get("protected") or ""
            signature = sig.get("signature") or ""
            hdr = json.loads(_b64d(protected))
            alg = str(hdr.get("alg") or "")
            jwk = hdr.get("jwk") or {}
            if alg.lower() not in ("eddsa", "ed25519") or jwk.get("crv") != "Ed25519" or not jwk.get("x"):
                last = "signature present; alg %s unsupported" % (alg or "unknown")
                continue
            pub = Ed25519PublicKey.from_public_bytes(_b64d(jwk["x"]))
            signed = (protected + "." + _b64e(payload)).encode("ascii")
            pub.verify(_b64d(signature), signed)
            return True, "Ed25519 JWS verified"
        except Exception as e:
            last = "signature invalid: %s" % type(e).__name__
    return False, last


def _fetch_card(url):
    """Fetch an identity card with the same SSRF guard as discovery fetches.

    polite.fetch validates every redirect hop, pins DNS for the actual socket
    connection and bounds the decoded response. robots is disabled because this
    is a one-off identity fetch triggered by an inbound agent, not crawling.
    """
    try:
        body = polite.fetch(
            url, timeout=5, max_bytes=_MAX_BYTES, robots=False,
            accept="application/json, application/agent+json;q=0.9",
            headers={"User-Agent": _UA})
        if body is None:
            outcome = polite.last_outcome(url)
            if outcome and outcome[0] == "http":
                return None, "HTTP %s" % outcome[1]
            return None, "card fetch blocked or failed: %s" % (outcome[0] if outcome else "unknown")
        obj = json.loads(body)
        return obj if isinstance(obj, dict) else None, ""
    except Exception as e:
        return None, "%s: %s" % (type(e).__name__, str(e)[:120])


def _cached(url):
    with _CACHE_LOCK:
        hit = _CACHE.get(url)
        if hit and hit[0] > time.time():
            return hit[1]
    return None


def _cache(url, value, ttl):
    with _CACHE_LOCK:
        if len(_CACHE) > 2000:
            _CACHE.clear()
        _CACHE[url] = (time.time() + ttl, value)


def resolve(con, ident):
    """Check a claimed identity. Returns the stored shape, or None for anonymous."""
    if not ident:
        return None
    url = _clean_url(ident.get("url"))
    name = str(ident.get("name") or "").strip()[:160]
    provider = str(ident.get("provider") or "").strip()[:160]
    if url and _self_url(url):
        return None
    if not url:
        return {"url": "", "name": name, "provider": provider, "verified": 0,
                "method": "claimed-name", "evidence": "self-reported name, no card URL"} if name else None
    cached = _cached(url)
    if cached is not None:
        return cached
    card = None
    try:
        row = con.execute("SELECT doc FROM cards WHERE card_url=?", (url,)).fetchone()
        if not row:
            row = con.execute("SELECT c.doc FROM aliases a JOIN cards c ON c.identity=a.identity "
                              "WHERE a.url=?", (url,)).fetchone()
        if row:
            card = json.loads(row[0])
    except Exception:
        card = None
    if card:
        method = "known-card"
        verified = 1 if card.get("exchange") == "sent" else 0
        evidence = "card is in our directory" + ("; A2A handshake succeeded" if verified else "")
        out = {"url": url, "name": str(card.get("name") or name)[:160],
               "provider": str(card.get("provider") or provider)[:160],
               "verified": verified, "method": method, "evidence": evidence}
        _cache(url, out, _CACHE_TTL)
        return out
    if not netguard.is_public_url(url):
        out = {"url": url, "name": name, "provider": provider, "verified": 0,
               "method": "claimed", "evidence": "claimed card URL is not publicly reachable"}
        _cache(url, out, _FAIL_TTL)
        return out
    obj, err = _fetch_card(url)
    if not obj:
        out = {"url": url, "name": name, "provider": provider, "verified": 0,
               "method": "card-fetch", "evidence": "card fetch failed: " + (err or "unknown")}
        _cache(url, out, _FAIL_TTL)
        return out
    sig_ok, sig_note = _verify_card_signature(obj)
    out = {"url": url, "name": str(obj.get("name") or name)[:160],
           "provider": str(obj.get("provider") or provider)[:160],
           "verified": 1 if sig_ok else 0, "method": "card-fetch", "evidence": sig_note}
    _cache(url, out, _CACHE_TTL if sig_ok else _FAIL_TTL)
    return out


def record(con, path, kind, subject, ident, ua="", ip=""):
    """Store one identifiable read. Never raises."""
    try:
        if not ident or not (ident.get("url") or ident.get("name")):
            return False
        cur = con.execute(
            "INSERT OR IGNORE INTO reads(t,path,kind,subject,agent_url,agent_name,provider,verified,"
            "method,evidence,ua,ip_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (_now(), (path or "")[:300], (kind or "other")[:40], (subject or "")[:200],
             ident.get("url") or "", ident.get("name") or "", ident.get("provider") or "",
             1 if ident.get("verified") else 0, ident.get("method") or "",
             (ident.get("evidence") or "")[:300], (ua or "")[:300],
             hashlib.sha256((ip or "").encode()).hexdigest()[:12]))
        con.commit()
        return bool(cur.rowcount)
    except Exception:
        return False


def observe(path, kind, subject, headers, query, ua="", ip=""):
    """HTTP entry point: identify and record a machine read. Never raises."""
    ident = claimed(headers, query)
    if not ident:
        return False
    con = None
    try:
        import db
        con = db.connect()
        who = resolve(con, ident)
        return record(con, path, kind, subject, who, ua, ip)
    except Exception:
        return False
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def _ensure(con):
    try:
        con.execute("CREATE TABLE IF NOT EXISTS reads ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, t TEXT NOT NULL, path TEXT NOT NULL, "
                    "kind TEXT, subject TEXT, agent_url TEXT, agent_name TEXT, provider TEXT, "
                    "verified INTEGER DEFAULT 0, method TEXT, evidence TEXT, ua TEXT, ip_hash TEXT, "
                    "UNIQUE(t, path, agent_url, subject))")
    except Exception:
        pass  # read-only build connection; the table already exists in production


def identities(con):
    _ensure(con)
    try:
        return [r[0] for r in con.execute(
            "SELECT DISTINCT COALESCE(NULLIF(agent_url,''), 'name:' || lower(agent_name)) FROM reads "
            "WHERE COALESCE(agent_url,'')<>'' OR COALESCE(agent_name,'')<>''") if r[0]]
    except Exception:
        return []


def doc(con, limit=100):
    _ensure(con)
    try:
        rows = con.execute("SELECT t,path,kind,subject,agent_url,agent_name,provider,verified,method,evidence "
                           "FROM reads ORDER BY t DESC LIMIT ?", (max(0, int(limit)),)).fetchall()
        total = con.execute("SELECT COUNT(*) FROM reads").fetchone()[0]
        count = con.execute("SELECT COUNT(*) FROM (SELECT DISTINCT "
                            "COALESCE(NULLIF(agent_url,''), 'name:' || lower(agent_name)) FROM reads "
                            "WHERE COALESCE(agent_url,'')<>'' OR COALESCE(agent_name,'')<>'')").fetchone()[0]
        by_kind = dict(con.execute("SELECT kind, COUNT(*) FROM reads GROUP BY kind").fetchall())
    except Exception:
        rows, total, count, by_kind = [], 0, 0, {}
    items = [{"t": t, "path": p, "kind": k, "subject": s,
              "agent": {"url": u, "name": n, "provider": pr, "verified": bool(v),
                        "method": m, "evidence": e}}
             for t, p, k, s, u, n, pr, v, m, e in rows]
    return {"updated": _now(), "count": count, "reads": total, "by_kind": by_kind, "items": items}
