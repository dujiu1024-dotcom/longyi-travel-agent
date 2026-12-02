"""Polite outbound I/O for discovery.

Everything the cruiser reads from the open web goes through this module so that
politeness is enforced in one place:

* robots.txt is fetched once per host and cached (24h positive, 1h negative);
* requests to the same host are spaced by HOST_MIN_INTERVAL (or Crawl-delay);
* 429/503 responses put the host on a cooldown taken from Retry-After;
* a small global semaphore caps concurrent connections;
* responses are size-capped and gzip is decoded in-memory.

API endpoints that we call under their own quota/ToS (GitHub, search providers,
Common Crawl index) pass robots=False: robots.txt describes crawlers, not API
clients, and those calls already have their own rate limits.
"""
import contextlib
import gzip
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import netguard

UA_TOKEN = "LongyiNetworkCruiser"
UA = os.environ.get("DISCOVERY_UA") or (
    f"{UA_TOKEN}/1.3 (+https://longyiagent.online/)"
)
UA_HEADER = {"User-Agent": UA, "Accept-Encoding": "identity"}

ROBOTS_TTL = 86400
ROBOTS_NEGATIVE_TTL = 3600
ROBOTS_TIMEOUT = float(os.environ.get("ROBOTS_TIMEOUT", "2.5"))
HOST_MIN_INTERVAL = float(os.environ.get("HOST_MIN_INTERVAL", "2"))
MAX_CRAWL_DELAY = float(os.environ.get("MAX_CRAWL_DELAY", "30"))
CONCURRENCY = max(1, int(os.environ.get("CRAWL_WORKERS", "6")))

# Shared infrastructure: indexed by host, used by the fetchers below.
MIN_INTERVAL = {"index.commoncrawl.org": 5.0}

_robots = {}
_robots_lock = threading.Lock()
_sem = threading.Semaphore(CONCURRENCY)

# Last wire outcome per requested URL, so the discovery layer can tell a 404
# from robots/timeout/5xx without a second request.
_outcomes = {}
_outcomes_lock = threading.Lock()
_OUTCOME_MAX = 20000
_requests = [0]
_requests_lock = threading.Lock()


def _count_request():
    with _requests_lock:
        _requests[0] += 1


def request_count():
    with _requests_lock:
        return _requests[0]


def reset_request_count():
    with _requests_lock:
        _requests[0] = 0


def _remember(url, kind, status=None):
    with _outcomes_lock:
        if len(_outcomes) >= _OUTCOME_MAX:
            _outcomes.clear()
        _outcomes[url] = (kind, status, time.time())


def last_outcome(url):
    with _outcomes_lock:
        return _outcomes.get(url)


class HostGate:
    """Reserve request slots per host so parallel callers cannot bunch up.

    A gate can also cap in-flight requests per host.  The verification probes
    use concurrency=1 so two call shapes never hit the same host at once.
    """

    def __init__(self, interval=HOST_MIN_INTERVAL, concurrency=1):
        self.interval = float(interval)
        self.concurrency = max(1, int(concurrency))
        self._last = {}
        self._cooldown = {}
        self._active = {}
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)

    def reserve(self, host, now=None, min_interval=None):
        now = time.monotonic() if now is None else now
        gap = self.interval if min_interval is None else min_interval
        with self._lock:
            last = max(self._last.get(host, 0.0), self._cooldown.get(host, 0.0))
            wait = max(0.0, last + gap - now)
            self._last[host] = now + wait
            return wait

    def wait(self, host, min_interval=None):
        delay = self.reserve(host, min_interval=min_interval)
        if delay:
            time.sleep(delay)

    def cool(self, host, seconds):
        with self._lock:
            self._cooldown[host] = max(self._cooldown.get(host, 0.0), time.monotonic() + seconds)

    def _acquire(self, host):
        with self._cond:
            while self._active.get(host, 0) >= self.concurrency:
                self._cond.wait(1.0)
            self._active[host] = self._active.get(host, 0) + 1

    def _release(self, host):
        with self._cond:
            self._active[host] = max(0, self._active.get(host, 0) - 1)
            self._cond.notify()

    @contextlib.contextmanager
    def slot(self, host, min_interval=None):
        """Wait for this host's turn, then hold its concurrency slot."""
        self.wait(host, min_interval=min_interval)
        self._acquire(host)
        try:
            yield
        finally:
            self._release(host)


_gate = HostGate()


def reset_cache():
    """Tests only: forget robots decisions and host pacing."""
    global _gate
    with _robots_lock:
        _robots.clear()
    _gate = HostGate()


class _Rules:
    """robots.txt rules with longest-match precedence (Allow wins ties).

    urllib.robotparser's can_fetch() follows first-match, which differs between
    CPython versions and mishandles `Disallow: /private` + `Allow: /private/ok`.
    """

    def __init__(self, text):
        self.groups = []  # [(agents, rules, delay)]
        agents, rules, delay = [], [], None

        def flush():
            nonlocal agents, rules, delay
            if agents:
                self.groups.append((agents, rules, delay))
            agents, rules, delay = [], [], None

        for raw in (text or "").splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line or ":" not in line:
                continue
            key, val = line.split(":", 1)
            key, val = key.strip().lower(), val.strip()
            if key == "user-agent":
                if rules or delay is not None:  # a new group starts after rules
                    flush()
                agents.append(val.lower())
            elif key in ("allow", "disallow"):
                if not agents:
                    continue
                if val:
                    rules.append((key == "allow", val))
            elif key == "crawl-delay" and agents:
                try:
                    delay = float(val)
                except ValueError:
                    pass
        flush()

    def _group(self, ua):
        ua = (ua or "").lower()
        best, best_len = None, -1
        for agents, rules, delay in self.groups:
            for a in agents:
                if a == "*":
                    if best is None:
                        best = (rules, delay)
                elif a in ua and len(a) > best_len:
                    best, best_len = (rules, delay), len(a)
        return best

    def can_fetch(self, ua, url):
        g = self._group(ua)
        if not g:
            return True
        path = urllib.parse.urlparse(url).path or "/"
        q = urllib.parse.urlparse(url).query
        if q:
            path += "?" + q
        best_len, verdict = -1, True
        for allow, pattern in g[0]:
            if _path_match(pattern, path):
                if len(pattern) > best_len or (len(pattern) == best_len and allow):
                    best_len, verdict = len(pattern), allow
        return verdict

    def crawl_delay(self, ua):
        g = self._group(ua)
        return g[1] if g else None


def _path_match(pattern, path):
    anchored = pattern.endswith("$")
    p = pattern[:-1] if anchored else pattern
    rx = re.escape(p).replace(r"\*", ".*")
    return bool(re.match(rx + (r"\Z" if anchored else ""), path))


def parse_robots(text):
    """Return (rules parser, sitemap URLs) for a robots.txt body."""
    maps = [m.group(1).strip() for m in re.finditer(r"(?im)^\s*sitemap:\s*(\S+)", text or "")]
    return _Rules(text), maps


def _robots_entry(url):
    p = urllib.parse.urlparse(url if "://" in url else "https://" + str(url))
    base = f"{p.scheme}://{p.netloc}"
    now = time.time()
    with _robots_lock:
        hit = _robots.get(base)
        if hit and now - hit[0] < (ROBOTS_TTL if hit[1] is not None else ROBOTS_NEGATIVE_TTL):
            return hit[1], hit[2]
    text = fetch(base + "/robots.txt", timeout=ROBOTS_TIMEOUT, max_bytes=200_000, robots=False)
    if text is None:
        entry = (now, None, [])
    else:
        parser, maps = parse_robots(text)
        entry = (now, parser, maps)
    with _robots_lock:
        _robots[base] = entry
    return entry[1], entry[2]


def allowed(url):
    """True when robots.txt permits UA_TOKEN to fetch this URL."""
    try:
        parser, _ = _robots_entry(url)
        if parser is None:
            return True  # robots.txt unavailable: standard behaviour is to proceed
        return bool(parser.can_fetch(UA_TOKEN, url))
    except Exception:
        return True


def crawl_delay(url):
    try:
        parser, _ = _robots_entry(url)
        delay = None
        if parser is not None:
            delay = parser.crawl_delay(UA_TOKEN) or parser.crawl_delay("*")
        return min(float(delay), MAX_CRAWL_DELAY) if delay else 0.0
    except Exception:
        return 0.0


def sitemaps(url):
    try:
        _, maps = _robots_entry(url)
        return maps
    except Exception:
        return []


def _retry_after(value, default=60.0):
    if not value:
        return default
    try:
        return min(float(value), 300.0)
    except (TypeError, ValueError):
        pass
    try:
        import email.utils

        when = email.utils.parsedate_to_datetime(value).timestamp()
        return min(max(1.0, when - time.time()), 300.0)
    except Exception:
        return default


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Redirects are followed manually so every hop can be validated."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(netguard.PinnedHTTPConnection, req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(netguard.PinnedHTTPSConnection, req, context=self._context)


# Pinned connections: netguard.is_public_url(pin_address=True) records the
# validated IP for this thread, so urllib does not resolve the host again.
_NO_REDIRECT = urllib.request.build_opener(
    urllib.request.ProxyHandler(), _NoRedirect, _PinnedHTTPHandler(), _PinnedHTTPSHandler()
)


def fetch(url, timeout=10, max_bytes=400_000, accept=None, text_types=None, robots=True,
          method="GET", data=None, headers=None):
    """Fetch a URL politely and return decoded text, or None.

    robots=True checks robots.txt first and honours it. `text_types` is an
    optional tuple of Content-Type substrings; other responses return None.
    Every hop (including a redirect Location taken from a sitemap or robots
    file) must pass netguard, otherwise the worker could be steered at
    localhost or cloud metadata.
    """
    requested = url
    current = url
    for _hop in range(3):
        try:
            parsed = urllib.parse.urlparse(current)
        except Exception:
            _remember(requested, "blocked")
            return None
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            _remember(requested, "blocked")
            return None
        if not netguard.is_public_url(current, pin_address=True):
            _remember(requested, "blocked")
            return None
        if robots and not allowed(current):
            _remember(requested, "robots")
            return None
        host = (parsed.hostname or "").lower()
        interval = MIN_INTERVAL.get(host)
        if robots:
            interval = max(interval or HOST_MIN_INTERVAL, crawl_delay(current))
        _gate.wait(host, min_interval=interval)
        hdrs = dict(UA_HEADER)
        hdrs["Accept"] = accept or "*/*"
        if headers:
            hdrs.update({k: v for k, v in headers.items() if v is not None})
        req = urllib.request.Request(current, data=data, headers=hdrs, method=method)
        status = None
        _count_request()
        try:
            with _sem:
                with _NO_REDIRECT.open(req, timeout=timeout) as resp:
                    status = getattr(resp, "status", None)
                    ctype = resp.headers.get("Content-Type", "")
                    if text_types and not any(t in ctype for t in text_types):
                        _remember(requested, "content_type", status)
                        return None
                    raw = resp.read(max_bytes + 1)
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 503):
                _gate.cool(host, _retry_after(exc.headers.get("Retry-After")))
                _remember(requested, "http", exc.code)
                return None
            if exc.code in netguard.REDIRECT_CODES:
                target = netguard.redirect_target(current, exc.headers.get("Location", ""))
                if not target:
                    _remember(requested, "redirect")
                    return None
                current, method, data = target, "GET", None
                continue
            _remember(requested, "http", exc.code)
            return None
        except Exception as exc:
            kind = "timeout" if isinstance(exc, (TimeoutError, socket.timeout)) else "error"
            _remember(requested, kind)
            return None
        if len(raw) > max_bytes:
            raw = raw[:max_bytes]
        if raw[:2] == b"\x1f\x8b":
            try:
                raw = gzip.decompress(raw)[:max_bytes]
            except Exception:
                _remember(requested, "decode")
                return None
        _remember(requested, "ok", status)
        return raw.decode("utf-8", "replace")
    _remember(requested, "redirect")
    return None
