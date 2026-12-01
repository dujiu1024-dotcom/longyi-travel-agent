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
import gzip
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser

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


class HostGate:
    """Reserve request slots per host so parallel callers cannot bunch up."""

    def __init__(self, interval=HOST_MIN_INTERVAL):
        self.interval = interval
        self._last = {}
        self._cooldown = {}
        self._lock = threading.Lock()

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


_gate = HostGate()


def reset_cache():
    """Tests only: forget robots decisions and host pacing."""
    global _gate
    with _robots_lock:
        _robots.clear()
    _gate = HostGate()


def parse_robots(text):
    """Return (RobotFileParser, sitemap URLs) for a robots.txt body."""
    parser = urllib.robotparser.RobotFileParser()
    try:
        parser.parse((text or "").splitlines())
    except Exception:
        pass
    maps = [m.group(1).strip() for m in re.finditer(r"(?im)^\s*sitemap:\s*(\S+)", text or "")]
    return parser, maps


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


def fetch(url, timeout=10, max_bytes=400_000, accept=None, text_types=None, robots=True,
          method="GET", data=None, headers=None):
    """Fetch a URL politely and return decoded text, or None.

    robots=True checks robots.txt first and honours it. `text_types` is an
    optional tuple of Content-Type substrings; other responses return None.
    """
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    if robots and not allowed(url):
        return None
    host = (parsed.hostname or "").lower()
    interval = MIN_INTERVAL.get(host)
    if robots:
        interval = max(interval or HOST_MIN_INTERVAL, crawl_delay(url))
    _gate.wait(host, min_interval=interval)
    hdrs = dict(UA_HEADER)
    hdrs["Accept"] = accept or "*/*"
    if headers:
        hdrs.update({k: v for k, v in headers.items() if v is not None})
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with _sem:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                ctype = resp.headers.get("Content-Type", "")
                if text_types and not any(t in ctype for t in text_types):
                    return None
                raw = resp.read(max_bytes + 1)
    except urllib.error.HTTPError as exc:
        if exc.code in (429, 503):
            _gate.cool(host, _retry_after(exc.headers.get("Retry-After")))
        return None
    except Exception:
        return None
    if len(raw) > max_bytes:
        raw = raw[:max_bytes]
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)[:max_bytes]
        except Exception:
            return None
    return raw.decode("utf-8", "replace")
