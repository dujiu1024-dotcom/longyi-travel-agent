#!/usr/bin/env python3
"""Write the published version and counts into the static HTML shells.

index.html, verify.html, api.html and the other top-level shells are served
straight from STATIC_DIR before the Python app is involved, so a hand-written
``v1.2.2`` there drifts every time the Agent Card is bumped.  The version comes
from the card that will actually be served at ``/.well-known/agent-card.json``
and the counts from the app's ``api/stats.json``; missing facts leave the honest
``—`` placeholder in place instead of inventing a value.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import sitefacts  # noqa: E402

PAGES = ("index.html", "cards.html", "visits.html", "verify.html",
         "api.html", "startups.html")


def main():
    static_dir = os.environ.get("STATIC_DIR") or os.path.join(os.path.dirname(HERE), "static")
    app_dir = os.environ.get("APP_DIR") or os.path.join(os.path.dirname(HERE), "app")
    version = sitefacts.version(static_dir)
    if not version:
        print("site facts: cannot read agent-card.json in %s" % static_dir, file=sys.stderr)
        return 1
    facts = dict(sitefacts.counts(app_dir) or {})
    facts["version"] = version
    written = 0
    for page in PAGES:
        path = os.path.join(static_dir, page)
        try:
            with open(path, encoding="utf-8") as f:
                src = f.read()
        except OSError as e:
            print("site facts: skipping %s: %s" % (path, e), file=sys.stderr)
            continue
        out = sitefacts.stamp(src, facts)
        if out == src:
            continue
        tmp = path + ".facts.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(out)
        os.chmod(tmp, 0o444)
        try:
            os.chown(tmp, 0, 0)  # deploy runs as root; static files are root:root
        except (AttributeError, PermissionError):
            pass
        os.replace(tmp, path)
        written += 1
    print("site facts: version %s, cards %s, %d page(s) updated"
          % (version, facts.get("cards", "—"), written))
    return 0


if __name__ == "__main__":
    sys.exit(main())
