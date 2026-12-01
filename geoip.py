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
_lock = threading.Lock()
_reader = None
_reader_mtime = None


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
