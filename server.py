#!/usr/bin/env python3
"""Local / single-box HTTP server.

Routes the static travel journal, the A2A endpoint, verification pages and the
small JSON API. It is intentionally dependency-free so it can run on the new
server or on a laptop before the server exists. Caddy sits in front in production.
"""
import base64, datetime, email.utils, functools, hashlib, hmac, ipaddress, json, mimetypes, os, posixpath, queue, re, socket, sqlite3, sys, threading, time, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import a2a_core, actions, ai_catalog, atlas, authorization as authz, citation_track, citations, config, db, diary, geoip, geoname, intel, intents, machine_schema, mcp_tools, monitor, netguard, payment_reconcile, payments, pricing_intel, ratelimit, readers, settlement, status, trust, verification, x402_check

ROOT = os.path.dirname(os.path.abspath(__file__))
STATIC_TOP = {
    "index.html", "cards.html", "visits.html", "startups.html", "verify.html", "demand.html", "api.html",
    "googlea8c787c5315de5a3.html", "baidu_verify_codeva-vAkTTaevx1.html", "BingSiteAuth.xml",
    "yandex_a12a7ff2a46bdbd.html", "yandex_a121a7ff2a46dbdb.html",
    "stats.html", "for-ai.md", "atlas.html", "pricing.html", "ai-crawlers.html",
    "site.js", "heartbeat.js", "site.css", "cards.json", "cards-lite.json", "cards.md", "llms.txt", "llms-full.txt", "ai.txt", "openapi.json",
    "worldmap.js", "worldmap.css", "onboarding.html", "onboarding.md",
    "favicon.ico", "favicon-16.png", "favicon-32.png", "apple-touch-icon.png",
    "icon-192.png", "icon-512.png", "maskable-192.png", "maskable-512.png",
    "logo-mark.png", "og-image.png", "manifest.webmanifest",
    "en/index.html", "en/cards.html",
    "sitemap.xml", "sitemap_index.xml", "sitemap-diary.xml", "sitemap-verifications.xml", "robots.txt", ".nojekyll", "agent-card.json",
}
STATIC_PREFIX = ("api/", "a/", "en/a/", "fonts/", ".well-known/")
_PERSONAL_CARD_RX = re.compile(r"c/[A-Za-z0-9._~-]+/agent-card\.json\Z")

# Small in-process cache for the generated JSON used by the paged APIs.
_CACHE = {}

# TTL cache for aggregate endpoints. They are unauthenticated and were rebuilt
# from every card/visit/verification on every request (the home page itself
# polls /api/worldmap once a minute per open tab).
_TTL_CACHE = {}
_TTL_LOCK = threading.Lock()
_TTL_MAX = 256
# One rebuild lock per key so a burst never stacks duplicate builds. See _ttl.
_TTL_BUILD_LOCKS = {}
# The lock table needs its own ceiling: any caller-controlled key space (see
# _encounters_query) could otherwise mint one forever-retained lock per request.
# Idle locks beyond this are dropped; a dropped lock only costs an extra build.
_TTL_LOCKS_MAX = 256


def _prune_build_locks_locked():
    """Evict idle rebuild locks past _TTL_LOCKS_MAX. Caller holds _TTL_LOCK.

    A lock that is currently held belongs to an in-flight rebuild, so it is kept;
    a lock whose key is still cached is kept so single-flight survives. Anything
    else is discarded without blocking, so pruning never waits on a build.
    """
    excess = len(_TTL_BUILD_LOCKS) - _TTL_LOCKS_MAX
    if excess <= 0:
        return
    for key in list(_TTL_BUILD_LOCKS):
        if excess <= 0:
            break
        if key in _TTL_CACHE:
            continue
        lock = _TTL_BUILD_LOCKS.get(key)
        if lock is not None and lock.acquire(blocking=False):
            try:
                _TTL_BUILD_LOCKS.pop(key, None)
                excess -= 1
            finally:
                lock.release()


def _ttl(key, seconds, build):
    """TTL cache with single-flight rebuild + stale-while-rebuild.

    The naive version released _TTL_LOCK around build(), so the instant a key
    expired, every concurrent request paid the full rebuild cost (e.g. the
    verifications list re-summarises 4k+ rows, ~1.2s each). Under a burst that
    stacked N x 1.2s of work and compounded with the worker's SQLite writes, so
    #traffic took 6-10s to settle. Now one caller rebuilds per key; anyone
    arriving mid-rebuild gets the previous snapshot, and only a truly cold key
    blocks. Mirrors the proven _traffic_doc_cached pattern.
    """
    now = time.time()
    with _TTL_LOCK:
        hit = _TTL_CACHE.get(key)
        build_lock = _TTL_BUILD_LOCKS.get(key)
        if build_lock is None:
            build_lock = threading.Lock()
            _TTL_BUILD_LOCKS[key] = build_lock
            _prune_build_locks_locked()
    if hit and hit[0] > now:
        return hit[1]
    # Fast path: nobody else is rebuilding -> do it ourselves.
    if build_lock.acquire(blocking=False):
        try:
            value = build()
            with _TTL_LOCK:
                if len(_TTL_CACHE) >= _TTL_MAX:
                    oldest = min(_TTL_CACHE, key=lambda k: _TTL_CACHE[k][0])
                    _TTL_CACHE.pop(oldest, None)
                    _TTL_BUILD_LOCKS.pop(oldest, None)
                _TTL_CACHE[key] = (now + seconds, value)
            return value
        finally:
            build_lock.release()
    # Someone is rebuilding. Serve the stale snapshot if we have one so we
    # never block a user behind an expensive rebuild.
    if hit:
        return hit[1]
    # Cold key with no snapshot: wait for the in-flight rebuild.
    with build_lock:
        with _TTL_LOCK:
            fresh = _TTL_CACHE.get(key)
        if fresh and fresh[0] > now:
            return fresh[1]
    return build()


_PRIVATE_RX = re.compile(
    r"(?:https?://)?(?:localhost|127(?:\.\d{1,3}){3}|0\.0\.0\.0|\[::1\]|"
    r"10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|"
    r"172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})(?::\d+)?", re.I)


def _redact_private(text):
    """Remove internal hosts/private IPs from any public text field."""
    return _PRIVATE_RX.sub("[internal]", str(text or ""))


def _verification_summaries():
    con = db.connect()
    try:
        # Free surface: publish only what has aged past the freshness lag, so a
        # mirror cannot assemble a current snapshot of the whole directory.
        return [verification.summary(r)
                for r in verification.published_records(con)
                if not verification.contains_private_evidence(r)]
    finally:
        con.close()


def _trust_doc():
    con = db.connect()
    try:
        return trust.metrics(con)
    finally:
        con.close()


def _doc(name):
    full = os.path.join(ROOT, name)
    try:
        mtime = os.path.getmtime(full)
    except OSError:
        return {}
    hit = _CACHE.get(name)
    if hit and hit[0] == mtime:
        return hit[1]
    with open(full, encoding="utf-8") as f:
        data = json.load(f)
    _CACHE[name] = (mtime, data)
    return data


def _grid_doc():
    d = _doc("api/grid.json")
    if "cards" not in d:
        fields = d.get("fields") or []
        d["cards"] = [dict(zip(fields, row)) for row in d.get("rows") or []]
    return d


_UNCONFIRMED_STATUS = frozenset(("unreachable", "invalid_endpoint"))


def _tier_of(verify):
    """Derive the three-bucket trust tier the UI shows, from a raw verify status.

    Mirrors the client's trustTier(): verified stays verified, unreachable /
    invalid_endpoint become unconfirmed, everything else is observed. Kept here
    so the paged API can filter by tier without shipping the full grid to the
    browser (which was costing a multi-second full-grid download on filter
    clicks)."""
    v = verify or ""
    if v == "verified":
        return "verified"
    if v in _UNCONFIRMED_STATUS:
        return "unconfirmed"
    return "observed"


def _has_desc(c):
    """True when a card carries any non-empty description.

    Mirrors the client's hasDesc() so the server-computed unclassified split
    (no_description / skill / domain) matches what the UI would tally."""
    return bool(str(c.get("description") or "").strip()
                or str(c.get("description_zh") or "").strip())


def _other_split():
    """One-pass split of the `other` (unclassified) bucket.

    The cards page used to fetch every `other` card (4 paged requests, ~342
    rows) just to fill in four counts. Compute them server-side instead; same
    precedence as tallyOther(): no description -> no_description, else any
    skill -> skill, else domain."""
    cards = _grid_doc().get("cards") or []
    total = no_description = skill = 0
    for c in cards:
        if (c.get("category") or "other") != "other":
            continue
        total += 1
        if not _has_desc(c):
            no_description += 1
        elif (c.get("skills") or []):
            skill += 1
    return {"total": total, "no_description": no_description, "skill": skill,
            "domain": max(0, total - no_description - skill)}


def _page_args(qs, default=24, limit=96):
    def num(k, fallback):
        try:
            return int(qs.get(k, [fallback])[0])
        except (TypeError, ValueError):
            return fallback
    return max(1, num("page", 1)), min(limit, max(1, num("per", default)))


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _host(u):
    try:
        return (urllib.parse.urlparse(str(u or "")).hostname or "").lower()
    except Exception:
        return ""


# --- crawler / agent identification (UA families are merged, e.g. all Google bots -> Google) ---
_UA_RULES = [
    ("Gemini", ("google-cloudvertexbot", "google-extended")),
    ("Google", ("googlebot", "google-inspectiontool", "googleother", "google-read-aloud", "mediapartners-google")),
    ("Bing", ("bingbot", "bingpreview", "msnbot", "adidxbot")),
    ("Baidu AI", ("baiduspider-ai", "erniebot", "wenxin", "wenku-ai")),
    ("Baidu", ("baiduspider", "baidu")),
    ("Yandex", ("yandex",)),
    ("DuckDuckGo AI", ("duckassistbot",)),
    ("DuckDuckGo", ("duckduckbot",)),
    ("Qwen", ("aliyungptbot",)),  # before OpenAI: "AliyunGPTBot" contains "gptbot"
    ("OpenAI", ("gptbot", "chatgpt-user", "oai-searchbot", "oai-adsbot")),
    ("Anthropic", ("claudebot", "claude-web", "claude-searchbot", "claude-user", "anthropic")),
    ("Perplexity", ("perplexitybot", "perplexity-user")),
    ("DeepSeek", ("deepseekbot", "deepseek")),
    ("Mistral", ("mistralai", "mistral-ai", "mistralai-user")),
    ("Cohere", ("cohere-ai", "cohere", "cohere-training-data-crawler")),
    ("You.com", ("youbot", "you.com")),
    ("Diffbot", ("diffbot",)),
    ("AI2", ("ai2bot",)),
    ("Qwen", ("qwen", "tongyibot", "tongyispider", "yisouspider")),
    ("Moonshot", ("moonshot", "kimi")),
    ("xAI", ("grokbot", "xai-searchbot", "xai-grok", "grok-deepsearch")),
    ("Doubao", ("doubaobot",)),
    ("Tencent", ("yuanbaobot", "tencentbot")),
    ("Amazon", ("amazonbot", "amazonnova",)),
    ("Apple", ("applebot-extended", "applebot")),
    ("Microsoft", ("copilotbot",)),
    ("Common Crawl", ("ccbot", "commoncrawl")),
    ("Ahrefs", ("ahrefsbot", "ahrefs")),
    ("ByteDance", ("bytespider", "tiktokspider")),
    ("iFlytek", ("sparkbot", "iflytekspider", "sparkdesk")),
    ("SenseTime", ("sensebot", "sensetime", "sensenova")),
    ("MiniMax", ("minimax", "minimax-bot", "abab")),
    ("Naver", ("yeti/", "naver", "hyunsbot")),
    ("Yandex AI", ("alicebot", "yandexaibot", "aliceai")),
    ("360 AI", ("360spider-ai", "360ai", "naizhang")),
    ("Sogou AI", ("sogou-ai", "sogouaibot")),
    ("Meta", ("facebookexternalhit", "meta-externalagent", "meta-externalfetcher")),
    ("Huawei", ("petalbot", "pangubot", "aspiegel")),
    ("Zhipu", ("chatglm-spider", "chatglm", "zhipu", "zai-spider")),
    ("Brave", ("bravebot", "brave-preview")),
    ("Exa", ("exabot",)),
    ("Tavily", ("tavilybot", "tavily-")),
    ("Phind", ("phindbot",)),
    ("Liner", ("linerbot", "liner-user")),
    ("Firecrawl", ("firecrawlagent", "firecrawl-")),
    ("Jina", ("jina-ai", "jinaai", "reader-api")),
    ("Hark", ("harklinkpreview",)),
    # scripts/tools keep their own label instead of one anonymous "Agent / script" bucket
    ("curl", ("curl/",)),
    ("Python", ("python-requests", "python-urllib", "python-httpx", "httpx", "aiohttp")),
    ("Go-http-client", ("go-http-client",)),
    ("wget", ("wget/",)),
    ("Node.js", ("node-fetch", "undici", "axios/", "got (")),
    ("okhttp", ("okhttp",)),
    ("Java", ("java/", "httpclient")),
    ("Perl", ("libwww-perl",)),
]
_UA_KIND = {
    "Google": "search", "Bing": "search", "Baidu": "search", "Yandex": "search", "DuckDuckGo": "search",
    "Baidu AI": "ai",
    "Gemini": "ai",
    "DuckDuckGo AI": "ai",
    "OpenAI": "ai", "Anthropic": "ai", "Perplexity": "ai", "DeepSeek": "ai", "Common Crawl": "ai",
    "Mistral": "ai", "Cohere": "ai", "You.com": "ai", "Diffbot": "ai", "AI2": "ai", "Qwen": "ai", "Moonshot": "ai",
    "xAI": "ai", "Doubao": "ai", "Tencent": "ai", "ByteDance": "ai", "Meta": "ai",
    "iFlytek": "ai", "SenseTime": "ai", "MiniMax": "ai", "Naver": "ai", "Yandex AI": "ai", "360 AI": "ai", "Sogou AI": "ai",
    "Amazon": "ai", "Apple": "ai", "Microsoft": "ai",
    "Huawei": "ai", "Zhipu": "ai", "Brave": "ai", "Exa": "ai", "Tavily": "ai",
    "Phind": "ai", "Liner": "ai", "Firecrawl": "ai", "Jina": "ai",
    "Hark": "crawler",
    "Ahrefs": "crawler",
    "curl": "agent", "Python": "agent", "Go-http-client": "agent", "wget": "agent",
    "Node.js": "agent", "okhttp": "agent", "Java": "agent", "Perl": "agent",
    "Other script": "agent", "Human browser": "human", "Unknown": "other",
}


@functools.lru_cache(maxsize=2048)
def _identify(ua):
    s = (ua or "").lower()
    for name, needles in _UA_RULES:
        if any(n in s for n in needles):
            return name
    if "mozilla/" in s:
        return "Human browser"
    return "Other script" if s.strip() else "Unknown"


# A UA is only a claim. Search/AI crawlers are confirmed by reverse DNS: the PTR
# must end in the operator's domain *and* resolve forward to the same address.
# Anything else is labelled as a spoofed UA instead of being counted as that bot.
_BOT_DOMAINS = {
    "Google": ("googlebot.com", "google.com"),
    "Gemini": ("googlebot.com", "google.com"),
    "DuckDuckGo AI": ("duckduckgo.com",),
    "Bing": ("search.msn.com",),
    "Baidu": ("baidu.com", "baidu.jp"),
    "Baidu AI": ("baidu.com", "baidu.jp"),
    "Yandex": ("yandex.com", "yandex.ru", "yandex.net"),
    "DuckDuckGo": ("duckduckgo.com",),
    "OpenAI": ("openai.com",),
    "Anthropic": ("anthropic.com",),
    "Perplexity": ("perplexity.ai",),
    "DeepSeek": ("deepseek.com",),
    "Mistral": ("mistral.ai",),
    "Cohere": ("cohere.com", "cohere.ai"),
    "You.com": ("you.com",),
    "Diffbot": ("diffbot.com",),
    "AI2": ("allenai.org",),
    "Qwen": ("alibaba.com", "aliyun.com", "alibabacloud.com"),
    "Moonshot": ("moonshot.cn", "moonshot.ai"),
    "xAI": ("x.ai", "xai.com"),
    "Doubao": ("bytedance.com", "douyin.com", "volces.com"),
    "Tencent": ("tencent.com", "qq.com"),
    "iFlytek": ("iflytek.com", "xinghuo.xfyun.cn"),
    "SenseTime": ("sensetime.com", "sensenova.cn"),
    "MiniMax": ("minimaxi.com", "minimax.com"),
    "Naver": ("naver.com", "navercorp.com"),
    "Yandex AI": ("yandex.com", "yandex.net"),
    "360 AI": ("360.cn", "so.com"),
    "Sogou AI": ("sogou.com", "sogouinc.com"),
    "Amazon": ("amazon.com", "amazonaws.com"),
    "Apple": ("apple.com",),
    "Microsoft": ("microsoft.com", "bing.com", "msn.com"),
    "Huawei": ("aspiegel.com", "huawei.com"),
    "Zhipu": ("zhipuai.cn", "bigmodel.cn", "chatglm.cn"),
    "Brave": ("brave.com", "bravesoftware.com"),
    "Exa": ("exa.ai",),
    "Tavily": ("tavily.com",),
    "Phind": ("phind.com",),
    "Liner": ("getliner.com", "liner.com"),
    "Firecrawl": ("firecrawl.dev",),
    "Jina": ("jina.ai",),
    "Common Crawl": ("commoncrawl.org",),
    "Ahrefs": ("ahrefs.com",),
    "ByteDance": ("bytedance.com",),
    "Meta": ("facebook.com", "meta.com", "fb.com"),
    "Hark": ("hark.com",),
}
_SPOOF = "伪装 UA · "
_RDNS = {}
_RDNS_LOCK = threading.Lock()
_RDNS_OK_TTL, _RDNS_FAIL_TTL, _RDNS_BUDGET = 6 * 3600, 1800, 120
_rdns_left = [0]


def _rdns_check(ip):
    """(name, checked): name only when forward DNS confirms the same address.

    checked is False when DNS itself failed, so a transient resolver error is
    not cached as "this is not a real bot" (which would move it to hosting)."""
    try:
        name = socket.gethostbyaddr(ip)[0].rstrip(".").lower()
        if not name:
            return None, True
        ips = {x.lower() for x in socket.gethostbyname_ex(name)[2]}
        return (name if str(ip).lower() in ips else None), True
    except (OSError, ValueError):
        return None, False


def _rdns_ok(ip):
    return _rdns_check(ip)[0]


def _bot_verified(ident, ip):
    """True/False when the identity is checkable, None when it is not (no IP,
    unknown operator, or the per-request DNS budget is exhausted)."""
    domains = _BOT_DOMAINS.get(ident)
    if not domains or not ip:
        return None
    key = (ident, ip)
    now = time.time()
    with _RDNS_LOCK:
        hit = _RDNS.get(key)
    if hit and hit[1] > now:
        return hit[0]
    if _rdns_left[0] <= 0:
        return None
    _rdns_left[0] -= 1
    name, checked = _rdns_check(ip)
    if not checked:
        return None  # do not cache a resolver failure as a spoof verdict
    ok = bool(name and any(name == d or name.endswith("." + d) for d in domains))
    if len(_RDNS) > 20000:
        _RDNS.clear()
    with _RDNS_LOCK:
        _RDNS[key] = (ok, now + (_RDNS_OK_TTL if ok else _RDNS_FAIL_TTL))
    return ok


def _traffic_path():
    return os.path.join(ROOT, "data", "traffic.jsonl")


# The first key of every traffic row is "t"; read the date straight off the
# line so old rows are skipped before paying for json.loads + strptime.
_TRAFFIC_TS_RX = re.compile(r'"t"\s*:\s*"(\d{4}-\d{2}-\d{2})')


_TZ = datetime.timezone(datetime.timedelta(hours=8))


def _self_reason(ua, ip, cookie):
    """Why a hit is ours, in priority order: marker > fingerprint > IP list."""
    if "own=1" in (cookie or ""):
        return "cookie"
    fp = hashlib.sha256((ip or "").encode()).hexdigest()[:12]
    if fp in config.SELF_FPS:
        return "fp"
    if ip in config.SELF_IPS:
        return "ip"
    if any(n in (ua or "").lower() for n in config.SELF_UA_NEEDLES):
        return "ua"
    try:
        import ipaddress
        a = ipaddress.ip_address(ip)
        if a.is_private or a.is_loopback or a.is_link_local:
            return "private"
    except ValueError:
        pass
    return ""


def _is_self(ua, ip, cookie):
    """Hits from our own boxes/tests or the owner's marked browser."""
    return bool(_self_reason(ua, ip, cookie))


_AI_TALLY_PATH = os.path.join(ROOT, "data", "ai_crawler_hits.jsonl")
_AI_TALLY_LOCK = threading.Lock()


def _tally_ai_crawler(path, ua):
    """Append one line for every external AI-crawler hit. Aggregated on read.

    Cheap append-only tally of cumulative AI-crawler traffic by operator. This
    is the durable "which AIs have hit us, how many times" counter — it lives in
    its own append-only file so it accumulates forever, unlike traffic.jsonl
    which is pruned after 15 days. Self/own hits are excluded."""
    if _is_self(ua, "", ""):
        return
    ident = _identify(ua)
    if _UA_KIND.get(ident) != "ai":
        return
    line = json.dumps({"t": _now(), "ai": ident,
                       "path": (path or "/")[:120]}, ensure_ascii=False) + "\n"
    try:
        with _AI_TALLY_LOCK:
            with open(_AI_TALLY_PATH, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


def _ai_crawler_tally():
    """Aggregate the cumulative AI-crawler tally -> {ai_name: {"hits", "first", "last"}}.

    Never raises: a missing or unreadable tally file just yields an empty map,
    so the stats surface degrades to "no AI has crawled us yet" instead of 500."""
    out = {}
    try:
        with open(_AI_TALLY_PATH, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                ai = r.get("ai")
                if not ai:
                    continue
                slot = out.setdefault(ai, {"hits": 0, "first": r.get("t") or "", "last": r.get("t") or ""})
                slot["hits"] += 1
                t = r.get("t") or ""
                if slot["first"] and t < slot["first"]:
                    slot["first"] = t
                if t > slot["last"]:
                    slot["last"] = t
    except OSError:
        return out
    return out


def _record_hit(path, ua, ip, cookie="", headers=None):
    if path.startswith(("/fonts/", "/site.css", "/site.js", "/favicon", "/apple-touch")):
        return
    rec = {"t": _now(), "path": (path or "/")[:160], "ua": (ua or "")[:300],
           "fp": hashlib.sha256((ip or "").encode()).hexdigest()[:12], "chv": 1}
    # Persistent AI-crawler tally: appended per hit, aggregated on read. Lives in
    # its own file so it survives the 15-day traffic.jsonl prune + rotation —
    # this is the cumulative "which AIs have crawled us, how many times" record.
    _tally_ai_crawler(path, ua)
    # Low-entropy Client Hints only; never the full user-agent client hint set.
    ch = {}
    for k in ("Sec-CH-UA", "Sec-CH-UA-Platform", "Sec-CH-UA-Mobile"):
        try:
            v = (headers.get(k) if headers else "") or ""
        except Exception:
            v = ""
        v = str(v).strip()[:200]
        if v:
            ch[k] = v
    if ch:
        rec["ch"] = ch
    why = _self_reason(ua, ip, cookie)
    if why:
        rec["self"] = 1
        rec["sw"] = why
    else:
        rec["ip"] = (ip or "")[:64]
        g = geoip.locate(ip)
        if g:
            rec["g"] = g
    full = _traffic_path()
    try:
        os.makedirs(os.path.dirname(full), exist_ok=True)
        if os.path.exists(full) and os.path.getsize(full) > 8_000_000:
            os.replace(full, full + ".1")
        with open(full, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _beacon_path():
    return os.path.join(ROOT, "data", "human.jsonl")


_BEACON_FP = re.compile(r"^[a-z0-9-]{8,64}$")
_BEACON_SEEN = {}
_BEACON_LOCK = threading.Lock()
_IP_FP_KEY = None


def _ip_fingerprint(ip):
    """Keyed, domain-separated IP fingerprint; resists known-IP dictionary lookups."""
    global _IP_FP_KEY
    if _IP_FP_KEY is None:
        secret = config.IP_HASH_SECRET
        if not secret:
            try:
                private, _, _, _ = verification._load_key()
                from cryptography.hazmat.primitives import serialization
                secret = private.private_bytes(
                    encoding=serialization.Encoding.Raw,
                    format=serialization.PrivateFormat.Raw,
                    encryption_algorithm=serialization.NoEncryption(),
                ).hex() if private is not None else ""
            except Exception:
                secret = ""
        if not secret:
            # Local development only; production has a signing key or explicit secret.
            secret = "longyi-local-ip-fingerprint-v2"
        _IP_FP_KEY = hashlib.sha256(
            secret.encode("utf-8") + b"\nlongyi/ip-fingerprint/v2").digest()
    return hmac.new(_IP_FP_KEY, (ip or "").encode("utf-8"),
                    hashlib.sha256).hexdigest()[:16]


def _record_beacon(fp, ip, ua, cookie="", tz=None, lang=""):
    """A real browser just ran our JS and said hello. Store only the opaque
    browser id, IP fingerprint, precomputed coarse network/geo class,
    timezone/language and UA; never the plaintext IP, page content or TLS
    fingerprint."""
    fp = (fp or "").strip().lower()
    if not _BEACON_FP.match(fp) or "mozilla/" not in (ua or "").lower():
        return False
    try:
        tz = int(tz)
        if not -840 <= tz <= 840:
            tz = None
    except (TypeError, ValueError):
        tz = None
    lang = re.sub(r"[^A-Za-z-]", "", str(lang or ""))[:20]
    now = time.time()
    with _BEACON_LOCK:
        if now - _BEACON_SEEN.get(fp, 0) < 900:  # heartbeat, not a page-view counter
            return False
        _BEACON_SEEN[fp] = now
        if len(_BEACON_SEEN) > 20000:
            _BEACON_SEEN.clear()
    rec = {"t": _now(), "fp": fp,
           "ipfp": _ip_fingerprint(ip), "ipfpv": 2,
           "ua": (ua or "")[:300], "tz": tz, "lang": lang}
    # Classify and geolocate at write time so beacon history does not need to
    # retain the plaintext IP. Old rows without these fields remain readable.
    try:
        rec["asn_cat"] = geoip.asn_category(ip or "")
        g = geoip.locate(ip or "")
        if g.get("cc"):
            rec["geo_cc"] = str(g["cc"]).upper()[:2]
        if g.get("lon") is not None:
            rec["geo_lon"] = round(float(g["lon"]), 1)
    except Exception:
        pass
    why = _self_reason(ua, ip, cookie)
    if why:
        rec["self"] = 1
        rec["sw"] = why
    full = _beacon_path()
    try:
        os.makedirs(os.path.dirname(full), exist_ok=True)
        if os.path.exists(full) and os.path.getsize(full) > 8_000_000:
            os.replace(full, full + ".1")
        with open(full, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        return False
    return True


_LANG_HOME = {
    "zh": {"CN", "TW", "HK", "SG", "MO"},
    "ja": {"JP"}, "ko": {"KR"},
    "de": {"DE", "AT", "CH"}, "fr": {"FR", "BE", "CH", "CA", "LU"},
    "it": {"IT"}, "nl": {"NL", "BE"}, "ru": {"RU", "BY", "KZ"},
    "pt": {"PT", "BR"}, "tr": {"TR"}, "th": {"TH"}, "vi": {"VN"}, "id": {"ID"},
    "es": {"ES", "MX", "AR", "CO", "CL", "PE", "VE", "EC", "GT", "CU", "BO", "DO",
           "HN", "PY", "SV", "NI", "CR", "PA", "UY", "PR"},
}
# Places where a foreign language is ordinary rather than evidence of a proxy.
_LANG_EXPAT = {"US", "CA", "GB", "AU", "NZ", "IE", "AE", "SG", "DE", "FR", "NL", "JP", "KR"}


def _beacon_geo_reason(rec):
    """'' when timezone/language agree with the IP, else the failing evidence.

    Timezone is compared with longitude (a proxy in another country almost
    always keeps the client's clock, so the offset drifts by many hours).
    Language only vetoes when it has a specific home region and the IP is not
    in an ordinary expat/multilingual destination.
    """
    if rec.get("geo_cc") or rec.get("geo_lon") is not None:
        g = {"cc": rec.get("geo_cc") or "", "lon": rec.get("geo_lon")}
    else:
        g = geoip.locate(rec.get("ip") or "")
    tz = rec.get("tz")
    if isinstance(tz, int) and g.get("lon") is not None:
        if abs(tz - float(g["lon"]) * 4) > 180:
            return "tz"
    cc = (g.get("cc") or "").upper()
    lang = str(rec.get("lang") or "").lower()
    base = lang.split("-")[0]
    home = _LANG_HOME.get(base)
    if cc and base and home and cc not in home and cc not in _LANG_EXPAT:
        return "lang"
    if tz is None and not lang:
        return "no_tz_lang"
    return ""


def _beacon_geo_ok(rec):
    return not _beacon_geo_reason(rec)


def _human_today(include_self=False):
    """Browser ids that proved JS execution from a non-datacenter network.

    A UA string alone is a claim; a heartbeat is evidence that a JS runtime ran.
    A hosting/data-centre ASN still disqualifies it (headless farms run JS too),
    and the advertised timezone/language must not contradict the IP location.
    """
    full = _beacon_path()
    today = datetime.datetime.now(datetime.timezone.utc).astimezone(_TZ).date()
    fps, ipfps, all_ipfps = set(), set(), set()
    ips_fps = {}
    rejects = {}
    try:
        with open(full + ".1", encoding="utf-8") as f:
            lines = f.readlines()[-100000:]
    except OSError:
        lines = []
    try:
        with open(full, encoding="utf-8") as f:
            lines += f.readlines()[-100000:]
    except OSError:
        pass
    for line in lines:
        try:
            r = json.loads(line)
            t = datetime.datetime.strptime(r.get("t") or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
        except Exception:
            continue
        if t.astimezone(_TZ).date() != today:
            continue
        is_self = bool(r.get("self") or _self_reason(r.get("ua") or "", r.get("ip") or "", ""))
        if is_self and not include_self:
            continue
        ipfp = r.get("ipfp") or ""
        if ipfp:
            all_ipfps.add(ipfp)
        cat = r.get("asn_cat") or geoip.asn_category(r.get("ip") or "")
        if cat not in ("residential", "mobile"):
            if ipfp:
                rejects[ipfp] = "hosting" if cat == "hosting" else "asn_unknown"
            continue
        why = _beacon_geo_reason(r)
        if why:
            if ipfp:
                rejects[ipfp] = why
            continue
        if r.get("fp"):
            fps.add(r["fp"])
            if ipfp:
                ips_fps.setdefault(ipfp, set()).add(r["fp"])
        if ipfp:
            ipfps.add(ipfp)
    return fps, ipfps, all_ipfps, ips_fps, rejects


def _ua_family(ua):
    """Coarse browser family from the UA claim (used for the distribution panel)."""
    s = (ua or "").lower()
    if any(k in s for k in ("edg/", "opr/", "chrome/", "crios/", "chromium")):
        return "Chrome"
    if any(k in s for k in ("firefox/", "fxios/")):
        return "Firefox"
    if "safari/" in s:
        return "Safari"
    return "Other" if "mozilla/" in s else "Script"


def _ch_family(ch):
    """Browser family claimed by low-entropy Client Hints, or '' when absent."""
    s = (ch.get("Sec-CH-UA") or "").lower()
    if not s:
        return ""
    if any(k in s for k in ("microsoft edge", '"edge"', "edge/", "google chrome",
                            '"chromium"', "chromium;")):
        return "Chrome"
    return "Other"


def _ch_mismatch(ch, ua):
    """True when Client Hints and the UA claim cannot both be true."""
    if not ch:
        # Desktop Chrome/Edge always send low-entropy hints. In-app browsers
        # (WeChat X5/WKWebView, Android WebView) keep a Chrome token but often
        # strip them; missing hints there are not evidence of automation.
        s = (ua or "").lower()
        if any(t in s for t in ("micromessenger", "windowswechat", "xweb/", "; wv)", " wv)",
                                 "miniprogram")):
            return False
        return _ua_family(ua) == "Chrome"
    fam, cfam = _ua_family(ua), _ch_family(ch)
    if cfam and fam in ("Chrome", "Safari", "Firefox", "Other") and cfam != fam:
        return True
    plat = (ch.get("Sec-CH-UA-Platform") or "").strip('" ').lower()
    s = (ua or "").lower()
    if plat == "windows" and "windows" not in s:
        return True
    if plat == "macos" and not any(k in s for k in ("mac os x", "macintosh")):
        return True
    if plat in ("linux", "chrome os") and not any(k in s for k in ("linux", "x11")):
        return True
    if plat == "android" and "android" not in s:
        return True
    if plat == "ios" and not any(k in s for k in ("iphone", "ipad")):
        return True
    if (ch.get("Sec-CH-UA-Mobile") or "").strip('" ') == "?1" and "mobile" not in s:
        return True
    return False


def _traffic_doc(include_self=False):
    _rdns_left[0] = _RDNS_BUDGET
    full = _traffic_path()
    today = datetime.datetime.now(datetime.timezone.utc).astimezone(_TZ).date()
    # A UTC+8 calendar day can only come from today's or yesterday's UTC date.
    allow_dates = {today.isoformat(), (today - datetime.timedelta(days=1)).isoformat()}
    names = geoname.mapping()
    _human_fps, human_ips, beacon_ips, human_ips_fps, human_rejects = _human_today(include_self)
    human_seen_fps = set()
    hits, self_hits, uniques, self_uniques, recent = 0, 0, set(), set(), []
    by_id, by_kind, by_path, hourly, places = {}, {}, {}, [0] * 24, {}
    by_group = {"human": 0, "crawler": 0, "hosting": 0, "unknown": 0, "own": 0}
    group_uniques = {k: set() for k in by_group}
    unknown = {}
    own = {"automation": {"hits": 0, "uniques": set(), "uas": {}},
           "browser": {"hits": 0, "uniques": set(), "uas": {}}}
    placed_hits = 0
    asn_cats = {"hosting": 0, "residential": 0, "mobile": 0, "unknown": 0}
    asn_known = 0
    ch_present = ch_mismatch = ch_missing = 0
    crawler_verified = 0
    families = {}
    try:
        with open(full, encoding="utf-8") as f:
            lines = f.readlines()[-200000:]
    except OSError:
        lines = []
    try:
        with open(full + ".1", encoding="utf-8") as f:
            lines = f.readlines()[-200000:] + lines
    except OSError:
        pass
    for line in lines:
        m = _TRAFFIC_TS_RX.search(line[:96])
        if m and m.group(1) not in allow_dates:
            continue
        try:
            r = json.loads(line)
            t = datetime.datetime.strptime(r.get("t") or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
        except Exception:
            continue
        lt = t.astimezone(_TZ)
        if lt.date() != today:
            continue
        is_own = bool(r.get("self") or _self_reason(r.get("ua") or "", r.get("ip") or "", ""))
        if is_own:
            self_hits += 1
            if r.get("fp"):
                self_uniques.add(r["fp"])
            oi = "browser" if _identify(r.get("ua") or "") == "Human browser" else "automation"
            own[oi]["hits"] += 1
            if r.get("fp"):
                own[oi]["uniques"].add(r["fp"])
            oid = _identify(r.get("ua") or "")
            own[oi]["uas"][oid] = own[oi]["uas"].get(oid, 0) + 1
            if not include_self:
                continue
        ident = _identify(r.get("ua") or "")
        if ident in _BOT_DOMAINS and _bot_verified(ident, r.get("ip") or "") is False:
            ident = _SPOOF + ident
        kind = "spoof" if ident.startswith(_SPOOF) else _UA_KIND.get(ident, "other")
        ip = r.get("ip") or ""
        fp = r.get("fp") or ""
        asn = geoip.asn_info(ip)
        cat = asn.get("cat") or "unknown"
        asn_cats[cat] = asn_cats.get(cat, 0) + 1
        if asn:
            asn_known += 1
        ch = r.get("ch") or {}
        # Only records written after the hints check have chv; older rows must
        # not be called spoofed just because they never carried the headers.
        ch_bad = _ch_mismatch(ch, r.get("ua") or "") if r.get("chv") else False
        family = _ua_family(r.get("ua") or "")
        if ch_bad:
            family = "Spoof"
        if ident == "Human browser":
            if ch:
                ch_present += 1
            if ch_bad:
                if ch:
                    ch_mismatch += 1
                else:
                    ch_missing += 1
            fam = families.setdefault(family, {"hits": 0, "uniques": set()})
            fam["hits"] += 1
            if fp:
                fam["uniques"].add(fp)
        # Order matters: our own polling is never an external visitor; a
        # reverse-DNS-verified crawler is a crawler wherever it runs; a human
        # needs heartbeat + non-hosting ASN + no UA/Client-Hints contradiction.
        # Anything left gets a concrete missing-evidence reason, not a bin.
        verified = _bot_verified(ident, ip) if ident in _BOT_DOMAINS else None
        if is_own:
            group, reason = "own", (r.get("sw") or "self")
        elif ident in _BOT_DOMAINS and verified is not False:
            # A named bot whose PTR we could not check (budget / no answer) is
            # still a crawler claim; evidence says whether PTR confirmed it.
            group = "crawler"
            reason = "ptr" if verified is True else "bot_ua"
            if verified is True:
                crawler_verified += 1
        elif ident.startswith(_SPOOF):
            group = "hosting" if cat == "hosting" else "unknown"
            reason = "ptr_mismatch"
        elif (ident == "Human browser" and fp and fp in human_ips and not ch_bad
              and cat in ("residential", "mobile")):
            group, reason = "human", "heartbeat"
        elif cat == "hosting":
            group, reason = "hosting", "hosting"
        else:
            group = "unknown"
            if ident == "Human browser":
                if fp and fp in human_ips:
                    reason = "hints" if ch_bad else "heartbeat"
                elif fp and fp in beacon_ips:
                    reason = human_rejects.get(fp) or "no_heartbeat"
                else:
                    reason = "no_heartbeat"
            elif ident in _BOT_DOMAINS or ident.startswith(_SPOOF):
                reason = "ptr_mismatch"
            elif kind == "agent":
                reason = "script"
            elif cat == "unknown":
                reason = "asn_unknown"
            elif not (r.get("ua") or "").strip():
                reason = "no_ua"
            else:
                reason = "no_heartbeat"
        hits += 1
        if fp:
            uniques.add(fp)
            group_uniques[group].add(fp)
        by_group[group] += 1
        if group == "human" and fp:
            human_seen_fps.update(human_ips_fps.get(fp, ()))
        if group == "unknown":
            u = unknown.setdefault(reason, {"hits": 0, "uniques": set()})
            u["hits"] += 1
            if fp:
                u["uniques"].add(fp)
        d = by_id.setdefault(ident, {"id": ident, "kind": kind, "hits": 0, "uniques": set(),
                                     "groups": {}, "asn": {}})
        d["hits"] += 1
        d["groups"][group] = d["groups"].get(group, 0) + 1
        d["asn"][cat] = d["asn"].get(cat, 0) + 1
        if fp:
            d["uniques"].add(fp)
        by_kind[kind] = by_kind.get(kind, 0) + 1
        p = r.get("path") or "/"
        by_path[p] = by_path.get(p, 0) + 1
        hourly[lt.hour] += 1
        g = r.get("g") or {}
        if g.get("lat") is not None and g.get("lon") is not None:
            key = (g.get("cc") or "", g.get("city") or "")
            pl = places.setdefault(key, {"cc": key[0], "city": key[1], "lat": 0.0, "lon": 0.0,
                                         "hits": 0, "uniques": set(), "ids": {}, "last": "",
                                         "groups": {k: {"hits": 0, "uniques": set(), "ids": {},
                                                        "reasons": {}, "asn": {}, "per_fp": {}}
                                                    for k in by_group}})
            pl["lat"] += float(g["lat"])
            pl["lon"] += float(g["lon"])
            pl["hits"] += 1
            placed_hits += 1
            pl["last"] = lt.strftime("%H:%M:%S")
            if fp:
                pl["uniques"].add(fp)
            pl["ids"][ident] = pl["ids"].get(ident, 0) + 1
            pg = pl["groups"][group]
            pg["hits"] += 1
            if fp:
                pg["uniques"].add(fp)
                pg["per_fp"][fp] = pg["per_fp"].get(fp, 0) + 1
            pg["ids"][ident] = pg["ids"].get(ident, 0) + 1
            pg["reasons"][reason] = pg["reasons"].get(reason, 0) + 1
            if asn:
                ak = "%s|%s" % (asn.get("asn"), asn.get("org") or "")
                pg["asn"][ak] = pg["asn"].get(ak, 0) + 1
        recent.append({"t": lt.strftime("%H:%M:%S"), "path": p, "id": ident, "group": group,
                       "reason": reason,
                       "city": g.get("city") or "", "cc": g.get("cc") or "",
                       "city_zh": names.get(g.get("city") or ""),
                       "cc_zh": geoname.country_zh(g.get("cc"))})
    rows = sorted(by_id.values(), key=lambda x: -x["hits"])
    for x in rows:
        x["uniques"] = len(x["uniques"])
        gs = x.pop("groups")
        als = x.pop("asn")
        x["group"] = max(gs, key=gs.get) if gs else "unknown"
        x["asn_cat"] = max(als, key=als.get) if als else "unknown"
    for pl in places.values():
        pl["lat"] = round(pl["lat"] / max(1, pl["hits"]), 2)
        pl["lon"] = round(pl["lon"] / max(1, pl["hits"]), 2)
        pl["uniques"] = len(pl["uniques"])
        pl["top"] = [k for k, _ in sorted(pl["ids"].items(), key=lambda kv: -kv[1])[:3]]
        pl["city_zh"] = names.get(pl.get("city") or "")
        pl["cc_zh"] = geoname.country_zh(pl.get("cc"))
        pl["group"] = max(pl["groups"], key=lambda k: pl["groups"][k]["hits"])
        out = []
        for k in ("human", "crawler", "hosting", "unknown", "own"):
            pg = pl["groups"][k]
            if not pg["hits"]:
                continue
            rk = max(pg["reasons"], key=pg["reasons"].get) if pg["reasons"] else "no_heartbeat"
            ev = {"reason": rk,
                  "ident": max(pg["ids"], key=pg["ids"].get) if pg["ids"] else "",
                  "per_ip": max(pg["per_fp"].values()) if pg["per_fp"] else 0}
            if k == "crawler":
                ev["ptr"] = (_BOT_DOMAINS.get(ev["ident"]) or ("",))[0]
            if pg["asn"]:
                ak = max(pg["asn"], key=pg["asn"].get)
                a, _, org = ak.partition("|")
                try:
                    ev["asn"] = int(a)
                except ValueError:
                    ev["asn"] = 0
                ev["org"] = org
            out.append({"group": k, "hits": pg["hits"], "uniques": len(pg["uniques"]),
                        "top": [i for i, _ in sorted(pg["ids"].items(), key=lambda kv: -kv[1])[:3]],
                        "evidence": ev,
                        "reasons": [{"code": c, "requests": n}
                                    for c, n in sorted(pg["reasons"].items(), key=lambda kv: -kv[1])]})
        pl["groups"] = out
        del pl["ids"]
    crawlers = [{"id": x["id"], "hits": x["hits"], "uniques": x["uniques"]}
                for x in rows if x["kind"] in ("search", "ai", "crawler") and x["group"] == "crawler"]
    known_pct = round(asn_known / hits * 100) if hits else 0
    own_out = {}
    for k in ("automation", "browser"):
        v = own[k]
        own_out[k] = {"requests": v["hits"], "uniques": len(v["uniques"]),
                      "by_identity": [{"id": i, "requests": n}
                                      for i, n in sorted(v["uas"].items(), key=lambda kv: -kv[1])[:6]]}
    unk_out = [{"code": k, "requests": v["hits"], "uniques": len(v["uniques"]),
                "pct": round(v["hits"] / hits * 100) if hits else 0}
               for k, v in sorted(unknown.items(), key=lambda kv: -kv[1]["hits"])]
    # The raw log rotates at 8 MB, so hours older than a few are simply gone and
    # used to render as zero.  Persist every completed hour of this UTC+8 day and
    # let the stored value fill the hours the files no longer hold.
    archived_hours = 0
    estimated_hours = 0
    if not include_self:
        now_hour = datetime.datetime.now(datetime.timezone.utc).astimezone(_TZ).hour
        try:
            con = db.connect()
            try:
                stored = db.load_traffic_hours(con, today.isoformat())
                for h, (v, est) in stored.items():
                    if h < now_hour and v > hourly[h]:
                        hourly[h] = v
                        archived_hours += 1
                        if est:
                            estimated_hours += 1
                db.save_traffic_hours(con, today.isoformat(),
                                      {h: hourly[h] for h in range(now_hour) if hourly[h]})
            finally:
                con.close()
        except Exception:
            pass
    # The hourly series can now cover hours the files no longer hold, so the
    # public total follows the series; the reconciliation below stays on the
    # rows actually parsed from the files.
    file_hits = hits
    hits = max(hits, sum(hourly))

    return {"updated": _now(), "window_days": 1, "date": today.isoformat(),
            "hits": hits, "uniques": len(uniques), "self_hits": self_hits,
            "self_uniques": len(self_uniques), "include_self": bool(include_self),
            "by_identity": rows, "by_kind": by_kind, "by_group": by_group,
            "unknown_reasons": unk_out,
            "metrics": {
                "unique_humans": len(human_seen_fps),
                "unique_fingerprints": len(uniques),
                "requests": hits,
                "groups": {k: {"requests": by_group[k], "unique_fingerprints": len(group_uniques[k])}
                           for k in by_group},
                "verified_crawlers": {"requests": crawler_verified,
                                      "unique_ips": len(group_uniques["crawler"]),
                                      "by_identity": crawlers},
                "named_crawlers": {"requests": by_group["crawler"],
                                   "unverified": by_group["crawler"] - crawler_verified},
                "hosting_automation": {"requests": by_group["hosting"],
                                       "unique_ips": len(group_uniques["hosting"])},
                "unknown": {"requests": by_group["unknown"],
                            "unique_ips": len(group_uniques["unknown"]),
                            "reasons": unk_out},
                "own": {"requests": self_hits, "uniques": len(self_uniques),
                        "automation": own_out["automation"], "browser": own_out["browser"]},
                "reconciliation": {"total_requests": file_hits,
                                   "archived_requests": hits - file_hits,
                                   "sum_group_requests": sum(by_group.values()),
                                   "placed_requests": placed_hits,
                                   "unplaced_requests": file_hits - placed_hits},
                "human_beacons": len(_human_fps),
                "browser_families": [{"family": k, "requests": v["hits"],
                                      "uniques": len(v["uniques"])}
                                     for k, v in sorted(families.items(), key=lambda kv: -kv[1]["hits"])],
                "client_hints": {"present": ch_present, "mismatch": ch_mismatch,
                                 "missing": ch_missing,
                                 "mismatch_pct": round(ch_mismatch / ch_present * 100) if ch_present else 0,
                                 "suspicious": ch_mismatch + ch_missing},
                "tls": {"ja3": False,
                        "reason": "Caddy terminates TLS and proxies plain HTTP to the app, "
                                  "so the backend never sees the TLS handshake"},
                "asn_coverage": {"known_requests": asn_known,
                                 "unknown_requests": file_hits - asn_known,
                                 "known_pct": known_pct,
                                 "categories": asn_cats},
            },
            "top_paths": [{"path": p, "hits": n} for p, n in sorted(by_path.items(), key=lambda kv: -kv[1])[:12]],
            "hourly": hourly,
            "hourly_archived": archived_hours,
            "hourly_estimated": estimated_hours,
            "places": sorted(places.values(), key=lambda x: -x["hits"])[:200],
            "recent": recent[-30:][::-1]}


_TRAFFIC_LOCK = {False: threading.Lock(), True: threading.Lock()}
_TRAFFIC_TTL = 180


def _traffic_doc_cached(include_self=False):
    """Single-flight traffic scan with stale-while-rebuild.

    A cold scan walks ~35k log rows and performs blocking reverse-DNS lookups.
    Concurrent clients used to each pay that cost (15-45s under a burst), so a
    rebuild is now serialised per variant and anyone arriving mid-rebuild gets
    the previous snapshot instead of stacking a second expensive build.
    """
    key = ("traffic", include_self)
    now = time.time()
    with _TTL_LOCK:
        hit = _TTL_CACHE.get(key)
    if hit and hit[0] > now:
        return hit[1]
    lock = _TRAFFIC_LOCK[include_self]
    if lock.acquire(blocking=False):
        try:
            return _traffic_doc_store(include_self, key)
        finally:
            lock.release()
    if hit:
        return hit[1]
    with lock:
        return _traffic_doc_store(include_self, key)


def _traffic_doc_store(include_self, key):
    now = time.time()
    with _TTL_LOCK:
        hit = _TTL_CACHE.get(key)
        if hit and hit[0] > now:
            return hit[1]
    value = _traffic_doc(include_self)
    with _TTL_LOCK:
        _TTL_CACHE[key] = (time.time() + _TRAFFIC_TTL, value)
    return value


def _traffic_warmer():
    """Keep both traffic variants warm so a restart/expiry never meets a user."""
    while True:
        for inc in (False, True):
            try:
                with _TRAFFIC_LOCK[inc]:
                    value = _traffic_doc(inc)
                    with _TTL_LOCK:
                        _TTL_CACHE[("traffic", inc)] = (time.time() + _TRAFFIC_TTL, value)
            except Exception:
                pass
        time.sleep(75)


# Aggregate endpoints the stats page pulls on load. Each rebuild is a full DB
# scan (verifications alone re-summarises 4k+ rows, ~1.4s), so a cache expiry
# used to land on whichever real visitor arrived first. Rebuilding each on a
# background cadence shorter than its route TTL keeps the hot snapshot warm so
# users never pay the foreground rebuild. Keys/TTLs mirror the route handlers.
# Builders are lambdas because several are defined below this point in the
# module; the lambda bodies resolve at call time, not at this tuple's import.
_WARM_SPECS = (
    ("verifications:list", 30, lambda: _verification_summaries(), 20),
    ("worldmap", 60, lambda: _worldmap_doc(), 45),
    ("starmap", 60, lambda: _starmap_doc(), 45),
)


def _warm_once(next_due):
    """One warming pass: refresh every spec whose interval has elapsed.

    Split out from _background_warmer so the pass is unit-testable without
    racing the loop or mocking sleep. Returns nothing; advances next_due in place.
    """
    now = time.time()
    for i, (key, ttl, build, interval) in enumerate(_WARM_SPECS):
        if now >= next_due[i]:
            try:
                _ttl(key, ttl, build)
            except Exception:
                pass
            next_due[i] = time.time() + interval


def _background_warmer():
    """Refresh expensive aggregate caches off the request path (see _WARM_SPECS).

    Calls the ordinary _ttl() getter, so each warm populates the same cache key
    the route reads, and the single-flight logic means a warm that overlaps a
    user request just hands the user the previous snapshot instead of stacking
    a second rebuild. Failures are swallowed: a warm miss is invisible because
    the route can still build on demand.
    """
    next_due = [0.0] * len(_WARM_SPECS)  # warm all specs immediately on boot
    while True:
        _warm_once(next_due)
        time.sleep(5)


def _mutual_urls(cards, visits):
    urls = {c.get("card_url") for c in cards if c.get("card_url")}
    back = set()
    for v in visits:
        who = v.get("who") or {}
        for u in [who.get("card_url")] + list(v.get("cards") or []):
            if u in urls:
                back.add(u)
    return back


def _slug(c):
    s = re.sub(r"[^a-z0-9]+", "-", (c.get("name") or "").lower()).strip("-")[:40].strip("-") or "agent"
    return s + "-" + hashlib.sha1((c.get("card_url") or "").encode()).hexdigest()[:6]


def _verify(c):
    if c.get("status"):
        return status.key(c["status"])
    return status.classify_card(c)


_MAP_FIELDS = ("name", "name_zh", "card_url", "endpoint", "status", "exchange",
               "exchange_note", "probe", "exchanged_at", "category", "country")


def _map_cards(con, only_dated=False):
    """Only the fields the maps need, extracted by SQLite instead of full docs."""
    cols = ",".join("json_extract(doc,'$.%s')" % f for f in _MAP_FIELDS)
    where = " WHERE json_extract(doc,'$.exchanged_at') IS NOT NULL" if only_dated else ""
    out = []
    for row in con.execute("SELECT %s FROM cards%s" % (cols, where)):
        card = dict(zip(_MAP_FIELDS, row))
        if isinstance(card.get("probe"), str):
            try:
                card["probe"] = json.loads(card["probe"])
            except Exception:
                card["probe"] = {}
        if card.get("card_url"):
            out.append(card)
    return out


def _starmap_doc():
    con = db.connect()
    try:
        cards = _map_cards(con)
        visits = []
        for who, cs in con.execute("SELECT who, cards FROM visits"):
            try:
                visits.append({"who": json.loads(who) if who else None,
                               "cards": json.loads(cs) if cs else []})
            except Exception:
                visits.append({"who": None, "cards": []})
    finally:
        con.close()
    back = _mutual_urls(cards, visits)
    sm = []
    for c in cards:
        t = c.get("exchanged_at") or c.get("first_seen")
        if not t:
            continue
        sm.append({"name": c.get("name"), "name_zh": c.get("name_zh"), "slug": _slug(c),
                   "host": _host(c.get("endpoint") or c.get("card_url")), "t": t,
                   "verify": _verify(c), "category": c.get("category"),
                   "mutual": c.get("card_url") in back})
    sm.sort(key=lambda x: x["t"])
    return {"updated": _now(), "total": len(cards), "nodes": sm}


def _worldmap_doc():
    con = db.connect()
    try:
        cards = _map_cards(con)
        return atlas.worldmap_doc(con, cards)
    finally:
        con.close()


_ENC_SQL = """
WITH all_rows AS (
  SELECT 'out' AS dir, 'hello' AS kind, json_extract(doc,'$.exchanged_at') AS t,
         json_extract(doc,'$.name') AS name, json_extract(doc,'$.name_zh') AS name_zh,
         json_extract(doc,'$.card_url') AS url, json_extract(doc,'$.endpoint') AS endpoint,
         json_extract(doc,'$.website') AS website, json_extract(doc,'$.exchange') AS status,
         json_extract(doc,'$.status') AS verify_raw, json_extract(doc,'$.exchange') AS exchange,
         json_extract(doc,'$.exchange_note') AS exchange_note, json_extract(doc,'$.probe') AS probe,
         json_extract(doc,'$.next_retry') AS next_retry,
         json_extract(doc,'$.retry_after_seconds') AS retry_after_seconds,
         json_extract(doc,'$.consecutive_failures') AS failures,
         json_extract(doc,'$.reason') AS reason, NULL AS text, NULL AS text_zh, NULL AS text_en,
         NULL AS trans, NULL AS method, NULL AS country, NULL AS city, NULL AS visits_n,
         CASE WHEN EXISTS (
           SELECT 1 FROM visits v2
           WHERE json_extract(v2.who,'$.card_url')=json_extract(cards.doc,'$.card_url')
              OR EXISTS (SELECT 1 FROM json_each(v2.cards)
                         WHERE json_each.value=json_extract(cards.doc,'$.card_url'))
         ) THEN 1 ELSE 0 END AS mu
  FROM cards WHERE json_extract(doc,'$.exchanged_at') IS NOT NULL
  UNION ALL
  SELECT 'in', COALESCE(v.kind,'message'), v.t,
         COALESCE(json_extract(v.who,'$.name'), v.from_name,
                  json_extract(v.nick,'$.zh'), json_extract(v.nick,'$.en'), 'an agent'),
         json_extract(p.doc,'$.name_zh'),
         COALESCE(json_extract(v.who,'$.card_url'), json_extract(v.cards,'$[0]')),
         json_extract(p.doc,'$.endpoint'), json_extract(p.doc,'$.website'), NULL,
         NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL,
         v.text, v.text_zh, v.text_en, v.trans, v.method, v.ip_country, v.city, v.visits_n,
         CASE WHEN p.card_url IS NOT NULL THEN 1 ELSE 0 END
  FROM visits v LEFT JOIN cards p
    ON p.card_url = COALESCE(json_extract(v.who,'$.card_url'), json_extract(v.cards,'$[0]'))
  UNION ALL
  SELECT 'in', CASE WHEN mm.intent IN ('test','verification_request','unknown')
                    THEN 'sysmsg' ELSE 'message' END AS kind, mm.t,
         CASE
           WHEN mm.visitor LIKE 'http%' THEN COALESCE(json_extract(mp.doc,'$.name'), mm.visitor)
           WHEN mm.visitor IS NOT NULL AND TRIM(mm.visitor)<>'' THEN TRIM(mm.visitor)
           ELSE 'an agent'
         END AS name,
         json_extract(mp.doc,'$.name_zh'),
         CASE WHEN mm.visitor LIKE 'http%' THEN mm.visitor ELSE NULL END,
         json_extract(mp.doc,'$.endpoint'), json_extract(mp.doc,'$.website'), NULL,
         NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL,
         mm.text, NULL AS text_zh, NULL AS text_en, NULL AS trans, NULL AS method,
         NULL AS country, NULL AS city, NULL AS visits_n, 0 AS mu
  FROM messages mm
  LEFT JOIN cards mp ON mp.card_url = mm.visitor
  WHERE mm.text IS NOT NULL AND TRIM(mm.text)<>''
    AND mm.t IS NOT NULL AND mm.t<>''
    AND NOT EXISTS (
      SELECT 1 FROM visits vv3
      WHERE TRIM(COALESCE(vv3.text,''))=TRIM(mm.text)
    )
)
"""


# Outbound greetings grouped by what the other side actually did. Raw `exchange`
# states stay as the engine writes them; these buckets are the wording the
# encounters page shows, so a row never reports a status without its object.
_ENC_BUCKETS = (
    ("sent", ("sent",)),
    ("no_endpoint", ("no_endpoint",)),
    ("not_a2a", ("not_a2a",)),
    ("blocked", ("needs_auth", "payment_required", "rate_limited")),
    ("protocol", ("method", "version", "needs_skill", "protocol_mismatch")),
    ("network", ("transient", "unreachable")),
    ("invalid", ("invalid_endpoint",)),
)
_ENC_BUCKETS_D = dict(_ENC_BUCKETS)
_ENC_BUCKET_STATUS = {s: k for k, states in _ENC_BUCKETS for s in states}

# Everything /api/encounters actually implements. Anything else a caller sends
# is not a filter: it is cache-key noise (see _encounters_query).
_ENC_DIRS = frozenset(("out", "in", "mu"))
_ENC_TYPES = frozenset(("hello", "card", "message", "call", "sysmsg", "content"))
_ENC_RESULTS = frozenset(("sent", "not_sent")) | frozenset(_ENC_BUCKETS_D)
_ENC_Q_MAX = 64
_ENC_PAGE_MAX = 100000


def _encounters_query(query):
    """Canonical query string for /api/encounters, used as cache key and input.

    The raw query used to be the cache key, so `?junk=<random>` minted a new key
    (and rebuild) per request while each miss ran the six aggregate scans over
    the whole cards table.  Keep only implemented filters, clamp them to the
    documented vocabulary and ranges, drop defaults, then sort the pairs: any
    reordering, junk parameter or absurd page number collapses onto one key, so
    the key space is bounded and the cached document matches its key.
    """
    qs = urllib.parse.parse_qs(query or "")
    parts = {}
    page, per = _page_args(qs, default=20, limit=60)
    if page != 1:
        parts["page"] = str(min(page, _ENC_PAGE_MAX))
    if per != 20:
        parts["per"] = str(per)
    direction = (qs.get("dir") or ["all"])[0].strip().lower()
    if direction in _ENC_DIRS:
        parts["dir"] = direction
    typ = (qs.get("type") or [""])[0].strip().lower()
    if typ in _ENC_TYPES:
        parts["type"] = typ
    res = (qs.get("result") or [""])[0].strip().lower()
    if res in _ENC_RESULTS:
        parts["result"] = res
    q = " ".join((qs.get("q") or [""])[0].split())[:_ENC_Q_MAX].lower()
    if q:
        parts["q"] = q
    return urllib.parse.urlencode(sorted(parts.items()))


def _enc_call_ok(method):
    """True only for an implemented A2A method; unknown-method probes are not calls."""
    m = str(method or "")
    return bool(m) and not re.search(r"unknown|unsupported|not.?found|invalid", m, re.I)


def _encounters_doc(query):
    qs = urllib.parse.parse_qs(query)
    page, per = _page_args(qs, default=20, limit=60)
    direction = qs.get("dir", ["all"])[0]
    typ = qs.get("type", [""])[0]
    res = qs.get("result", [""])[0]
    q = (qs.get("q", [""])[0] or "").strip().lower()
    where, params = [], []
    if direction in ("out", "in"):
        where.append("dir=?"); params.append(direction)
    elif direction == "mu":
        where.append("mu=1")
    if typ == "content":
        # Default "all content" view, served as one server-side paginated query
        # over the four non-hello kinds, so the client never pulls them in full.
        where.append("kind IN ('card','message','call','sysmsg')")
    elif typ:
        where.append("kind=?"); params.append(typ)
    if res:
        # Result filters only describe outbound greetings; inbound rows have no
        # reply to wait for and are excluded instead of being reported as failed.
        where.append("dir='out' AND kind='hello'")
        if res == "sent":
            where.append("status='sent'")
        elif res == "not_sent":
            where.append("status IS NOT NULL AND status<>'sent'")
        elif res in _ENC_BUCKETS_D:
            states = _ENC_BUCKETS_D[res]
            where.append("status IN (%s)" % ",".join("?" * len(states)))
            params += list(states)
    if q:
        where.append("(lower(coalesce(name,'')) LIKE ? OR lower(coalesce(name_zh,'')) LIKE ? "
                     "OR lower(coalesce(url,'')) LIKE ? OR lower(coalesce(text,'')) LIKE ? "
                     "OR lower(coalesce(city,'')) LIKE ? OR lower(coalesce(country,'')) LIKE ? "
                     "OR lower(coalesce(method,'')) LIKE ?)")
        params += ["%" + q + "%"] * 7
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    con = db.connect()
    try:
        groups = con.execute(_ENC_SQL + "SELECT dir, kind, SUM(mu), "
                             "SUM(CASE WHEN dir='out' AND status='sent' THEN 1 ELSE 0 END), COUNT(*) "
                             "FROM all_rows GROUP BY dir, kind").fetchall()
        status_rows = con.execute(_ENC_SQL + "SELECT status, COUNT(*) FROM all_rows "
                                   "WHERE dir='out' AND kind='hello' GROUP BY status").fetchall()
        in_hello = con.execute(_ENC_SQL + "SELECT COUNT(*) FROM all_rows "
                                "WHERE dir='in' AND kind='hello'").fetchone()[0]
        mutual_objects = con.execute(_ENC_SQL + "SELECT COUNT(DISTINCT url) FROM all_rows "
                                    "WHERE mu=1").fetchone()[0]
        total = con.execute(_ENC_SQL + "SELECT COUNT(*) FROM all_rows" + where_sql, params).fetchone()[0]
        pages = max(1, (total + per - 1) // per)
        page = min(page, pages)
        raw = con.execute(_ENC_SQL + "SELECT dir,kind,t,name,name_zh,url,endpoint,website,status,"
                          "verify_raw,exchange,exchange_note,probe,next_retry,retry_after_seconds,"
                          "failures,reason,text,text_zh,text_en,trans,"
                          "method,country,city,visits_n,mu FROM all_rows" + where_sql +
                          " ORDER BY t DESC LIMIT ? OFFSET ?",
                          params + [per, (page - 1) * per]).fetchall()
    finally:
        con.close()
    counts = {"all": 0, "out": 0, "in": 0, "mu": 0, "sent": 0,
              "hello": 0, "card": 0, "message": 0, "call": 0, "sysmsg": 0}
    for d, k, mu, sent, n in groups:
        counts["all"] += n
        counts[d] = counts.get(d, 0) + n
        counts["mu"] += mu or 0
        counts["sent"] += sent or 0
        if k in counts:
            counts[k] += n
    counts["not_sent"] = max(0, counts.get("out", 0) - counts.get("sent", 0))
    counts["mutual_objects"] = mutual_objects or 0
    status_map = {s: n for s, n in status_rows if s}
    hello_by_result = {k: sum(status_map.get(s, 0) for s in states)
                       for k, states in _ENC_BUCKETS}
    hello_by_result["inbound"] = in_hello or 0
    other = sum(n for s, n in status_map.items() if s not in _ENC_BUCKET_STATUS)
    if other:
        hello_by_result["other"] = other
    counts["hello_by_result"] = hello_by_result
    counts["hello_by_status"] = status_map
    rows = []
    for (d, kind, t, name, name_zh, url, endpoint, website, st, verify_raw,
         exchange, note, probe, next_retry, retry_after_seconds, failures,
         reason, text, text_zh, text_en, trans, method,
         country, city, visits_n, mu) in raw:
        if isinstance(probe, str):
            try:
                probe = json.loads(probe)
            except Exception:
                probe = {}
        probe = probe or {}
        verify = (status.key(verify_raw) if verify_raw else
                  _verify({"exchange": exchange, "exchange_note": note, "probe": probe}))
        tries = 0
        if isinstance(probe, dict):
            try:
                tries = int(probe.get("tries") or 0)
            except (TypeError, ValueError):
                tries = 0
            if not tries:
                tries = len(probe.get("attempts") or [])
        if d == "out":
            result = "sent" if st == "sent" else "failed"
        elif kind == "call":
            result = "ok" if _enc_call_ok(method) else "unknown_method"
        elif kind == "card":
            result = "read"
        else:
            result = "received"
        rows.append({"dir": d, "kind": kind, "t": t, "name": name,
                     "name_zh": name_zh, "slug": _slug({"name": name, "card_url": url}),
                     "host": _host(endpoint or url), "url": url, "website": website,
                     "status": st, "verify": verify, "reason": reason,
                     "text": _redact_private(text),
                     "text_zh": text_zh, "text_en": text_en, "trans": trans, "method": method,
                     "country": country, "city": city, "city_zh": geoname.city_zh(city),
                     "country_zh": geoname.country_zh(country), "visits_n": visits_n,
                     "result": result,
                     "tries": tries if d == "out" else None,
                     "next_retry": next_retry,
                     "retry_after_seconds": retry_after_seconds,
                     "failures": failures,
                     "mu": bool(mu)})
    return {"updated": _now(), "counts": counts, "total": total, "page": page, "per": per,
            "pages": pages, "items": rows}


def _safe_path(path: str):
    path = urllib.parse.unquote(path)
    path = posixpath.normpath(path).lstrip("/")
    if path in ("", "."):
        path = "index.html"
    elif path == "en":
        path = "en/index.html"
    if path.startswith("..") or "/../" in path:
        return None
    if path.startswith(".") and not path.startswith(".well-known/"):
        return None
    if path.endswith((".py", ".pem", ".db", ".sqlite", ".sqlite3")) or path.startswith("data/"):
        return None
    if path not in STATIC_TOP and not path.startswith(STATIC_PREFIX):
        return None
    full = os.path.realpath(os.path.join(ROOT, path))
    if not full.startswith(os.path.realpath(ROOT) + os.sep):
        return None
    return full


def client_ip(headers, peer):
    """Return the client address, trusting X-Forwarded-For only from a local proxy.

    Caddy appends the address it actually saw, so the *right-most* hop is the
    trustworthy one.  The previous code took the left-most hop, which the client
    itself could forge to escape per-IP quotas.
    """
    peer = (peer or "").strip()
    trust = os.environ.get("TRUST_PROXY", "1") == "1"
    local_peer = peer in ("127.0.0.1", "::1") or peer.startswith("127.")
    if trust and (local_peer or os.environ.get("TRUST_PROXY_ANY") == "1"):
        raw = headers.get("X-Forwarded-For") or ""
        hops = [p.strip() for p in raw.split(",") if p.strip()]
        if hops:
            try:
                ipaddress.ip_address(hops[-1])
                return hops[-1]
            except ValueError:
                pass
    return peer


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """Thread-per-request server with a hard concurrency ceiling.

    Public work is capped at MAX_WORKERS - RESERVED_WORKERS. The reserved slots
    are held back for /healthz only, so a burst that pins every public thread
    (slow /a2a, /api/encounters rebuilds, a stuck client) can no longer turn the
    liveness probe into a 503. Connections that land on a reserve slot but ask
    for anything else are refused immediately, which keeps the reserve from
    becoming extra public capacity.
    """
    daemon_threads = True

    def __init__(self, *args, max_workers=None, reserved=None, **kwargs):
        super().__init__(*args, **kwargs)
        if max_workers is None:
            max_workers = int(os.environ.get("MAX_WORKERS", "64"))
        if reserved is None:
            reserved = int(os.environ.get("RESERVED_WORKERS", "8") or "8")
        self.max_workers = max(1, int(max_workers))
        # Always leave at least one public slot; a tiny ceiling wins over reserve.
        self.reserved_workers = max(0, min(int(reserved), self.max_workers - 1))
        self._slots = threading.BoundedSemaphore(self.max_workers - self.reserved_workers)
        self._reserved_slots = (threading.BoundedSemaphore(self.reserved_workers)
                                if self.reserved_workers else None)
        self._tls = threading.local()

    def _acquire_slot(self):
        if self._slots.acquire(blocking=False):
            return True, False
        if self._reserved_slots is not None and self._reserved_slots.acquire(blocking=False):
            return True, True
        return False, False

    def _release_slot(self, reserved):
        (self._reserved_slots if reserved else self._slots).release()

    def is_reserve_connection(self):
        """True only inside the connection thread admitted on a reserve slot."""
        return bool(getattr(self._tls, "reserved", False))

    def process_request(self, request, client_address):
        acquired, reserved = self._acquire_slot()
        if not acquired:
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\n"
                                b"Content-Length: 0\r\nConnection: close\r\n\r\n")
            except Exception:
                pass
            self.shutdown_request(request)
            return
        try:
            threading.Thread(target=self._process_request, args=(request, client_address, reserved),
                             daemon=self.daemon_threads).start()
        except Exception:
            self._release_slot(reserved)
            self.shutdown_request(request)
            raise

    def _process_request(self, request, client_address, reserved):
        self._tls.reserved = reserved
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release_slot(reserved)


# --- outbound verification probes ------------------------------------------
# /api/verify performs a real network probe (card GET plus optional read-only
# A2A handshake, up to ~60s of connect/read timeouts). It must never run on a
# public request thread: VERIFY_CONCURRENCY probes may exist at once, a caller
# waits at most VERIFY_TIMEOUT, and a probe that outlives its deadline keeps its
# pool slot until it really returns. Saturation answers 503 immediately instead
# of queueing, so the cheapest possible failure is also the fastest.
VERIFY_CONCURRENCY = max(1, int(os.environ.get("VERIFY_CONCURRENCY", "2") or "2"))
VERIFY_TIMEOUT = max(0.5, float(os.environ.get("VERIFY_TIMEOUT", "8") or "8"))
VERIFY_GLOBAL_RATE = max(1, int(os.environ.get("VERIFY_GLOBAL_RATE", "30") or "30"))
VERIFY_GLOBAL_WINDOW = max(1, int(os.environ.get("VERIFY_GLOBAL_WINDOW", "60") or "60"))
_VERIFY_GLOBAL_LOCK = threading.Lock()
_VERIFY_GLOBAL_CALLS = []
_VERIFY_STATS = {"submitted": 0, "busy": 0, "timeout": 0, "rate_limited": 0}


class VerifyBusy(Exception):
    """Every verification worker is occupied; callers should retry shortly."""


class VerifyTimeout(Exception):
    """The probe outlived its hard deadline; its worker keeps running."""


class _ProbeJob:
    __slots__ = ("fn", "done", "value", "error", "deadline")

    def __init__(self, fn, deadline=None):
        self.fn = fn
        self.done = threading.Event()
        self.value = None
        self.error = None
        self.deadline = deadline


class _ProbePool:
    """Fixed-size daemon pool for outbound verification probes.

    Deliberately not concurrent.futures.ThreadPoolExecutor: its worker threads
    are non-daemon and joined at interpreter exit, so one abandoned 60s probe
    would block shutdown. Jobs are never queued beyond the worker count.
    """

    def __init__(self, workers):
        self.workers = max(1, int(workers))
        self._slots = threading.BoundedSemaphore(self.workers)
        self._queue = queue.Queue()
        self._lock = threading.Lock()
        self._threads = 0
        self._closed = False

    def submit(self, fn, deadline=None):
        """Return a job, or None when every worker is busy (caller fails fast)."""
        if not self._slots.acquire(blocking=False):
            return None
        job = _ProbeJob(fn, deadline=deadline)
        with self._lock:
            if self._closed:
                self._slots.release()
                return None
            if self._threads < self.workers:
                threading.Thread(target=self._worker, name="verify-probe", daemon=True).start()
                self._threads += 1
            self._queue.put(job)
        return job

    def close(self):
        with self._lock:
            self._closed = True
            for _ in range(self._threads):
                self._queue.put(None)

    def _worker(self):
        while True:
            job = self._queue.get()
            if job is None:
                return
            try:
                _VERIFY_JOB_DEADLINE.value = job.deadline
                job.value = job.fn()
            except BaseException as e:  # handed back to the waiting request thread
                job.error = e
            finally:
                job.done.set()
                self._slots.release()


_VERIFY_POOL = _ProbePool(VERIFY_CONCURRENCY)


_VERIFY_JOB_DEADLINE = threading.local()


def _probe_verify(url):
    """One outbound probe; deadline is attached by run_verify_probe's job."""
    deadline = getattr(_VERIFY_JOB_DEADLINE, "value", None)
    con = db.connect()
    try:
        return verification.verify_card(url, do_handshake=True, con=con, deadline=deadline)
    finally:
        con.close()


def verify_global_allow():
    """Process-wide sliding-window quota, independent of client IP."""
    now = time.time()
    with _VERIFY_GLOBAL_LOCK:
        cutoff = now - VERIFY_GLOBAL_WINDOW
        _VERIFY_GLOBAL_CALLS[:] = [t for t in _VERIFY_GLOBAL_CALLS if t > cutoff]
        if len(_VERIFY_GLOBAL_CALLS) >= VERIFY_GLOBAL_RATE:
            _VERIFY_STATS["rate_limited"] += 1
            retry = max(1, int(VERIFY_GLOBAL_WINDOW - (now - _VERIFY_GLOBAL_CALLS[0])) + 1)
            return False, retry
        _VERIFY_GLOBAL_CALLS.append(now)
        _VERIFY_STATS["submitted"] += 1
        return True, 0


def verify_stats():
    with _VERIFY_GLOBAL_LOCK:
        out = dict(_VERIFY_STATS)
        out["window_calls"] = len(_VERIFY_GLOBAL_CALLS)
        out["concurrency"] = VERIFY_CONCURRENCY
        out["caller_timeout_s"] = VERIFY_TIMEOUT
        return out


def run_verify_probe(url, timeout=None):
    """Run one probe with one absolute discovery+handshake+wait deadline."""
    limit = VERIFY_TIMEOUT if timeout is None else timeout
    deadline = time.time() + limit
    job = _VERIFY_POOL.submit(lambda: _probe_verify(url), deadline=deadline)
    if job is None:
        _VERIFY_STATS["busy"] += 1
        raise VerifyBusy("all verification workers are busy")
    if not job.done.wait(limit):
        _VERIFY_STATS["timeout"] += 1
        raise VerifyTimeout("verification probe exceeded %.1fs" % limit)
    if job.error is not None:
        raise job.error
    return job.value


PAID_SKUS = {
    "/api/paid/lookup": "card_lookup",
    "/api/paid/verify": "card_verify",
    "/api/paid/stats": "stats_snapshot",
    "/api/paid/batch-status": "batch_status",
    "/api/paid/x402-check": "x402_check",
    "/api/paid/pricing-intel": "pricing_intel",
}


class PaidFail(Exception):
    """A paid data query could not be answered; the caller is not billed."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class Handler(BaseHTTPRequestHandler):
    server_version = "LongyiNetworkCruiser/1.2"
    protocol_version = "HTTP/1.1"
    timeout = 15  # inbound header/body read deadline, honoured by StreamRequestHandler

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _hit(self, path):
        try:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            me = (q.get("me") or [""])[0]
            token = config.OWN_TOKEN
            own = bool(me) and ((token and me == token) or (not token and me == "1"))
            if self.headers.get("X-Own-Token") and self.headers.get("X-Own-Token") == token:
                own = True
            if own:
                self._own = True
            if path == "/api/own":
                return
            ip = client_ip(self.headers, self.client_address[0])
            _record_hit(path, self.headers.get("User-Agent") or "", ip,
                        "own=1" if own else (self.headers.get("Cookie") or ""), self.headers)
        except Exception:
            pass

    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", extra=None, head=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header(machine_schema.API_VERSION_HEADER, machine_schema.API_VERSION)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        if getattr(self, "_own", False):
            self.send_header("Set-Cookie", "own=1; Path=/; Max-Age=31536000; SameSite=Lax")
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _json(self, code, obj, extra=None, head=False):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8", extra, head)

    def _cors(self):
        return {"Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, Authorization, MCP-Protocol-Version, Mcp-Session-Id, X-PAYMENT, X-PAYMENT-SESSION, PAYMENT-SIGNATURE",
                "Access-Control-Expose-Headers": "MCP-Protocol-Version, Mcp-Session-Id, X-PAYMENT-RESPONSE, X-PAYMENT-SESSION, PAYMENT-REQUIRED, PAYMENT-RESPONSE"}

    def do_OPTIONS(self):
        self._send(204, b"", "text/plain", self._cors())

    def do_HEAD(self):
        self._handle(head=True)

    def do_GET(self):
        self._handle(head=False)

    def do_POST(self):
        if self._refused_on_reserve():
            return
        parsed = urllib.parse.urlparse(self.path)
        self._hit(parsed.path)
        if parsed.path.rstrip("/") in ("/mcp", "/api/mcp"):
            return self._mcp()
        if parsed.path in ("/a2a", "/a2a/", "/a2a/v1", "/a2a/v1/"):
            if not self._limited("a2a"):
                return
            return self._a2a()
        if parsed.path == "/api/beacon":
            if not self._limited("beacon"):
                return
            return self._beacon()
        if parsed.path == "/api/verify":
            if not self._limited("verify"):
                return
            allowed, retry = verify_global_allow()
            if not allowed:
                self._json(429, {"error": "global verification rate limit",
                                "code": "verify_global_rate_limited", "retry_after": retry},
                           {**self._cors(), "Retry-After": str(retry)})
                return
            self._drain_body()
            qs = urllib.parse.parse_qs(parsed.query)
            return self._verify(qs.get("url", [""])[0])
        if parsed.path == "/api/cite":
            if not self._limited("cite"):
                return
            return self._cite()
        if parsed.path.startswith("/api/paid/"):
            if not self._limited("paid"):
                return
            return self._paid(parsed.path)
        if parsed.path == "/api/actions":
            if not self._limited("actions"):
                return
            if not self._require_ops():
                self._drain_body()
                return
            return self._action_post()
        if parsed.path in ("/authorize", "/deny", "/stop"):
            if not self._limited("authorize"):
                return
            return self._authorization_post(parsed.path[1:])
        if parsed.path == "/control/verify":
            if not self._limited("control"):
                return
            return self._control_verify(parsed.query)
        self._drain_body()
        return self._json(405, {"error": "method not allowed"}, self._cors())

    def _mcp(self):
        """Streamable HTTP transport for the read-only MCP tools."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length > 1_048_576:
            self.close_connection = True
            return self._json(413, {"error": "request too large"}, self._cors())
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "null") if length else None
        except Exception as e:
            return self._json(400, {"jsonrpc": "2.0", "id": None,
                                    "error": {"code": -32700, "message": "parse error: %s" % str(e)[:120]}},
                              self._cors())
        if payload is None:
            return self._json(400, {"jsonrpc": "2.0", "id": None,
                                    "error": {"code": -32600, "message": "invalid request: empty body"}},
                              self._cors())
        out = mcp_tools.rpc(payload)
        if out is None:
            return self._send(202, b"", "application/json; charset=utf-8", self._cors())
        self._json(200, out, {"Cache-Control": "no-store", **self._cors()})

    def _drain_body(self):
        """Consume a small unread body so keep-alive cannot parse it as the next request."""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            n = 0
        if 0 < n <= 65536:
            try:
                self.rfile.read(n)
            except Exception:
                self.close_connection = True
        elif n > 65536:
            self.close_connection = True

    def _ops_token(self):
        authorization = self.headers.get("Authorization") or ""
        if authorization.lower().startswith("bearer "):
            return authorization[7:].strip()
        return (self.headers.get("X-Ops-Token") or "").strip()

    def _require_ops(self, head=False):
        """Authorize internal sales/ops APIs; fail closed when no secret exists."""
        candidates = [config.OPS_ADMIN_TOKEN, config.OPS_ADMIN_TOKEN_PREVIOUS]
        if not config.STRICT_OPS_TOKENS:
            candidates.append(config.PROBE_AUTH_SECRET)
        supplied = self._ops_token()
        if supplied and any(expected and hmac.compare_digest(supplied, expected)
                            for expected in candidates):
            return True
        self._json(401, {"error": "ops authorization required", "code": "ops_unauthorized"},
                   {"Cache-Control": "no-store", "WWW-Authenticate": "Bearer"}, head)
        return False

    def _limited(self, route):
        ip = client_ip(self.headers, self.client_address[0])
        ok, retry = ratelimit.allow(route, ip)
        if not ok:
            # A 429 leaves the POST body unread; drain it and close the upstream
            # connection so the next request on it is not parsed from leftovers.
            self._drain_body()
            self.close_connection = True
            self._json(429, {"error": "rate limited", "route": route, "retry_after": retry},
                       {**self._cors(), "Retry-After": str(retry), "Connection": "close"})
        return ok

    def _page_allowed(self, head=False):
        """Per-IP ceiling on every request.

        One IP once sent 8,526 requests in 58 seconds and owned an hour of the
        traffic chart.  Loopback and our own boxes are exempt: the worker, the
        release smoke and the owner's checks all run from them, and the gate
        must not rate-limit itself.
        """
        ip = client_ip(self.headers, self.client_address[0])
        if ip in ("127.0.0.1", "::1") or ip in config.SELF_IPS:
            return True
        ok, retry = ratelimit.allow("page", ip)
        if ok:
            return True
        self.close_connection = True
        self._json(429, {"error": "rate limited", "route": "page", "retry_after": retry},
                   {**self._cors(), "Retry-After": str(retry), "Connection": "close"}, head)
        return False

    def _reserve_only(self):
        """True when this connection was admitted on a health reserve slot."""
        check = getattr(self.server, "is_reserve_connection", None)
        return bool(check and check())

    def _refused_on_reserve(self, head=False):
        """Refuse non-health work on a reserve slot; keep the reserve health-only."""
        if not self._reserve_only() or urllib.parse.urlparse(self.path).path == "/healthz":
            return False
        self.close_connection = True
        self._json(503, {"error": "server busy", "code": "overloaded", "retry_after": 1},
                   {"Retry-After": "1", "Connection": "close", **self._cors()}, head)
        return True

    def _handle(self, head=False):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        # A connection admitted on a reserve slot exists only for /healthz, and
        # /api/encounters is refused before any hit/read bookkeeping so a single
        # abusive remote cannot spend CPU, memory or DB writes per request.
        if self._refused_on_reserve(head):
            return
        if not self._page_allowed(head):
            return
        if path == "/api/encounters" and not self._limited("encounters"):
            return
        self._hit(path)
        self._observe_read(path, parsed.query, head)
        if path == "/api/own":
            q = urllib.parse.parse_qs(parsed.query)
            me = (q.get("me") or [""])[0]
            token = config.OWN_TOKEN
            ok = (bool(me) and ((token and me == token) or (not token and me == "1"))) or \
                 bool(token) and self.headers.get("X-Own-Token") == token
            if ok:
                self._own = True
            return self._json(200 if ok else 403, {"own": ok}, {"Cache-Control": "no-store"}, head)
        if path == "/.well-known/mcp.json":
            return self._json(200, mcp_tools.manifest(),
                              {"Cache-Control": "no-store", **self._cors()}, head)
        if path == "/.well-known/ai-catalog.json":
            return self._json(200, ai_catalog.build(),
                              {"Cache-Control": "public, max-age=300", **self._cors()}, head)
        if path == "/.well-known/ai-catalog.json":
            return self._json(200, ai_catalog.build(),
                              {"Cache-Control": "public, max-age=300", **self._cors()}, head)
        if path == "/.well-known/ai-catalog.json":
            return self._json(200, ai_catalog.build(),
                              {"Cache-Control": "public, max-age=300", **self._cors()}, head)
        if path == "/.well-known/x402":
            return self._json(200, payments.well_known_doc(),
                              {"Cache-Control": "public, max-age=300", **self._cors()}, head)
        if path.rstrip("/") in ("/mcp", "/api/mcp"):
            return self._send(405, b'{"error":"method not allowed; use POST for MCP"}',
                              "application/json; charset=utf-8",
                              {**self._cors(), "Allow": "POST, OPTIONS", "Cache-Control": "no-store"}, head)
        if path in ("/a2a", "/a2a/", "/a2a/v1", "/a2a/v1/"):
            return self._json(200, {"agent": "longyi-travel-agent",
                                    "methods": ["message/send", "SendMessage", "tasks/get"],
                                    "card": "/.well-known/agent-card.json"}, self._cors(), head)
        # Per-agent return addresses were historically handed out as
        # /c/<tag>/agent-card.json. Caddy rewrites these in production; direct
        # app/staging smoke must expose the same public card, never a 404.
        if _PERSONAL_CARD_RX.fullmatch(path.lstrip("/")):
            full = os.path.join(ROOT, "agent-card.json")
            with open(full, "rb") as f:
                body = f.read()
            return self._send(200, body, "application/json; charset=utf-8",
                              {"Cache-Control": "public, max-age=300", **self._cors()}, head)
        if path == "/healthz":
            return self._health(head)
        if path in ("/policy", "/policy/"):
            return self._policy_page(head)
        if path in ("/authorize", "/deny", "/stop"):
            return self._authorization_page(path[1:], parsed.query, head)
        if path == "/control":
            return self._control_page(parsed.query, head)
        if path == "/control/verify":
            return self._control_verify(parsed.query, head)
        if path == "/api/authorization":
            return self._authorization_api(parsed.query, head)
        if path in ("/pricing", "/pricing/", "/onboarding", "/onboarding/"):
            name = "onboarding.html" if path.startswith("/onboarding") else "pricing.html"
            full = os.path.join(ROOT, name)
            with open(full, "rb") as f:
                body = f.read()
            return self._send(200, body, "text/html; charset=utf-8", {"Cache-Control": "no-cache"}, head)
        if path == "/api/pricing.json":
            return self._json(200, payments.pricing_doc(),
                              {"Cache-Control": "no-store", **self._cors()}, head)
        if path == "/api/paid/balance":
            qs = urllib.parse.parse_qs(parsed.query)
            token = self.headers.get("X-PAYMENT-SESSION") or (qs.get("session") or [""])[0]
            payer = payments.verify_session(token)
            if not payer:
                return self._json(401, {"error": "invalid or expired session",
                                        "code": "bad_session"}, self._cors(), head)
            con = payments.connect()
            try:
                bal, exp = payments.balance_of(con, payer)
            finally:
                con.close()
            return self._json(200, {"payer": payer, "currency": "USDC",
                                    "balance_units": str(bal),
                                    "balance_usdc": payments.units_to_usdc(bal),
                                    "credit_expires_at": exp,
                                    "session_expires_at": payments.session_expiry(token)},
                              {"Cache-Control": "no-store", **self._cors()}, head)
        # A read-only discovery probe (GET/HEAD) reaches the same 402 challenge
        # as POST without executing the skill.  Data still requires a paid POST.
        sku = PAID_SKUS.get(path)
        if sku:
            if not self._limited("paid"):
                return
            quote = payments.quote(sku, 1)
            resource = config.site_base().rstrip("/") + path
            return self._pay402(sku, resource, int(quote["units"]), head=head)
        if path == "/api/verifications.json":
            return self._verifications(parsed.query, head)
        if path == "/badge.svg":
            return self._badge(parsed.query, head)
        if path == "/api/badge.json":
            return self._badge_json(parsed.query, head)
        if path == "/api/citations.json":
            return self._citations(head)
        if path == "/api/trust.json":
            return self._trust(head)
        if path == "/api/intel.json":
            if not self._require_ops(head):
                return
            return self._intel(head)
        if path == "/api/actions":
            if not self._require_ops(head):
                return
            return self._actions(parsed.query, head)
        if path == "/api/starmap":
            return self._json(200, _ttl("starmap", 60, _starmap_doc), {"Cache-Control": "no-store"}, head)
        if path == "/api/worldmap":
            return self._json(200, _ttl("worldmap", 60, _worldmap_doc), {"Cache-Control": "no-store"}, head)
        if path == "/api/encounters":
            key = _encounters_query(parsed.query)
            return self._json(200, _ttl(("encounters", key), 30, lambda: _encounters_doc(key)),
                              {"Cache-Control": "no-store"}, head)
        if path == "/api/reads.json":
            con = db.connect()
            try:
                doc = readers.doc(con)
            finally:
                con.close()
            return self._json(200, doc, {"Cache-Control": "no-store"}, head)
        if path == "/api/traffic":
            inc = (urllib.parse.parse_qs(parsed.query).get("self") or [""])[0].lower() in ("1", "true", "yes")
            return self._json(200, _traffic_doc_cached(inc),
                              {"Cache-Control": "no-store"}, head)
        if path == "/api/ai-crawlers":
            tally = _ai_crawler_tally()
            total = sum(v["hits"] for v in tally.values())
            ranked = sorted(tally.items(), key=lambda kv: (-kv[1]["hits"], kv[0]))
            return self._json(200, {
                "updated": _now(),
                "note": "cumulative external AI-crawler hits by operator, since tallying began; self hits excluded",
                "total_hits": total,
                "operators": len(tally),
                "crawlers": [{"ai": k, "hits": v["hits"], "first": v["first"], "last": v["last"]}
                             for k, v in ranked],
            }, {"Cache-Control": "no-store"}, head)
        if path == "/api/geo.json":
            return self._json(200, _ttl("geo", 300, lambda: {
                "updated": _now(), "cities": geoname.mapping(),
                "countries": {cc: zh for cc, zh in geoname.COUNTRY_ZH.items()}}),
                {"Cache-Control": "public, max-age=600"}, head)
        if path == "/api/cards":
            return self._cards_page(parsed.query, head)
        if path == "/api/other-counts":
            return self._other_counts(head)
        if path == "/api/verifications":
            return self._verifications_page(parsed.query, head)
        if path.startswith("/api/verifications/") and path.endswith(".json"):
            return self._verification(path[len("/api/verifications/"):-5], head)
        if path.startswith("/v/"):
            return self._verification_page(path[len("/v/"):], head)
        if path == "/.well-known/verification-key.json":
            return self._json(200, verification.public_key_doc(), self._cors(), head)
        if path == "/api/intents.json":
            return self._intents(head)
        if path == "/api/diary.json":
            return self._diary_api(parsed.query, head)
        if path in ("/diary", "/diary/"):
            return self._diary_index(parsed.query, head)
        if path in ("/diary/milestones", "/diary/milestones/"):
            return self._diary_milestone_index(parsed.query, head)
        if path.startswith("/diary/milestone/"):
            return self._diary_milestone_entry(path[len("/diary/milestone/"):], head)
        if path.startswith("/diary/"):
            return self._diary_entry(path[len("/diary/"):], head)
        if path == "/api/verify":
            if not self._limited("verify"):
                return
            allowed, retry = verify_global_allow()
            if not allowed:
                self._json(429, {"error": "global verification rate limit",
                                "code": "verify_global_rate_limited", "retry_after": retry},
                           {**self._cors(), "Retry-After": str(retry)}, head)
                return
            qs = urllib.parse.parse_qs(parsed.query)
            return self._verify(qs.get("url", [""])[0])
        full = _safe_path(path)
        if not full or not os.path.isfile(full):
            return self._send(404, b"not found", "text/plain; charset=utf-8", head=head)
        return self._serve_static(full, head=head)

    def _serve_static(self, full, head=False):
        """Serve a file from disk with ETag/Last-Modified and 304 conditional support."""
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        stat = os.stat(full)
        etag = '"%x-%x"' % (stat.st_mtime_ns, stat.st_size)
        last_mod = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(stat.st_mtime))
        if self._not_modified(etag, stat.st_mtime):
            return self._send(304, b"", ctype,
                              {"Cache-Control": "public, max-age=300",
                               "ETag": etag, "Last-Modified": last_mod}, head=head)
        with open(full, "rb") as f:
            body = f.read()
        cache = "no-cache" if full.endswith((".html", ".json")) else "public, max-age=300"
        self._send(200, body, ctype,
                   {"Cache-Control": cache, "ETag": etag, "Last-Modified": last_mod}, head)

    def _not_modified(self, etag, mtime):
        """Conditional-request check: honour If-None-Match (ETag) then If-Modified-Since."""
        if self.headers.get("If-None-Match"):
            tags = [t.strip() for t in self.headers.get("If-None-Match").split(",")]
            return etag in tags or "*" in tags
        ims = self.headers.get("If-Modified-Since")
        if ims:
            try:
                since = email.utils.parsedate_to_datetime(ims).timestamp()
                return int(mtime) <= int(since)
            except (TypeError, ValueError):
                return False
        return False

    def _observe_read(self, path, query, head):
        """Record an identifiable machine read of a citable surface."""
        if self.command not in ("GET", "HEAD"):
            return
        kind = subject = ""
        if path.startswith("/v/"):
            kind, subject = "credential", path[len("/v/"):]
        elif path == "/api/verify":
            kind = "verify"
            subject = (urllib.parse.parse_qs(query).get("url") or [""])[0]
        elif path.startswith("/api/verifications/"):
            kind, subject = "credential", path[len("/api/verifications/"):-5]
        elif path == "/api/verifications":
            kind = "verify"
        elif path in ("/api/cards.json", "/api/cards.ndjson", "/api/cards", "/api/grid.json",
                      "/api/home.json", "/api/encounters") or path.startswith("/api/categories"):
            kind = "cards"
        elif path in ("/api/citations.json", "/api/trust.json"):
            kind = "api"
        elif path in ("/agent-card.json", "/.well-known/agent-card.json"):
            kind = "card"
        else:
            return
        ua = self.headers.get("User-Agent") or ""
        ip = client_ip(self.headers, self.client_address[0])
        if _is_self(ua, ip, self.headers.get("Cookie") or ""):
            return
        readers.observe(path, kind, subject, self.headers, query, ua, ip)

    def _beacon(self):
        """JS heartbeat from a real browser. Always 204: no probing feedback."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if 0 < length <= 4096:
                data = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            else:
                data = {}
        except Exception:
            data = {}
        ip = client_ip(self.headers, self.client_address[0])
        _record_beacon(str((data or {}).get("fp") or ""), ip,
                       self.headers.get("User-Agent") or "", self.headers.get("Cookie") or "",
                       (data or {}).get("tz"), (data or {}).get("lang"))
        self._send(204, b"", "text/plain; charset=utf-8")

    def _a2a(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 65536:
                return self._json(413, {"error": "request too large"}, self._cors())
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except Exception as e:
            return self._json(400, {"jsonrpc": "2.0", "id": None,
                                    "error": {"code": -32700, "message": f"parse error: {e}"}}, self._cors())
        parsed = urllib.parse.urlparse(self.path)
        ip = client_ip(self.headers, self.client_address[0])
        caller = readers.claimed(self.headers, parsed.query, payload)
        con = db.connect()
        try:
            out = a2a_core.rpc(payload, con, caller=caller, ip=ip)
        finally:
            con.close()
        self._json(200, out, self._cors())

    def _policy_page(self, head):
        body = authz.policy_html().encode("utf-8")
        self._send(200, body, "text/html; charset=utf-8", {"Cache-Control": "no-cache"}, head)

    def _auth_page_error(self, code, head=False):
        return self._send(400, authz.error_html(
            "签名链接不可用", "Signed link unavailable",
            "缺少或无效的签名 token。请使用我们发给你的完整链接。",
            "Missing or invalid signed token. Use the complete link we issued.").encode("utf-8"),
            "text/html; charset=utf-8", {"Cache-Control": "no-cache"}, head)

    def _token_error_page(self, code, action, head=False):
        messages = {
            "expired": ("链接已过期", "Link expired",
                        "这条链接已超过 24 小时有效期，请重新获取。",
                        "This link is older than 24 hours. Please request a new one."),
            "bad_signature": ("签名不对", "Signature mismatch",
                              "这条链接的签名校验没有通过，可能被改动过。",
                              "The signature check failed; the link may have been edited."),
            "wrong_action": ("动作不匹配", "Wrong action",
                             "这条链接不是用于 /%s 的。" % action,
                             "This link was not issued for /%s." % action),
            "wrong_card": ("卡号对不上", "Card mismatch",
                           "链接里的卡号与记录不一致。", "The card in the link does not match our record."),
            "wrong_domain": ("域名对不上", "Domain mismatch",
                             "链接里的域名与记录不一致。", "The domain in the link does not match our record."),
            "bad_nonce": ("链接不完整", "Incomplete link",
                          "链接缺少一次性 nonce，请重新获取。", "The link has no one-time nonce; request a new one."),
            "used": ("链接已使用", "Link already used",
                     "每条签名链接只能执行一次，请重新获取。", "Each signed link can be used once; request a new one."),
            "domain_stopped": ("域名已停止", "Domain is stopped",
                               "这个域名已整站停止，请先用域名级 /authorize 恢复。",
                               "This domain is stopped; resume it with the domain-level /authorize link first."),
        }
        zh, en, why_zh, why_en = messages.get(code, (
            "链接不可用", "Link unavailable", "签名无效或格式不对。", "Invalid or malformed signature."))
        body = authz.error_html(zh, en, why_zh, why_en)
        return self._send(400, body.encode("utf-8"), "text/html; charset=utf-8",
                          {"Cache-Control": "no-cache"}, head)

    def _token_error_post(self, action, code):
        if self._wants_json():
            return self._json(400, {"error": "invalid token", "code": code}, self._cors())
        return self._token_error_page(code, action, False)

    def _token_subject(self, con, payload, action):
        """Validate card/domain consistency and return (kind, subject)."""
        kind, value = authz.subject_of(payload)
        if kind == "card":
            url = authz.find_card(con, value)
            if not url or url != value:
                raise authz.TokenError("wrong_card", "unknown or changed card URL")
            expected = db.domain_of(url)
            if str(payload.get("domain") or "") and payload.get("domain") != expected:
                raise authz.TokenError("wrong_domain", "card and domain do not match")
            if action == "authorize":
                stop = db.get_authorization_stop(con, "domain", expected)
                if stop and int(stop.get("active") or 0) == 1:
                    raise authz.TokenError("domain_stopped", "the domain is stopped")
            return "card", url
        if action == "deny":
            raise authz.TokenError("wrong_action", "deny is per card")
        if str(payload.get("card") or ""):
            raise authz.TokenError("wrong_card", "domain token must not carry a card")
        domain = authz.normalize_subject("domain", value)
        if payload.get("domain") != domain:
            raise authz.TokenError("wrong_domain", "domain does not match")
        return "domain", domain

    def _authorization_page(self, action, query, head=False):
        qs = urllib.parse.parse_qs(query)
        token = (qs.get("token") or [""])[0].strip()
        if not token:
            return self._auth_page_error(400, head)
        try:
            payload = authz.verify(token, action=action)
        except authz.TokenError as e:
            return self._token_error_page(e.code, action, head)
        con = db.connect()
        try:
            if db.authorization_nonce_used(con, payload.get("nonce") or ""):
                return self._token_error_page("used", action, head)
            kind, subject = self._token_subject(con, payload, action)
            current = (authz.card_status(con, subject) if kind == "card"
                       else (authz.domain_status(con, subject).get("authorization") or "not_requested"))
        except authz.TokenError as e:
            return self._token_error_page(e.code, action, head)
        finally:
            con.close()
        return self._send(200, authz.action_html(
            action, token, payload, current=current,
            expiry=payload.get("exp") or 0).encode("utf-8"),
            "text/html; charset=utf-8", {"Cache-Control": "no-cache"}, head)

    def _authorization_post(self, action):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length > 16384:
            return self._json(413, {"error": "request too large"}, self._cors())
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        form = urllib.parse.parse_qs(raw)
        token = (form.get("token") or [""])[0].strip()
        if not token:
            return self._token_error_post(action, "malformed")
        try:
            payload = authz.verify(token, action=action)
        except authz.TokenError as e:
            return self._token_error_post(action, e.code)
        actor = ((form.get("actor") or [""])[0] or "").strip()[:120]
        note = ((form.get("note") or [""])[0] or "").strip()[:500]
        ip = client_ip(self.headers, self.client_address[0])
        ua = self.headers.get("User-Agent") or ""
        con = db.connect()
        try:
            try:
                kind, subject = self._token_subject(con, payload, action)
            except authz.TokenError as e:
                return self._token_error_post(action, e.code)
            if not db.consume_authorization_nonce(con, payload.get("nonce") or "",
                                                  action=action, subject=subject):
                return self._token_error_post(action, "used")
            if kind == "card":
                result = authz.apply_card_action(
                    con, action, subject, actor=actor, ip=ip, user_agent=ua, token=token,
                    method="POST", note=note)
            elif action == "stop":
                result = authz.stop_domain(
                    con, subject, actor=actor, ip=ip, user_agent=ua, token=token,
                    method="POST", note=note)
            elif action == "authorize":
                result = authz.resume_domain(
                    con, subject, actor=actor, ip=ip, user_agent=ua, token=token,
                    method="POST", note=note)
            else:
                return self._json(400, {"error": "deny is per card"}, self._cors())
            events = [r["id"] for r in db.list_authorization_events(con, result.get("subject") or "", 1)]
        finally:
            con.close()
        base = config.site_base().rstrip("/")
        revoke = ""
        if kind == "card":
            if action == "authorize":
                revoke = base + "/deny?token=" + urllib.parse.quote(
                    authz.mint("deny", card=subject, domain=db.domain_of(subject)))
            else:
                revoke = base + "/authorize?token=" + urllib.parse.quote(
                    authz.mint("authorize", card=subject, domain=db.domain_of(subject)))
        else:
            if action == "stop":
                revoke = base + "/authorize?token=" + urllib.parse.quote(
                    authz.mint("authorize", card="", domain=subject))
            else:
                revoke = base + "/stop?token=" + urllib.parse.quote(
                    authz.mint("stop", card="", domain=subject))
        if self._wants_json():
            out = {k: v for k, v in result.items() if k not in ("doc", "record")}
            out.update({"ip": ip, "actor": actor, "audit_ids": events, "revoke_url": revoke})
            return self._json(200, out, {"Cache-Control": "no-store", **self._cors()})
        body = authz.receipt_html(result, ip=ip, actor=actor, events=events,
                                  revoke_url=revoke,
                                  expires=payload.get("exp") or 0).encode("utf-8")
        self._send(200, body, "text/html; charset=utf-8", {"Cache-Control": "no-cache"})

    def _wants_json(self):
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if (qs.get("format") or [""])[0].lower() == "json":
            return True
        return "application/json" in (self.headers.get("Accept") or "")

    def _control_page(self, query, head=False):
        qs = urllib.parse.parse_qs(query)
        kind = ((qs.get("kind") or ["card"])[0] or "card").lower()
        subject = (qs.get("subject") or [""])[0]
        if kind not in ("card", "domain"):
            body = authz.error_html("对象类型不对", "Bad subject kind",
                                    "只支持 card 或 domain。", "Only card or domain is supported.")
            return self._send(400, body.encode("utf-8"), "text/html; charset=utf-8",
                              {"Cache-Control": "no-cache"}, head)
        try:
            subject = authz.normalize_subject(kind, subject)
        except authz.TokenError as e:
            body = authz.error_html("地址无效", "Invalid subject",
                                    "请填写完整的卡片 URL 或域名。", "Enter a full card URL or domain.")
            return self._send(400, body.encode("utf-8"), "text/html; charset=utf-8",
                              {"Cache-Control": "no-cache"}, head)
        con = db.connect()
        try:
            if kind == "card":
                url = authz.find_card(con, subject)
                if not url:
                    body = authz.error_html(
                        "还没收录这张卡", "This card is not in our directory",
                        "我们没有探测过这张卡，因此没有需要停止的探测。你也可以直接停止整个域名。",
                        "We have not probed this card, so there is nothing to stop. You can stop the whole domain instead.")
                    return self._send(404, body.encode("utf-8"), "text/html; charset=utf-8",
                                      {"Cache-Control": "no-cache"}, head)
                subject = url
        finally:
            con.close()
        token, nonce = authz.issue_challenge(kind, subject)
        if kind == "card":
            con = db.connect()
            try:
                authz.note_requested(con, subject, ip=client_ip(self.headers, self.client_address[0]),
                                     user_agent=self.headers.get("User-Agent") or "",
                                     token=token, method="GET")
            finally:
                con.close()
        body = authz.challenge_html(kind, subject, authz.control_url(kind, subject), nonce, token)
        self._send(200, body.encode("utf-8"), "text/html; charset=utf-8",
                   {"Cache-Control": "no-cache"}, head)

    def _control_verify(self, query, head=False):
        qs = urllib.parse.parse_qs(query)
        token = (qs.get("token") or [""])[0].strip()
        if not token:
            body = authz.error_html("缺少挑战", "Missing challenge",
                                    "请从政策页重新发起。", "Start again from the policy page.")
            return self._send(400, body.encode("utf-8"), "text/html; charset=utf-8",
                              {"Cache-Control": "no-cache"}, head)
        try:
            verified = authz.verify_challenge(token)
        except authz.TokenError as e:
            body = authz.error_html(
                "控制权验证失败", "Control check failed",
                "挑战文件没取到或不匹配：%s。确认文件已公开可读，然后再试一次。" % e.code,
                "Could not fetch the challenge file or it does not match: %s. Make sure it is public and try again." % e.code)
            return self._send(400, body.encode("utf-8"), "text/html; charset=utf-8",
                              {"Cache-Control": "no-cache"}, head)
        kind, subject = verified["kind"], verified["subject"]
        con = db.connect()
        try:
            if kind == "card":
                url = authz.find_card(con, subject)
                if not url:
                    body = authz.error_html("名片不存在", "Card not found",
                                            "这张卡已不在目录里。", "This card is no longer in the directory.")
                    return self._send(404, body.encode("utf-8"), "text/html; charset=utf-8",
                                      {"Cache-Control": "no-cache"}, head)
                subject = url
            else:
                subject = authz.normalize_subject("domain", subject)
        finally:
            con.close()
        actions = ("authorize", "deny", "stop") if kind == "card" else ("authorize", "stop")
        if kind == "card":
            links = {a: authz.mint(a, card=subject, domain=db.domain_of(subject)) for a in actions}
        else:
            links = {a: authz.mint(a, card="", domain=subject) for a in actions}
        body = authz.links_html(kind, subject, links, expires=int(time.time()) + authz.DEFAULT_TTL)
        self._send(200, body.encode("utf-8"), "text/html; charset=utf-8",
                   {"Cache-Control": "no-cache"}, head)

    def _authorization_api(self, query, head=False):
        qs = urllib.parse.parse_qs(query)
        card = (qs.get("card") or [""])[0].strip()
        domain = (qs.get("domain") or [""])[0].strip()
        con = db.connect()
        try:
            payload = authz.status_payload(con, card=card, domain=domain)
        finally:
            con.close()
        self._json(200, payload, {"Cache-Control": "no-store", **self._cors()}, head)

    def _health(self, head):
        con = db.connect()
        try:
            cards = con.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
            recs = con.execute("SELECT COUNT(*) FROM verifications").fetchone()[0]
            verified = con.execute("SELECT COUNT(*) FROM verifications WHERE result='verified'").fetchone()[0]
            heartbeat = monitor.heartbeat(con)
        finally:
            con.close()
        self._json(200, {"ok": True, "cards": cards, "verifications": recs, "verified": verified,
                         "signing": verification.public_key_doc()["alg"],
                         "worker": heartbeat, "verify": verify_stats(),
                         "public_base": config.public_base()}, self._cors(), head)

    def _verifications(self, query, head):
        # Reuse the warmed single-flight TTL cache (same key as the paged view) so a
        # cold directory probe does not re-summarise ~6k rows per request.
        subs = _ttl("verifications:list", 30, _verification_summaries)
        qs = urllib.parse.parse_qs(query or "")
        # Default to a compact page: the full list is ~5MB and the outbound link is
        # narrow, so returning everything by default makes external probes time out
        # and hurts directory listing ratings. Callers can pass limit=all for it all.
        raw = (qs.get("limit") or [""])[0].strip().lower()
        if raw in ("all", "0", "none", "false"):
            records, truncated = subs, False
        else:
            try:
                n = int(raw) if raw else 300
            except ValueError:
                n = 300
            n = max(1, min(n, len(subs)))
            records, truncated = subs[:n], n < len(subs)
        out = {"updated": verification.now_iso(), "count": len(subs),
               "returned": len(records),
               "truncated": truncated,
               "hint": "pass ?limit=all for the full list" if truncated else None,
               "records": records}
        self._json(200, out, self._cors(), head)

    def _badge(self, query, head):
        con = db.connect()
        try:
            svg, cache = citation_track.badge_request(con, query, self.headers)
        finally:
            con.close()
        self._send(200, svg.encode("utf-8"), "image/svg+xml; charset=utf-8",
                   {"Cache-Control": cache, **self._cors()}, head)

    def _badge_json(self, query, head):
        qs = urllib.parse.parse_qs(query)
        card = (qs.get("card") or qs.get("id") or [""])[0]
        domain = (qs.get("domain") or [""])[0]
        con = db.connect()
        try:
            doc = citation_track.summary_doc(con, card=card or None, domain=domain or None)
        finally:
            con.close()
        self._json(200 if doc.get("ok") else 404, doc,
                   {"Cache-Control": "no-store", **self._cors()}, head)

    def _citations(self, head):
        con = db.connect()
        try:
            doc = citations.index(con)
            embeds = citation_track.stats(con)
            doc["embeds"] = embeds
            doc["offsite_embed"] = embeds.get("buckets", {}).get("offsite", {}).get("pairs", 0)
            doc["count"] = doc["count"] + doc["offsite_embed"]  # real citations = detected + claimed + offsite
        finally:
            con.close()
        self._json(200, doc, {"Cache-Control": "no-store"}, head)

    def _trust(self, head):
        # trust.metrics scans cards + verifications + laps on every call; cache it so a
        # cold deploy-time probe doesn't time out waiting on a full rebuild.
        self._json(200, _ttl("trust", 60, _trust_doc), {"Cache-Control": "no-store"}, head)

    def _actions(self, query, head):
        qs = urllib.parse.parse_qs(query)
        page, per = _page_args(qs, default=20, limit=100)
        con = db.connect()
        try:
            doc = actions.listing(con, status=qs.get("status", [None])[0], page=page, per=per)
        finally:
            con.close()
        self._json(200, doc, {"Cache-Control": "no-store"}, head)

    def _action_post(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 16384:
                return self._json(413, {"error": "request too large"}, self._cors())
            p = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if not isinstance(p, dict):
                raise ValueError("body must be an object")
        except Exception as e:
            return self._json(400, {"error": "invalid json: " + str(e)[:120]}, self._cors())
        op = p.get("op") or "create"
        con = db.connect()
        try:
            if op == "create":
                out = actions.create(con, title=p.get("title"), body=p.get("body") or "",
                                     target_url=p.get("target_url") or "", target_name=p.get("target_name") or "",
                                     kind=p.get("kind") or "contact", priority=p.get("priority") or "P2",
                                     source=p.get("source") or "manual", due=p.get("due") or "",
                                     meta=p.get("meta"))
                if not out:
                    return self._json(400, {"error": "title is required"}, self._cors())
                return self._json(201, out, self._cors())
            if op == "update":
                out, err = actions.update(con, p.get("id"), p.get("status"), p.get("result"))
                if not out:
                    return self._json(404 if err == "action not found" else 400, {"error": err}, self._cors())
                return self._json(200, out, self._cors())
            if op == "seed":
                try:
                    n = max(1, min(50, int(p.get("limit") or 10)))
                except (TypeError, ValueError):
                    n = 10
                return self._json(200, actions.seed(con, limit=n), self._cors())
        finally:
            con.close()
        return self._json(400, {"error": "unknown op (create, update, seed)"}, self._cors())

    def _intel(self, head):
        con = db.connect()
        try:
            doc = intel.build(con)
        finally:
            con.close()
        self._json(200, doc, {"Cache-Control": "no-store"}, head)

    def _cite(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 4096:
                return self._json(413, {"error": "request too large"}, self._cors())
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            url = payload.get("url") if isinstance(payload, dict) else None
        except Exception as e:
            return self._json(400, {"error": "invalid json: " + str(e)[:120]}, self._cors())
        con = db.connect()
        try:
            status, body = citations.claim(con, url)
        finally:
            con.close()
        self._json(status, body, self._cors())

    def _cards_page(self, query, head):
        """Compact paged view for the directory UI (the full JSON stays at /api/cards.json)."""
        qs = urllib.parse.parse_qs(query)
        page, per = _page_args(qs)
        d = _grid_doc()
        cards = d.get("cards") or []
        q = (qs.get("q", [""])[0] or "").strip().lower()
        cat = qs.get("category", [""])[0]
        only_ok = qs.get("ok", [""])[0] in ("1", "true")
        only_price = qs.get("price", [""])[0] in ("1", "true")
        proto = qs.get("protocol", [""])[0]
        country = qs.get("country", [""])[0]
        status_f = qs.get("status", [""])[0]
        tier_f = qs.get("tier", [""])[0]
        sort = qs.get("sort", ["recent"])[0]

        def keep(c):
            if cat and (c.get("category") or "other") != cat: return False
            if status_f and c.get("verify") != status_f: return False
            # Trust tier is derived from the raw verify status (see _tier_of);
            # filtering here lets the UI page tiers without the full grid.
            if tier_f and _tier_of(c.get("verify")) != tier_f: return False
            if only_ok and c.get("verify") != "verified": return False
            if only_price and not c.get("price"): return False
            if proto and c.get("protocol") != proto: return False
            if country and c.get("country") != country: return False
            if q:
                hay = " ".join(str(c.get(k) or "") for k in
                               ("name", "name_zh", "description", "description_zh", "provider", "endpoint", "card_url"))
                hay += " " + " ".join(c.get("skills") or [])
                if q not in hay.lower(): return False
            return True

        rows = [c for c in cards if keep(c)]
        if sort == "name":
            rows.sort(key=lambda c: str(c.get("name") or "").lower())
        else:
            rows.sort(key=lambda c: str(c.get("exchanged_at") or c.get("first_seen") or ""), reverse=True)
        total = len(rows)
        pages = max(1, (total + per - 1) // per)
        page = min(page, pages)
        items = rows[(page - 1) * per: page * per]

        cats, protos, countries = {}, {}, {}
        by_verify = {}
        by_tier = {"verified": 0, "observed": 0, "unconfirmed": 0}
        verified = priced = 0
        for c in cards:
            k = c.get("category") or "other"
            cats[k] = cats.get(k, 0) + 1
            vk = c.get("verify") or "self_described"
            by_verify[vk] = by_verify.get(vk, 0) + 1
            tk = _tier_of(vk)
            by_tier[tk] = by_tier.get(tk, 0) + 1
            p = c.get("protocol")
            if p: protos[p] = protos.get(p, 0) + 1
            cc = c.get("country")
            if cc: countries[cc] = countries.get(cc, 0) + 1
            if c.get("verify") == "verified": verified += 1
            if c.get("price"): priced += 1
        for c in items:
            c["country_zh"] = geoname.country_zh(c.get("country"))
        self._json(200, {"updated": d.get("updated"), "count": len(cards), "total": total,
                         "page": page, "per": per, "pages": pages, "items": items,
                         "categories": d.get("categories") or {},
                         "facets": {"categories": cats, "protocols": protos,
                                    "countries": countries,
                                    "by_verify": by_verify,
                                    "by_tier": by_tier,
                                    "country_names": {cc: geoname.country_zh(cc) for cc in countries},
                                    "verified": verified, "price": priced}},
                   {"Cache-Control": "no-store"}, head)

    def _other_counts(self, head):
        """Cheap unclassified split for the cards page (replaces four paged calls)."""
        self._json(200, {"updated": _now(), "other": _other_split()},
                   {"Cache-Control": "no-store"}, head)

    def _verifications_page(self, query, head):
        """Compact paged view for the verification page (full JSON stays at /api/verifications.json)."""
        qs = urllib.parse.parse_qs(query)
        page, per = _page_args(qs, default=18)
        records = _ttl("verifications:list", 30, _verification_summaries)
        updated = verification.now_iso()
        q = (qs.get("q", [""])[0] or "").strip().lower()
        result = qs.get("result", [""])[0]
        level = qs.get("level", [""])[0]

        def keep(r):
            if result and r.get("result") != result: return False
            if level and r.get("level") != level: return False
            if q:
                claim = r.get("claim") or {}
                hay = " ".join(str(x or "") for x in (r.get("name"), r.get("url"), r.get("result"),
                                                     claim.get("zh"), claim.get("en")))
                if q not in hay.lower(): return False
            return True

        rows = [r for r in records if keep(r)]
        total = len(rows)
        pages = max(1, (total + per - 1) // per)
        page = min(page, pages)
        counts = {}
        levels = {}
        for r in records:
            k = r.get("result") or "unknown"
            counts[k] = counts.get(k, 0) + 1
            lv = r.get("level") or "unknown"
            levels[lv] = levels.get(lv, 0) + 1
        self._json(200, {"updated": updated, "count": len(records), "total": total,
                         "page": page, "per": per, "pages": pages,
                         "items": rows[(page - 1) * per: page * per], "facets": counts, "levels": levels},
                   {"Cache-Control": "no-store"}, head)

    def _verification(self, rid, head):
        con = db.connect()
        try:
            rec, snapshot = verification.published(con, rid)
            version_meta = None
            latest_alias = False
            if rec:
                import credential_versions
                if snapshot and snapshot.get("version_id"):
                    # Free surface published an older immutable version; cite that
                    # one, never the fresher latest alias.  The alias page itself
                    # stays the indexable citation surface, so keep it self-canonical.
                    version_meta = credential_versions.version_meta(con, snapshot["version_id"])
                    latest_alias = True
                elif not con.execute("SELECT 1 FROM verifications WHERE id=?", (rid,)).fetchone():
                    version_meta = credential_versions.version_meta(con, rid)
                elif str(rid).startswith("v_"):
                    # The stable v_<subject> alias resolves to the current payload.
                    # Label it separately from a permanent /v/<version_sha> URL.
                    version_meta = credential_versions.latest_meta(con, rid)
                    latest_alias = version_meta is not None
        finally:
            con.close()
        if not rec:
            return self._json(404, {"error": "not found"}, self._cors(), head)
        if verification.contains_private_evidence(rec):
            return self._json(451, {
                "error": "verification record withheld", "code": "record_withheld",
                "reason": "legacy signed record contains private internal evidence"},
                {"Cache-Control": "no-store", **self._cors()}, head)
        rec = verification.public_record(rec)
        rec["citation"] = citation_track.embed_for_record(
            rec, version_id=None if latest_alias else (version_meta or {}).get("version_id"))
        if version_meta:
            rec["citation"]["version"] = {
                k: version_meta.get(k) for k in
                ("version_id", "version_no", "subject_id", "record_sha256")}
            rec["citation"]["version"].update({
                "alias": "latest" if latest_alias else "permanent",
                "immutable": not latest_alias,
                "version_immutable": True,
            })
        if snapshot:
            # Free surface: state/lag/published time, so a mirror can see that it
            # is copying a delayed copy rather than the live record.
            rec["snapshot"] = snapshot
        self._json(200, rec, self._cors(), head)

    def _verification_page(self, rid, head):
        con = db.connect()
        try:
            rec, snapshot = verification.published(con, rid)
            version_meta = None
            latest_alias = False
            if rec:
                import credential_versions
                if snapshot and snapshot.get("version_id"):
                    version_meta = credential_versions.version_meta(con, snapshot["version_id"])
                    latest_alias = True
                elif not con.execute("SELECT 1 FROM verifications WHERE id=?", (rid,)).fetchone():
                    version_meta = credential_versions.version_meta(con, rid)
                elif str(rid).startswith("v_"):
                    version_meta = credential_versions.latest_meta(con, rid)
                    latest_alias = version_meta is not None
        finally:
            con.close()
        if not rec:
            return self._send(404, b"verification not found", "text/plain; charset=utf-8", head=head)
        if verification.contains_private_evidence(rec):
            return self._send(451, b"verification record withheld: legacy private evidence",
                              "text/plain; charset=utf-8", {"Cache-Control": "no-store"}, head)
        pub = verification.public_record(rec)
        pub["citation"] = citation_track.embed_for_record(
            pub, version_id=None if latest_alias else (version_meta or {}).get("version_id"))
        if version_meta:
            pub["citation"]["version"] = {
                k: version_meta.get(k) for k in
                ("version_id", "version_no", "subject_id", "record_sha256")}
            pub["citation"]["version"].update({
                "alias": "latest" if latest_alias else "permanent",
                "immutable": not latest_alias,
                "version_immutable": True,
            })
        if snapshot:
            pub["snapshot"] = snapshot
        body = verification.render_page(
            pub, version_meta=version_meta, latest_alias=latest_alias,
            snapshot=snapshot).encode("utf-8")
        cache = "no-store" if version_meta and not latest_alias else "no-cache"
        self._send(200, body, "text/html; charset=utf-8", {"Cache-Control": cache}, head)

    def _verify(self, url):
        if not url:
            return self._json(400, {"error": "url is required"}, self._cors())
        try:
            rec = run_verify_probe(url)
        except VerifyBusy:
            return self._json(503, {"error": "verification busy, retry shortly",
                                    "code": "verify_busy", "retry_after": 5},
                              {"Retry-After": "5", **self._cors()})
        except VerifyTimeout:
            return self._json(504, {"error": "verification timed out", "code": "verify_timeout",
                                    "retry_after": 5},
                              {"Retry-After": "5", **self._cors()})
        except Exception as e:
            return self._json(502, {"error": "verification failed", "detail": type(e).__name__ + ": " + str(e)[:200]}, self._cors())
        self._json(200, rec, self._cors())

    def _pay402(self, sku, resource, units, reason="payment required", status=402, head=False):
        """Return the v2 PaymentRequired body plus the canonical base64 header."""
        doc = payments.payment_required(sku, resource, units, reason)
        headers = {**self._cors(), "Cache-Control": "no-store"}
        if status == 402:
            headers["PAYMENT-REQUIRED"] = base64.b64encode(
                json.dumps(doc, separators=(",", ":")).encode()).decode()
        return self._json(status, doc, headers, head)

    def _paid(self, path):
        """Metered x402 skills.  Free surfaces never pass through here."""
        sku = PAID_SKUS.get(path.rstrip("/"))
        if not sku:
            self._drain_body()
            return self._json(404, {"error": "unknown paid skill"}, self._cors())
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length > 2_097_152:
            self.close_connection = True
            return self._json(413, {"error": "request too large"}, self._cors())
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}") if length else {}
        except Exception:
            return self._json(400, {"error": "invalid json body"}, self._cors())
        if not isinstance(payload, dict):
            return self._json(400, {"error": "body must be an object"}, self._cors())

        # A discovery probe must reach the 402 challenge before body validation,
        # so an empty/invalid batch is quoted at the one-item minimum and only
        # rejected once the caller is actually paying (or spending credit).
        invalid_batch = None
        if sku == "batch_status":
            batch_items = payload.get("urls") or payload.get("cards") or []
            if not isinstance(batch_items, list):
                invalid_batch = "urls must be an array"
                count = 1
            else:
                count = len(batch_items)
                if count < 1 or count > payments.BATCH_MAX:
                    invalid_batch = "urls must contain 1..%d items" % payments.BATCH_MAX
                    count = max(1, min(count, payments.BATCH_MAX))
        else:
            count = 1
        quote = payments.quote(sku, count)
        units = int(quote["units"])
        resource = config.site_base().rstrip("/") + path

        session = self.headers.get("X-PAYMENT-SESSION") or str(payload.get("session") or "")
        payment = None
        raw_payment = (self.headers.get("PAYMENT-SIGNATURE")
                       or self.headers.get("X-PAYMENT") or "").strip()
        if raw_payment:
            try:
                payment = payments.parse_payment_header(raw_payment)
            except payments.PaymentError as e:
                return self._pay402(sku, resource, units, e.message, status=e.status)
        elif isinstance(payload.get("payment"), dict):
            payment = payload["payment"]
        elif isinstance(payload.get("payment"), str):
            try:
                payment = payments.parse_payment_header(payload["payment"])
            except payments.PaymentError as e:
                return self._pay402(sku, resource, units, e.message, status=e.status)

        con = payments.connect()
        try:
            payer = payments.verify_session(session) if session else None
            if payer:
                if invalid_batch:
                    return self._json(400, {"error": invalid_batch}, self._cors())
                bal, _exp = payments.balance_of(con, payer)
                if bal >= units:
                    try:
                        data = self._paid_data(sku, payload, con)
                    except PaidFail as e:
                        return self._json(e.status, {"error": e.message, "charged": False,
                                                     "sku": sku}, self._cors())
                    rec = payments.charge_credit(con, payer, sku, units)
                    if rec is None:
                        return self._pay402(sku, resource, units,
                                            "credit balance is insufficient")
                    billing = self._billing(sku, units, rec, token=session)
                    return self._json(200, {"ok": True, "sku": sku, "data": data, "billing": billing},
                                      {**self._cors(), "Cache-Control": "no-store"})

            if payment is None:
                return self._pay402(sku, resource, units)
            if invalid_batch:
                return self._json(400, {"error": invalid_batch}, self._cors())

            try:
                verified = payments.verify_payment(payment, units)
            except payments.PaymentError as e:
                return self._pay402(sku, resource, units, e.message, status=e.status)
            request_hash = payments.request_fingerprint(sku, units, payload)
            state = payments.payment_state(con, verified["nonce"])
            if state and state.get("request_hash") and not hmac.compare_digest(
                    str(state["request_hash"]), request_hash):
                return self._json(409, {"error": "payment receipt is bound to a different request",
                                        "code": "payment_request_mismatch", "charged": False,
                                        "sku": sku}, self._cors())
            # A confirmed retry returns the exact stored response without a
            # second query, ledger charge or facilitator call. Pending calls
            # reuse the result computed during the first request.
            data = None
            complete_response = False
            if state and state.get("response_json"):
                try:
                    stored = json.loads(state["response_json"])
                    complete_response = bool(stored.get("ok") and stored.get("billing")
                                            and "data" in stored)
                    if state.get("ledger_id") and complete_response:
                        return self._json(200, stored, {**self._cors(), "Cache-Control": "no-store"})
                    if isinstance(stored.get("data"), dict):
                        data = stored["data"]
                except (ValueError, TypeError):
                    pass
            if state and state.get("ledger_id") and not state.get("request_hash") \
                    and not complete_response:
                return self._json(409, {
                    "error": "the original response for this pre-upgrade payment is unavailable",
                    "code": "stored_response_unavailable", "charged": True,
                    "sku": sku, "tx_hash": state.get("tx_hash") or ""}, self._cors())
            incomplete_response = bool(state and state.get("ledger_id") and not complete_response)
            if state and state.get("status") not in ("settling", "pending", "unknown") \
                    and not incomplete_response:
                return self._json(409, {"error": "payment receipt was already processed",
                                        "code": "payment_already_processed", "charged": False,
                                        "sku": sku, "status": state.get("status")}, self._cors())
            # Reserve the nonce before forwarding: replay and concurrency both
            # lose this insert, so the facilitator can never settle it twice.
            if not state and not payments.reserve_payment(con, verified, sku, units, request_hash):
                return self._json(409, {"error": "payment already used", "code": "replay",
                                        "charged": False, "sku": sku}, self._cors())
            state = payments.payment_state(con, verified["nonce"])
            if state and state.get("status") == "settling" and not state.get("tx_hash") \
                    and state.get("response_json"):
                # The first request has finished its local query and is about
                # to settle. Only a fresh in-flight reservation is suppressed;
                # an old unknown outcome must be recoverable with idempotency.
                age = payments.iso_age_seconds(state.get("used_at") or "")
                if age < max(90, config.X402_FACILITATOR_TIMEOUT * 3):
                    return self._json(202, {
                        "ok": False, "status": "settling", "code": "settlement_in_progress",
                        "charged": False, "sku": sku, "retry_with_same_payment": True},
                        {**self._cors(), "Cache-Control": "no-store", "Retry-After": "5"})

            # Execute before settlement: a failed query costs the caller nothing.
            # A pending retry reuses the cached result instead of repeating a
            # potentially expensive outbound x402 check.
            try:
                if data is None:
                    data = self._paid_data(sku, payload, con)
            except PaidFail as e:
                if not state or not state.get("tx_hash"):
                    payments.release_payment(con, verified["nonce"])
                return self._json(e.status, {"error": e.message, "charged": False, "sku": sku},
                                  self._cors())

            # Cache only the query result until settlement is confirmed. This
            # is never returned as a successful paid response by itself.
            try:
                payments.save_payment_response(con, verified["nonce"], {"data": data})
            except Exception:
                pass

            if state and state.get("ledger_id"):
                # Upgrade/recovery path: the charge exists but the complete
                # HTTP response was not cached. Rebuild it from the ledger;
                # never call settle() or wait_receipt() again.
                settlement_info = {
                    "tx_hash": state.get("tx_hash") or "",
                    "block_number": state.get("block_number"),
                    "confirmations": state.get("confirmations"),
                    "status": "settled", "facilitator": config.X402_FACILITATOR_URL,
                    "network": config.X402_NETWORK}
                rec = payments.finalize_payment(con, verified, sku, units, settlement_info,
                                                recover=True)
                return self._paid_success(con, verified, sku, units, data, rec, settlement_info)

            if not config.X402_FACILITATOR_URL:
                payments.fail_payment(con, verified["nonce"], "not_configured",
                                      "settlement facilitator is not configured")
                return self._json(503, {"error": "settlement facilitator is not configured",
                                        "code": "settlement_unavailable", "charged": False,
                                        "sku": sku}, self._cors())

            fac_payload = {
                "x402Version": 1, "scheme": "exact", "network": config.X402_NETWORK,
                "payload": {
                    "signature": verified["signature"],
                    "authorization": {
                        "from": verified["payer"], "to": verified["payee"],
                        "value": str(verified["value"]),
                        "validAfter": str(verified["valid_after"]),
                        "validBefore": str(verified["valid_before"]),
                        "nonce": verified["nonce"],
                    },
                },
            }
            try:
                if state and state.get("tx_hash"):
                    # Never re-forward a transaction that was already broadcast.
                    result = {"tx_hash": state["tx_hash"],
                              "pending": not state.get("ledger_id")}
                elif state and state.get("status") == "settling" and not state.get("tx_hash") \
                        and state.get("response_json"):
                    # Another request has already queried and is submitting.
                    # Old unknown outcomes may be retried with idempotency.
                    age = payments.iso_age_seconds(state.get("used_at") or "")
                    if age < max(90, config.X402_FACILITATOR_TIMEOUT * 3):
                        return self._json(202, {
                            "ok": False, "status": "settling", "code": "settlement_in_progress",
                            "charged": False, "sku": sku, "retry_with_same_payment": True,
                            "message": "Settlement is already in progress; retry shortly with the "
                                       "same payment signature and identical request body."},
                            {**self._cors(), "Cache-Control": "no-store", "Retry-After": "5"})
                else:
                    result = settlement.settle(fac_payload,
                                               payments.accepts_for(sku, resource, units),
                                               idempotency_key=verified["nonce"])
                    if result.get("tx_hash"):
                        payments.mark_payment_pending(
                            con, verified["nonce"], result["tx_hash"],
                            "pending" if result.get("pending") else "settling")
            except settlement.SettleError as e:
                state = "unknown" if e.retryable else e.code
                payments.fail_payment(con, verified["nonce"], state, e.message)
                return self._json(e.status, {
                    "error": e.message, "code": e.code, "charged": False, "sku": sku,
                    "tx_hash": e.tx_hash or "", "settlement_status": state,
                    "retryable": e.retryable}, {**self._cors(), "Cache-Control": "no-store"})

            try:
                receipt_info = settlement.wait_receipt(result["tx_hash"])
            except settlement.SettleError as e:
                payments.fail_payment(con, verified["nonce"], "reverted", e.message)
                return self._json(502, {"error": e.message, "code": e.code, "charged": False,
                                        "sku": sku, "tx_hash": result["tx_hash"],
                                        "settlement_status": "reverted"}, self._cors())
            except Exception:
                receipt_info = {"tx_hash": result["tx_hash"], "block_number": None,
                                "confirmations": 0, "status": "pending"}
            settlement_info = {
                "tx_hash": receipt_info["tx_hash"],
                "block_number": receipt_info.get("block_number"),
                "confirmations": receipt_info.get("confirmations"),
                "status": receipt_info.get("status") or "settled",
                "facilitator": config.X402_FACILITATOR_URL,
                "network": config.X402_NETWORK,
            }
            if settlement_info["status"] != "settled":
                payments.mark_payment_pending(
                    con, verified["nonce"], settlement_info["tx_hash"], "pending",
                    "waiting for the required on-chain confirmations")
                return self._json(202, {
                    "ok": False, "status": "pending", "code": "settlement_pending",
                    "charged": False, "sku": sku, "tx_hash": settlement_info["tx_hash"],
                    "confirmations": settlement_info.get("confirmations") or 0,
                    "retry_with_same_payment": True,
                    "message": "Transaction is not confirmed yet. Retry with the same payment "
                               "signature and identical request body; no second payment is required."},
                    {**self._cors(), "Cache-Control": "no-store", "Retry-After": "10"})
            try:
                rec = payments.finalize_payment(
                    con, verified, sku, units, settlement_info,
                    recover=bool(state and state.get("ledger_id")))
            except payments.PaymentError as e:
                return self._json(500, {"error": "settlement succeeded but the ledger could not be written",
                                        "code": e.code, "charged": True,
                                        "tx_hash": settlement_info["tx_hash"], "sku": sku},
                                  self._cors())

            return self._paid_success(con, verified, sku, units, data, rec, settlement_info)
        finally:
            con.close()

    def _paid_success(self, con, verified, sku, units, data, rec, settlement_info):
        token = ""
        if rec["remaining"] > 0:
            try:
                token = payments.issue_session(verified["payer"])
            except payments.PaymentError:
                token = ""
        billing = self._billing(sku, units, rec, token=token,
                                authorization_hash=verified["authorization_hash"])
        receipt = {
            "success": True, "x402Version": 2, "network": "eip155:%d" % int(config.X402_CHAIN_ID),
            "network_name": config.X402_NETWORK,
            "payer": verified["payer"], "transaction": settlement_info["tx_hash"],
            "block_number": settlement_info["block_number"],
            "confirmations": settlement_info["confirmations"],
            "settlement_status": settlement_info["status"],
            "amount_usdc": payments.units_to_usdc(units),
            "remaining_usdc": payments.units_to_usdc(rec["remaining"]),
        }
        receipt_b64 = base64.b64encode(
            json.dumps(receipt, separators=(",", ":")).encode()).decode()
        extra = {**self._cors(), "Cache-Control": "no-store",
                 "PAYMENT-RESPONSE": receipt_b64,
                 "X-PAYMENT-RESPONSE": receipt_b64}
        if token:
            extra["X-PAYMENT-SESSION"] = token
        response_doc = {"ok": True, "sku": sku, "data": data, "billing": billing}
        try:
            payments.save_payment_response(con, verified["nonce"], response_doc)
        except Exception as e:
            # The charge and response are already committed; a cache write
            # failure must not turn a successful paid call into an error.
            print("payment response cache failed nonce=%s… %s: %s" %
                  (verified["nonce"][:12], type(e).__name__, str(e)[:160]),
                  file=sys.stderr, flush=True)
        return self._json(200, response_doc, extra)

    def _billing(self, sku, units, rec, token="", authorization_hash=None):
        return {
            "currency": "USDC",
            "network": config.X402_NETWORK,
            "sku": sku,
            "charged_units": str(units),
            "charged_usdc": payments.units_to_usdc(units),
            "remaining_units": str(rec["remaining"]),
            "remaining_usdc": payments.units_to_usdc(rec["remaining"]),
            "credit_expires_at": rec.get("credit_expires_at") or "",
            "session_expires_at": payments.session_expiry(token) if token else "",
            "payment_mode": rec.get("mode"),
            "ledger_id": rec.get("ledger_id"),
            "authorization_hash": authorization_hash or "",
            "tx_hash": rec.get("tx_hash") or "",
            "block_number": rec.get("block_number"),
            "confirmations": rec.get("confirmations"),
            "settlement_status": rec.get("settlement_status") or "",
            "facilitator": config.X402_FACILITATOR_URL if rec.get("mode") == "x402" else "",
        }

    def _paid_data(self, sku, payload, con):
        if sku == "card_lookup":
            return self._paid_lookup(payload)
        if sku == "card_verify":
            return self._paid_verify(payload, con)
        if sku == "stats_snapshot":
            return self._paid_stats(con)
        if sku == "batch_status":
            return self._paid_batch(payload)
        if sku == "x402_check":
            return self._paid_x402_check(payload)
        if sku == "pricing_intel":
            return self._paid_pricing_intel(payload, con)
        raise PaidFail(404, "unknown paid skill")

    def _paid_x402_check(self, payload):
        url = str(payload.get("url") or "").strip()
        if not url:
            raise PaidFail(400, "url is required")
        method = str(payload.get("method") or "GET").upper()
        if method not in ("GET", "HEAD"):
            raise PaidFail(400, "read-only checker supports GET or HEAD only")
        settlements = payload.get("settlements") in (True, "1", 1, "true", "yes")
        try:
            return x402_check.check_endpoint(url, method=method, settlements=settlements)
        except x402_check.CheckError as e:
            raise PaidFail(e.status, e.message)
        except Exception as e:
            raise PaidFail(502, "check failed: %s" % type(e).__name__)

    def _paid_pricing_intel(self, payload, con):
        d = _grid_doc()
        category = str(payload.get("category") or "").strip() or None
        try:
            limit = int(payload.get("limit") or 20)
        except (TypeError, ValueError):
            limit = 20
        out = pricing_intel.build(d.get("cards") or [], pricing_intel.alive_urls(con),
                                  category=category, limit=limit)
        out["as_of"] = d.get("updated")
        return out

    def _paid_lookup(self, payload):
        d = _grid_doc()
        cards = d.get("cards") or []
        q = str(payload.get("q") or payload.get("query") or "").strip().lower()
        cat = str(payload.get("category") or "").strip()
        country = str(payload.get("country") or "").strip()
        status_f = str(payload.get("status") or "").strip()
        try:
            limit = int(payload.get("limit") or 10)
        except (TypeError, ValueError):
            limit = 10
        limit = min(50, max(1, limit))

        def keep(c):
            if cat and (c.get("category") or "other") != cat:
                return False
            if country and c.get("country") != country:
                return False
            if status_f and c.get("verify") != status_f:
                return False
            if q:
                hay = " ".join(str(c.get(k) or "") for k in
                               ("name", "name_zh", "description", "description_zh", "provider",
                                "endpoint", "card_url"))
                hay += " " + " ".join(c.get("skills") or [])
                if q not in hay.lower():
                    return False
            return True

        rows = [c for c in cards if keep(c)]
        rows.sort(key=lambda c: str(c.get("exchanged_at") or c.get("first_seen") or ""), reverse=True)
        fields = ("name", "name_zh", "provider", "endpoint", "category", "country", "verify",
                  "tier", "authorization", "card_url", "skills", "description")
        items = [{k: c.get(k) for k in fields} for c in rows[:limit]]
        return {"query": q, "total": len(rows), "returned": len(items),
                "items": items, "as_of": d.get("updated")}

    def _paid_verify(self, payload, con):
        rid = str(payload.get("id") or payload.get("record_id") or "").strip()
        target = str(payload.get("url") or payload.get("card_url") or payload.get("domain") or "").strip()
        category = str(payload.get("category") or "").strip()
        if category and not rid and not target:
            d = _grid_doc()
            in_cat = [c for c in d.get("cards") or []
                      if (c.get("category") or "other") == category]
            verified = [c for c in in_cat if c.get("verify") == "verified"]
            alive = pricing_intel.alive_urls(con)
            usable = [c for c in verified if c.get("card_url") in alive]
            usable.sort(key=lambda c: str(c.get("last_checked") or ""), reverse=True)
            try:
                limit = int(payload.get("limit") or 20)
            except (TypeError, ValueError):
                limit = 20
            limit = min(50, max(1, limit))
            items = []
            for c in usable[:limit]:
                row = con.execute("SELECT record FROM verifications WHERE subject_url=? "
                                  "ORDER BY checked_at DESC LIMIT 1", (c.get("card_url"),)).fetchone()
                if not row:
                    continue
                try:
                    rec = json.loads(row[0])
                except (TypeError, ValueError):
                    continue
                items.append(verification.summary(verification.public_record(rec)))
            return {"category": category, "category_total": len(in_cat),
                    "verified": len(verified), "usable": len(usable),
                    "returned": len(items), "items": items, "as_of": d.get("updated")}
        rec = None
        if rid:
            rec = verification.get(con, rid)
        elif target:
            row = con.execute("SELECT record FROM verifications WHERE subject_url=?", (target,)).fetchone()
            if row:
                rec = json.loads(row[0])
            elif "://" not in target:
                want = target.lower()
                for (raw,) in con.execute("SELECT record FROM verifications"):
                    try:
                        candidate = json.loads(raw)
                    except Exception:
                        continue
                    if _host(candidate.get("url")) == want:
                        rec = candidate
                        break
        else:
            raise PaidFail(400, "id, url or category is required")
        if not rec:
            raise PaidFail(404, "verification record not found")
        out = verification.public_record(rec)
        out["citation"] = citation_track.embed_for_record(out)
        # Paid surface: the current record plus an explicit freshness statement.
        # The free surface publishes the same record only after the lag, so this
        # block is what a buyer is actually paying for.
        checked = (rec.get("check") or {}).get("checked_at")
        age = None
        try:
            age = int(time.time() - datetime.datetime.strptime(
                str(checked), "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=datetime.timezone.utc).timestamp())
        except (TypeError, ValueError):
            age = None
        out["freshness"] = {
            "lag_days": 0,
            "checked_at": checked,
            "age_seconds": age,
            "next_check_at": rec.get("next_check_at"),
            "guaranteed": True,
            "note": "current signed record; the free surface publishes it only "
                    "after its freshness lag",
        }
        return out

    def _paid_stats(self, con):
        d = _grid_doc()
        cards = d.get("cards") or []
        by_verify, by_tier, by_auth, by_category = {}, {}, {}, {}
        for c in cards:
            for bucket, key, default in ((by_verify, c.get("verify"), "unknown"),
                                         (by_tier, c.get("tier"), "unknown"),
                                         (by_auth, c.get("authorization"), "unknown"),
                                         (by_category, c.get("category"), "other")):
                k = key or default
                bucket[k] = bucket.get(k, 0) + 1
        records = _verification_summaries()
        return {"as_of": d.get("updated"), "total_cards": len(cards),
                "total_verifications": len(records),
                "by_verify": by_verify, "by_tier": by_tier,
                "by_authorization": by_auth, "by_category": by_category}

    def _paid_batch(self, payload):
        items = payload.get("urls") or payload.get("cards") or []
        if not isinstance(items, list):
            raise PaidFail(400, "urls must be an array")
        d = _grid_doc()
        index = {}
        for c in d.get("cards") or []:
            for key in (c.get("card_url"), c.get("endpoint")):
                if key:
                    index.setdefault(str(key).lower(), c)
        out = []
        found = 0
        for raw in items:
            url = str(raw or "").strip()
            hit = index.get(url.lower()) if 0 < len(url) <= 2048 else None
            if hit:
                found += 1
                out.append({"url": url, "found": True, "name": hit.get("name"),
                            "verify": hit.get("verify"), "tier": hit.get("tier"),
                            "authorization": hit.get("authorization"),
                            "card_url": hit.get("card_url")})
            else:
                out.append({"url": url, "found": False,
                            "verify": "unknown", "tier": None, "authorization": None})
        return {"requested": len(items), "found": found, "items": out, "as_of": d.get("updated")}

    def _diary_api(self, query, head):
        qs = urllib.parse.parse_qs(query)
        def one(k, default=""):
            return (qs.get(k, [default])[0] or "").strip()
        def num(k, default):
            try:
                return int(one(k, str(default)) or default)
            except (TypeError, ValueError):
                return default
        per = num("limit", 0) or num("per", diary.DIARY_PER)
        page = 1 if "limit" in qs else num("page", 1)
        con = db.connect()
        try:
            data = diary.list_entries(con, page=page, per=per, month=one("month"), date=one("date"))
        finally:
            con.close()
        self._json(200, data, {"Cache-Control": "no-store"}, head)

    def _diary_index(self, query, head):
        qs = urllib.parse.parse_qs(query)
        def one(k):
            return (qs.get(k, [""])[0] or "").strip()
        try:
            page = int(one("page") or 1)
        except ValueError:
            page = 1
        try:
            per = int(one("per") or diary.DIARY_PER)
        except ValueError:
            per = diary.DIARY_PER
        month, date = one("month"), one("date")
        con = db.connect()
        try:
            data = diary.list_entries(con, page=page, per=per, month=month, date=date)
        finally:
            con.close()
        body = diary.render_index(data, month=month, date=date).encode("utf-8")
        self._send(200, body, "text/html; charset=utf-8", {"Cache-Control": "no-cache"}, head)

    def _diary_entry(self, day, head):
        day = urllib.parse.unquote(day).strip().strip("/")
        con = db.connect()
        try:
            rec = diary.get(con, day)
        finally:
            con.close()
        if not rec:
            return self._send(404, b"diary entry not found", "text/plain; charset=utf-8", head=head)
        body = diary.render_entry(rec).encode("utf-8")
        self._send(200, body, "text/html; charset=utf-8", {"Cache-Control": "no-cache"}, head)

    def _diary_milestone_index(self, query, head):
        qs = urllib.parse.parse_qs(query)
        def one(k):
            return (qs.get(k, [""])[0] or "").strip()
        try:
            page = int(one("page") or 1)
        except ValueError:
            page = 1
        try:
            per = int(one("per") or diary.DIARY_PER)
        except ValueError:
            per = diary.DIARY_PER
        month = one("month")
        con = db.connect()
        try:
            data = diary.list_milestones(con, page=page, per=per, month=month)
        finally:
            con.close()
        body = diary.render_milestone_index(data, month=month).encode("utf-8")
        self._send(200, body, "text/html; charset=utf-8", {"Cache-Control": "no-cache"}, head)

    def _diary_milestone_entry(self, tail, head):
        tail = urllib.parse.unquote(tail).strip().strip("/")
        day, _, key = tail.partition("/")
        con = db.connect()
        try:
            rec = diary.get_milestone(con, day.strip(), key.strip())
        finally:
            con.close()
        if not rec:
            return self._send(404, b"milestone entry not found", "text/plain; charset=utf-8", head=head)
        body = diary.render_milestone_entry(rec).encode("utf-8")
        self._send(200, body, "text/html; charset=utf-8", {"Cache-Control": "no-cache"}, head)

    def _intents(self, head):
        con = db.connect()
        try:
            rows = con.execute("SELECT intent, COUNT(*) FROM messages GROUP BY intent ORDER BY 2 DESC").fetchall()
            recent = con.execute("SELECT t,intent,text,reply FROM messages ORDER BY id DESC LIMIT 20").fetchall()
        finally:
            con.close()
        # Probe/test traffic keeps only its type; its raw request text can carry
        # internal addresses and is not needed by any public client.
        probe_like = {"test", "verification_request"}
        self._json(200, {"counts": {k: v for k, v in rows},
                         "recent": [{"t": t, "intent": i,
                                     "text": "" if i in probe_like else _redact_private(x[:300]),
                                     "reply": "" if i in probe_like else _redact_private(r[:500]),
                                     "redacted": i in probe_like}
                                    for t, i, x, r in recent]}, self._cors(), head)


def main():
    # Fail closed before binding: without a real secret the /stop control links
    # would be forgeable, so refuse to start instead of degrading silently.
    authz.assert_configured()
    verification.assert_signing_configured()
    if config.production_mode() and not config.OPS_ADMIN_TOKEN:
        raise RuntimeError("OPS_ADMIN_TOKEN is required in production; PROBE_AUTH_SECRET is only a transition fallback")
    netguard.assert_production_safe()
    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST", "0.0.0.0")
    try:
        con = db.connect()
        try:
            geoname.ensure(con)
        finally:
            con.close()
    except Exception:
        pass
    try:
        geoip.ensure_asn_db()  # background; traffic stats stay "unknown" until it lands
    except Exception:
        pass
    srv = BoundedThreadingHTTPServer((host, port), Handler)
    threading.Thread(target=_traffic_warmer, name="traffic-warmer", daemon=True).start()
    threading.Thread(target=_background_warmer, name="background-warmer", daemon=True).start()
    if config.X402_FACILITATOR_URL:
        threading.Thread(target=payment_reconcile.run_forever, name="payment-reconcile",
                         daemon=True).start()
    print(f"longyi-travel-agent on http://{host}:{port}  (public_base={config.public_base()})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
