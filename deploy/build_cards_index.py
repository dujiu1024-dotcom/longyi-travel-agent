#!/usr/bin/env python3
"""Fill cards.html with real links to every detail page.

The directory grid is rendered by JavaScript, so a crawler that does not run JS
sees no card links at all.  This runs as part of deploy and replaces the marked
block with a static, collapsible index of ``a/<slug>.html`` links from the
worker's own api/grid.json.  It is idempotent: the markers stay in the file.
"""
import html
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.environ.get("APP_DIR") or os.path.join(os.path.dirname(HERE), "app")
STATIC_DIR = os.environ.get("STATIC_DIR") or os.path.join(os.path.dirname(HERE), "static")
MARK = re.compile(r"<!--STATIC_CARDS_START-->.*?<!--STATIC_CARDS_END-->", re.S)
# Crawlable links inlined into the initial HTML. The full index (~4200 entries,
# ~344KB) used to be inlined here, forcing every visitor to download it even
# though the block sits collapsed inside <details>. Keep a prefix static so
# crawlers and no-JS readers still get real links, and render the tail on
# demand from grid.json (already fetched by the JS grid) when expanded.
STATIC_INLINE = int(os.environ.get("CARDS_STATIC_INLINE", "300"))


def rows_from_grid(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError) as e:
        print("cards index: grid unavailable:", e, file=sys.stderr)
        return []
    fields = d.get("fields") or []
    if fields:
        return [dict(zip(fields, r)) for r in d.get("rows") or []]
    return d.get("cards") or []


def render_links(rows):
    items = []
    for c in rows:
        slug = str(c.get("slug") or "").strip()
        if not slug or "/" in slug or slug.startswith("."):
            continue
        name = str(c.get("name") or c.get("name_zh") or c.get("card_url") or slug).strip()
        items.append((name.lower(), slug, name))
    items.sort()
    return items


def build(template, rows):
    """Inline only a crawlable prefix; the tail loads on demand (see STATIC_INLINE)."""
    items = render_links(rows)
    n = len(items)
    prefix = items[:STATIC_INLINE]
    head = "".join('<li><a href="a/%s.html">%s</a></li>' % (html.escape(slug), html.escape(name))
                   for _, slug, name in prefix)
    if n > STATIC_INLINE:
        # The tail is rendered client-side from grid.json (already fetched by the
        # JS grid, so no extra request on expand). No-JS readers and crawlers
        # still see the prefix plus the canonical api/cards.json / sitemap.xml.
        # Bilingual label via the same .zh/.en spans the rest of cards.html uses.
        more = n - STATIC_INLINE
        head += ('<li id="staticMore"><button type="button" onclick="expandStatic(this)" '
                 'data-total="%d"><span class="zh">展开全部 %s 条</span>'
                 '<span class="en">Show all %s</span></button></li>'
                 % (n, more, more))
    block = "<!--STATIC_CARDS_START-->%s<!--STATIC_CARDS_END-->" % head
    match = MARK.search(template)
    if not match:
        return template, 0
    # grid.json is rewritten while this runs; a half-written read yields a
    # handful of rows.  Never let that shrink the crawlable index (the release
    # gate asserts >=100 links): keep the previous block instead.
    old_links = match.group(0).count('href="a/')
    if old_links >= 100 and block.count('href="a/') * 2 < old_links:
        print("cards index: partial grid (%d rows) would shrink %d links; kept the previous block"
              % (n, old_links), file=sys.stderr)
        return template, n
    return MARK.sub(lambda _: block, template, count=1), n


def main():
    grid = os.path.join(APP_DIR, "api", "grid.json")
    page = os.path.join(STATIC_DIR, "cards.html")
    rows = rows_from_grid(grid)
    if not rows:
        print("cards index: no cards, template left unchanged")
        return 0
    try:
        with open(page, encoding="utf-8") as f:
            template = f.read()
    except OSError as e:
        print("cards index: cannot read", page, e, file=sys.stderr)
        return 1
    # Same rule as the worker: detail pages on disk say how big the index is, so
    # a grid read that saw a fraction of them is ignored.
    detail_dir = os.path.join(STATIC_DIR, "a")
    try:
        on_disk = sum(1 for f in os.listdir(detail_dir) if f.endswith(".html"))
    except OSError:
        on_disk = 0
    if on_disk >= 100 and len(rows) * 2 < on_disk:
        print("cards index: partial grid (%d rows) vs %d detail pages; left unchanged"
              % (len(rows), on_disk), file=sys.stderr)
        return 0
    out, n = build(template, rows)
    tmp = page + ".idx.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(out)
    os.chmod(tmp, 0o444)
    try:
        os.chown(tmp, 0, 0)  # deploy runs as root; static files are root:root
    except (AttributeError, PermissionError):
        pass
    os.replace(tmp, page)
    print("cards index: %d static detail links written to %s" % (n, page))
    return 0


if __name__ == "__main__":
    sys.exit(main())
