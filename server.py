#!/usr/bin/env python3
"""Local / single-box HTTP server.

Routes the static travel journal, the A2A endpoint, verification pages and the
small JSON API. It is intentionally dependency-free so it can run on the new
server or on a laptop before the server exists. Caddy sits in front in production.
"""
import json, mimetypes, os, posixpath, sqlite3, sys, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import a2a_core, config, db, intents, verification

ROOT = os.path.dirname(os.path.abspath(__file__))
STATIC_TOP = {
    "index.html", "cards.html", "visits.html", "startups.html", "verify.html", "demand.html", "api.html",
    "site.js", "site.css", "cards.json", "cards.md", "llms.txt", "openapi.json",
    "sitemap.xml", "robots.txt", ".nojekyll", "agent-card.json",
}
STATIC_PREFIX = ("api/", "a/", "fonts/", ".well-known/")

# Small in-process cache for the generated JSON used by the paged APIs.
_CACHE = {}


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


def _page_args(qs, default=24, limit=96):
    def num(k, fallback):
        try:
            return int(qs.get(k, [fallback])[0])
        except (TypeError, ValueError):
            return fallback
    return max(1, num("page", 1)), min(limit, max(1, num("per", default)))


def _safe_path(path: str):
    path = urllib.parse.unquote(path)
    path = posixpath.normpath(path).lstrip("/")
    if path in ("", "."):
        path = "index.html"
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


class Handler(BaseHTTPRequestHandler):
    server_version = "LongyiNetworkCruiser/1.2"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", extra=None, head=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _json(self, code, obj, extra=None, head=False):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8", extra, head)

    def _cors(self):
        return {"Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, Authorization"}

    def do_OPTIONS(self):
        self._send(204, b"", "text/plain", self._cors())

    def do_HEAD(self):
        self._handle(head=True)

    def do_GET(self):
        self._handle(head=False)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/a2a", "/a2a/", "/a2a/v1", "/a2a/v1/"):
            return self._a2a()
        if parsed.path == "/api/verify":
            qs = urllib.parse.parse_qs(parsed.query)
            return self._verify(qs.get("url", [""])[0])
        return self._json(405, {"error": "method not allowed"}, self._cors())

    def _handle(self, head=False):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path in ("/a2a", "/a2a/", "/a2a/v1", "/a2a/v1/"):
            return self._json(200, {"agent": "longyi-travel-agent",
                                    "methods": ["message/send", "SendMessage", "tasks/get"],
                                    "card": "/.well-known/agent-card.json"}, self._cors(), head)
        if path == "/healthz":
            return self._health(head)
        if path == "/api/verifications.json":
            return self._verifications(head)
        if path == "/api/cards":
            return self._cards_page(parsed.query, head)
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
        if path == "/api/verify":
            qs = urllib.parse.parse_qs(parsed.query)
            return self._verify(qs.get("url", [""])[0])
        full = _safe_path(path)
        if not full or not os.path.isfile(full):
            return self._send(404, b"not found", "text/plain; charset=utf-8", head=head)
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        with open(full, "rb") as f:
            body = f.read()
        cache = "no-cache" if full.endswith((".html", ".json")) else "public, max-age=300"
        self._send(200, body, ctype, {"Cache-Control": cache}, head)

    def _a2a(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 65536:
                return self._json(413, {"error": "request too large"}, self._cors())
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except Exception as e:
            return self._json(400, {"jsonrpc": "2.0", "id": None,
                                    "error": {"code": -32700, "message": f"parse error: {e}"}}, self._cors())
        con = db.connect()
        try:
            out = a2a_core.rpc(payload, con)
        finally:
            con.close()
        self._json(200, out, self._cors())

    def _health(self, head):
        con = db.connect()
        try:
            cards = con.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
            recs = con.execute("SELECT COUNT(*) FROM verifications").fetchone()[0]
        finally:
            con.close()
        self._json(200, {"ok": True, "cards": cards, "verifications": recs,
                         "signing": verification.public_key_doc()["alg"],
                         "public_base": config.public_base()}, self._cors(), head)

    def _verifications(self, head):
        con = db.connect()
        try:
            records = verification.list_records(con)
        finally:
            con.close()
        out = {"updated": verification.now_iso(), "count": len(records),
               "records": [verification.summary(r) for r in records]}
        self._json(200, out, self._cors(), head)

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
        sort = qs.get("sort", ["recent"])[0]

        def keep(c):
            if cat and (c.get("category") or "other") != cat: return False
            if only_ok and c.get("verify") != "ok": return False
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
        verified = priced = 0
        for c in cards:
            k = c.get("category") or "other"
            cats[k] = cats.get(k, 0) + 1
            p = c.get("protocol")
            if p: protos[p] = protos.get(p, 0) + 1
            cc = c.get("country")
            if cc: countries[cc] = countries.get(cc, 0) + 1
            if c.get("verify") == "ok": verified += 1
            if c.get("price"): priced += 1
        self._json(200, {"updated": d.get("updated"), "count": len(cards), "total": total,
                         "page": page, "per": per, "pages": pages, "items": items,
                         "categories": d.get("categories") or {},
                         "facets": {"categories": cats, "protocols": protos,
                                    "countries": countries, "verified": verified, "price": priced}},
                   {"Cache-Control": "no-store"}, head)

    def _verifications_page(self, query, head):
        """Compact paged view for the verification page (full JSON stays at /api/verifications.json)."""
        qs = urllib.parse.parse_qs(query)
        page, per = _page_args(qs, default=18)
        con = db.connect()
        try:
            records = [verification.summary(r) for r in verification.list_records(con)]
        finally:
            con.close()
        updated = verification.now_iso()
        q = (qs.get("q", [""])[0] or "").strip().lower()
        result = qs.get("result", [""])[0]

        def keep(r):
            if result and r.get("result") != result: return False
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
        for r in records:
            k = r.get("result") or "unknown"
            counts[k] = counts.get(k, 0) + 1
        self._json(200, {"updated": updated, "count": len(records), "total": total,
                         "page": page, "per": per, "pages": pages,
                         "items": rows[(page - 1) * per: page * per], "facets": counts},
                   {"Cache-Control": "no-store"}, head)

    def _verification(self, rid, head):
        con = db.connect()
        try:
            rec = verification.get(con, rid)
        finally:
            con.close()
        if not rec:
            return self._json(404, {"error": "not found"}, self._cors(), head)
        self._json(200, rec, self._cors(), head)

    def _verification_page(self, rid, head):
        con = db.connect()
        try:
            rec = verification.get(con, rid)
        finally:
            con.close()
        if not rec:
            return self._send(404, b"verification not found", "text/plain; charset=utf-8", head=head)
        body = verification.render_page(rec).encode("utf-8")
        self._send(200, body, "text/html; charset=utf-8", {"Cache-Control": "no-cache"}, head)

    def _verify(self, url):
        if not url:
            return self._json(400, {"error": "url is required"}, self._cors())
        con = db.connect()
        try:
            rec = verification.verify_card(url, do_handshake=True, con=con)
        finally:
            con.close()
        self._json(200, rec, self._cors())

    def _intents(self, head):
        con = db.connect()
        try:
            rows = con.execute("SELECT intent, COUNT(*) FROM messages GROUP BY intent ORDER BY 2 DESC").fetchall()
            recent = con.execute("SELECT t,intent,text,reply FROM messages ORDER BY id DESC LIMIT 20").fetchall()
        finally:
            con.close()
        self._json(200, {"counts": {k: v for k, v in rows},
                         "recent": [{"t": t, "intent": i, "text": x[:300], "reply": r[:500]}
                                    for t, i, x, r in recent]}, self._cors(), head)


def main():
    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST", "0.0.0.0")
    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"longyi-travel-agent on http://{host}:{port}  (public_base={config.public_base()})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
