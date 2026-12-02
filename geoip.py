"""Offline IP -> coarse location, using the free DB-IP Lite city database.

The database is refreshed by the worker (exchange.py); nothing here talks to the
network. Lookups are best-effort: a missing database, a private address or a
malformed record simply yields {} and the traffic log keeps going.

DB-IP Lite is CC BY 4.0: https://db-ip.com
"""
import datetime
import gzip
import ipaddress
import os
import threading
import time
import urllib.request

import config

DB_PATH = os.environ.get("GEOIP_DB") or os.path.join(config.HERE, "data", "dbip-city.mmdb")
ASN_DB_PATH = os.environ.get("GEOIP_ASN_DB") or os.path.join(config.HERE, "data", "dbip-asn-lite.mmdb")
_lock = threading.Lock()
_reader = None
_reader_mtime = None
_asn_lock = threading.Lock()
_asn_reader = None
_asn_reader_mtime = None
# IP -> {"asn", "org", "cat"}; traffic aggregation calls this once per hit and
# the same handful of addresses repeat on every page.
_ASN_CACHE = {}
_ASN_CACHE_MAX = 50_000


def _get():
    global _reader, _reader_mtime
    try:
        mtime = os.path.getmtime(DB_PATH)
    except OSError:
        return None
    with _lock:
        if _reader is None or mtime != _reader_mtime:
            try:
                import maxminddb
                _reader = maxminddb.open_database(DB_PATH)
                _reader_mtime = mtime
            except Exception:
                _reader = None
        return _reader


def _get_asn():
    global _asn_reader, _asn_reader_mtime
    try:
        mtime = os.path.getmtime(ASN_DB_PATH)
    except OSError:
        return None
    with _asn_lock:
        if _asn_reader is None or mtime != _asn_reader_mtime:
            try:
                import maxminddb
                _asn_reader = maxminddb.open_database(ASN_DB_PATH)
                _asn_reader_mtime = mtime
            except Exception:
                _asn_reader = None
        return _asn_reader


# ASNs we know are rented compute, not people. The table is deliberately small
# and explicit: it covers the providers that actually show up in access logs.
# Anything else with an ASN stays "residential" (the ASN database already tells
# us it is an end-user network rather than a data centre).
HOSTING_ASN = {
    16276: "OVH", 16509: "Amazon AWS", 14618: "Amazon AWS", 396982: "Google Cloud",
    15169: "Google", 8075: "Microsoft Azure", 14061: "DigitalOcean", 24940: "Hetzner",
    37963: "Alibaba Cloud", 45102: "Alibaba Cloud", 45090: "Tencent Cloud",
    132203: "Tencent Cloud", 20473: "Vultr", 63949: "Linode", 31898: "Oracle Cloud",
    13335: "Cloudflare", 20940: "Akamai", 54113: "Fastly", 51167: "Contabo",
    12876: "Scaleway", 16265: "Leaseweb", 9009: "M247", 199524: "G-Core",
    202053: "UpCloud", 47583: "Hostinger", 26496: "GoDaddy", 22612: "Namecheap",
    36352: "ColoCrossing", 55286: "B2 Net", 40676: "Psychz", 46844: "Sharktech",
    49981: "WorldStream", 28753: "Leaseweb", 60781: "Leaseweb", 42708: "GleSYS",
}
MOBILE_ASN = {
    9808: "China Mobile", 24444: "China Mobile", 24400: "China Mobile",
    4837: "China Unicom", 4808: "China Unicom",
    21928: "T-Mobile", 6167: "Verizon Wireless", 20057: "AT&T Mobility",
}
_HOSTING_ORG = ("amazon", "google", "microsoft", "azure", "digitalocean", "ovh", "hetzner",
                "linode", "vultr", "alibaba", "aliyun", "tencent", "oracle cloud", "cloudflare",
                "akamai", "fastly", "contabo", "scaleway", "leaseweb", "m247", "g-core",
                "upcloud", "hostinger", "godaddy", "namecheap", "colocation", "colocrossing",
                "data center", "datacenter", "dedicated", "hosting", "server", " vps", "cloud")
_MOBILE_ORG = ("mobile", "wireless", "cellular", "lte", " 5g", " 4g", "t-mobile", "vodafone")


def classify_asn(asn, org=""):
    """hosting / mobile / residential / unknown for one ASN + organisation name."""
    try:
        n = int(asn)
    except (TypeError, ValueError):
        n = 0
    if n in HOSTING_ASN:
        return "hosting"
    if n in MOBILE_ASN:
        return "mobile"
    s = (org or "").lower()
    if n and any(k in s for k in _HOSTING_ORG):
        return "hosting"
    if n and any(k in s for k in _MOBILE_ORG):
        return "mobile"
    return "residential" if n else "unknown"


def asn_info(ip):
    """{asn, org, cat} for a public IP; {} when the ASN database has no answer."""
    ip = (ip or "").strip()
    if not ip:
        return {}
    hit = _ASN_CACHE.get(ip)
    if hit is not None:
        return hit
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return {}
    if addr.is_private or addr.is_loopback or addr.is_link_local:
        return {}
    r = _get_asn()
    if r is None:
        return {}
    try:
        d = r.get(ip) or {}
    except Exception:
        return {}
    asn = d.get("autonomous_system_number")
    org = d.get("autonomous_system_organization") or ""
    if not asn:
        return {}
    out = {"asn": int(asn), "org": str(org)[:120], "cat": classify_asn(asn, org)}
    if len(_ASN_CACHE) >= _ASN_CACHE_MAX:
        _ASN_CACHE.clear()
    _ASN_CACHE[ip] = out
    return out


def asn_category(ip):
    return (asn_info(ip) or {}).get("cat") or "unknown"


def locate(ip):
    """Return {cc, city, lat, lon} for a public IP, or {} when unknown."""
    ip = (ip or "").strip()
    if not ip:
        return {}
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return {}
    if addr.is_private or addr.is_loopback or addr.is_link_local:
        return {}
    r = _get()
    if r is None:
        return {}
    try:
        d = r.get(ip) or {}
    except Exception:
        return {}
    loc = d.get("location") or {}
    lat, lon = loc.get("latitude"), loc.get("longitude")
    if lat is None or lon is None:
        return {}
    names = (d.get("city") or {}).get("names") or {}
    country = (d.get("country") or {}).get("iso_code") or ""
    return {"cc": country, "city": names.get("en") or "", "lat": round(float(lat), 3), "lon": round(float(lon), 3)}


# --- monthly refresh of the free DB-IP city database (CC BY 4.0) ------------
_DOWNLOADING = threading.Event()


def _month_url(offset=0):
    d = datetime.date.today().replace(day=1)
    while offset:
        d = (d - datetime.timedelta(days=1)).replace(day=1)
        offset -= 1
    return f"https://download.db-ip.com/free/dbip-city-lite-{d:%Y-%m}.mmdb.gz"


def _download():
    try:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        for offset in (0, 1, 2):
            try:
                req = urllib.request.Request(_month_url(offset), headers={"User-Agent": "longyi-agent/1.0"})
                with urllib.request.urlopen(req, timeout=600) as r:
                    raw = gzip.decompress(r.read())
                tmp = DB_PATH + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(raw)
                os.replace(tmp, DB_PATH)
                return
            except Exception as e:
                print("geoip download failed:", str(e)[:120], flush=True)
    finally:
        _DOWNLOADING.clear()


def ensure_db(days=35):
    """Kick off a background refresh when the database is missing or stale."""
    try:
        age = (time.time() - os.path.getmtime(DB_PATH)) / 86400
        if age < days:
            return
    except OSError:
        pass
    if _DOWNLOADING.is_set():
        return
    _DOWNLOADING.set()
    threading.Thread(target=_download, daemon=True).start()


# --- monthly refresh of the free DB-IP ASN database (CC BY 4.0) -------------
_ASN_DOWNLOADING = threading.Event()


def _month_asn_url(offset=0):
    d = datetime.date.today().replace(day=1)
    while offset:
        d = (d - datetime.timedelta(days=1)).replace(day=1)
        offset -= 1
    return f"https://download.db-ip.com/free/dbip-asn-lite-{d:%Y-%m}.mmdb.gz"


def _download_asn():
    try:
        os.makedirs(os.path.dirname(ASN_DB_PATH), exist_ok=True)
        for offset in (0, 1, 2):
            try:
                req = urllib.request.Request(_month_asn_url(offset), headers={"User-Agent": "longyi-agent/1.0"})
                with urllib.request.urlopen(req, timeout=600) as r:
                    raw = gzip.decompress(r.read())
                tmp = ASN_DB_PATH + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(raw)
                os.replace(tmp, ASN_DB_PATH)
                return
            except Exception as e:
                print("asn download failed:", str(e)[:120], flush=True)
    finally:
        _ASN_DOWNLOADING.clear()


def ensure_asn_db(days=35):
    """Kick off a background refresh of the ASN database used by traffic stats."""
    try:
        age = (time.time() - os.path.getmtime(ASN_DB_PATH)) / 86400
        if age < days:
            return
    except OSError:
        pass
    if _ASN_DOWNLOADING.is_set():
        return
    _ASN_DOWNLOADING.set()
    threading.Thread(target=_download_asn, daemon=True).start()
