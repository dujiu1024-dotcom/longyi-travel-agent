"""Startup research: find funded startups (angel/seed, Series A-D) around the world from news,
work out what they do, how they partner and how they win customers, and whether they run their own
A2A agent. Startups with an agent get queued (strategy "startup") so the normal pipeline adds their
card and says hello; the card and the company are bound together in the exports.

Runs inside exchange.py's lap, at most once every 15 minutes, with a hard time budget.
Sources: Google News RSS search (rotating stage x region queries, ~2 per run) and a few publisher RSS feeds.
State lives in data/agent.db (tables startups, news_seen, startup_meta)."""
import hashlib, html, json, os, re, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
EVERY = int(os.environ.get("STARTUP_EVERY", str(15 * 60)))
BROWSER = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36",
           "Accept-Language": "en-US,en;q=0.8,zh-CN;q=0.6"}
AGENT_UA = {"User-Agent": "LongyiNetworkCruiser/1.2 (+https://longyi-travel-agent.netlify.app/api)", "Accept": "application/json"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS startups (domain TEXT PRIMARY KEY, name TEXT, country TEXT, stage TEXT, amount TEXT, announced TEXT,
   headline TEXT, news_url TEXT, website TEXT, business_zh TEXT, business_en TEXT, partnership_zh TEXT, partnership_en TEXT,
   acquisition_zh TEXT, acquisition_en TEXT, agent_card TEXT, agent_checked_at REAL, added_at REAL, doc TEXT);
CREATE TABLE IF NOT EXISTS news_seen (id TEXT PRIMARY KEY, at REAL);
CREATE TABLE IF NOT EXISTS startup_meta (k TEXT PRIMARY KEY, v TEXT);
"""
STAGES = ("angel", "A", "B", "C", "D")
STAGE_EN = {"angel": '("seed round" OR "pre-seed" OR "angel round")', "A": '"Series A"', "B": '"Series B"', "C": '"Series C"', "D": '"Series D"'}
STAGE_CN = {"angel": "天使轮 融资", "A": "A轮融资", "B": "B轮融资", "C": "C轮融资", "D": "D轮融资"}
STAGE_JA = {"angel": "シード 資金調達", "A": "シリーズA 資金調達", "B": "シリーズB 資金調達", "C": "シリーズC 資金調達", "D": "シリーズD 資金調達"}
STAGE_KO = {"angel": "시드 투자 유치", "A": "시리즈A 투자 유치", "B": "시리즈B 투자 유치", "C": "시리즈C 투자 유치", "D": "시리즈D 투자 유치"}
# region -> (edition hl, gl, ceid, extra words for the query, query builder)
REGIONS = [
    ("US", "en-US", "US", "US:en", ""), ("GB", "en-GB", "GB", "GB:en", ""), ("IN", "en-IN", "IN", "IN:en", ""),
    ("SG", "en-SG", "SG", "SG:en", ""), ("AU", "en-AU", "AU", "AU:en", ""), ("CA", "en-CA", "CA", "CA:en", ""),
    ("CN", "zh-CN", "CN", "CN:zh-Hans", "cn"), ("DE", "en-US", "US", "US:en", "German startup"), ("FR", "en-US", "US", "US:en", "French startup"),
    ("JP", "ja", "JP", "JP:ja", "ja"), ("KR", "ko", "KR", "KR:ko", "ko"), ("BR", "en-US", "US", "US:en", "Brazilian startup"),
    ("NG", "en-NG", "NG", "NG:en", ""), ("KE", "en-KE", "KE", "KE:en", ""), ("AE", "en-AE", "AE", "AE:en", ""),
    ("IL", "en-IL", "IL", "IL:en", ""), ("ID", "en-ID", "ID", "ID:en", ""),
]
FEEDS = ["https://techcrunch.com/category/venture/feed/", "https://news.crunchbase.com/feed/", "https://tech.eu/feed/",
         "https://inc42.com/buzz/feed/", "https://techcabal.com/feed/", "https://betakit.com/feed/"]
FUNDING = re.compile(r"rais|series [a-d]\b|seed|pre-seed|angel|funding|round|融资|轮|資金調達|シリーズ|투자|시리즈", re.I)
NOT_SITE = re.compile(r"(^|\.)(linkedin|crunchbase|pitchbook|wikipedia|prnewswire|businesswire|globenewswire|morningstar|techcrunch|yahoo|x|twitter|"
                      r"facebook|instagram|youtube|tiktok|bloomberg|reuters|forbes|cbinsights|tracxn|zoominfo|dealroom|apollo|rocketreach|glassdoor|"
                      r"indeed|wellfound|angel|f6s|owler|craft|g2|capterra|medium|substack|github|google|bing|msn|apple|amazon|baidu|qq|sohu|163|"
                      r"sina|36kr|qcc|tianyancha|aiqicha|zhihu|weibo|news|reddit|bilibili|support|docs)\.", re.I)

def init(con):
    con.executescript(SCHEMA)
    con.execute("INSERT OR IGNORE INTO strategy(name) VALUES ('startup')") if con.execute(
        "SELECT 1 FROM sqlite_master WHERE name='strategy'").fetchone() else None

def _meta(con, k, v=None):
    if v is None:
        r = con.execute("SELECT v FROM startup_meta WHERE k=?", (k,)).fetchone(); return r[0] if r else None
    con.execute("INSERT OR REPLACE INTO startup_meta VALUES (?,?)", (k, str(v)))

def _get(url, timeout=10, headers=BROWSER, limit=600_000):
    try:
        r = urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout)
        return r.geturl(), r.headers.get("Content-Type", ""), r.read(limit).decode("utf-8", "replace")
    except Exception:
        return None, None, None

def _host(u):
    try: return (urllib.parse.urlparse(u).hostname or "").lower()
    except Exception: return ""

def _root(host):
    h = host[4:] if host.startswith("www.") else host
    return h

def _slug(s): return re.sub(r"[^a-z0-9]", "", (s or "").lower())

# ---------- 1. news ----------
def queries(con, n=2):
    """Rotate through every stage x region pair, n per run."""
    combos = [(s, r) for r in REGIONS for s in STAGES]
    i = int(_meta(con, "query_i") or 0)
    out = []
    for k in range(n):
        stage, (cc, hl, gl, ceid, extra) = combos[(i + k) % len(combos)]
        if extra == "cn": q = STAGE_CN[stage]
        elif extra == "ja": q = STAGE_JA[stage]
        elif extra == "ko": q = STAGE_KO[stage]
        else: q = f"{STAGE_EN[stage]} raises startup {extra}".strip()
        q += " when:7d"
        out.append((cc, stage, "https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": q, "hl": hl, "gl": gl, "ceid": ceid})))
    _meta(con, "query_i", (i + n) % len(combos))
    return out

def parse_rss(text, hint_cc=None, hint_stage=None):
    items = []
    for m in re.findall(r"<item>(.*?)</item>", text or "", re.S):
        g = lambda tag: (re.search(rf"<{tag}[^>]*>(.*?)</{tag}>", m, re.S) or [None, ""])[1]
        title = html.unescape(re.sub(r"<!\[CDATA\[|\]\]>", "", g("title"))).strip()
        link = html.unescape(re.sub(r"<!\[CDATA\[|\]\]>", "", g("link"))).strip()
        src = re.search(r'<source url="([^"]+)"', m)
        if title:
            items.append({"title": title, "link": link, "source": src.group(1) if src else None, "date": g("pubDate").strip(),
                          "cc_hint": hint_cc, "stage_hint": hint_stage})
    return items

def headlines(con, limit=10):
    urls = queries(con)
    fi = int(_meta(con, "feed_i") or 0); _meta(con, "feed_i", (fi + 1) % len(FEEDS))
    urls.append((None, None, FEEDS[fi]))
    pages = list(zip(urls, pmap(lambda x: _get(x[2], 15)[2], urls, 3, 16)))
    lists = []
    for (cc, st, u), text in pages:
        got = parse_rss(text, cc, st)
        print(f"startups: {len(got)} items from {u[:90]}", flush=True)
        lists.append(got)
    items = [x for tup in __import__("itertools").zip_longest(*lists) for x in tup if x]  # interleave sources
    seen = {r[0] for r in con.execute("SELECT id FROM news_seen")}
    out, ids = [], set()
    for it in items:
        it["id"] = hashlib.sha1(re.sub(r"\s+-\s+[^-]+$", "", it["title"]).lower().encode()).hexdigest()[:16]
        if it["id"] in seen or it["id"] in ids or not FUNDING.search(it["title"]): continue
        ids.add(it["id"]); out.append(it)
    return out[:limit]

# ---------- 2. extraction ----------
def norm_stage(s):
    s = str(s or "").lower().replace("series", "").replace("round", "").replace("轮", "").strip(" -_")
    if s in ("angel", "seed", "pre-seed", "preseed", "pre seed", "天使", "种子", "angel/seed", "seed/angel"): return "angel"
    m = re.fullmatch(r"([a-d])\+?", s)
    return m.group(1).upper() if m else None

def pmap(fn, xs, workers, timeout, default=None):
    """Parallel map that gives up after timeout seconds (unfinished items get default) without waiting for stragglers."""
    from concurrent.futures import wait
    ex = ThreadPoolExecutor(workers)
    futs = [ex.submit(fn, x) for x in xs]
    wait(futs, timeout=max(1, timeout))
    out = [f.result() if f.done() and not f.exception() else default for f in futs]
    ex.shutdown(wait=False, cancel_futures=True)
    return out

def extract(items, llm_json):
    prompt = ("Each line is a startup-funding news headline. For each, extract the startup that raised money. "
              "Return ONLY a JSON array, same order and length, of objects "
              "{\"company\": name or null, \"stage\": one of angel|seed|pre-seed|A|B|C|D|other, \"amount\": e.g. \"$10M\"/\"数亿元\" or null, "
              "\"country\": ISO 3166-1 alpha-2 of the startup's home country or null, \"website\": the startup's official domain if you are sure, else null, "
              "\"name_en\": the company's English/brand name if the headline is not in English, else null}. "
              "Pre-A, Series E or later, IPO, debt, acquisitions, and funds raising money are \"other\". Use null when the headline is not one startup raising.\n\n"
              + "\n".join(f"{i+1}. {it['title']}" for i, it in enumerate(items)))
    arr = llm_json(prompt, len(items))
    if not arr: return None
    out = []
    for it, x in zip(items, arr):
        if not isinstance(x, dict) or not x.get("company"): continue
        st = norm_stage(x.get("stage"))
        if st not in STAGES: continue
        cc = str(x.get("country") or (it.get("cc_hint") if it.get("cc_hint") in ("CN", "JP", "KR") else "") or "").upper()[:2] or None
        out.append({**it, "company": str(x["company"]).strip()[:80], "name_en": x.get("name_en"), "stage": st,
                    "amount": x.get("amount"), "country": cc, "guess": x.get("website")})
    return out

# ---------- 3. official website ----------
def bing(q):
    _, _, t = _get("https://www.bing.com/search?format=rss&setlang=en-US&cc=US&q=" + urllib.parse.quote(q), 10)
    return [html.unescape(l) for _, l in re.findall(r"<item><title>(.*?)</title><link>(.*?)</link>", t or "")][:8]

def _title(page):
    t = re.search(r"<title[^>]*>(.*?)</title>", page or "", re.S | re.I)
    site = re.search(r'property=["\']og:site_name["\'][^>]*content=["\']([^"\']+)', page or "", re.I)
    return html.unescape(((t.group(1) if t else "") + " " + (site.group(1) if site else "")).strip())

def page_text(page):
    t = _title(page)
    desc = " ".join(html.unescape(m) for m in re.findall(r'<meta[^>]+(?:name|property)=["\'](?:description|og:description)["\'][^>]+content=["\']([^"\']+)', page or "", re.I))
    body = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", page or "")
    body = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body)))
    return (f"TITLE: {t}\nMETA: {desc}\nTEXT: {body}")[:2000]

def candidates(s):
    names = [n for n in (s["company"], s.get("name_en")) if n]
    out = []
    if s.get("guess"):
        g = str(s["guess"]).strip(); out.append(g if g.startswith("http") else "https://" + g)
    for n in names:
        for u in bing(f'"{n}"'):
            if u.startswith("http") and not NOT_SITE.search(_host(u) + ".") and "bing.com" not in u: out.append(u)
        sl = _slug(n.split(" (")[0])
        if 3 <= len(sl) <= 30 and sl.isascii():
            first = _slug(n.split()[0])
            for d in (f"{sl}.com", f"{sl}.ai", f"{sl}.io", f"get{sl}.com", f"{sl}.co", f"{sl}ai.com", f"{sl}hq.com") + ((f"{first}.com", f"{first}.ai") if first != sl and len(first) >= 4 else ()):
                out.append("https://" + d)
    seen, uniq = set(), []
    for u in out:
        r = _root(_host(u))
        if r and r not in seen: seen.add(r); uniq.append("https://" + _host(u) + "/")
    return uniq[:14]

def close(sl, dom):
    """Company slug and domain label are the same name, allowing get-/try-/-ai/-hq/-app style affixes."""
    if sl == dom: return True
    for a in ("get", "try", "use", "join", "hello", "go", "the"):
        if dom == a + sl: return True
    for b in ("ai", "hq", "app", "io", "inc", "labs", "tech", "health", "bio", "pay"):
        if dom == sl + b: return True
    return (sl in dom and len(sl) >= 0.7 * len(dom)) or (dom in sl and len(dom) >= max(5, 0.7 * len(sl)))

def verify(s, url):
    """The homepage must be the company's: its name appears in the domain, or in the page title with a shared domain token."""
    final, ct, page = _get(url, 8)
    if not page or "html" not in (ct or ""): return None
    host = _root(_host(final))
    if not host or NOT_SITE.search(host + "."): return None
    dom = _slug(host.rsplit(".", 1)[0])
    names = [n for n in (s["company"], s.get("name_en")) if n]
    title = _title(page).lower()
    for n in names:
        sl = _slug(n)
        toks = [_slug(w) for w in re.split(r"[\s.\-]+", n) if len(_slug(w)) >= 3]
        if sl and len(sl) >= 3 and close(sl, dom):
            return final, page
        if sl and re.search(r"(?<![a-z0-9])" + re.escape(n.lower()) + r"(?![a-z0-9])", title) and any(t in dom for t in toks):
            return final, page
        # non-Latin names: the page title must contain the name itself
        if not n.isascii() and n.replace(" ", "") in _title(page).replace(" ", ""):
            return final, page
    return None

def resolve(s):
    for u in candidates(s):
        v = verify(s, u)
        if v: return v
    return None, None

# ---------- 4. agent detection ----------
def _card(url):
    _, _, t = _get(url, 6, AGENT_UA, 300_000)
    try: d = json.loads(t or "")
    except Exception: return None
    if isinstance(d, dict) and d.get("name") and (d.get("url") or d.get("supportedInterfaces") or d.get("skills")): return url
    return None

CARD_LINK = re.compile(r"https?://[^\s\"'<>]+?(?:/\.well-known/agent(?:-card)?\.json|/agent-card\.json)", re.I)
def find_agent(website, homepage=None):
    host = _root(_host(website))
    if not host: return None
    urls = [f"https://{host}/.well-known/agent-card.json", f"https://{host}/.well-known/agent.json",
            f"https://www.{host}/.well-known/agent-card.json", f"https://a2a.{host}/.well-known/agent-card.json",
            f"https://agent.{host}/.well-known/agent-card.json", f"https://agents.{host}/.well-known/agent-card.json",
            f"https://api.{host}/.well-known/agent-card.json"]
    _, _, llms = _get(f"https://{host}/llms.txt", 6)
    for t in (homepage or "", llms or ""):
        for m in CARD_LINK.findall(t): urls.insert(0, m.replace("http://", "https://"))
    with ThreadPoolExecutor(8) as ex:
        for hit in ex.map(_card, list(dict.fromkeys(urls))):
            if hit: return hit
    return None

# ---------- 5. profile ----------
def profile(rows, llm_json):
    prompt = ("For each startup below (from its funding headline and homepage text), describe briefly: "
              "business (what it mainly does, one sentence), partnership (主要合作方式: e.g. API/integrations, reseller/channel partners, enterprise contracts, "
              "marketplace, OEM/white-label, government/public tenders, strategic alliances), acquisition (获客方式: e.g. direct/enterprise sales, PLG/self-serve, "
              "partners/channels, content/SEO, community, marketplaces, paid ads). If something is not evident from the text, infer it and mark it "
              "(Chinese: start with \"推测：\", English: start with \"Likely: \"). Return ONLY a JSON array, same order and length, of objects "
              "{\"site_ok\": true if the homepage text clearly belongs to this startup, false if it is some other company/site, null if there is no homepage, "
              "\"business_zh\",\"business_en\",\"partnership_zh\",\"partnership_en\",\"acquisition_zh\",\"acquisition_en\"}; each value under 80 words, "
              "_zh in Simplified Chinese.\n\n"
              + json.dumps([{"company": s["company"], "headline": s["title"], "website": s.get("website"), "homepage": (s.get("text") or "")[:1500]} for s in rows], ensure_ascii=False))
    return llm_json(prompt, len(rows))

# ---------- run ----------
def run(con, llm_json, emit=lambda *a, **k: None, budget=45):
    t0 = time.time()
    init(con)
    last = float(_meta(con, "last_run") or 0)
    if time.time() - last < EVERY: return {"skipped": True}
    _meta(con, "last_run", time.time()); con.commit()
    emit("status", zh="检索各国创业公司融资新闻（天使轮 / A–D 轮）", en="Researching startup funding news (angel, Series A-D)")
    items = headlines(con)
    res = {"headlines": len(items), "added": 0, "agents": 0}
    if not items: return res
    found = extract(items, llm_json)
    if found is None:
        print("startups: extraction LLM failed; will retry these headlines", flush=True); return res
    con.executemany("INSERT OR IGNORE INTO news_seen VALUES (?,?)", [(it["id"], time.time()) for it in items]); con.commit()
    known = {(n or "").lower() for (n,) in con.execute("SELECT name FROM startups")}
    found = [s for s in found if s["company"].lower() not in known]
    res["funding"] = len(found)
    if not found: return res
    left = lambda: budget - (time.time() - t0)
    sites = pmap(resolve, found, 6, max(20, left() - 25), (None, None))
    for s, (site, page) in zip(found, sites):
        s["website"] = site; s["text"] = page_text(page) if page else ""; s["page"] = page
    prof = profile(found, llm_json) if left() > -40 else None
    for i, s in enumerate(found):  # the model also judges whether the homepage really is this startup's
        p = prof[i] if prof and isinstance(prof[i], dict) else {}
        if s.get("website") and p.get("site_ok") is False:
            print(f"startups: {s['company']}: {s['website']} is not its site", flush=True); s["website"] = s["page"] = None
    agents = pmap(lambda s: find_agent(s["website"], s.get("page")) if s.get("website") else None, found, 6, 15)
    for i, s in enumerate(found):
        p = (prof[i] if prof and isinstance(prof[i], dict) else {}) or {}
        dom = _root(_host(s["website"])) if s.get("website") else "?" + _slug(s["company"])[:40]
        card = agents[i]
        doc = {"title": s["title"], "source": s.get("source"), "region_query": s.get("cc_hint")}
        con.execute("INSERT OR IGNORE INTO startups VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (dom, s["company"], s.get("country"), s["stage"], s.get("amount"), s.get("date"), s["title"], s.get("link"), s.get("website"),
                     p.get("business_zh"), p.get("business_en"), p.get("partnership_zh"), p.get("partnership_en"), p.get("acquisition_zh"),
                     p.get("acquisition_en"), card, time.time() if s.get("website") else None, time.time(), json.dumps(doc, ensure_ascii=False)))
        res["added"] += 1
        print(f"startup + {s['company']} [{s['stage']} {s.get('amount')}] {s.get('country')} {s.get('website')} agent={card}", flush=True)
        if card:
            queue_card(con, card, s["company"]); res["agents"] += 1
            emit("startup", name=s["company"], stage=s["stage"], country=s.get("country"), website=s.get("website"), card_url=card,
                 zh=f"发现创业公司 {s['company']}（{s['stage']}轮）有自己的 agent，准备握手", en=f"Startup {s['company']} (Series {s['stage']}) runs an agent — going to shake hands")
    # profiles that failed earlier get a second try next time; also re-check old ones for agents once a week
    recheck(con, left)
    con.commit()
    emit("status", zh=f"创业公司检索：新增 {res['added']} 家，其中 {res['agents']} 家有 agent", en=f"Startup research: {res['added']} new, {res['agents']} with an agent")
    res["seconds"] = round(time.time() - t0, 1)
    return res

def queue_card(con, card, company):
    import explore
    explore.add(con, card, "card", "startup:" + company, 0, "startup")
    # if it was probed before and failed, give it another go
    con.execute("UPDATE frontier SET tried_at=NULL, strategy='startup' WHERE url=? AND (ok IS NULL OR ok=0)", (card,))

def recheck(con, left, n=4):
    for dom, name in con.execute("SELECT domain, name FROM startups WHERE website IS NULL AND (agent_checked_at IS NULL OR agent_checked_at < ?) "
                                 "ORDER BY added_at DESC LIMIT 3", (time.time() - 86400,)).fetchall():
        if left() < 8: break
        site, page = resolve({"company": name})
        card = find_agent(site, page) if site else None
        if site and not con.execute("SELECT 1 FROM startups WHERE domain=?", (_root(_host(site)),)).fetchone():
            con.execute("UPDATE startups SET domain=?, website=?, agent_card=?, agent_checked_at=? WHERE domain=?", (_root(_host(site)), site, card, time.time(), dom))
            if card: queue_card(con, card, name)
        else:
            con.execute("UPDATE startups SET agent_checked_at=? WHERE domain=?", (time.time(), dom))
    rows = con.execute("SELECT domain, website FROM startups WHERE website IS NOT NULL AND agent_card IS NULL AND agent_checked_at < ? "
                       "ORDER BY agent_checked_at LIMIT ?", (time.time() - 7 * 86400, n)).fetchall()
    for dom, site in rows:
        if left() < 5: break
        card = find_agent(site)
        con.execute("UPDATE startups SET agent_card=?, agent_checked_at=? WHERE domain=?", (card, time.time(), dom))
        if card:
            name = con.execute("SELECT name FROM startups WHERE domain=?", (dom,)).fetchone()[0]
            queue_card(con, card, name)

# ---------- binding + export ----------
def _company(r):
    return {"name": r["name"], "stage": r["stage"], "country": r["country"], "website": r["website"], "amount": r["amount"]}

def rows(con):
    init(con)
    cols = [d[1] for d in con.execute("PRAGMA table_info(startups)")]
    return [dict(zip(cols, r)) for r in con.execute("SELECT * FROM startups ORDER BY added_at DESC")]

def bind(con, have, alias):
    """Attach the company to the card it runs (matched by card url, alias, or the card's host/website)."""
    by_host = {}
    for u, c in have.items():
        for x in [u] + (c.get("aliases") or []) + [c.get("website") or ""]:
            h = _root(_host(x))
            if h: by_host.setdefault(h, u)
    n = 0
    for r in rows(con):
        if not r["agent_card"]: continue
        u = alias.get(r["agent_card"], r["agent_card"])
        if u not in have:
            u = by_host.get(_root(_host(r["agent_card"])))
        if u in have:
            have[u]["company"] = _company(r); n += 1
    return n

def export(con, have, alias, now):
    rs, out = rows(con), []
    for r in rs:
        u = alias.get(r["agent_card"], r["agent_card"]) if r["agent_card"] else None
        c = have.get(u) if u else None
        out.append({k: r[k] for k in ("name", "country", "stage", "amount", "announced", "headline", "news_url", "website", "business_zh", "business_en",
                                       "partnership_zh", "partnership_en", "acquisition_zh", "acquisition_en")} |
                   {"domain": None if r["domain"].startswith("?") else r["domain"], "agent_card": r["agent_card"],
                    "agent": ({"card_url": u, "name": c.get("name"), "exchange": c.get("exchange"), "exchanged_at": c.get("exchanged_at")} if c
                              else ({"card_url": r["agent_card"], "exchange": "queued"} if r["agent_card"] else None)),
                    "added_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r["added_at"] or 0))})
    by_stage = {s: sum(1 for x in out if x["stage"] == s) for s in STAGES}
    matrix = {}
    for x in out:
        cc = x["country"] or "??"; matrix.setdefault(cc, {s: 0 for s in STAGES}); matrix[cc][x["stage"]] += 1
    doc = {"updated": now, "count": len(out), "by_stage": by_stage,
           "by_country": dict(sorted(((k, sum(v.values())) for k, v in matrix.items()), key=lambda kv: -kv[1])), "country_stage": matrix,
           "with_agent": sum(1 for x in out if x["agent_card"]), "handshaken": sum(1 for x in out if (x["agent"] or {}).get("exchange") == "sent"),
           "startups": out}
    os.makedirs(os.path.join(HERE, "api"), exist_ok=True)
    with open(os.path.join(HERE, "api", "startups.json"), "w", encoding="utf-8") as f: json.dump(doc, f, ensure_ascii=False, indent=1)
    return doc
