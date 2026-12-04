"""Self-directed exploration: the agent finds new places on its own.

Every page, card, reply or visit it reads is mined for links. A link that looks like an
Agent Card is queued for probing; any other link's host gets its well-known card paths
queued, and its page is crawled (up to MAX_DEPTH hops) for more links. A page that keeps
yielding new card links is remembered as a "directory" and re-read every day.
Registries are only seeds; after that the frontier grows by itself.
All state lives in the agent's own database (tables frontier, pages)."""
import json, os, re, sqlite3, threading, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

import polite

UA = {"User-Agent": "LongyiNetworkCruiser/1.2 (+https://longyiagent.online/api.html)"}
MAX_DEPTH = 3
SCHEMA = """
CREATE TABLE IF NOT EXISTS frontier (url TEXT PRIMARY KEY, kind TEXT, source TEXT, depth INTEGER,
                                     added_at REAL, tried_at REAL, ok INTEGER);
CREATE TABLE IF NOT EXISTS strategy (name TEXT PRIMARY KEY, tried INTEGER DEFAULT 0, hits INTEGER DEFAULT 0, last_run REAL);
CREATE TABLE IF NOT EXISTS pages    (url TEXT PRIMARY KEY, depth INTEGER, fetched_at REAL, yielded INTEGER DEFAULT 0,
                                     directory INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS host_probe (
    host TEXT PRIMARY KEY, domain TEXT, state TEXT, reason TEXT, http_status INTEGER,
    first_seen REAL, last_probe REAL, retry_at REAL, sources TEXT, card_url TEXT,
    activated_by TEXT, activated_at REAL, activation_reason TEXT);
CREATE INDEX IF NOT EXISTS idx_host_probe_domain ON host_probe(domain);
"""

# Card paths that mean "the usual well-known card". They all collapse to one
# probe per host; paths like /api/a2a/<handle> or /v1/agents/<id>/agent-card.json
# are distinct agents on multi-tenant hosts and must keep their own URL.
WELL_KNOWN_CARD_PATHS = ("/.well-known/agent-card.json", "/.well-known/agent.json", "/agent-card.json")
HOST_PENDING_TTL = float(os.environ.get("HOST_PENDING_TTL", "86400"))       # queued, not yet probed
NEG_NO_CARD_TTL = float(os.environ.get("NEG_NO_CARD_TTL", "15552000"))     # 404 / 200-but-not-a-card: 180d
NEG_TRANSIENT_TTL = float(os.environ.get("NEG_TRANSIENT_TTL", "604800"))   # timeout / 5xx / reset: 7d
KNOWN_HOST_TTL = float(os.environ.get("KNOWN_HOST_TTL", "300"))            # cards-table cache
# Retention for unbounded tables (agent.db grew 57->90MB in 2 days because the
# negative host-probe cache, the event log and probe history were never trimmed).
# Dropping a host_probe row is safe: mark() treats a miss as a brand-new host and
# re-probes it, which is exactly the "expired" semantic. Positive verdicts
# (valid/known) and robots-obeyed/blocked hosts are kept so we never re-probe a
# card we already trust or re-crawl a host robots forbids.
HOST_NEG_RETENTION_DAYS = float(os.environ.get("HOST_NEG_RETENTION_DAYS", "14"))
EVENTS_RETENTION_DAYS = float(os.environ.get("EVENTS_RETENTION_DAYS", "30"))
PROBE_HISTORY_RETENTION_DAYS = float(os.environ.get("PROBE_HISTORY_RETENTION_DAYS", "14"))
URL_RE = re.compile(r"https://[A-Za-z0-9._~%-]+(?:\.[A-Za-z]{2,})(?::\d+)?(?:/[^\s\"'<>()\[\]{}`\\|^]*)?")
CARD_RE = re.compile(r"/\.well-known/(agent-card|agent)\.json$|/agent-card\.json$|/api/a2a/[A-Za-z0-9_-]+$", re.I)
SKIP_HOST = re.compile(r"(^|\.)(google|googleapis|gstatic|facebook|twitter|x|linkedin|youtube|instagram|tiktok|w3\.org|schema\.org|"
                       r"apple|microsoft|cloudflare|jsdelivr|unpkg|fonts|wikipedia|amazon|amazonaws|doubleclick|gravatar|"
                       r"shields\.io|npmjs|pypi|medium|reddit|discord|t\.me|telegram|example|localhost|githubassets|githubusercontent|github\.com)\.",
                       re.I)
TEXT_TYPES = ("text/", "application/json", "application/ld+json", "application/xml", "application/yaml")
AGENTY = re.compile(r"agent|a2a|mcp|registry|director|llms|well-known|\.md$|\.json$|/api", re.I)

# The method: each way of finding agents is a strategy. Every candidate remembers which strategy
# produced it; every probe credits that strategy with a try and, if it was a real card, a hit.
# Each lap's probe budget is shared out by hit rate (with a floor so no strategy starves),
# so the agent spends its time on whatever has actually been finding agents lately.
STRATEGIES = {
  "registry":  "read public agent registries (only seeds)",
  "link":      "follow every URL found inside agent cards it has read",
  "crawl":     "read web pages, llms.txt and agents.md files and follow their links",
  "peer":      "ask every agent it greets which other agents it knows",
  "visitor":   "follow links visiting agents leave at its front door",
  "subdomain": "for every host with an agent, try sibling hosts a2a./agent./agents./api.",
  "ct-log":    "watch public TLS certificate logs for new a2a./agent. hostnames",
  "github":    "search public GitHub repos for agent-card.json files",
  "search":    "query public web-search APIs for pages that mention agent cards",
  "awesome":   "read public awesome-lists and tool directories",
  "sitemap":   "read robots.txt, sitemap.xml, llms.txt and agents.md on known hosts",
  "common-crawl": "look up known domains in Common Crawl's public index",
  "startup":   "cards surfaced by startup research",
  "handed-over": "cards left at the front door by visiting agents",
  "a2aregistry": "diff the A2A registry API and re-probe changed wellKnownURI cards",
  "agentpeering": "read the AgentPeering sitemap and parse new agent pages",
  "a2a-directory": "read the sing1ee/a2a-directory README card links",
  "aithos": "diff the aithos registry cursor pages",
  "clawdchat": "read ClawdChat sitemap-agents-*.xml and each profile's agent_card_url",
  "thecolony": "read The Colony directory profiles and probe their external websites",
  "duami": "query the Duami A2A search index by capability",
  "mcp-catalog": "probe domains found in the official MCP registry",
  "nothumansearch": "probe MCP-flavoured domains from nothumansearch.ai",
  "manual": "operator-forced re-probe of one host",
}
def init(con):
    con.executescript(SCHEMA)
    cols = [r[1] for r in con.execute("PRAGMA table_info(frontier)")]
    if "strategy" not in cols: con.execute("ALTER TABLE frontier ADD COLUMN strategy TEXT")
    hcols = {r[1] for r in con.execute("PRAGMA table_info(host_probe)")}
    for col, decl in (("activated_by", "TEXT"), ("activated_at", "REAL"), ("activation_reason", "TEXT")):
        if col not in hcols:
            con.execute(f"ALTER TABLE host_probe ADD COLUMN {col} {decl}")
    for k in STRATEGIES: con.execute("INSERT OR IGNORE INTO strategy(name) VALUES (?)", (k,))

def _host(u):
    try: return (urllib.parse.urlparse(u).hostname or "").lower()
    except Exception: return ""

def _clean(u):
    u = u.rstrip(".,;:!?*_'\"")
    p = urllib.parse.urlparse(u)
    if not p.hostname or SKIP_HOST.search(p.hostname + ".") or re.match(r"^\d+\.\d+\.\d+\.\d+$", p.hostname): return None
    return urllib.parse.urlunparse(("https", p.netloc.lower(), p.path or "/", "", p.query, ""))

def normalize_host(value):
    """Lower-case, IDNA, www- and default-port-free host key."""
    try:
        raw = str(value or "").strip()
        if raw and "://" not in raw:
            raw = "https://" + raw
        p = urllib.parse.urlsplit(raw)
        h = (p.hostname or "").lower().rstrip(".")
    except Exception:
        return ""
    if not h:
        return ""
    if h.startswith("www."):
        h = h[4:]
    try:
        h = h.encode("idna").decode("ascii")
    except Exception:
        pass
    if not re.match(r"^[a-z0-9.-]+\.[a-z0-9-]+$", h):
        return ""
    if re.match(r"^\d+\.\d+\.\d+\.\d+$", h) or SKIP_HOST.search(h + "."):
        return ""
    return h


CARD_FILE_HOSTS = {"raw.githubusercontent.com"}


def _raw_host(url):
    try:
        return (urllib.parse.urlsplit(str(url or "")).hostname or "").lower()
    except Exception:
        return ""


def canonical_card_url(url):
    """Collapse agent-card.json / agent.json / agent-card.json to one well-known URL."""
    try:
        p = urllib.parse.urlsplit(str(url or ""))
    except Exception:
        return url
    if _raw_host(url) in CARD_FILE_HOSTS:
        return urllib.parse.urlunsplit(("https", p.netloc.lower(), p.path or "/", p.query, ""))
    host = normalize_host(url)
    if not host:
        return url
    path = p.path or "/"
    if path in WELL_KNOWN_CARD_PATHS:
        path = "/.well-known/agent-card.json"
    return urllib.parse.urlunsplit(("https", host, path, p.query, ""))


TRACKING_PARAMS = {"fbclid", "gclid", "msclkid", "mc_cid", "mc_eid"}


def _tenant_query(q):
    """The part of a query string that identifies a tenant; tracking noise ignored."""
    if not q:
        return ""
    pairs = []
    for k, v in urllib.parse.parse_qsl(q, keep_blank_values=True):
        kl = k.lower()
        if kl.startswith("utm_") or kl in TRACKING_PARAMS:
            continue
        pairs.append((k, v))
    if not pairs:
        return ""
    pairs.sort()
    return urllib.parse.urlencode(pairs)


def card_key(url):
    """Ledger key: host for the plain well-known path, host|path for path tenants,
    host|path?query (or host?query) when the tenant lives in the query string.

    A host can legitimately publish thousands of distinct agents on distinct
    paths (or query-scoped cards); only the bare well-known path folds to one
    probe per host.
    """
    try:
        p = urllib.parse.urlsplit(str(url or ""))
    except Exception:
        return ""
    if _raw_host(url) in CARD_FILE_HOSTS:
        return "url:" + canonical_card_url(url)
    host = normalize_host(url)
    if not host:
        return ""
    path = p.path or "/"
    if path in WELL_KNOWN_CARD_PATHS:
        key = host
    else:
        key = host + "|" + path.rstrip("/")
    query = _tenant_query(p.query)
    return key + ("?" + query if query else "")


def _source_list(raw):
    try:
        v = json.loads(raw or "[]")
        return v if isinstance(v, list) else []
    except (TypeError, ValueError):
        return []


def _record_host(con, key, domain, state, reason, status=None, retry_at=None,
                 source=None, card_url=None, now=None):
    now = time.time() if now is None else now
    row = con.execute("SELECT sources FROM host_probe WHERE host=?", (key,)).fetchone()
    sources = _source_list(row[0] if row else None)
    if source and str(source)[:120] not in sources:
        sources.append(str(source)[:120])
    con.execute(
        "INSERT INTO host_probe(host, domain, state, reason, http_status, first_seen, last_probe, "
        "retry_at, sources, card_url) VALUES (?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(host) DO UPDATE SET domain=excluded.domain, state=excluded.state, "
        "reason=excluded.reason, http_status=excluded.http_status, last_probe=excluded.last_probe, "
        "retry_at=excluded.retry_at, sources=excluded.sources, card_url=excluded.card_url",
        (key, domain, state, reason, status, now, now, retry_at,
         json.dumps(sources, ensure_ascii=False), card_url or ""))


def host_gate(con, key, domain, source, now=None, refresh=False):
    """Return ('new'|'retry'|'skip', state) for a normalized card key.

    refresh=True is only passed by a directory adapter when that entry is new
    or its updated_at/lastmod changed. It may shorten a negative-cache TTL, but
    never bypasses robots or a valid/known card.
    """
    now = time.time() if now is None else now
    row = con.execute("SELECT state, retry_at, sources FROM host_probe WHERE host=?", (key,)).fetchone()
    if not row:
        return "new", None
    state, retry_at, raw_sources = row
    if source:
        sources = _source_list(raw_sources)
        if str(source)[:120] not in sources:
            sources.append(str(source)[:120])
            con.execute("UPDATE host_probe SET sources=? WHERE host=?",
                        (json.dumps(sources, ensure_ascii=False), key))
    if state in ("valid", "known", "robots", "blocked"):
        return "skip", state
    if retry_at is not None and retry_at > now and not refresh:
        return "skip", state
    return "retry", state


_known_cache = {"con": None, "count": -1, "at": 0.0, "hosts": set()}
_known_lock = threading.Lock()


def known_card_hosts(con):
    """Normalized hosts that already have a stored card (cached briefly)."""
    now = time.time()
    with _known_lock:
        try:
            count = con.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
        except sqlite3.Error:
            return set()
        if (_known_cache["con"] is con and _known_cache["count"] == count
                and now - _known_cache["at"] < KNOWN_HOST_TTL):
            return _known_cache["hosts"]
        hosts = set()
        try:
            rows = con.execute("SELECT doc FROM cards").fetchall()
        except sqlite3.Error:
            rows = []
        for (doc,) in rows:
            try:
                c = json.loads(doc)
            except (TypeError, ValueError):
                continue
            if not isinstance(c, dict):
                continue
            vals = [c.get("card_url"), c.get("endpoint"), c.get("website"), c.get("url")]
            prov = c.get("provider") or {}
            if isinstance(prov, dict):
                vals.append(prov.get("url"))
            for u in vals:
                h = normalize_host(u)
                if h:
                    hosts.add(h)
        _known_cache.update({"con": con, "count": count, "at": now, "hosts": hosts})
        return hosts


def record_host_outcome(con, url, ok, now=None):
    """Write one probe result into host_probe; called by mark() for every probe."""
    key = card_key(url)
    if not key:
        return
    now = time.time() if now is None else now
    outcome = polite.last_outcome(url) if hasattr(polite, "last_outcome") else None
    kind, status = (outcome[0], outcome[1]) if outcome else ("unknown", None)
    if ok:
        state, reason, retry_at = "valid", "card", None
    elif kind in ("robots", "blocked"):
        state, reason, retry_at = kind, kind, None
    elif kind == "http" and status in (404, 410):
        state, reason, retry_at = "no_card", "http_%s" % status, now + NEG_NO_CARD_TTL
    elif kind == "http" and status in (401, 403, 429):
        state, reason, retry_at = "transient", "http_%s" % status, now + NEG_TRANSIENT_TTL
    elif kind == "http" and status and 500 <= status < 600:
        state, reason, retry_at = "transient", "http_%s" % status, now + NEG_TRANSIENT_TTL
    elif kind in ("timeout", "error", "decode", "redirect"):
        state, reason, retry_at = "transient", kind, now + NEG_TRANSIENT_TTL
    elif kind in ("ok", "content_type"):
        state, reason, retry_at = "no_card", "not_a_card", now + NEG_NO_CARD_TTL
    else:
        state, reason, retry_at = "transient", kind, now + NEG_TRANSIENT_TTL
    _record_host(con, key, normalize_host(url), state, reason, status, retry_at, None, url, now)


def activate_host(con, host, by, reason, now=None):
    """Manual override: make one normalized host eligible for exactly one new probe."""
    host = normalize_host(host)
    if not host:
        return {"error": "invalid host"}
    now = time.time() if now is None else now
    row = con.execute("SELECT state FROM host_probe WHERE host=?", (host,)).fetchone()
    if row and row[0] in ("robots", "blocked"):
        return {"error": "robots_disallowed" if row[0] == "robots" else "blocked_host", "host": host}
    url = "https://" + host + "/.well-known/agent-card.json"
    for legacy in (url, "https://" + host + "/.well-known/agent.json", "https://" + host + "/agent-card.json"):
        try:
            con.execute("DELETE FROM probed WHERE url=?", (legacy,))
        except sqlite3.Error:
            pass
    con.execute("INSERT OR IGNORE INTO frontier(url, kind, source, depth, added_at, strategy) "
                "VALUES (?,?,?,?,?,?)", (url, "card", "manual:" + str(by)[:60], 0, now, "manual"))
    con.execute("UPDATE frontier SET tried_at=NULL, ok=NULL WHERE url=?", (url,))
    _record_host(con, host, host, "pending", "manual_activation", None,
                 now + HOST_PENDING_TTL, None, url, now)
    con.execute("UPDATE host_probe SET activated_by=?, activated_at=?, activation_reason=? WHERE host=?",
                (str(by)[:120], now, str(reason)[:500], host))
    return {"host": host, "url": url, "queued": True, "by": by, "at": now, "reason": reason}


def add(con, url, kind, source, depth, strategy="link", refresh=False):
    """Queue one URL. Returns 1 when it became (or was re-activated as) a new probe."""
    if kind == "card":
        url = canonical_card_url(url)
        key = card_key(url)
        if not key:
            return 0
        domain = normalize_host(url)
        action, state = host_gate(con, key, domain, source, refresh=refresh)
        if action == "skip":
            return 0
        if key == domain and domain in known_card_hosts(con):
            _record_host(con, key, domain, "known", "already in directory", None, None, source, url)
            return 0
        if action == "retry":
            con.execute("INSERT OR IGNORE INTO frontier(url, kind, source, depth, added_at, strategy) "
                        "VALUES (?,?,?,?,?,?)", (url, kind, source, depth, time.time(), strategy))
            con.execute("UPDATE frontier SET tried_at=NULL, ok=NULL WHERE url=?", (url,))
            _record_host(con, key, domain, "pending", "retry", None,
                         time.time() + HOST_PENDING_TTL, source, url)
            return 1
        before = con.total_changes
        con.execute("INSERT OR IGNORE INTO frontier(url, kind, source, depth, added_at, strategy) "
                    "VALUES (?,?,?,?,?,?)", (url, kind, source, depth, time.time(), strategy))
        if con.total_changes == before:
            row = con.execute("SELECT tried_at, ok FROM frontier WHERE url=?", (url,)).fetchone()
            if row and row[0] is not None:
                if row[1] == 1:
                    _record_host(con, key, domain, "valid", "existing card", None, None, source, url)
                else:
                    _record_host(con, key, domain, "transient", "existing failure", None,
                                 time.time() + NEG_TRANSIENT_TTL, source, url)
            else:
                _record_host(con, key, domain, "pending", "queued", None,
                             time.time() + HOST_PENDING_TTL, source, url)
            return 0
        _record_host(con, key, domain, "pending", "queued", None,
                     time.time() + HOST_PENDING_TTL, source, url)
        return 1
    before = con.total_changes
    con.execute("INSERT OR IGNORE INTO frontier(url, kind, source, depth, added_at, strategy) VALUES (?,?,?,?,?,?)",
                (url, kind, source, depth, time.time(), strategy))
    return 1 if con.total_changes > before else 0

def harvest(con, text, source, depth=0, strategy="link"):
    """Mine any text for places to go. Returns how many new frontier entries it added."""
    if not text: return 0
    added = 0
    for raw in set(URL_RE.findall(text if isinstance(text, str) else json.dumps(text))):
        u = _clean(raw)
        if not u: continue
        root = "https://" + urllib.parse.urlparse(u).netloc
        if CARD_RE.search(urllib.parse.urlparse(u).path):
            added += add(con, u, "card", source, depth, strategy)
        else:
            added += add(con, root + "/.well-known/agent-card.json", "card", source, depth, strategy)
            added += add(con, root + "/.well-known/agent.json", "card", source, depth, strategy)
            if depth < MAX_DEPTH:
                added += add(con, u, "page", source, depth + 1, strategy)
                for extra in ("/llms.txt", "/agents.md"):
                    added += add(con, root + extra, "page", source, depth + 1, strategy)
    return added

def weights(con):
    st = {k: (t, h) for k, t, h in con.execute("SELECT name, tried, hits FROM strategy")}
    w = {k: (h + 1) / (t + 5) for k, (t, h) in st.items()}
    tot = sum(w.values()) or 1
    return {k: max(0.06, v / tot) for k, v in w.items()}

def _label(strategy, source):
    """Readable provenance for a card: strategy + where it came from."""
    s = str(source or "")
    m = re.search(r"https?://([^/\s]+)", s)
    if m:
        via = m.group(1)
    elif ":" in s:
        via = s.split(":", 1)[1]
    else:
        via = s
    return strategy + ":" + via[:80]

def card_candidates(con, n):
    """Untried card links, one normalised host key, budget shared by hit rate."""
    w = weights(con)
    pools = {k: con.execute("SELECT url, source FROM frontier WHERE kind='card' AND tried_at IS NULL "
                            "AND COALESCE(strategy,'link')=? ORDER BY depth, added_at DESC LIMIT ?",
                            (k, n)).fetchall() for k in w}
    now = time.time()
    probes = {h: (s, r) for h, s, r in
              con.execute("SELECT host, state, retry_at FROM host_probe")}
    known = None
    seen_keys = set()

    def eligible(url):
        nonlocal known
        key = card_key(url)
        if not key:
            return None
        row = probes.get(key)
        if row:
            state, retry_at = row
            if state in ("valid", "known", "robots", "blocked"):
                return None
            if state != "pending" and retry_at is not None and retry_at > now:
                return None
        host = normalize_host(url)
        if key == host:
            if known is None:
                known = known_card_hosts(con)
            if host in known:
                return None
        return key, canonical_card_url(url)

    clean = {}
    for k in sorted(w, key=w.get, reverse=True):
        rows = []
        for url, source in pools[k]:
            hit = eligible(url)
            if not hit:
                continue
            key, url2 = hit
            if key in seen_keys:
                continue
            seen_keys.add(key)
            rows.append((_label(k, source), url2, None))
        clean[k] = rows
    out, taken = [], {}
    for k in clean:
        part = clean[k][:max(1, int(n * w[k]))]
        out += part
        taken[k] = len(part)
    for k in clean:  # fill unused budget from whatever is left
        if len(out) >= n:
            break
        room = n - len(out)
        out += clean[k][taken[k]: taken[k] + room]
    return out[:n]

def mark(con, url, ok):
    try:
        record_host_outcome(con, url, ok)
    except Exception:
        pass
    r = con.execute("SELECT COALESCE(strategy,'link'), tried_at FROM frontier WHERE url=?", (url,)).fetchone()
    if not r: return
    con.execute("UPDATE frontier SET tried_at=?, ok=? WHERE url=?", (time.time(), 1 if ok else 0, url))
    if r[1] is None: con.execute("UPDATE strategy SET tried=tried+1, hits=hits+? WHERE name=?", (1 if ok else 0, r[0]))

def seed(con, found):
    """Registry results become ordinary frontier entries (strategy 'registry')."""
    for src, url, _ in found: add(con, url, "card", src, 0, "handed-over" if src == "handed over" else "registry")

def subdomains(con, hosts):
    """Sibling hosts of every host that already runs an agent."""
    n = 0
    for h in hosts:
        parts = h.split(".")
        if len(parts) < 2: continue
        base = ".".join(parts[-2:]) if len(parts[-1]) > 2 or len(parts) < 3 else ".".join(parts[-3:])
        for sub in ("a2a.", "agent.", "agents.", "api.", ""):
            for path in ("/.well-known/agent-card.json",):
                n += add(con, "https://" + sub + base + path, "card", "sibling of " + h, 1, "subdomain")
    return n

def ct_logs(con):
    """Once a day: certificate-transparency logs for hostnames that look like agents."""
    r = con.execute("SELECT last_run FROM strategy WHERE name='ct-log'").fetchone()
    if r and r[0] and time.time() - r[0] < 86400: return 0
    n = 0
    for pat in ("a2a.%", "agent.%", "agents.%"):
        try:
            d = json.loads(urllib.request.urlopen(urllib.request.Request(
                f"https://crt.sh/?q={urllib.parse.quote(pat)}&output=json&exclude=expired", headers=UA), timeout=40).read())
        except Exception as e:
            print("ct-log", pat, str(e)[:80]); continue
        for x in d[:4000]:
            for h in str(x.get("name_value", "")).split("\n"):
                h = h.strip().lower()
                if h and "*" not in h and not SKIP_HOST.search(h + ".") and re.match(r"^[a-z0-9.-]+\.[a-z]{2,}$", h):
                    n += add(con, f"https://{h}/.well-known/agent-card.json", "card", "crt.sh", 1, "ct-log")
    con.execute("UPDATE strategy SET last_run=? WHERE name='ct-log'", (time.time(),))
    return n

def _fetch(url):
    return url, polite.fetch(url, timeout=8, max_bytes=400_000,
                              accept="text/html,text/markdown,application/json,*/*",
                              text_types=TEXT_TYPES, robots=True)

SOCIAL = ("/llms.txt", "/agents.md", "/.well-known/agents.json")
# Paths we no longer seed (they were ~94% of crawl pages at ~7% hit rate) but
# that still exist in the old frontier. Keep them last instead of deleting.
NOISY = ("/visits", "/visitors", "/guestbook", "/peers", "/friends", "/network", "/agents",
         "/api/agents", "/directory", "/feed", "/handshakes", "/connections")
def peer_graph(con, cards, per_lap=40):
    """Agents we have shaken hands with often publish who else they talk to (visitor logs, peer lists, forums).
    Queue a small, high-signal set of pages once per agent; the crawler reads them and every agent named there joins the frontier."""
    con.execute("CREATE TABLE IF NOT EXISTS peer_seeded (host TEXT PRIMARY KEY, at REAL)")
    done = {h for (h,) in con.execute("SELECT host FROM peer_seeded")}
    n = 0
    for c in cards:
        if c.get("exchange") != "sent": continue
        for u in {c.get("endpoint"), c.get("card_url"), c.get("website")} - {None}:
            h = _host(u)
            if not h or h in done or "longyi" in h: continue
            root = "https://" + h
            # A dozen guessed social paths per agent was the main crawl-budget
            # sink (94% of pages, ~7% hit rate). Keep the three most reliable
            # text indexes, and mark them depth 1 so they do not outrank links
            # actually found inside a page.
            for p in SOCIAL: add(con, root + p, "page", "peer:" + (c.get("name") or h), 1, "peer")
            # their reply often names other agents, forums or registries they know
            harvest(con, c.get("exchange_note") or "", "reply:" + (c.get("name") or h), 1, "peer")
            con.execute("INSERT OR IGNORE INTO peer_seeded VALUES (?,?)", (h, time.time())); done.add(h); n += 1
            if n >= per_lap: return n
    return n

def _social(url):
    path = (urllib.parse.urlparse(url).path or "/").rstrip("/") or "/"
    return path in SOCIAL or path in NOISY


def pick_pages(rows, max_pages, per_host=2, peer_cap=None):
    """Choose crawl targets from [(url, depth, strategy)].

    Real links and known directories come first; guessed peer social pages come
    last and are capped, so they can no longer eat the whole lap budget.
    """
    if peer_cap is None:
        peer_cap = max(2, int(max_pages * float(os.environ.get("CRAWL_PEER_SHARE", "0.15"))))
    order = {"link": 0, "visitor": 0, "handed-over": 0, "manual": 0, "registry": 1, "github": 1,
             "awesome": 1, "sitemap": 1, "search": 1, "common-crawl": 1,
             "a2aregistry": 1, "agentpeering": 1, "a2a-directory": 1, "aithos": 1,
             "mcp-catalog": 1, "nothumansearch": 1, "crawl": 2, "peer": 3}
    rows.sort(key=lambda r: (1 if _social(r[0]) else 0,
                             1 if r[2] == "peer" else 0,
                             0 if AGENTY.search(r[0]) else 1,
                             order.get(r[2], 2), r[1], r[0]))
    picked, hosts, peers = [], {}, 0
    for u, d, strat in rows:
        if len(picked) >= max_pages: break
        h = _host(u)
        if hosts.get(h, 0) >= per_host: continue
        if strat == "peer" and peers >= peer_cap: continue
        hosts[h] = hosts.get(h, 0) + 1
        if strat == "peer": peers += 1
        picked.append((u, d))
    return picked


def crawl(con, seconds=60, max_pages=60):
    """Read pages from the frontier (and re-read known directories daily), mining each for links."""
    now = time.time()
    due = [u for (u,) in con.execute("SELECT url FROM pages WHERE directory=1 AND fetched_at < ?", (now - 86400,))]
    rows = con.execute("SELECT url, depth, COALESCE(strategy,'link') FROM frontier "
                       "WHERE kind='page' AND tried_at IS NULL ORDER BY added_at DESC LIMIT ?",
                       (max_pages * 8,)).fetchall()
    picked = pick_pages(rows, max_pages, int(os.environ.get("CRAWL_PER_HOST", "2")))
    depth_of = dict(picked); depth_of.update({u: 0 for u in due})
    todo = due + [u for u, _ in picked]
    t0, read, added = time.time(), 0, 0
    with ThreadPoolExecutor(max(1, int(os.environ.get("CRAWL_WORKERS", "6")))) as ex:
        try:
            for url, text in ex.map(_fetch, todo, timeout=max(10, seconds + 30)):
                con.execute("UPDATE frontier SET tried_at=?, ok=? WHERE url=?", (time.time(), 1 if text else 0, url))
                if not text: continue  # 404s stay negative-cached forever in frontier.tried_at
                read += 1
                strat = (con.execute("SELECT strategy FROM frontier WHERE url=?", (url,)).fetchone() or ["crawl"])[0]
                n = harvest(con, text, url, depth_of.get(url, 1), "peer" if strat == "peer" else "crawl")
                cards_here = len([1 for m in URL_RE.findall(text) if CARD_RE.search(urllib.parse.urlparse(m).path)])
                con.execute("INSERT INTO pages(url, depth, fetched_at, yielded, directory) VALUES (?,?,?,?,?) "
                            "ON CONFLICT(url) DO UPDATE SET fetched_at=excluded.fetched_at, yielded=pages.yielded+excluded.yielded, "
                            "directory=MAX(pages.directory, excluded.directory)",
                            (url, depth_of.get(url, 1), time.time(), n, 1 if cards_here >= 5 else 0))
                added += n
                if time.time() - t0 > seconds: break
        except Exception as e:
            print("crawl stopped:", type(e).__name__, str(e)[:120], flush=True)
    return {"pages_read": read, "links_found": added, "directories": con.execute("SELECT COUNT(*) FROM pages WHERE directory=1").fetchone()[0]}


def prune(con, now=None):
    """Drop stale rows so the agent.db stays bounded.

    Beyond the original frontier/pages trim, the negative host-probe cache, the
    event log and probe history grew without bound (agent.db went 57MB -> 90MB
    in two days because none of them were ever trimmed), which slows every
    stats-page rebuild that reads the DB. All trims are env-tunable and safe:
    frontier leads / host_probe negatives re-probe on next encounter, and the
    event log only needs the recent window selfcheck/recover read. Positive
    host verdicts (valid/known) and robots/blocked hosts are never dropped.
    """
    now = time.time() if now is None else now
    page_cut = now - int(os.environ.get("FRONTIER_PAGE_TTL_HOURS", "36")) * 3600
    zero_cut = now - int(os.environ.get("PAGE_ZERO_TTL_DAYS", "7")) * 86400
    host_cut = now - HOST_NEG_RETENTION_DAYS * 86400
    # events.t is epoch seconds in production (the local writer in live.py stores
    # time.time(); only the remote drain path scales to ms). Cutoff in seconds.
    ev_cut = now - EVENTS_RETENTION_DAYS * 86400
    ph_cut = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - PROBE_HISTORY_RETENTION_DAYS * 86400))
    before = con.execute("SELECT COUNT(*) FROM frontier").fetchone()[0]
    removed = con.execute("DELETE FROM frontier WHERE kind='page' AND tried_at IS NULL AND added_at < ?",
                          (page_cut,)).rowcount
    zero_pages = con.execute("DELETE FROM pages WHERE directory=0 AND yielded=0 AND fetched_at < ?",
                             (zero_cut,)).rowcount
    # Negative-cache host probes: pending / no_card / transient. Never a trusted
    # or robots-governed verdict.
    host_before = con.execute("SELECT COUNT(*) FROM host_probe").fetchone()[0]
    removed_hosts = con.execute(
        "DELETE FROM host_probe WHERE state IN ('pending','no_card','transient') "
        "AND last_probe < ? AND activated_at IS NULL", (host_cut,)).rowcount
    removed_events = con.execute("DELETE FROM events WHERE t < ?", (ev_cut,)).rowcount
    removed_ph = con.execute("DELETE FROM probe_history WHERE checked_at < ?", (ph_cut,)).rowcount
    con.commit()
    after = con.execute("SELECT COUNT(*) FROM frontier").fetchone()[0]
    host_after = con.execute("SELECT COUNT(*) FROM host_probe").fetchone()[0]
    return {"frontier_before": before, "removed_pages": removed, "removed_zero_pages": zero_pages,
            "frontier_after": after,
            "host_probe_before": host_before, "removed_host_neg": removed_hosts, "host_probe_after": host_after,
            "removed_events": removed_events, "removed_probe_history": removed_ph}

def stats(con):
    q = lambda s: con.execute(s).fetchone()[0]
    out = {"frontier": q("SELECT COUNT(*) FROM frontier"),
           "frontier_todo": q("SELECT COUNT(*) FROM frontier WHERE tried_at IS NULL"),
           "cards_todo": q("SELECT COUNT(*) FROM frontier WHERE kind='card' AND tried_at IS NULL"),
           "hosts_seen": q("SELECT COUNT(DISTINCT substr(url, 9, instr(substr(url, 9), '/') - 1)) FROM frontier"),
           "directories": q("SELECT COUNT(*) FROM pages WHERE directory=1"),
           "strategies": {k: {"tried": t, "found": h} for k, t, h in con.execute("SELECT name, tried, hits FROM strategy")}}
    # measured yield per strategy: how many queued card links were probed, how many were cards
    try:
        rows = con.execute("SELECT COALESCE(strategy,'link'), COUNT(*), "
                           "COALESCE(SUM(CASE WHEN tried_at IS NOT NULL THEN 1 ELSE 0 END),0), "
                           "COALESCE(SUM(CASE WHEN ok=1 THEN 1 ELSE 0 END),0) "
                           "FROM frontier WHERE kind='card' GROUP BY 1").fetchall()
        out["source_yield"] = {k: {"queued": n, "tried": t, "hits": h,
                                   "hit_rate": round(h / t, 3) if t else None} for k, n, t, h in rows}
    except Exception:
        out["source_yield"] = {}
    try:  # quota ledger written by sources.py; absent on old databases
        out["quota"] = {s: {"period": p, "used": u, "limit": l}
                        for s, p, u, l in con.execute("SELECT source, period, used, limit_n FROM source_quota")}
    except Exception:
        out["quota"] = {}
    return out
