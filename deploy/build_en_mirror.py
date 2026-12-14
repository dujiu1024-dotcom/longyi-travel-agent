#!/usr/bin/env python3
"""Write /en/index.html and /en/cards.html from the installed Chinese pages.

The mirror is English by URL: it forces data-l="en", keeps its own canonical,
and sends every link that has no English mirror (verify, API, CSS, ...) to the
root. Detail pages under /en/a/ are written by sitegen with the same idea.
"""
import html
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.environ.get("STATIC_DIR") or os.path.join(os.path.dirname(HERE), "static")
BASE = (os.environ.get("SMOKE_BASE") or "https://longyiagent.online").rstrip("/")

EN_HEAD = ('<script>'
           'document.documentElement.dataset.l="en";document.documentElement.lang="en";'
           'window.FORCE_EN=1;'
           'var _fetch=window.fetch;window.fetch=function(u,o){'
           'if(typeof u==="string"&&/^(?:api\\/|for-ai\\.md|llms\\.txt|cards\\.md|openapi\\.json|sitemap\\.xml|agent-card\\.json)/.test(u))u="/"+u;'
           'return _fetch.call(this,u,o)};</script>')
PREPAINT = re.compile(r'<script>try\{var l=localStorage\.getItem\("lang"\).*?</script>', re.S)
LINK = re.compile(r'(href|src)="([^"]+)"')
TEXT = {
    "index.html": (
        "Longyi Network Cruiser — AI Agent Directory, Status & Signed Verification",
        "Search public AI agents and check whether their endpoints answer. A2A/MCP Agent Card directory, read-only verification, evidence hashes, Ed25519 records and free APIs.",
    ),
    "cards.html": (
        "AI Agent Card Directory & Verification · Longyi Network Cruiser",
        "Search public A2A and MCP AI agent cards by name, capability, category, country and live verification status, with stable evidence pages.",
    ),
}


def local(u):
    """Links with no English mirror go to the root; home, cards and details stay."""
    if re.match(r'^(?:[a-z]+:|//|#|\?)', u, re.I) or u.startswith("/"):
        return u
    clean = u[2:] if u.startswith("./") else u
    if clean.startswith("a/") or clean.split("?")[0] in ("cards.html", "") or u == "./":
        return u
    return "/" + clean


def _links(html):
    """Rewrite href/src in markup only; script templates build their own URLs."""
    out = []
    for part in re.split(r'(<script\b.*?</script>|<style\b.*?</style>)', html, flags=re.S | re.I):
        if re.match(r'<(script|style)\b', part, re.I):
            m = re.match(r'(<[^>]+>)(.*)', part, re.S)
            if m:
                out.append(LINK.sub(lambda x: '%s="%s"' % (x.group(1), local(x.group(2))), m.group(1)) + m.group(2))
            else:
                out.append(part)
        else:
            out.append(LINK.sub(lambda m: '%s="%s"' % (m.group(1), local(m.group(2))), part))
    return "".join(out)


def mirror(src, page):
    s = src
    s = re.sub(r'<html lang="zh" data-l="zh">', '<html lang="en" data-l="en">', s, count=1)
    s = PREPAINT.sub(EN_HEAD, s, count=1)
    s = s.replace('href="site.css?v=', 'href="/site.css?v=').replace('src="site.js?v=', 'src="/site.js?v=')
    s = _links(s)
    if page == "index.html":
        s = s.replace('<link rel="canonical" href="%s/">' % BASE, '<link rel="canonical" href="%s/en/">' % BASE)
        s = s.replace('<meta property="og:url" content="%s/">' % BASE, '<meta property="og:url" content="%s/en/">' % BASE)
        s = s.replace('content="zh_CN"', 'content="en_US"')
    else:
        s = s.replace('<link rel="canonical" href="%s/cards.html">' % BASE,
                      '<link rel="canonical" href="%s/en/cards.html">' % BASE)
    title, desc = TEXT[page]
    s = re.sub(r"<title>.*?</title>", "<title>%s</title>" % html.escape(title), s, count=1)
    s = re.sub(r'<meta property="og:title" content="[^"]*">',
               '<meta property="og:title" content="%s">' % html.escape(title), s, count=1)
    s = re.sub(r'<meta name="twitter:title" content="[^"]*">',
               '<meta name="twitter:title" content="%s">' % html.escape(title), s, count=1)
    s = re.sub(r'<meta name="description" content="[^"]*">',
               '<meta name="description" content="%s">' % html.escape(desc), s, count=1)
    s = re.sub(r'<meta property="og:description" content="[^"]*">',
               '<meta property="og:description" content="%s">' % html.escape(desc), s, count=1)
    s = re.sub(r'<meta name="twitter:description" content="[^"]*">',
               '<meta name="twitter:description" content="%s">' % html.escape(desc), s, count=1)
    if 'hreflang="en"' not in s:
        pair = ('<link rel="alternate" hreflang="zh-CN" href="%s/%s">'
                '<link rel="alternate" hreflang="en" href="%s/en/%s">'
                '<link rel="alternate" hreflang="x-default" href="%s/en/%s">'
                % (BASE, page, BASE, page, BASE, page))
        s = s.replace("</head>", pair + "</head>", 1)
    return s


def main():
    out_dir = os.path.join(STATIC_DIR, "en")
    os.makedirs(out_dir, exist_ok=True)
    for page in ("index.html", "cards.html"):
        src_path = os.path.join(STATIC_DIR, page)
        try:
            with open(src_path, encoding="utf-8") as f:
                src = f.read()
        except OSError as e:
            print("en mirror: cannot read", src_path, e, file=sys.stderr)
            return 1
        body = mirror(src, page)
        dst = os.path.join(out_dir, page)
        tmp = dst + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(body)
        os.chmod(tmp, 0o444)
        try:
            os.chown(tmp, 0, 0)
        except (AttributeError, PermissionError):
            pass
        os.replace(tmp, dst)
        print("en mirror:", dst, len(body), "bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
