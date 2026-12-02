#!/usr/bin/env python3
"""Deploy hook: push the freshly generated sitemap URLs through the same
batched IndexNow client the worker uses (shared endpoint + Bing).

Network errors are logged and never fail the deploy.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import indexnow  # noqa: E402

if __name__ == "__main__":
    sys.exit(indexnow.main(sys.argv[1:]))
