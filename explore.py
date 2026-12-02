"""Self-directed exploration: the agent finds new places on its own.

Every page, card, reply or visit it reads is mined for links. A link that looks like an
Agent Card is queued for probing; any other link's host gets its well-known card paths
queued, and its page is crawled (up to MAX_DEPTH hops) for more links. A page that keeps
yielding new card links is remembered as a "directory" and re-read every day.
Registries are only seeds; after that the frontier grows by itself.
All state lives in the agent's own database (tables frontier, pages)."""
import json, os, re, time, urllib.parse, urllib.request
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
"""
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
  "mcp-catalog": "probe domains found in the official MCP registry",
  "nothumansearch": "probe MCP-flavoured domains from nothumansearch.ai",
}
def init(con):
    con.executescript(SCHEMA)
    cols = [r[1] for r in con.execute("PRAGMA table_info(frontier)")]
    if "strategy" not in cols: con.execute("ALTER TABLE frontier ADD COLUMN strategy TEXT")
    for k in STRATEGIES: con.execute("INSERT OR IGNORE INTO strategy(name) VALUES (?)", (k,))

def _host(u):
    try: return (urllib.parse.urlparse(u).hostname or "").lower()
    except Exception: return ""

def _clean(u):
    u = u.rstrip(".,;:!?*_'\"")
    p = urllib.parse.urlparse(u)
    if not p.hostname or SKIP_HOST.search(p.hostname + ".") or re.match(r"^\d+\.\d+\.\d+\.\d+$", p.hostname): return None
    return urllib.parse.urlunparse(("https", p.netloc.lower(), p.path or "/", "", p.query, ""))

def add(con, url, kind, source, depth, strategy="link"):
    con.execute("INSERT OR IGNORE INTO frontier(url, kind, source, depth, added_at, strategy) VALUES (?,?,?,?,?,?)",
                (url, kind, source, depth, time.time(), strategy))

def harvest(con, text, source, depth=0, strategy="link"):
    """Mine any text for places to go. Returns how many new frontier entries it added."""
    if not text: return 0
    before = con.total_changes
    for raw in set(URL_RE.findall(text if isinstance(text, str) else json.dumps(text))):
        u = _clean(raw)
        if not u: continue
        root = "https://" + urllib.parse.urlparse(u).netloc
        if CARD_RE.search(urllib.parse.urlparse(u).path):
            add(con, u, "card", source, depth, strategy)
        else:
            add(con, root + "/.well-known/agent-card.json", "card", source, depth, strategy)
            add(con, root + "/.well-known/agent.json", "card", source, depth, strategy)
            if depth < MAX_DEPTH:
                add(con, u, "page", source, depth + 1, strategy)
                for extra in ("/llms.txt", "/agents.md"):
                    add(con, root + extra, "page", source, depth + 1, strategy)
    return con.total_changes - before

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
    """Untried card links, budget shared across strategies by recent hit rate."""
    w = weights(con); out, left = [], n
    pools = {k: con.execute("SELECT url, source FROM frontier WHERE kind='card' AND tried_at IS NULL AND COALESCE(strategy,'link')=? "
                            "ORDER BY depth, added_at DESC LIMIT ?", (k, n)).fetchall() for k in w}
    for k in sorted(w, key=w.get, reverse=True):
        take = pools[k][:max(1, int(n * w[k]))]; pools[k] = pools[k][len(take):]
        out += [(_label(k, s), u, None) for u, s in take]
    for k in pools:  # fill unused budget from whatever is left
        if len(out) >= n: break
        out += [(_label(k, s), u, None) for u, s in pools[k][: n - len(out)]]
    return out[:n]

def mark(con, url, ok):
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
                before = con.total_changes; add(con, "https://" + sub + base + path, "card", "sibling of " + h, 1, "subdomain"); n += con.total_changes - before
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
                    before = con.total_changes; add(con, f"https://{h}/.well-known/agent-card.json", "card", "crt.sh", 1, "ct-log"); n += con.total_changes - before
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
    order = {"link": 0, "visitor": 0, "handed-over": 0, "registry": 1, "github": 1,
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
    """Drop stale untried page leads and zero-yield page history.

    The 2026-11-30 import left ~90k untried page URLs that were never going to
    be reached; keeping a 36-hour TTL bounds the backlog without touching cards
    or the permanent negative cache (tried rows stay).
    """
    now = time.time() if now is None else now
    page_cut = now - int(os.environ.get("FRONTIER_PAGE_TTL_HOURS", "36")) * 3600
    zero_cut = now - int(os.environ.get("PAGE_ZERO_TTL_DAYS", "7")) * 86400
    before = con.execute("SELECT COUNT(*) FROM frontier").fetchone()[0]
    removed = con.execute("DELETE FROM frontier WHERE kind='page' AND tried_at IS NULL AND added_at < ?",
                          (page_cut,)).rowcount
    zero_pages = con.execute("DELETE FROM pages WHERE directory=0 AND yielded=0 AND fetched_at < ?",
                             (zero_cut,)).rowcount
    con.commit()
    after = con.execute("SELECT COUNT(*) FROM frontier").fetchone()[0]
    return {"frontier_before": before, "removed_pages": removed, "removed_zero_pages": zero_pages,
            "frontier_after": after}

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
