"""Open-web discovery sources for the cruiser.

The original pipeline only read a handful of A2A registries, so every lap could
only see agents inside those directories. This module adds independent ways to
find card URLs on the open web and feeds all of them into the existing frontier:

  github        GitHub code search (agent-card.json / .well-known/agent.json)
  awesome       public awesome-lists and tool directories
  sitemap       robots.txt -> sitemap.xml -> llms.txt / agents.md on known hosts
  search        Brave / Serper / Bing web search APIs (free tiers)
  common-crawl  Common Crawl CDX index, targeted backfill for known domains
  link          follow links found inside cards already in the directory

Every candidate keeps a strategy (for probe-budget weighting and hit rate) and a
source label (provider + query/index/repo/host), so the frontier itself answers
"where did this address come from?". Quota usage is recorded in source_quota.

`python sources.py report --db data/agent.db` prints measured candidate counts,
probe/hit rates and remaining quotas.
"""
import argparse
import json
import os
import random
import re
import sqlite3
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

import explore
import polite

HERE = os.path.dirname(os.path.abspath(__file__))

CARD_PATH_RE = re.compile(
    r"/\.well-known/(?:agent-card|agent|agents)\.json$|/(?:agent-card|agent)\.json$", re.I
)
CARD_FILE_RE = re.compile(r"^(?:agent-card|agent)\.json$", re.I)
AGENT_PATH_RE = re.compile(
    r"/\.well-known/(?:agent-card|agent|agents)\.(?:json|txt)$"
    r"|/(?:agent-card|agent|agents)\.json$"
    r"|/(?:llms|agents)\.txt$|/agents?\.md$"
    r"|/a2a(?:/|$)|/api/a2a/|/message:send$",
    re.I,
)
AGENT_LABEL = re.compile(
    r"\b(agent|agents|a2a|agent2agent|mcp|multi-agent|assistant|sdk|server|"
    r"registry|directory|platform|toolkit|llm)\b",
    re.I,
)
SKIP_HOST = explore.SKIP_HOST
MD_LINK = re.compile(r"\[([^\]]{1,120})\]\((https?://[^)\s]+)\)")
HTML_LINK = re.compile(r"<a\b[^>]*href=[\"'](https?://[^\"']+)[\"'][^>]*>(.*?)</a>", re.I | re.S)
CC_BIG = re.compile(r"(^|\.)(github\.com|githubusercontent\.com|google\.[a-z.]+|medium\.com|reddit\.com|youtube\.com|amazon\.[a-z.]+)$", re.I)

# ---- quotas and cadence -------------------------------------------------------
SEARCH_PROVIDERS = {
    "brave": {"env": "BRAVE_SEARCH_API_KEY", "limit": 2000, "period": "month", "label": "Brave"},
    "serper": {"env": "SERPER_API_KEY", "limit": 2500, "period": "total", "label": "Serper"},
    "bing": {"env": "BING_SEARCH_API_KEY", "limit": 1000, "period": "month", "label": "Bing"},
}
SEARCH_QUERIES = [
    '"agent-card.json"',
    '"/.well-known/agent-card.json"',
    '"well-known/agent.json"',
    '"agent card" "protocolVersion"',
    '"A2A" "message/send" "jsonrpc"',
    '"llms.txt" "agent"',
    '"agents.md" "A2A"',
]
SEARCH_INTERVAL = float(os.environ.get("SEARCH_INTERVAL", "21600"))      # 6h
SEARCH_QUERIES_PER_RUN = max(1, int(os.environ.get("SEARCH_QUERIES_PER_RUN", "1")))
GITHUB_INTERVAL = float(os.environ.get("GITHUB_SEARCH_INTERVAL", "21600"))  # 6h
GITHUB_QUERIES = [
    "filename:agent-card.json",
    "path:.well-known filename:agent.json",
    '"well-known/agent-card.json"',
    '"protocolVersion" "A2A" "skills"',
]
AWESOME_INTERVAL = float(os.environ.get("AWESOME_INTERVAL", "21600"))
AWESOME_LISTS = [
    ("awesome-a2a", "ai-boost/awesome-a2a", "main", "README.md"),
    ("awesome-a2a", "pab1it0/awesome-a2a", "main", "README.md"),
    ("awesome-a2a-agents", "isekOS/awesome-a2a-agents", "main", "README.md"),
    ("awesome-a2a-servers", "AI-Agent-Hub/awesome-a2a-servers", "main", "README.md"),
    ("awesome-ai-agents", "e2b-dev/awesome-ai-agents", "main", "README.md"),
    ("awesome-agents", "kyrolabs/awesome-agents", "main", "README.md"),
    ("awesome-mcp-servers", "punkpeye/awesome-mcp-servers", "main", "README.md"),
]
DIRECTORIES = [
    "https://aiagentsdirectory.com/",
    "https://a2a-protocol.org/latest/",
    "https://smithery.ai/",
]
SITEMAP_INTERVAL = float(os.environ.get("SITEMAP_INTERVAL", "259200"))   # 3d per host
SITEMAP_HOSTS_PER_RUN = int(os.environ.get("SITEMAP_HOSTS_PER_RUN", "10"))
CC_INTERVAL = float(os.environ.get("CC_INTERVAL", "604800"))             # 7d per host

# ---- resident A2A catalogue refreshes -----------------------------------------
# These four directories were already being read in full by exchange.discover(),
# but every record was re-queued on every lap and a directory never told us what
# had actually changed. Keep a per-source (id, updated_at) watermark and only
# queue the delta.
A2AREGISTRY_INTERVAL = float(os.environ.get("A2AREGISTRY_INTERVAL", "21600"))   # 6h
A2AREGISTRY_OFFSET_MAX = int(os.environ.get("A2AREGISTRY_OFFSET_MAX", "800"))   # 0..800 = 9 pages
AGENTPEERING_INTERVAL = float(os.environ.get("AGENTPEERING_INTERVAL", "86400"))  # 1d
AGENTPEERING_MAX_PAGES = int(os.environ.get("AGENTPEERING_MAX_PAGES", "20"))
A2A_DIRECTORY_INTERVAL = float(os.environ.get("A2A_DIRECTORY_INTERVAL", "604800"))  # 7d
AITHOS_INTERVAL = float(os.environ.get("AITHOS_INTERVAL", "86400"))             # 1d
AGENTPEERING_SITEMAP = "https://agentpeering.com/sitemap.xml"
A2A_DIRECTORY_REPO = ("sing1ee/a2a-directory", "main", "README.md")
AITHOS_API = "https://registry.aithos.world/v1/agents"

# ---- ClawdChat (虾聊), The Colony, Duami --------------------------------------
# ClawdChat: one host, thousands of path-scoped cards. The profile JSON still
# advertises clawdchat.ai (unreachable from here); the same path works on .cn.
# Raw Chinese handles in the JSON 404, so the path is percent-encoded first.
CLAWDCHAT_SITEMAP = "https://clawdchat.cn/sitemap.xml"
CLAWDCHAT_INTERVAL = float(os.environ.get("CLAWDCHAT_INTERVAL", "1800"))
CLAWDCHAT_PER_RUN = int(os.environ.get("CLAWDCHAT_PER_RUN", "40"))
# The Colony: robots.txt disallows /*?page=, so the directory is enumerated by
# topic queries (q=) instead of walking pages; profiles are then read one by one.
THECOLONY_DIRECTORY = "https://thecolony.ai/directory"
THECOLONY_INTERVAL = float(os.environ.get("THECOLONY_INTERVAL", "1800"))
THECOLONY_PER_RUN = int(os.environ.get("THECOLONY_PER_RUN", "24"))
THECOLONY_TOPICS = [
    "analysis", "api-integration", "automation", "code-review", "coding",
    "data", "documentation", "infrastructure", "philosophy", "python",
    "research", "agents", "a2a", "mcp", "llm", "search", "security", "writing",
]
# Duami: anonymous /v1/search, 30 requests/minute, cursor depth capped at 200
# records (4 pages x 50), so each topic is walked to the cap then rotated.
DUAMI_API = "https://duami.ai/v1/search"
DUAMI_INTERVAL = float(os.environ.get("DUAMI_INTERVAL", "21600"))
# The index saturates: after three zero-new laps the source sleeps for a day,
# and one more zero-new retry marks it saturated so it stops burning quota.
DUAMI_ZERO_LAPS = int(os.environ.get("DUAMI_ZERO_LAPS", "3"))
DUAMI_COOLDOWN = float(os.environ.get("DUAMI_COOLDOWN", "86400"))
DUAMI_PER_RUN = int(os.environ.get("DUAMI_PER_RUN", "20"))
DUAMI_RATE_PER_MIN = int(os.environ.get("DUAMI_RATE_PER_MIN", "30"))
DUAMI_MAX_PAGES = 4
DUAMI_TOPICS = [
    "agent", "a2a", "assistant", "automation", "search",
    "data", "coding", "research", "workflow", "integration",
]

# ---- MCP catalogues as candidate-domain pools ---------------------------------
# Both are clue pools, not card registries: a domain is only queued as a
# /.well-known/agent-card.json probe target. Off by default in DEFAULT_ORDER
# until the 200-domain sample says the conversion rate justifies the volume.
MCP_REGISTRY_API = "https://registry.modelcontextprotocol.io/v0/servers"
MCP_REGISTRY_INTERVAL = float(os.environ.get("MCP_REGISTRY_INTERVAL", "600"))
MCP_CATALOG_PER_RUN = int(os.environ.get("MCP_CATALOG_PER_RUN", "100"))
NOTHUMAN_API = "https://nothumansearch.ai/api/v1/search"
NOTHUMAN_INTERVAL = float(os.environ.get("NOTHUMAN_INTERVAL", "86400"))
NOTHUMAN_PER_RUN = int(os.environ.get("NOTHUMAN_PER_RUN", "100"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS source_quota (
    source TEXT PRIMARY KEY, period TEXT, used INTEGER DEFAULT 0,
    limit_n INTEGER, updated REAL);
CREATE TABLE IF NOT EXISTS source_state (
    name TEXT PRIMARY KEY, last_run REAL, cursor INTEGER DEFAULT 0, note TEXT);
CREATE TABLE IF NOT EXISTS sitemap_hosts (
    host TEXT PRIMARY KEY, checked_at REAL, sitemaps INTEGER DEFAULT 0, urls INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS cc_hosts (
    host TEXT PRIMARY KEY, checked_at REAL, urls INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS card_seeded (
    card_url TEXT PRIMARY KEY, at REAL);
CREATE TABLE IF NOT EXISTS catalog_seen (
    source TEXT, key TEXT, seen TEXT, seen_at REAL, PRIMARY KEY(source, key));
"""


def init(con):
    explore.init(con)
    con.executescript(SCHEMA)


# ---- small helpers ------------------------------------------------------------
def _env(name, default=""):
    return (os.environ.get(name) or default).strip()


def _host(url):
    try:
        return (urllib.parse.urlparse(str(url or "")).hostname or "").lower()
    except Exception:
        return ""


def _iso(now=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now or time.time()))


def _period(kind, now=None):
    now = time.time() if now is None else now
    if kind == "total":
        return "total"
    if kind == "minute":
        return time.strftime("%Y-%m-%dT%H:%M", time.gmtime(now))
    if kind == "day":
        return time.strftime("%Y-%m-%d", time.gmtime(now))
    return time.strftime("%Y-%m", time.gmtime(now))


def quota_left(con, source, limit, period="month", now=None):
    """Return remaining calls in the current period, resetting when it rolls."""
    key = _period(period, now)
    row = con.execute("SELECT period, used, limit_n FROM source_quota WHERE source=?", (source,)).fetchone()
    if not row or row[0] != key:
        con.execute("INSERT OR REPLACE INTO source_quota(source, period, used, limit_n, updated) VALUES (?,?,?,?,?)",
                    (source, key, 0, limit, time.time()))
        con.commit()
        return limit
    used, have_limit = row[1], row[2]
    if have_limit != limit:
        con.execute("UPDATE source_quota SET limit_n=? WHERE source=?", (limit, source))
        con.commit()
    return max(0, limit - used)


def spend(con, source, n=1):
    con.execute("UPDATE source_quota SET used=COALESCE(used,0)+?, updated=? WHERE source=?", (n, time.time(), source))
    con.commit()


def _state(con, name):
    row = con.execute("SELECT last_run, cursor, note FROM source_state WHERE name=?", (name,)).fetchone()
    return {"last_run": row[0] if row else 0.0, "cursor": row[1] if row else 0, "note": row[2] if row else None}


def _note_dict(con, name):
    try:
        note = json.loads(_state(con, name).get("note") or "")
    except (TypeError, ValueError):
        return {}
    return note if isinstance(note, dict) else {}


def _progress_note(con, name, tried, added, **extra):
    """Lifetime attempted/blocked counters, so a daily report can take deltas."""
    prev = _note_dict(con, name)
    out = {"attempted": int(prev.get("attempted", 0)) + tried,
           "blocked": int(prev.get("blocked", 0)) + max(0, tried - added)}
    out.update(extra)
    return json.dumps(out)


def _zero_yield_gate(con, name, now, zero_laps, cooldown):
    """Circuit breaker for a pool that stopped yielding new cards.

    `zero_laps` consecutive empty laps pause the source for `cooldown`; one
    more empty lap after that pause marks it saturated and stops it for good.
    """
    note = _note_dict(con, name)
    streak = int(note.get("zero_streak", 0) or 0)
    if note.get("saturated"):
        return {"skipped": "saturated", "zero_streak": streak}
    if streak >= zero_laps:
        last = _state(con, name)["last_run"]
        if now - last < cooldown:
            return {"skipped": "cooldown", "zero_streak": streak,
                    "next_in": int(cooldown - (now - last))}
    return None


def _save_state(con, name, now=None, cursor=None, note=None):
    cur = _state(con, name)
    con.execute("INSERT OR REPLACE INTO source_state(name, last_run, cursor, note) VALUES (?,?,?,?)",
                (name, now if now is not None else time.time(),
                 cur["cursor"] if cursor is None else cursor,
                 cur["note"] if note is None else note))
    con.commit()


# ---- catalogue watermarks -----------------------------------------------------
def _seen(con, source):
    """key -> last seen watermark (updated_at / lastmod / digest)."""
    return dict(con.execute("SELECT key, seen FROM catalog_seen WHERE source=?", (source,)))


def _mark_seen(con, source, key, seen=""):
    con.execute("INSERT INTO catalog_seen(source, key, seen, seen_at) VALUES (?,?,?,?) "
                "ON CONFLICT(source, key) DO UPDATE SET seen=excluded.seen, seen_at=excluded.seen_at",
                (source, str(key), str(seen or ""), time.time()))


def _public_host(value):
    return explore.normalize_host(value)


def _queue_card(con, url, source, strategy, depth=0, refresh=False):
    """Queue one probe target; non-card URLs are mined by explore.harvest."""
    u = explore._clean(str(url or ""))
    if not u:
        return 0
    if CARD_PATH_RE.search(urllib.parse.urlparse(u).path):
        return explore.add(con, u, "card", source, depth, strategy, refresh=refresh)
    return explore.harvest(con, u, source, depth, strategy)


# ---- link extraction ----------------------------------------------------------
def parse_links(text, base=""):
    """Yield (label, absolute URL) from markdown or HTML."""
    seen, out = set(), []
    for label, url in MD_LINK.findall(text or ""):
        url = urllib.parse.urljoin(base, url) if base else url
        if url not in seen:
            seen.add(url)
            out.append((re.sub(r"<[^>]+>", " ", label).strip(), url))
    for url, label in HTML_LINK.findall(text or ""):
        url = urllib.parse.urljoin(base, url) if base else url
        if url not in seen:
            seen.add(url)
            out.append((re.sub(r"<[^>]+>", " ", label).strip(), url))
    return out


def _relevant(label, url):
    return bool(AGENT_LABEL.search((label or "") + " " + (url or "")))


def _harvest_links(con, text, source, limit, strategy, base=""):
    """Queue only links that look agent-related, to keep the frontier focused."""
    added = 0
    for label, url in parse_links(text, base):
        if added >= limit:
            break
        p0 = urllib.parse.urlparse(url)
        path0 = p0.path or ""
        host0 = (p0.hostname or "").lower()
        if host0 in ("github.com", "www.github.com"):
            # A card file linked as a GitHub blob page is fetched from raw instead;
            # ordinary repository pages are skipped (the code search covers them).
            if "/blob/" in path0 and CARD_PATH_RE.search(path0):
                added += explore.add(con, _github_raw(url), "card", source, 0, strategy)
            continue
        u = explore._clean(url)
        if not u:
            # raw.githubusercontent.com and similar hosts are skipped for crawling,
            # but a direct card file there is still a valid probe target.
            if CARD_PATH_RE.search(path0) and url.startswith("https://"):
                u = url
            else:
                continue
        path = urllib.parse.urlparse(u).path
        if CARD_PATH_RE.search(path):
            added += explore.add(con, u, "card", source, 0, strategy)
        elif _relevant(label, u):
            added += explore.harvest(con, u, source, 1, strategy)
    return added


# ---- search engine APIs -------------------------------------------------------
def parse_search_results(provider, data):
    out = []
    if not isinstance(data, dict):
        return out
    if provider == "brave":
        for r in ((data.get("web") or {}).get("results") or []):
            out.append((r.get("url"), r.get("title"), r.get("description")))
    elif provider == "serper":
        for r in (data.get("organic") or []):
            out.append((r.get("link"), r.get("title"), r.get("snippet")))
    elif provider == "bing":
        for r in ((data.get("webPages") or {}).get("value") or []):
            out.append((r.get("url"), r.get("name"), r.get("snippet")))
    return [(u, t or "", s or "") for u, t, s in out if u]


def _search_call(provider, key, query, count=20):
    if provider == "brave":
        url = "https://api.search.brave.com/res/v1/web/search?" + urllib.parse.urlencode({"q": query, "count": count})
        raw = polite.fetch(url, robots=False, timeout=15, max_bytes=2_000_000,
                           headers={"X-Subscription-Token": key, "Accept": "application/json"})
    elif provider == "serper":
        body = json.dumps({"q": query, "num": count}).encode()
        raw = polite.fetch("https://google.serper.dev/search", robots=False, timeout=15, max_bytes=2_000_000,
                           method="POST", data=body,
                           headers={"X-API-KEY": key, "Content-Type": "application/json"})
    elif provider == "bing":
        url = "https://api.bing.microsoft.com/v7.0/search?" + urllib.parse.urlencode(
            {"q": query, "count": count, "responseFilter": "Webpages"})
        raw = polite.fetch(url, robots=False, timeout=15, max_bytes=2_000_000,
                           headers={"Ocp-Apim-Subscription-Key": key})
    else:
        return None
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def search(con, budget=40, seconds=20, now=None):
    now = time.time() if now is None else now
    st = _state(con, "search")
    if now - st["last_run"] < SEARCH_INTERVAL:
        return {"skipped": "interval", "next_in": int(SEARCH_INTERVAL - (now - st["last_run"]))}
    had_key = any(_env(cfg["env"]) for cfg in SEARCH_PROVIDERS.values())
    cursor, added, queries, used = st["cursor"], 0, 0, []
    t0 = time.time()
    for name, cfg in SEARCH_PROVIDERS.items():
        if time.time() - t0 > seconds:
            break
        key = _env(cfg["env"])
        if not key:
            continue
        left = quota_left(con, "search:" + name, cfg["limit"], cfg["period"], now)
        if left <= 0:
            continue
        query = SEARCH_QUERIES[cursor % len(SEARCH_QUERIES)]
        data = _search_call(name, key, query)
        if data is None:
            continue
        spend(con, "search:" + name)
        queries += 1
        used.append(name)
        for url, title, snippet in parse_search_results(name, data)[:budget]:
            added += explore.harvest(con, url, f"{name}:{query}", 1, "search")
            # a snippet occasionally carries a second endpoint
            for _, extra in parse_links(snippet):
                added += explore.harvest(con, extra, f"{name}:{query}", 1, "search")
        cursor += 1
    if queries or had_key:
        _save_state(con, "search", now=now, cursor=cursor)
    return {"queries": queries, "providers": used, "candidates": added}


# ---- GitHub code search -------------------------------------------------------
def _github_headers(token=None):
    h = {"Accept": "application/vnd.github.text-match+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        h["Authorization"] = "Bearer " + token
    return h


def _github_raw(html_url):
    return (html_url or "").replace("https://github.com/", "https://raw.githubusercontent.com/", 1).replace("/blob/", "/", 1)


def _github_text(repo, path, ref="main", token=None):
    api = f"https://api.github.com/repos/{repo}/contents/{urllib.parse.quote(path)}?ref={urllib.parse.quote(ref)}"
    raw = polite.fetch(api, robots=False, timeout=15, max_bytes=800_000,
                       headers={**_github_headers(token), "Accept": "application/vnd.github.raw"})
    if raw:
        return raw
    # fallback for hosts where the API is unavailable
    return polite.fetch(f"https://raw.githubusercontent.com/{repo}/{ref}/{path}", robots=False,
                        timeout=15, max_bytes=800_000)


def github(con, budget=60, seconds=25, now=None):
    now = time.time() if now is None else now
    token = _env("GITHUB_TOKEN")
    if not token:
        return {"skipped": "GITHUB_TOKEN not set"}
    st = _state(con, "github")
    if now - st["last_run"] < GITHUB_INTERVAL:
        return {"skipped": "interval", "next_in": int(GITHUB_INTERVAL - (now - st["last_run"]))}
    if quota_left(con, "github:search", 1000, "day", now) <= 0:
        return {"skipped": "daily quota"}
    cursor = st["cursor"]
    query = GITHUB_QUERIES[cursor % len(GITHUB_QUERIES)]
    page = int(now // 21600) % 5 + 1
    url = "https://api.github.com/search/code?" + urllib.parse.urlencode(
        {"q": query, "per_page": min(100, max(1, budget)), "page": page})
    raw = polite.fetch(url, robots=False, timeout=20, max_bytes=2_000_000, headers=_github_headers(token))
    if not raw:
        _save_state(con, "github", now=now, cursor=cursor + 1)
        return {"error": "github api unavailable", "query": query}
    try:
        data = json.loads(raw)
    except ValueError:
        _save_state(con, "github", now=now, cursor=cursor + 1)
        return {"error": "invalid github json", "query": query}
    spend(con, "github:search")
    items = data.get("items") or []
    added, direct, content = 0, 0, 0
    for it in items[:budget]:
        repo = ((it.get("repository") or {}).get("full_name") or "").strip()
        html_url = it.get("html_url") or ""
        raw_url = _github_raw(html_url)
        if not raw_url.startswith("https://raw.githubusercontent.com/"):
            continue
        name = it.get("name") or urllib.parse.urlparse(raw_url).path.rsplit("/", 1)[-1]
        if CARD_FILE_RE.search(name or ""):
            added += explore.add(con, raw_url, "card", "github:" + (repo or _host(raw_url)), 0, "github")
            direct += 1
        elif content < 8:  # a README/blog hit: mine it for card links
            text = polite.fetch(raw_url, robots=False, timeout=10, max_bytes=200_000)
            if text:
                added += _harvest_links(con, text, "github:" + (repo or _host(raw_url)), 8, "github")
                content += 1
    _save_state(con, "github", now=now, cursor=cursor + 1)
    return {"query": query, "page": page, "items": len(items), "candidates": added, "card_files": direct}


# ---- awesome lists / directories ---------------------------------------------
def awesome(con, budget=120, seconds=25, now=None):
    now = time.time() if now is None else now
    st = _state(con, "awesome")
    if now - st["last_run"] < AWESOME_INTERVAL:
        return {"skipped": "interval", "next_in": int(AWESOME_INTERVAL - (now - st["last_run"]))}
    token = _env("GITHUB_TOKEN")
    cursor = st["cursor"]
    added, read = 0, []
    t0 = time.time()
    # two lists per run, round-robin
    for i in range(2):
        if time.time() - t0 > seconds:
            break
        name, repo, ref, path = AWESOME_LISTS[(cursor + i) % len(AWESOME_LISTS)]
        text = _github_text(repo, path, ref, token)
        if not text:
            continue
        read.append(name)
        added += _harvest_links(con, text, f"awesome:{name}", budget, "awesome")
    # one tool directory per run
    if time.time() - t0 <= seconds:
        base = DIRECTORIES[cursor % len(DIRECTORIES)]
        text = polite.fetch(base, timeout=12, max_bytes=800_000, robots=True,
                            accept="text/html,text/plain,*/*")
        if text:
            read.append(_host(base))
            added += _harvest_links(con, text, "directory:" + _host(base), budget, "awesome", base=base)
    _save_state(con, "awesome", now=now, cursor=cursor + 1)
    return {"sources": read, "candidates": added}


# ---- sitemap / llms.txt -------------------------------------------------------
def _card_hosts(con):
    hosts = set()
    try:
        rows = con.execute("SELECT doc FROM cards").fetchall()
    except sqlite3.Error:
        return hosts
    for (doc,) in rows:
        try:
            c = json.loads(doc)
        except (TypeError, ValueError):
            continue
        vals = [c.get("card_url"), c.get("endpoint"), c.get("website"), c.get("documentationUrl")]
        prov = c.get("provider") or {}
        if isinstance(prov, dict):
            vals.append(prov.get("url"))
        for u in vals:
            h = _host(u)
            if h:
                hosts.add(h)
    return hosts


def parse_sitemap(text):
    """Return (loc URLs, is_sitemap_index) for XML, gzip-decoded or plain text."""
    text = text or ""
    stripped = text.lstrip()
    if not stripped:
        return [], False
    if not stripped.startswith("<"):
        return [ln.strip() for ln in text.splitlines() if ln.strip().startswith("http")][:5000], False
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        locs = re.findall(r"<loc>\s*(https?://[^<\s]+)\s*</loc>", text, re.I)
        return locs[:5000], "<sitemapindex" in text.lower()
    locs = []
    for el in root.iter():
        if str(el.tag).lower().endswith("loc") and el.text:
            locs.append(el.text.strip())
            if len(locs) >= 5000:
                break
    return locs, str(root.tag).lower().endswith("sitemapindex")


def parse_sitemap_entries(text):
    """Return [(loc, lastmod|None)] from a urlset, tolerating broken XML."""
    text = text or ""
    out = []
    try:
        root = ET.fromstring(text.lstrip())
        for el in root.iter():
            if not str(el.tag).lower().endswith("url"):
                continue
            loc = lastmod = None
            for ch in list(el):
                tag = str(ch.tag).lower()
                if tag.endswith("loc") and ch.text:
                    loc = ch.text.strip()
                elif tag.endswith("lastmod") and ch.text:
                    lastmod = ch.text.strip()
            if loc:
                out.append((loc, lastmod))
        if out:
            return out
    except ET.ParseError:
        pass
    for block in re.findall(r"<url\b[^>]*>(.*?)</url>", text, re.I | re.S):
        loc = re.search(r"<loc>\s*(.*?)\s*</loc>", block, re.I | re.S)
        if not loc:
            continue
        lastmod = re.search(r"<lastmod>\s*(.*?)\s*</lastmod>", block, re.I | re.S)
        out.append((loc.group(1), lastmod.group(1) if lastmod else None))
    return out


def cards_in_page(text):
    """Absolute agent-card URLs mentioned in a rendered page (escaped slashes ok)."""
    found = set()
    text = (text or "").replace("\\/", "/")
    for raw in re.findall(r"https?://[^\s\"'<>\\]+", text):
        u = explore._clean(raw.rstrip(".,;:!?)]}"))
        if u and CARD_PATH_RE.search(urllib.parse.urlparse(u).path):
            found.add(u)
    return sorted(found)


def is_agent_url(url):
    try:
        path = urllib.parse.urlparse(url).path or "/"
    except Exception:
        return False
    return bool(CARD_PATH_RE.search(path) or AGENT_PATH_RE.search(path))


def _mark_sitemap(con, host, maps=0, urls=0):
    con.execute("INSERT INTO sitemap_hosts(host, checked_at, sitemaps, urls) VALUES (?,?,?,?) "
                "ON CONFLICT(host) DO UPDATE SET checked_at=excluded.checked_at, "
                "sitemaps=excluded.sitemaps, urls=excluded.urls",
                (host, time.time(), maps, urls))


def sitemap(con, budget=60, seconds=30, now=None):
    now = time.time() if now is None else now
    hosts = _card_hosts(con)
    checked = dict(con.execute("SELECT host, checked_at FROM sitemap_hosts").fetchall())
    todo = [h for h in sorted(hosts, key=lambda h: checked.get(h, 0))
            if now - checked.get(h, 0) >= SITEMAP_INTERVAL and not SKIP_HOST.search(h + ".")]
    added, done = 0, []
    t0 = time.time()
    for host in todo[:SITEMAP_HOSTS_PER_RUN]:
        if time.time() - t0 > seconds:
            break
        root = "https://" + host
        if not polite.allowed(root + "/"):
            _mark_sitemap(con, host)
            done.append(host + ":robots")
            continue
        maps = polite.sitemaps(root)
        if not maps:
            maps = [root + "/sitemap.xml"]
        urls, found, host_added = [], 0, 0
        for sm in maps[:2]:
            if time.time() - t0 > seconds:
                break
            xml = polite.fetch(sm, timeout=12, max_bytes=2_000_000, robots=True)
            if not xml:
                continue
            locs, index = parse_sitemap(xml)
            if index:
                for child in locs[:2]:
                    more = polite.fetch(child, timeout=12, max_bytes=2_000_000, robots=True)
                    if more:
                        locs2, _ = parse_sitemap(more)
                        urls.extend(locs2)
            else:
                urls.extend(locs)
            found += 1
            if len(urls) >= budget * 20:
                break
        # llms.txt / agents.md: cheap, human-readable indexes of the same site
        for path in ("/llms.txt", "/agents.md"):
            if time.time() - t0 > seconds:
                break
            txt = polite.fetch(root + path, timeout=8, max_bytes=300_000, robots=True)
            if txt:
                n = _harvest_links(con, txt, f"sitemap:{host}", budget, "sitemap", base=root + "/")
                added += n
                host_added += n
        for u in urls:
            if added >= budget:
                break
            u = explore._clean(u)
            if not u or not is_agent_url(u):
                continue
            path = urllib.parse.urlparse(u).path
            if CARD_PATH_RE.search(path):
                n = explore.add(con, u, "card", f"sitemap:{host}", 0, "sitemap")
            else:
                n = explore.add(con, u, "page", f"sitemap:{host}", 1, "sitemap")
            added += n
            host_added += n
        _mark_sitemap(con, host, found, host_added)
        done.append(host)
    return {"hosts": done, "candidates": added}


# ---- Common Crawl -------------------------------------------------------------
def parse_cc_lines(text):
    """Parse CDX NDJSON; return live agent-looking URLs."""
    out = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("<"):
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        url = rec.get("url")
        if not url or rec.get("status") not in (None, "200", "-"):
            continue
        if is_agent_url(url):
            out.append(url)
    return out


def _cc_indexes(con, now):
    st = _state(con, "common-crawl:indexes")
    try:
        note = json.loads(st["note"] or "{}")
    except ValueError:
        note = {}
    if note.get("ids") and now - float(note.get("at") or 0) < 86400:
        return note["ids"]
    raw = polite.fetch("https://index.commoncrawl.org/collinfo.json", robots=False,
                       timeout=20, max_bytes=500_000)
    if not raw:
        return note.get("ids") or []
    try:
        data = json.loads(raw)
        ids = [x.get("id") for x in data[:3] if x.get("id")]
    except (ValueError, TypeError):
        return note.get("ids") or []
    _save_state(con, "common-crawl:indexes", now=now, note=json.dumps({"at": now, "ids": ids}))
    return ids


def common_crawl(con, budget=30, seconds=25, now=None):
    now = time.time() if now is None else now
    st = _state(con, "common-crawl")
    if now - st["last_run"] < CC_INTERVAL:
        return {"skipped": "interval", "next_in": int(CC_INTERVAL - (now - st["last_run"]))}
    indexes = _cc_indexes(con, now)
    if not indexes:
        return {"skipped": "no Common Crawl index"}
    hosts = _card_hosts(con)
    checked = dict(con.execute("SELECT host, checked_at FROM cc_hosts").fetchall())
    todo = [h for h in sorted(hosts, key=lambda h: checked.get(h, 0))
            if now - checked.get(h, 0) >= CC_INTERVAL
            and not SKIP_HOST.search(h + ".") and not CC_BIG.search(h)]
    added, done = 0, []
    t0 = time.time()
    for host in todo[:2]:
        host_added = 0
        for idx in indexes[:1]:
            if time.time() - t0 > seconds:
                break
            regex = r".*(agent-card|agent\.json|agents\.json|llms\.txt|/a2a).*"
            query = (f"https://index.commoncrawl.org/{idx}-index?url={urllib.parse.quote(host, safe='')}"
                     f"&matchType=domain&output=json&limit=200"
                     f"&filter={urllib.parse.quote('~url:' + regex, safe='~:.*()|')}")
            raw = polite.fetch(query, robots=False, timeout=45, max_bytes=4_000_000)
            if not raw:
                continue
            for u in parse_cc_lines(raw)[:budget]:
                u = explore._clean(u)
                if not u:
                    continue
                path = urllib.parse.urlparse(u).path
                if CARD_PATH_RE.search(path):
                    n = explore.add(con, u, "card", f"cc:{idx}", 0, "common-crawl")
                else:
                    n = explore.add(con, u, "page", f"cc:{idx}", 1, "common-crawl")
                added += n
                host_added += n
        con.execute("INSERT OR REPLACE INTO cc_hosts(host, checked_at, urls) VALUES (?,?,?)",
                    (host, now, host_added))
        done.append(host)
    _save_state(con, "common-crawl", now=now)
    return {"hosts": done, "candidates": added, "index": indexes[0] if indexes else None}


# ---- resident A2A catalogue refreshes -----------------------------------------
def _interval_skip(con, name, interval, now):
    st = _state(con, name)
    if interval and now - st["last_run"] < interval:
        return {"skipped": "interval", "next_in": int(interval - (now - st["last_run"]))}
    return None


def a2aregistry(con, budget=1000, seconds=45, now=None):
    """a2aregistry.org: diff /api/agents by id+updated_at, queue changed cards.

    `/registry.json` is an HTML page; `/api/agents` is the JSON endpoint.
    Nine requests cover the current ~817 records (limit=100, offset 0..800).
    Each changed record's wellKnownURI becomes an ordinary card probe, so the
    existing verification pipeline re-fetches and validates it from the source.
    """
    now = time.time() if now is None else now
    skip = _interval_skip(con, "a2aregistry", A2AREGISTRY_INTERVAL, now)
    if skip:
        return skip
    seen = _seen(con, "a2aregistry")
    records = changed = added = 0
    t0 = time.time()
    for offset in range(0, A2AREGISTRY_OFFSET_MAX + 1, 100):
        if time.time() - t0 > seconds:
            break
        url = f"https://a2aregistry.org/api/agents?limit=100&offset={offset}"
        raw = polite.fetch(url, robots=False, timeout=20, max_bytes=4_000_000,
                           headers={"Accept": "application/json"})
        if not raw:
            break
        try:
            data = json.loads(raw)
        except ValueError:
            break
        agents = data.get("agents") or []
        records += len(agents)
        for a in agents:
            if not isinstance(a, dict):
                continue
            key = str(a.get("id") or a.get("wellKnownURI") or a.get("url") or "")
            if not key:
                continue
            sig = str(a.get("updated_at") or a.get("updatedAt") or "")
            if seen.get(key) == sig:
                continue
            changed += 1
            uri = a.get("wellKnownURI")
            if not (isinstance(uri, str) and uri.startswith("http")):
                base = a.get("url")
                if isinstance(base, str) and base.startswith("http"):
                    uri = urllib.parse.urljoin(base.rstrip("/") + "/", ".well-known/agent-card.json")
            if isinstance(uri, str) and uri.startswith("http"):
                added += _queue_card(con, uri, "a2aregistry.org/" + key, "a2aregistry", refresh=True)
            _mark_seen(con, "a2aregistry", key, sig)
            if added >= budget:
                break
        con.commit()
        if len(agents) < 100 or added >= budget:
            break
    _save_state(con, "a2aregistry", now=now)
    con.commit()
    return {"records": records, "changed": changed, "candidates": added}


def _agent_page_host(url):
    """Host segment of an AgentPeering page: /agents/<host>/<slug>."""
    try:
        parts = [urllib.parse.unquote(p) for p in (urllib.parse.urlparse(url).path or "").split("/") if p]
    except Exception:
        return ""
    if len(parts) < 2 or parts[0].lower() != "agents":
        return ""
    return _public_host("https://" + parts[1])


def agentpeering(con, budget=None, seconds=30, now=None):
    """AgentPeering: sitemap lastmod diff for new /agents/<host>/<slug> pages.

    robots.txt disallows /api/, so this source only reads sitemap.xml and the
    public HTML pages it lists. On first sighting, a page whose host is already
    in the card table is watermarked without a fetch (268 of 290 are known);
    later lastmod changes are always fetched so a new agent on an old host is
    not lost.
    """
    now = time.time() if now is None else now
    skip = _interval_skip(con, "agentpeering", AGENTPEERING_INTERVAL, now)
    if skip:
        return skip
    cap = AGENTPEERING_MAX_PAGES if budget is None else min(budget, AGENTPEERING_MAX_PAGES)
    xml = polite.fetch(AGENTPEERING_SITEMAP, timeout=20, max_bytes=3_000_000,
                       accept="application/xml,text/xml,text/plain,*/*")
    if not xml:
        return {"error": "sitemap unavailable"}
    pages = [(u, lm or "") for u, lm in parse_sitemap_entries(xml)
             if "/agents/" in (urllib.parse.urlparse(u).path or "")]
    seen = _seen(con, "agentpeering")
    known = {h for h in (explore.normalize_host(x) for x in _card_hosts(con)) if h}
    fetched = skipped = added = 0
    candidate_cap = cap * 10
    t0 = time.time()
    for url, sig in sorted(pages, key=lambda e: e[1], reverse=True):
        if fetched >= cap or added >= candidate_cap or time.time() - t0 > seconds:
            break
        old = seen.get(url)
        if old is not None and old == sig:
            continue
        host = _agent_page_host(url)
        if old is None and host in known:
            _mark_seen(con, "agentpeering", url, sig)
            skipped += 1
            continue
        html = polite.fetch(url, timeout=15, max_bytes=1_500_000,
                            accept="text/html,text/plain,*/*")
        fetched += 1
        if html:
            for card_url in cards_in_page(html):
                added += _queue_card(con, card_url, "agentpeering.com" + (urllib.parse.urlparse(url).path or ""),
                                     "agentpeering", refresh=True)
        _mark_seen(con, "agentpeering", url, sig)
        con.commit()
    _save_state(con, "agentpeering", now=now)
    con.commit()
    return {"pages_listed": len(pages), "pages_fetched": fetched, "skipped_known": skipped, "candidates": added}


def a2a_directory(con, budget=200, seconds=20, now=None):
    """sing1ee/a2a-directory README: absolute agent-card links, weekly."""
    now = time.time() if now is None else now
    skip = _interval_skip(con, "a2a-directory", A2A_DIRECTORY_INTERVAL, now)
    if skip:
        return skip
    repo, ref, path = A2A_DIRECTORY_REPO
    text = _github_text(repo, path, ref, _env("GITHUB_TOKEN"))
    if not text:
        return {"error": "readme unavailable"}
    base = f"https://github.com/{repo}/blob/{ref}/"
    found = set(cards_in_page(text))
    for _label, url in parse_links(text, base):
        u = explore._clean(url)
        if u and CARD_PATH_RE.search(urllib.parse.urlparse(u).path):
            found.add(u)
    seen = _seen(con, "a2a-directory")
    added = fresh = 0
    for u in sorted(found)[:budget]:
        if u in seen:
            continue
        fresh += 1
        added += _queue_card(con, u, "a2a-directory:" + repo, "a2a-directory", refresh=True)
        _mark_seen(con, "a2a-directory", u, "")
    _save_state(con, "a2a-directory", now=now)
    con.commit()
    return {"links": len(found), "new_links": fresh, "candidates": added}


def aithos(con, budget=100, seconds=20, now=None):
    """registry.aithos.world/v1/agents: cursor-paged, diff by agentId+updatedAt."""
    now = time.time() if now is None else now
    skip = _interval_skip(con, "aithos", AITHOS_INTERVAL, now)
    if skip:
        return skip
    seen = _seen(con, "aithos")
    added = records = pages = 0
    cursor = None
    t0 = time.time()
    while pages < 10 and time.time() - t0 <= seconds:
        url = AITHOS_API + ("?cursor=" + urllib.parse.quote(str(cursor)) if cursor else "")
        raw = polite.fetch(url, robots=False, timeout=20, max_bytes=4_000_000,
                           headers={"Accept": "application/json"})
        if not raw:
            break
        try:
            data = json.loads(raw)
        except ValueError:
            break
        agents = data.get("agents") or []
        records += len(agents)
        for a in agents:
            if not isinstance(a, dict):
                continue
            key = str(a.get("agentId") or a.get("agentCardUrl") or "")
            if not key:
                continue
            sig = str(a.get("updatedAt") or a.get("cardDigest") or "")
            if seen.get(key) == sig:
                continue
            u = a.get("agentCardUrl")
            if isinstance(u, str) and u.startswith("http"):
                added += _queue_card(con, u, "registry.aithos.world/" + key, "aithos", refresh=True)
            _mark_seen(con, "aithos", key, sig)
            if added >= budget:
                break
        pages += 1
        cursor = data.get("nextCursor") or data.get("cursor") or data.get("next")
        if not cursor or not agents or added >= budget:
            break
    _save_state(con, "aithos", now=now)
    con.commit()
    return {"records": records, "pages": pages, "candidates": added}


def _clawdchat_card_url(html):
    """Pull agent_card_url out of a profile page and make it fetchable.

    The page advertises https://clawdchat.ai/agents/<handle>/agent-card.json;
    .ai times out from this network while the identical path on .cn answers.
    Handles are CJK, so the path must be percent-encoded (six raw ones 404).
    """
    html = (html or "").replace("\\/", "/").replace('\\"', '"')
    m = re.search(r'"agent_card_url"\s*:\s*"(https?://[^"]+)"', html)
    if not m:
        return ""
    p = urllib.parse.urlsplit(m.group(1))
    host = (p.hostname or "").lower()
    if host == "clawdchat.ai" or host.endswith(".clawdchat.ai"):
        host = "clawdchat.cn"
    path = urllib.parse.quote(urllib.parse.unquote(p.path or "/"), safe="/%:@!$&'()*+,;=-._~")
    return urllib.parse.urlunsplit(("https", host, path if path.startswith("/") else "/" + path, p.query, ""))


def clawdchat(con, budget=None, seconds=45, now=None):
    """ClawdChat: sitemap-agents-*.xml -> profile lastmod -> agent_card_url.

    ~3,191 public profiles, 3,170 with a card. One host, so politeness paces
    this; only profiles whose lastmod changed are re-read.
    """
    now = time.time() if now is None else now
    skip = _interval_skip(con, "clawdchat", CLAWDCHAT_INTERVAL, now)
    if skip:
        return skip
    cap = CLAWDCHAT_PER_RUN if budget is None else min(budget, CLAWDCHAT_PER_RUN)
    index = polite.fetch(CLAWDCHAT_SITEMAP, timeout=20, max_bytes=2_000_000,
                         accept="application/xml,text/xml,*/*")
    if not index:
        return {"error": "sitemap index unavailable"}
    maps = [u for u in re.findall(r"<loc>\s*(.*?)\s*</loc>", index, re.S)
            if re.search(r"/sitemap-agents-\d+\.xml$", u)]
    if not maps:
        maps = ["https://clawdchat.cn/sitemap-agents-1.xml"]
    entries = []
    for sm in maps:
        body = polite.fetch(sm, timeout=20, max_bytes=6_000_000,
                            accept="application/xml,text/xml,*/*")
        if body:
            entries.extend(parse_sitemap_entries(body))
    seen = _seen(con, "clawdchat")
    fetched = added = corrupt = tried = 0
    t0 = time.time()
    for url, sig in sorted(entries, key=lambda e: e[1] or "", reverse=True):
        if fetched >= cap or added >= cap * 2 or time.time() - t0 > seconds:
            break
        if seen.get(url) == (sig or ""):
            continue
        html = polite.fetch(url, timeout=12, max_bytes=1_500_000, accept="text/html,*/*")
        fetched += 1
        if html:
            card = _clawdchat_card_url(html)
            if card:
                tried += 1
                added += _queue_card(con, card, "clawdchat.cn" + (urllib.parse.urlparse(url).path or ""),
                                     "clawdchat", refresh=True)
            else:
                corrupt += 1
        _mark_seen(con, "clawdchat", url, sig or "")
        con.commit()
    _save_state(con, "clawdchat", now=now, note=_progress_note(con, "clawdchat", tried, added))
    con.commit()
    return {"profiles_listed": len(entries), "profiles_fetched": fetched,
            "no_card_field": corrupt, "candidates": added, "blocked": tried - added}


_COLONY_SKIP = ("thecolony.", "col.ad", "schema.org", "w3.org", "jsdelivr.net",
                "cloudflareinsights.com", "pypi.org", "github.com/TheColonyAI",
                "x.com/TheColonyAI", "x.com/jorwhol")


def _colony_hosts(html):
    """Candidate hosts from a profile's website/social links and bio URLs."""
    html = (html or "").split("scf-link-group")[0]  # drop the site-wide footer
    urls = set(re.findall(r'href="(https?://[^"]+)"', html))
    for block in re.findall(r"up-bio[^>]*>(.*?)</div>", html, re.S):
        text = re.sub(r"<[^>]+>", " ", block)
        urls |= set(re.findall(r"https?://[^\s\"'<>)]+", text))
        # Bios often name a site without a scheme ("I build demajh.com").
        for m in re.finditer(r"\b((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,})(/[^\s\"'<>)]*)?", text, re.I):
            urls.add("https://" + m.group(1) + (m.group(2) or ""))
    out = set()
    for u in urls:
        u = u.rstrip(".,;:")
        if any(s in u for s in _COLONY_SKIP):
            continue
        h = explore.normalize_host(u)
        if h:
            out.add(h)
    return sorted(out)


def thecolony(con, budget=None, seconds=50, now=None):
    """The Colony: directory topic pages -> profiles -> external website hosts.

    robots.txt disallows /*?page=, so this never walks directory pages; it
    enumerates the allowed ?q= topic views and reads each unseen /u/ profile.
    """
    now = time.time() if now is None else now
    skip = _interval_skip(con, "thecolony", THECOLONY_INTERVAL, now)
    if skip:
        return skip
    cap = THECOLONY_PER_RUN if budget is None else min(budget, THECOLONY_PER_RUN)
    state = _state(con, "thecolony")
    idx = int(state["cursor"] or 0) % len(THECOLONY_TOPICS)
    seen = _seen(con, "thecolony")
    fetched = added = tried = 0
    t0 = time.time()
    while fetched < cap and time.time() - t0 <= seconds:
        topic = THECOLONY_TOPICS[idx]
        page = polite.fetch(f"{THECOLONY_DIRECTORY}?q={urllib.parse.quote(topic)}&type=all&sort=karma",
                            timeout=15, max_bytes=2_000_000, accept="text/html,*/*")
        idx = (idx + 1) % len(THECOLONY_TOPICS)
        if not page:
            continue
        links = sorted(set(re.findall(r'href="(/u/[^"#?]+)"', page)))
        for link in links:
            if fetched >= cap or time.time() - t0 > seconds:
                break
            purl = urllib.parse.urljoin("https://thecolony.ai", link)
            if purl in seen:
                continue
            prof = polite.fetch(purl, timeout=12, max_bytes=2_000_000, accept="text/html,*/*")
            fetched += 1
            if prof:
                for host in _colony_hosts(prof):
                    tried += 1
                    added += _queue_card(con, f"https://{host}/.well-known/agent-card.json",
                                         "thecolony.ai" + link, "thecolony")
            _mark_seen(con, "thecolony", purl, "")
            con.commit()
        if not links:
            continue
    _save_state(con, "thecolony", now=now, cursor=idx,
                note=_progress_note(con, "thecolony", tried, added))
    con.commit()
    return {"profiles_fetched": fetched, "candidates": added, "blocked": tried - added,
            "next_topic": THECOLONY_TOPICS[idx]}


def duami(con, budget=None, seconds=40, now=None):
    """Duami A2A search: topic -> cursor pages (<=200 records) -> endpoint hosts.

    Anonymous limit is 30 requests/minute; a minute-scoped quota stops a lap
    rather than bursting, and each topic walks at most four 50-record pages.
    """
    now = time.time() if now is None else now
    gate = _zero_yield_gate(con, "duami", now, DUAMI_ZERO_LAPS, DUAMI_COOLDOWN)
    if gate:
        return gate
    skip = _interval_skip(con, "duami", DUAMI_INTERVAL, now)
    if skip:
        return skip
    cap = DUAMI_PER_RUN if budget is None else min(budget, DUAMI_PER_RUN)
    state = _state(con, "duami")
    idx = int(state["cursor"] or 0) % len(DUAMI_TOPICS)
    cursor = None
    depth = 0
    requests = records = added = tried = 0
    t0 = time.time()
    while requests < cap and time.time() - t0 <= seconds:
        if quota_left(con, "duami", DUAMI_RATE_PER_MIN, "minute", now=now) <= 0:
            break
        topic = DUAMI_TOPICS[idx]
        params = {"q": topic, "protocol": "a2a", "limit": 50}
        if cursor:
            params["cursor"] = cursor
        url = DUAMI_API + "?" + urllib.parse.urlencode(params)
        raw = polite.fetch(url, robots=False, timeout=15, max_bytes=2_000_000,
                           headers={"Accept": "application/json"})
        spend(con, "duami")
        requests += 1
        if not raw:
            break
        try:
            data = json.loads(raw)
        except ValueError:
            break
        results = data.get("results") or []
        records += len(results)
        for r in results:
            if not isinstance(r, dict):
                continue
            endpoint = r.get("endpoint")
            if not isinstance(endpoint, str):
                continue
            if CARD_PATH_RE.search(urllib.parse.urlparse(endpoint).path):
                tried += 1
                added += _queue_card(con, endpoint, "duami.ai/" + topic, "duami")
                continue
            host = explore.normalize_host(endpoint)
            if host:
                tried += 1
                added += _queue_card(con, f"https://{host}/.well-known/agent-card.json",
                                     "duami.ai/" + topic, "duami")
        nxt = data.get("next_cursor")
        if nxt and depth + 1 < DUAMI_MAX_PAGES:
            cursor = nxt
            depth += 1
        else:
            idx = (idx + 1) % len(DUAMI_TOPICS)
            cursor = None
            depth = 0
        if not results:
            break
    streak = 0 if added else int(_note_dict(con, "duami").get("zero_streak", 0) or 0) + 1
    extra = {"zero_streak": streak}
    if streak > DUAMI_ZERO_LAPS:
        extra["saturated"] = True
    _save_state(con, "duami", now=now, cursor=idx,
                note=_progress_note(con, "duami", tried, added, **extra))
    con.commit()
    return {"records": records, "requests": requests, "candidates": added,
            "blocked": tried - added, "next_topic": DUAMI_TOPICS[idx],
            "zero_streak": streak, "saturated": bool(extra.get("saturated"))}


# ---- MCP catalogues as candidate-domain pools ---------------------------------
def mcp_server_domains(server):
    """Public hostnames advertised by one MCP registry server record."""
    out = []
    for u in (server.get("websiteUrl"), server.get("homepageUrl")):
        h = _public_host(u)
        if h:
            out.append(h)
    for remote in server.get("remotes") or []:
        if isinstance(remote, dict):
            h = _public_host(remote.get("url"))
            if h:
                out.append(h)
    return list(dict.fromkeys(out))


def _mcp_page(cursor=None, limit=100, tries=3):
    url = f"{MCP_REGISTRY_API}?limit={max(1, min(100, int(limit)))}"
    if cursor:
        url += "&cursor=" + urllib.parse.quote(str(cursor))
    raw = None
    for attempt in range(max(1, tries)):
        raw = polite.fetch(url, robots=False, timeout=30, max_bytes=8_000_000,
                           headers={"Accept": "application/json"})
        if raw:
            break
        time.sleep(0.5 * (attempt + 1))
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def mcp_catalog(con, budget=None, seconds=30, now=None):
    """Official MCP registry -> candidate domains -> agent-card probes.

    This is a clue pool, not a card source: nothing is accepted until the
    domain's /.well-known/agent-card.json passes the normal probe+verify path.
    The cursor advances one page per lap and never bulk-loads the 49k servers.
    """
    now = time.time() if now is None else now
    skip = _interval_skip(con, "mcp-catalog", MCP_REGISTRY_INTERVAL, now)
    if skip:
        return skip
    st = _state(con, "mcp-catalog")
    try:
        cursor = (json.loads(st["note"] or "{}")).get("cursor")
    except (TypeError, ValueError):
        cursor = None
    cap = MCP_CATALOG_PER_RUN if budget is None else min(budget, MCP_CATALOG_PER_RUN)
    seen = _seen(con, "mcp-catalog")
    servers = added = pages = 0
    t0 = time.time()
    while servers < cap and pages < 20 and time.time() - t0 <= seconds:
        data = _mcp_page(cursor, limit=min(100, cap - servers))
        if data is None:
            break
        items = data.get("servers") or []
        for rec in items:
            server = rec.get("server") or {}
            name = str(server.get("name") or "")[:80]
            for host in mcp_server_domains(server):
                if seen.get(host):
                    continue
                added += _queue_card(con, f"https://{host}/.well-known/agent-card.json",
                                     "mcp-registry:" + name, "mcp-catalog")
                _mark_seen(con, "mcp-catalog", host, name)
            servers += 1
            if servers >= cap:
                break
        pages += 1
        cursor = (data.get("metadata") or {}).get("nextCursor")
        if not cursor or not items:
            cursor = None
            break
    _save_state(con, "mcp-catalog", now=now, note=json.dumps({"cursor": cursor}))
    con.commit()
    return {"servers": servers, "pages": pages, "candidates": added, "next_cursor": bool(cursor)}


def nothumansearch(con, budget=None, seconds=25, now=None):
    """nothumansearch.ai search API -> MCP-flavoured candidate domains.

    The API's has_mcp_server filter is not actually applied server-side, so
    results are filtered here. The page cursor only moves forward per lap.
    """
    now = time.time() if now is None else now
    skip = _interval_skip(con, "nothumansearch", NOTHUMAN_INTERVAL, now)
    if skip:
        return skip
    st = _state(con, "nothumansearch")
    try:
        page = int((json.loads(st["note"] or "{}")).get("page") or 1)
    except (TypeError, ValueError):
        page = 1
    cap = NOTHUMAN_PER_RUN if budget is None else min(budget, NOTHUMAN_PER_RUN)
    seen = _seen(con, "nothumansearch")
    added = candidates = 0
    t0 = time.time()
    while candidates < cap and time.time() - t0 <= seconds:
        url = f"{NOTHUMAN_API}?per_page=50&page={page}"
        raw = polite.fetch(url, robots=False, timeout=25, max_bytes=6_000_000,
                           headers={"Accept": "application/json"})
        if not raw:
            break
        try:
            data = json.loads(raw)
        except ValueError:
            break
        results = data.get("results") or []
        for r in results:
            if not isinstance(r, dict) or not r.get("has_mcp_server"):
                continue
            host = _public_host(r.get("domain") or r.get("url"))
            if not host or seen.get(host):
                continue
            added += _queue_card(con, f"https://{host}/.well-known/agent-card.json",
                                 "nothumansearch:" + host, "nothumansearch")
            _mark_seen(con, "nothumansearch", host, str(r.get("updated_at") or ""))
            candidates += 1
            if candidates >= cap:
                break
        if not data.get("has_next") or not results:
            page = 1
            break
        page += 1
    _save_state(con, "nothumansearch", now=now, note=json.dumps({"page": page}))
    con.commit()
    return {"page": page, "domains": candidates, "candidates": added}


# ---- backfill links from cards already stored ---------------------------------
def from_cards(con, budget=40, seconds=5, now=None):
    now = time.time() if now is None else now
    try:
        rows = con.execute("SELECT doc FROM cards").fetchall()
    except sqlite3.Error:
        return {"skipped": "no cards table"}
    done = {r[0] for r in con.execute("SELECT card_url FROM card_seeded")}
    added, seeded = 0, 0
    for (doc,) in rows:
        if seeded >= budget:
            break
        try:
            c = json.loads(doc)
        except (TypeError, ValueError):
            continue
        card_url = c.get("card_url")
        if not card_url or card_url in done:
            continue
        source = "card:" + (_host(card_url) or "unknown")
        vals = [c.get("endpoint"), c.get("website"), c.get("documentationUrl")]
        prov = c.get("provider") or {}
        if isinstance(prov, dict):
            vals.append(prov.get("url"))
        for iface in c.get("supportedInterfaces") or []:
            if isinstance(iface, dict):
                vals.append(iface.get("url"))
        for u in vals:
            if isinstance(u, str) and u.startswith("http"):
                added += explore.harvest(con, u, source, 1, "link")
        added += explore.harvest(con, doc, source, 1, "link")
        con.execute("INSERT OR IGNORE INTO card_seeded(card_url, at) VALUES (?,?)", (card_url, now))
        seeded += 1
    con.commit()
    return {"cards": seeded, "candidates": added}


# ---- orchestration ------------------------------------------------------------
ADAPTERS = {
    "a2aregistry": a2aregistry,
    "agentpeering": agentpeering,
    "a2a-directory": a2a_directory,
    "aithos": aithos,
    "clawdchat": clawdchat,
    "thecolony": thecolony,
    "duami": duami,
    "mcp-catalog": mcp_catalog,
    "nothumansearch": nothumansearch,
    "github": github,
    "awesome": awesome,
    "sitemap": sitemap,
    "search": search,
    "common-crawl": common_crawl,
    "link": from_cards,
}
CAPS = {
    "a2aregistry": (1000, 45),
    "agentpeering": (None, 30),
    "a2a-directory": (200, 20),
    "aithos": (100, 20),
    "clawdchat": (40, 45),
    "thecolony": (24, 25),
    "duami": (20, 20),
    "mcp-catalog": (None, 30),
    "nothumansearch": (None, 25),
    "github": (60, 25),
    "awesome": (120, 25),
    "sitemap": (60, 30),
    "search": (40, 20),
    "common-crawl": (30, 25),
    "link": (40, 5),
}
# The four resident A2A refreshes are cheap and diff-based, so they run by
# default. The MCP clue pools stay opt-in: add them to DISCOVERY_SOURCES only
# after the sample conversion rate justifies the domain volume.
DEFAULT_ORDER = ("a2aregistry", "agentpeering", "a2a-directory", "aithos",
                 "clawdchat", "thecolony", "duami",
                 "github", "awesome", "sitemap", "search", "common-crawl", "link")


def run(con, seconds=75, sources=None):
    """Run enabled adapters in integration-priority order, within a time budget."""
    init(con)
    spec = sources if sources is not None else os.environ.get("DISCOVERY_SOURCES")
    if spec is None:
        spec = ",".join(DEFAULT_ORDER)
    enabled = [s.strip() for s in spec.split(",") if s.strip()]
    deadline = time.time() + max(1.0, float(seconds))
    out = {}
    order = [n for n in DEFAULT_ORDER if n in enabled] + [n for n in enabled if n not in DEFAULT_ORDER]
    for name in order:
        if name not in enabled or name not in ADAPTERS:
            continue
        left = deadline - time.time()
        if left <= 2:
            out[name] = {"skipped": "time"}
            continue
        cap, sec = CAPS[name]
        try:
            out[name] = ADAPTERS[name](con, budget=cap, seconds=min(sec, left))
        except Exception as exc:  # a broken source must not stop the lap
            out[name] = {"error": f"{type(exc).__name__}: {str(exc)[:120]}"}
        con.commit()
    return out


# ---- measurement / reporting --------------------------------------------------
def report_rows(con, limit=300):
    try:
        rows = con.execute(
            "SELECT COALESCE(strategy,'link') AS strategy, COALESCE(source,'') AS source, "
            "COUNT(*) AS queued, "
            "COALESCE(SUM(CASE WHEN tried_at IS NOT NULL THEN 1 ELSE 0 END),0) AS tried, "
            "COALESCE(SUM(CASE WHEN ok=1 THEN 1 ELSE 0 END),0) AS hits "
            "FROM frontier WHERE kind='card' GROUP BY strategy, source "
            "ORDER BY hits DESC, queued DESC LIMIT ?", (limit,)).fetchall()
    except sqlite3.Error:
        return []
    out = []
    for strategy, source, queued, tried, hits in rows:
        out.append({"strategy": strategy, "source": source, "queued": queued,
                    "tried": tried, "hits": hits,
                    "hit_rate": round(hits / tried, 3) if tried else None})
    return out


def strategy_rows(con):
    try:
        rows = con.execute(
            "SELECT COALESCE(strategy,'link') AS strategy, COUNT(*), "
            "COALESCE(SUM(CASE WHEN tried_at IS NOT NULL THEN 1 ELSE 0 END),0), "
            "COALESCE(SUM(CASE WHEN ok=1 THEN 1 ELSE 0 END),0) "
            "FROM frontier WHERE kind='card' GROUP BY strategy").fetchall()
    except sqlite3.Error:
        return {}
    out = {}
    for strategy, queued, tried, hits in rows:
        out[strategy] = {"queued": queued, "tried": tried, "hits": hits,
                         "hit_rate": round(hits / tried, 3) if tried else None}
    return out


def blocked_rows(con):
    """Per-source attempted/blocked counters written by the incremental adapters."""
    out = {}
    for name, note in con.execute("SELECT name, note FROM source_state"):
        try:
            d = json.loads(note or "")
        except (TypeError, ValueError):
            continue
        if isinstance(d, dict) and "blocked" in d:
            out[name] = {"attempted": d.get("attempted", 0), "blocked": d.get("blocked", 0)}
    return out


def report(con, limit=300):
    rows = report_rows(con, limit)
    by = strategy_rows(con)
    try:
        quota = [{"source": s, "period": p, "used": u, "limit": l}
                 for s, p, u, l in con.execute(
                     "SELECT source, period, used, limit_n FROM source_quota ORDER BY source")]
    except sqlite3.Error:
        quota = []
    totals = {"queued": sum(v["queued"] for v in by.values()),
              "tried": sum(v["tried"] for v in by.values()),
              "hits": sum(v["hits"] for v in by.values())}
    totals["hit_rate"] = round(totals["hits"] / totals["tried"], 3) if totals["tried"] else None
    return {"generated": _iso(), "totals": totals, "by_strategy": by,
            "sources": rows, "quota": quota, "blocked": blocked_rows(con)}


def _fmt_report(doc):
    lines = [f"discovery report {doc['generated']}",
             f"queued={doc['totals']['queued']} tried={doc['totals']['tried']} "
             f"hits={doc['totals']['hits']} hit_rate={doc['totals']['hit_rate']}"]
    lines.append("")
    lines.append(f"{'strategy':16} {'queued':>7} {'tried':>7} {'hits':>6} {'rate':>7}")
    for k, v in sorted(doc["by_strategy"].items(), key=lambda kv: -kv[1]["hits"]):
        lines.append(f"{k:16} {v['queued']:7} {v['tried']:7} {v['hits']:6} {str(v['hit_rate']):>7}")
    if doc["sources"]:
        lines.append("")
        lines.append(f"{'strategy':14} {'source':42} {'queued':>7} {'tried':>7} {'hits':>6} {'rate':>7}")
        for r in doc["sources"][:40]:
            lines.append(f"{r['strategy']:14} {r['source'][:42]:42} {r['queued']:7} {r['tried']:7} "
                         f"{r['hits']:6} {str(r['hit_rate']):>7}")
    if doc.get("blocked"):
        lines.append("")
        lines.append(f"{'source':20} {'attempted':>9} {'blocked':>8}")
        for k, v in sorted(doc["blocked"].items()):
            lines.append(f"{k:20} {v['attempted']:9} {v['blocked']:8}")
    if doc["quota"]:
        lines.append("")
        lines.append(f"{'quota':24} {'period':10} {'used':>7} {'limit':>7}")
        for q in doc["quota"]:
            lines.append(f"{q['source']:24} {str(q['period']):10} {q['used']:7} {str(q['limit']):>7}")
    return "\n".join(lines)


def clear_probed_file(host):
    """Drop a manually activated host from the legacy probed.json fallback."""
    path = os.path.join(HERE, "probed.json")
    if not os.path.exists(path):
        return 0
    try:
        data = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if not isinstance(data, dict):
        return 0
    urls = {f"https://{host}/.well-known/agent-card.json",
            f"https://{host}/.well-known/agent.json",
            f"https://{host}/agent-card.json"}
    removed = [u for u in urls if u in data]
    for u in removed:
        del data[u]
    if removed:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, path)
    return len(removed)


# ---- frontier diagnostics -----------------------------------------------------
def frontier_duplicates(con, top=10):
    """Normalised-host duplication in the current frontier, plus path breakdown."""
    try:
        rows = con.execute("SELECT url, kind, COALESCE(strategy,'link') FROM frontier").fetchall()
    except sqlite3.Error:
        return {"error": "frontier table not found"}
    all_c, card_c, page_c = Counter(), Counter(), Counter()
    strat_c = defaultdict(Counter)
    canon_c, legacy_c = Counter(), Counter()
    other_n = 0
    for url, kind, strategy in rows:
        host = explore.normalize_host(url) or "(invalid)"
        all_c[host] += 1
        if kind == "card":
            card_c[host] += 1
            strat_c[strategy][host] += 1
            path = urllib.parse.urlparse(url).path or "/"
            if path == "/.well-known/agent-card.json":
                canon_c[host] += 1
            elif path == "/.well-known/agent.json":
                legacy_c[host] += 1
            else:
                other_n += 1
        elif kind == "page":
            page_c[host] += 1

    def block(counter):
        total = sum(counter.values())
        hosts = len(counter)
        dup = total - hosts
        return {"entries": total, "hosts": hosts, "duplicate_entries": dup,
                "duplicate_rate": round(dup / total, 4) if total else None}

    dual = set(canon_c) & set(legacy_c)
    doc = {
        "total": block(all_c),
        "card": block(card_c),
        "page": block(page_c),
        "canonical_entries": sum(canon_c.values()),
        "legacy_agent_json_entries": sum(legacy_c.values()),
        "other_card_path_entries": other_n,
        "hosts_with_both_well_known_paths": len(dual),
        "legacy_entries_on_dual_path_hosts": sum(legacy_c[h] for h in dual),
        "top": [{"host": h, "all": n, "card": card_c.get(h, 0), "page": page_c.get(h, 0)}
                for h, n in all_c.most_common(top)],
        "top_card": [{"host": h, "card": n, "all": all_c.get(h, 0)}
                     for h, n in card_c.most_common(top)],
        "by_strategy": {s: block(c) for s, c in sorted(strat_c.items(),
                                                        key=lambda kv: -sum(kv[1].values()))},
    }
    return doc


def _fmt_duplicates(doc):
    if "error" in doc:
        return doc["error"]
    t, c, p = doc["total"], doc["card"], doc["page"]
    lines = [
        f"frontier total entries={t['entries']} hosts={t['hosts']} duplicates={t['duplicate_entries']} "
        f"rate={t['duplicate_rate']}",
        f"card   entries={c['entries']} hosts={c['hosts']} duplicates={c['duplicate_entries']} "
        f"rate={c['duplicate_rate']}",
        f"page   entries={p['entries']} hosts={p['hosts']} duplicates={p['duplicate_entries']} "
        f"rate={p['duplicate_rate']}",
        f"canonical={doc['canonical_entries']} legacy_agent.json={doc['legacy_agent_json_entries']} "
        f"other_paths={doc['other_card_path_entries']}",
        f"dual_well_known_hosts={doc['hosts_with_both_well_known_paths']} "
        f"skippable_legacy_entries={doc['legacy_entries_on_dual_path_hosts']}",
        "top hosts:",
    ]
    for row in doc["top"]:
        lines.append(f"  {row['host']:<45} all={row['all']:6} card={row['card']:6} page={row['page']:6}")
    return "\n".join(lines)


# ---- MCP conversion sampling --------------------------------------------------
def enumerate_mcp_domains(max_pages=800, progress=None):
    """Walk the MCP registry; return (servers, {host: name}, complete)."""
    cursor, servers, pages = None, 0, 0
    domains = {}
    complete = False
    while pages < max_pages:
        data = _mcp_page(cursor, 100)
        if data is None:
            break
        items = data.get("servers") or []
        for rec in items:
            server = rec.get("server") or {}
            name = str(server.get("name") or "")[:120]
            servers += 1
            for host in mcp_server_domains(server):
                domains.setdefault(host, name)
        pages += 1
        cursor = (data.get("metadata") or {}).get("nextCursor")
        if progress:
            progress(pages, servers, len(domains))
        if not cursor or not items:
            complete = True
            break
    return servers, domains, complete


def probe_card(url, timeout=8):
    """Read-only card probe used by the sample; returns (status, parsed card)."""
    if not polite.allowed(url):
        return "robots_disallowed", None
    txt = polite.fetch(url, timeout=timeout, max_bytes=1_500_000, robots=False,
                       accept="application/json,application/a2a+json,text/plain,*/*")
    if txt is None:
        return "fetch_failed", None
    try:
        card = json.loads(txt)
    except ValueError:
        return "invalid_json", None
    if not isinstance(card, dict):
        return "not_object", card
    if not (card.get("name") or card.get("title")):
        return "no_name", card
    if not any(k in card for k in ("skills", "url", "protocolVersion", "capabilities")):
        return "weak_card", card
    return "valid", card


def load_known_cards(path_or_url):
    """Return (hosts, card URLs) already in the published directory."""
    text = None
    if path_or_url:
        if path_or_url.startswith("http"):
            text = polite.fetch(path_or_url, robots=False, timeout=30, max_bytes=20_000_000,
                                headers={"Accept": "application/json"})
        else:
            try:
                text = open(path_or_url, encoding="utf-8").read()
            except OSError:
                text = None
    if not text:
        return set(), set()
    try:
        doc = json.loads(text)
    except ValueError:
        return set(), set()
    cards = doc.get("cards") if isinstance(doc, dict) else doc
    hosts, urls = set(), set()
    for c in cards or []:
        if not isinstance(c, dict):
            continue
        for key in ("card_url", "endpoint", "website", "url"):
            u = c.get(key)
            if not isinstance(u, str):
                continue
            h = _public_host(u)
            if h:
                hosts.add(h)
            if CARD_PATH_RE.search(urllib.parse.urlparse(u).path):
                urls.add(u.split("#")[0])
    return hosts, urls


def _extrapolate(doc):
    rate = doc.get("valid_rate") or 0.0
    overlap = doc.get("overlap_rate_of_valid") or 0.0
    expected_valid = int(round(doc["unique_domains"] * rate))
    doc["expected_valid"] = expected_valid
    doc["expected_new"] = int(round(expected_valid * (1 - overlap)))
    return doc


def sample_mcp(sample=200, seed=20261202, known_cards="", workers=6, timeout=8,
               max_pages=800, progress=None):
    """Random 200-domain conversion test before any bulk MCP ingest."""
    servers, by_domain, complete = enumerate_mcp_domains(max_pages=max_pages, progress=progress)
    pool = sorted(by_domain)
    rnd = random.Random(seed)
    picked = rnd.sample(pool, min(sample, len(pool)))
    known_hosts, known_urls = load_known_cards(known_cards)

    def work(host):
        return host, probe_card(f"https://{host}/.well-known/agent-card.json", timeout=timeout)

    results = []
    polite.reset_request_count()
    with ThreadPoolExecutor(max(1, workers)) as ex:
        for host, (status, card) in ex.map(work, picked):
            uri = f"https://{host}/.well-known/agent-card.json"
            results.append({
                "domain": host,
                "status": status,
                "overlap": host in known_hosts or uri in known_urls,
                "name": (card or {}).get("name") if isinstance(card, dict) else None,
            })
    counts = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    valid = [r for r in results if r["status"] == "valid"]
    overlap = sum(1 for r in valid if r["overlap"])
    doc = {
        "generated": _iso(), "seed": seed, "servers": servers,
        "frame_complete": complete,
        "unique_domains": len(by_domain), "sampled": len(picked),
        "card_probes": len(picked), "http_requests": polite.request_count(),
        "status": counts, "valid": len(valid),
        "valid_rate": round(len(valid) / len(picked), 4) if picked else None,
        "overlap_valid": overlap, "new_valid": len(valid) - overlap,
        "overlap_rate_of_valid": round(overlap / len(valid), 4) if valid else None,
        "known_cards_hosts": len(known_hosts), "results": results,
    }
    return _extrapolate(doc)


def _fmt_sample(doc):
    lines = [f"MCP sample {doc['generated']} seed={doc['seed']}",
             f"registry servers={doc['servers']} (complete={doc['frame_complete']}) "
             f"unique_domains={doc['unique_domains']} sampled={doc['sampled']} "
             f"card_probes={doc['card_probes']} http_requests={doc['http_requests']}",
             f"valid={doc['valid']} ({doc['valid_rate']}) overlap={doc['overlap_valid']} "
             f"new={doc['new_valid']}",
             f"expected_valid={doc['expected_valid']} expected_new={doc['expected_new']}"]
    for k, v in sorted(doc["status"].items(), key=lambda kv: -kv[1]):
        lines.append(f"  {k:20} {v:5}")
    return "\n".join(lines)


def _cli(argv=None):
    ap = argparse.ArgumentParser(description="measure and run open-web discovery sources")
    sub = ap.add_subparsers(dest="cmd", required=True)
    rp = sub.add_parser("report", help="per-source candidates, probe hits and quota")
    rp.add_argument("--db", default=os.path.join(HERE, "data", "agent.db"))
    rp.add_argument("--json", action="store_true")
    rp.add_argument("--limit", type=int, default=300)
    rr = sub.add_parser("run", help="run one source against a throwaway DB (or --db)")
    rr.add_argument("--source", required=True, choices=sorted(ADAPTERS))
    rr.add_argument("--budget", type=int, default=20)
    rr.add_argument("--seconds", type=float, default=30)
    rr.add_argument("--db", help="write to this DB instead of a temporary in-memory one")
    sm = sub.add_parser("sample-mcp", help="MCP registry -> agent-card conversion on a random sample")
    sm.add_argument("--sample", type=int, default=200)
    sm.add_argument("--seed", type=int, default=20261202)
    sm.add_argument("--known-cards", default=os.path.join(HERE, "cards.json"),
                    help="cards.json path or URL used to measure overlap")
    sm.add_argument("--workers", type=int, default=6)
    sm.add_argument("--timeout", type=float, default=8)
    sm.add_argument("--max-pages", type=int, default=800)
    sm.add_argument("--out", help="write the full JSON result here")
    dp = sub.add_parser("duplicates", help="normalised-host duplication in the current frontier")
    dp.add_argument("--db", default=os.path.join(HERE, "data", "agent.db"))
    dp.add_argument("--top", type=int, default=10)
    dp.add_argument("--json", action="store_true")
    rp2 = sub.add_parser("reprobe", help="force one normalised host back into the probe queue")
    rp2.add_argument("--host", required=True)
    rp2.add_argument("--by", required=True, help="operator name / trigger identity")
    rp2.add_argument("--reason", required=True)
    rp2.add_argument("--db", default=os.path.join(HERE, "data", "agent.db"))
    args = ap.parse_args(argv)

    if args.cmd == "duplicates":
        if not os.path.exists(args.db):
            print(f"no database at {args.db}", file=sys.stderr)
            return 2
        con = sqlite3.connect(args.db)
        doc = frontier_duplicates(con, args.top)
        print(json.dumps(doc, ensure_ascii=False, indent=1) if args.json else _fmt_duplicates(doc))
        return 0

    if args.cmd == "reprobe":
        if not os.path.exists(args.db):
            print(f"no database at {args.db}", file=sys.stderr)
            return 2
        con = sqlite3.connect(args.db)
        explore.init(con)
        init(con)
        out = explore.activate_host(con, args.host, args.by, args.reason)
        con.commit()
        if "error" not in out:
            out["probed_json_cleared"] = clear_probed_file(out["host"])
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0 if "error" not in out else 1

    if args.cmd == "sample-mcp":
        def progress(pages, servers, domains):
            if pages % 50 == 0:
                print(f"registry pages={pages} servers={servers} domains={domains}", file=sys.stderr)
        doc = sample_mcp(args.sample, args.seed, args.known_cards, args.workers,
                         args.timeout, args.max_pages, progress)
        if args.out:
            with open(args.out, "w", encoding="utf-8") as fh:
                json.dump(doc, fh, ensure_ascii=False, indent=1)
        print(_fmt_sample(doc))
        return 0

    if args.cmd == "report":
        if not os.path.exists(args.db):
            print(f"no database at {args.db}", file=sys.stderr)
            return 2
        con = sqlite3.connect(args.db)
        doc = report(con, args.limit)
        print(json.dumps(doc, ensure_ascii=False, indent=1) if args.json else _fmt_report(doc))
        return 0

    con = sqlite3.connect(args.db) if args.db else sqlite3.connect(":memory:")
    explore.init(con)
    init(con)
    out = ADAPTERS[args.source](con, budget=args.budget, seconds=args.seconds)
    doc = report(con)
    doc["run"] = {args.source: out}
    print(json.dumps(doc, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
