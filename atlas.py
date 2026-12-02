"""Card world map: endpoint host -> IP -> city, persisted per card.

The A2A card carries no coordinates. We resolve the endpoint host, look the IP
up in the local DB-IP database, and fall back to the card's inferred country
(centroid) when DNS or the lookup fails. Rows live in `card_geo` so the site
never resolves DNS at render time and history can be refreshed/backfilled.

IP geolocation is the hosting location, not the operator's address; the UI says
so and labels each point's source (ip / country / unknown).
"""
import datetime
import hashlib
import json
import math
import os
import re
import socket
import sqlite3
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import config
import geoip

TOKEN = int(os.environ.get("ATLAS_REFRESH_PER_LAP", "250"))
TTL = 30 * 86400
MISS_TTL = 7 * 86400

# Coarse capitals for the countries the cards actually mention; a fallback only.
COUNTRY_XY = {
    "US": (38.9, -77.0), "CA": (45.4, -75.7), "MX": (19.4, -99.1), "BR": (-23.5, -46.6),
    "AR": (-34.6, -58.4), "CL": (-33.4, -70.6), "GB": (51.5, -0.1), "IE": (53.3, -6.3),
    "FR": (48.9, 2.4), "DE": (52.5, 13.4), "NL": (52.4, 4.9), "BE": (50.8, 4.4),
    "ES": (40.4, -3.7), "PT": (38.7, -9.1), "IT": (41.9, 12.5), "CH": (47.4, 8.5),
    "AT": (48.2, 16.4), "SE": (59.3, 18.1), "NO": (59.9, 10.8), "DK": (55.7, 12.6),
    "FI": (60.2, 24.9), "EE": (59.4, 24.8), "LT": (54.7, 25.3), "LV": (56.9, 24.1),
    "PL": (52.2, 21.0), "CZ": (50.1, 14.4), "SK": (48.1, 17.1), "HU": (47.5, 19.0),
    "RO": (44.4, 26.1), "BG": (42.7, 23.3), "GR": (38.0, 23.7), "TR": (39.9, 32.9),
    "RU": (55.8, 37.6), "UA": (50.5, 30.5), "IL": (32.1, 34.8), "AE": (25.2, 55.3),
    "SA": (24.7, 46.7), "IN": (28.6, 77.2), "SG": (1.35, 103.8), "JP": (35.7, 139.7),
    "KR": (37.6, 127.0), "CN": (39.9, 116.4), "HK": (22.3, 114.2), "TW": (25.0, 121.6),
    "TH": (13.8, 100.5), "VN": (21.0, 105.8), "MY": (3.1, 101.7), "ID": (-6.2, 106.8),
    "PH": (14.6, 121.0), "AU": (-33.9, 151.2), "NZ": (-36.8, 174.8), "ZA": (-26.2, 28.0),
    "NG": (6.5, 3.4), "KE": (-1.3, 36.8), "EG": (30.0, 31.2),
}
RANK = {"ok": 0, "non_a2a": 1, "proto": 2, "auth": 3, "self": 4, "down": 5}
GEO_SCHEMA = """CREATE TABLE IF NOT EXISTS card_geo (
    card_url TEXT PRIMARY KEY, host TEXT, ip TEXT, cc TEXT, city TEXT,
    lat REAL, lon REAL, source TEXT, resolved_at TEXT);
CREATE INDEX IF NOT EXISTS idx_card_geo_host ON card_geo(host);"""


def _now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ts(s):
    try:
        return datetime.datetime.strptime(s or "", "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return 0


def ensure(con):
    try:
        con.executescript(GEO_SCHEMA)
    except Exception:
        pass


_HOME = {"at": 0.0, "v": None}


def home_point():
    """Where our own box sits, for the probe/visit lines. Cached for an hour."""
    now = time.time()
    if now - _HOME["at"] < 3600:
        return _HOME["v"]
    p = None
    try:
        host = urllib.parse.urlparse(config.public_base()).hostname or ""
        ip = socket.gethostbyname(host)
        g = geoip.locate(ip)
        if g and g.get("lat") is not None:
            p = {"name": "LONGYI", "cc": g.get("cc") or "", "city": g.get("city") or "",
                 "lat": g["lat"], "lon": g["lon"], "ip": ip}
    except Exception:
        pass
    _HOME.update(at=now, v=p)
    return p


def verify_state(c):
    st = c.get("exchange") or "pending"
    if st == "sent": return "ok"
    if st == "pending": return "self"
    if st == "needs_auth": return "auth"
    if st == "not_a2a": return "non_a2a"
    if st in ("version", "method", "needs_skill"): return "proto"
    return "down"


def slug(c):
    s = re.sub(r"[^a-z0-9]+", "-", (c.get("name") or "").lower()).strip("-")[:40].strip("-") or "agent"
    return s + "-" + hashlib.sha1((c.get("card_url") or "").encode()).hexdigest()[:6]


def host_of(c):
    u = c.get("endpoint") or c.get("card_url") or ""
    try:
        return (urllib.parse.urlparse(u).hostname or "").lower()
    except Exception:
        return ""


def _one(h):
    try:
        infos = socket.getaddrinfo(h, None, proto=socket.IPPROTO_TCP)
        ip = infos[0][4][0] if infos else ""
        g = geoip.locate(ip)
        if g:
            return h, {"ip": ip, "cc": g.get("cc") or "", "city": g.get("city") or "",
                       "lat": g.get("lat"), "lon": g.get("lon")}
    except Exception:
        pass
    return h, None


def refresh(con, cards, limit=None):
    """Resolve/refresh up to `limit` cards into card_geo; returns rows updated."""
    ensure(con)
    now = datetime.datetime.now(datetime.timezone.utc).timestamp()
    have = {}
    try:
        for url, host, src, at in con.execute("SELECT card_url, host, source, resolved_at FROM card_geo"):
            have[url] = (host, src, _ts(at))
    except Exception:
        pass
    todo = []
    for c in cards:
        u = c.get("card_url") or ""
        hit = have.get(u)
        ttl = MISS_TTL if hit and hit[1] == "unknown" else TTL
        if not hit or now - hit[2] > ttl:
            todo.append(c)
    todo = todo[:len(todo) if limit is None else max(0, int(limit))]
    if not todo:
        return 0
    hosts = sorted({host_of(c) for c in todo if host_of(c)})
    old = socket.getdefaulttimeout()
    socket.setdefaulttimeout(3)
    geo = {}
    try:
        with ThreadPoolExecutor(max_workers=24) as ex:
            for h, g in ex.map(_one, hosts):
                geo[h] = g
    finally:
        socket.setdefaulttimeout(old)
    stamp, rows = _now(), []
    for c in todo:
        u = c.get("card_url") or ""
        if not u:
            continue
        h = host_of(c)
        g = geo.get(h)
        if g:
            rows.append((u, h, g["ip"], g["cc"], g["city"], g["lat"], g["lon"], "ip", stamp))
            continue
        cc = (c.get("country") or "").upper()
        xy = COUNTRY_XY.get(cc)
        if xy:
            rows.append((u, h, None, cc, None, xy[0], xy[1], "country", stamp))
        else:
            rows.append((u, h, None, cc or None, None, None, None, "unknown", stamp))
    try:
        con.executemany("INSERT INTO card_geo(card_url,host,ip,cc,city,lat,lon,source,resolved_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(card_url) DO UPDATE SET "
                        "host=excluded.host, ip=excluded.ip, cc=excluded.cc, city=excluded.city, "
                        "lat=excluded.lat, lon=excluded.lon, source=excluded.source, resolved_at=excluded.resolved_at", rows)
        con.commit()
    except Exception as e:
        print("atlas refresh save failed:", str(e)[:160], flush=True)
        return 0
    return len(rows)


def worldmap_doc(con, cards):
    """Cluster persisted rows; no network, no writes."""
    try:
        rows = {u: (ip, cc, city, lat, lon, src, at) for u, ip, cc, city, lat, lon, src, at in
                con.execute("SELECT card_url, ip, cc, city, lat, lon, source, resolved_at FROM card_geo")}
    except Exception:
        rows = {}
    pts, cov = {}, {"cards": len(cards), "located_ip": 0, "located_country": 0,
                    "unknown": 0, "sources": {"ip": 0, "country": 0, "unknown": 0},
                    "hosts": 0, "hosts_resolved": 0, "cities": 0, "countries": 0,
                    "resolved_at": ""}
    newst = ""
    ip_hosts = set()
    for c in cards:
        h = host_of(c)
        if h:
            cov["hosts"] += 1
        g = rows.get(c.get("card_url") or "")
        if g and g[3] is not None:
            ip, cc, city, lat, lon, src, at = g
            if src == "ip":
                cov["located_ip"] += 1
                if h:
                    ip_hosts.add(h)
                key = (cc or "", city or "")
            else:
                cov["located_country"] += 1
                key = (cc or "", "")
            cov["sources"][src if src in cov["sources"] else "unknown"] += 1
            newst = max(newst, at or "")
        else:
            cov["unknown"] += 1
            cov["sources"]["unknown"] += 1
            continue
        p = pts.get(key)
        if not p:
            p = pts[key] = {"cc": key[0], "city": key[1], "src": src, "lat": 0.0, "lon": 0.0,
                            "n": 0, "hello": 0, "items": [], "v": {}, "resolved_at": at}
        p["n"] += 1
        if c.get("exchanged_at"):
            p["hello"] += 1
        p["lat"] += lat
        p["lon"] += lon
        p["resolved_at"] = max(p["resolved_at"], at or "")
        v = verify_state(c)
        p["v"][v] = p["v"].get(v, 0) + 1
        p["items"].append({"name": c.get("name"), "slug": slug(c), "verify": v})
    for p in pts.values():
        p["lat"] = round(p["lat"] / p["n"], 2)
        p["lon"] = round(p["lon"] / p["n"], 2)
        p["items"].sort(key=lambda x: (RANK.get(x["verify"], 9), (x.get("name") or "").lower()))
        p["items"] = p["items"][:8]
        p["verify"] = max(p["v"], key=p["v"].get) if p["v"] else "down"
        p["mix"] = dict(p["v"])
        del p["v"]
    cov["cities"] = sum(1 for p in pts.values() if p["city"])
    cov["countries"] = len({p["cc"] for p in pts.values() if p["cc"]})
    cov["hosts_resolved"] = len(ip_hosts)
    cov["resolved_at"] = newst
    points = sorted(pts.values(), key=lambda p: -p["n"])
    points = _spread(points)
    relations = _relations(con, cards, points, rows)
    return {"updated": _now(), "total": len(cards), "points": points, "coverage": cov,
            "relations": relations,
            "basis": "point = hosting IP city (DB-IP Lite, per-card card_geo); "
                     "hosting location != operator location",
            "sources": {"ip": "DNS + DB-IP city", "country": "card country (centroid)",
                        "unknown": "no location"}}


def _spread(points):
    """Nudge cities that sit on top of each other (Newark/New York) so dots stay readable."""
    placed = []
    for p in points:
        if p.get("city"):
            for q in placed:
                if abs(p["lat"] - q[0]) < 1.3 and abs(p["lon"] - q[1]) < 1.3:
                    h = hashlib.sha1((p["cc"] + p["city"]).encode()).digest()
                    a = (h[0] / 255.0) * 6.283
                    d = 1.5 + (h[1] / 255.0)
                    p["lat"] = round(p["lat"] + d * math.sin(a), 2)
                    p["lon"] = round(p["lon"] + d * math.cos(a), 2)
                    p["shifted"] = True
                    break
        placed.append((p["lat"], p["lon"]))
    return points


def _relations(con, cards, points, rows):
    """Links we can honestly draw from what is stored. Missing kinds say why."""
    home = home_point()
    by_url = {}
    for c in cards:
        u = c.get("card_url") or ""
        g = rows.get(u)
        if g and g[3] is not None:
            by_url[u] = (float(g[4]), float(g[3]), g[1] or "", g[2] or "")
    probe = [{"cc": p["cc"], "city": p["city"], "lat": p["lat"], "lon": p["lon"], "n": p["n"]}
             for p in points]
    hello = [{"cc": p["cc"], "city": p["city"], "lat": p["lat"], "lon": p["lon"], "n": p["hello"]}
             for p in points if p.get("hello")]
    city_xy = {(p["cc"], p["city"]): (p["lat"], p["lon"])
               for p in points if p.get("city") and p.get("src") == "ip"}
    inbound = []
    try:
        for cc, city, n in con.execute(
                "SELECT COALESCE(ip_country,''), COALESCE(city,''), count(*) FROM visits GROUP BY 1,2"):
            xy = city_xy.get((cc, city))
            src = "city"
            if not xy:
                xy = COUNTRY_XY.get(cc)
                src = "country"
            if not xy or not n:
                continue
            inbound.append({"cc": cc, "city": city if src == "city" else "",
                            "lat": xy[0], "lon": xy[1], "n": n, "src": src})
    except Exception:
        pass
    mutual, pairs = [], {}
    try:
        for raw, in con.execute("SELECT cards FROM visits"):
            try:
                urls = [u for u in json.loads(raw or "[]") if isinstance(u, str)]
            except Exception:
                continue
            ps = [by_url[u] for u in urls if u in by_url]
            for i in range(len(ps)):
                for j in range(i + 1, len(ps)):
                    a, b = ps[i], ps[j]
                    if (a[2], a[3]) == (b[2], b[3]):
                        continue
                    k = tuple(sorted([(a[2], a[3]), (b[2], b[3])]))
                    d = pairs.setdefault(k, {"a_lat": a[1], "a_lon": a[0], "b_lat": b[1], "b_lon": b[0],
                                             "a_city": a[3], "b_city": b[3], "n": 0})
                    d["n"] += 1
        mutual = sorted(pairs.values(), key=lambda x: -x["n"])[:40]
    except Exception:
        pass
    cites = 0
    try:
        cites = con.execute("SELECT count(*) FROM citation_claims WHERE verified=1").fetchone()[0]
    except Exception:
        pass
    return {
        "home": home,
        "types": [
            {"id": "probe", "zh": "探测", "en": "Probe", "edges": len(probe),
             "count": sum(x["n"] for x in probe), "note": "own box -> each located place, one line per place"},
            {"id": "hello", "zh": "Hello 送达", "en": "Hello delivered", "edges": len(hello),
             "count": sum(x["n"] for x in hello), "note": "cards with a successful hello (card.exchanged_at)"},
            {"id": "inbound", "zh": "来访", "en": "Inbound visits", "edges": len(inbound),
             "count": sum(x["n"] for x in inbound), "note": "visits table, grouped by recorded city"},
            {"id": "mutual", "zh": "名片互访", "en": "Card-to-card", "edges": len(mutual),
             "count": sum(x["n"] for x in mutual),
             "note": "no data yet: visits carry no counterpart card_url (visits.cards is empty)"},
            {"id": "citation", "zh": "引用/回复", "en": "Citation / reply", "edges": 0,
             "count": cites, "note": "citation_claims verified=0; messages carry no external identity"},
        ],
        "lines": {"probe": probe, "hello": hello, "inbound": inbound, "mutual": mutual, "citation": []},
    }


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Backfill/refresh card_geo")
    ap.add_argument("--limit", type=int, default=0, help="max cards this run (0 = all)")
    a = ap.parse_args()
    con = sqlite3.connect(os.environ.get("AGENT_DB_PATH") or os.path.join(config.HERE, "data", "agent.db"),
                          timeout=30)
    con.execute("PRAGMA busy_timeout=20000")
    cards = [json.loads(r[0]) for r in con.execute("SELECT doc FROM cards")]
    n = refresh(con, cards, limit=a.limit or None)
    d = worldmap_doc(con, cards)
    print(json.dumps({"updated_rows": n, "coverage": d["coverage"], "points": len(d["points"])},
                     ensure_ascii=False, indent=1))
    con.close()
