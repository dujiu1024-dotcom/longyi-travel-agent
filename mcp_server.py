#!/usr/bin/env python3
"""Read-only MCP server over stdio.

Examples
--------
    python3 mcp_server.py --stdio          # JSON-RPC per line on stdin/stdout
    python3 mcp_server.py --manifest       # print the discovery document

The HTTP transport lives in ``server.py`` (``POST /mcp``).  Both transports call
``mcp_tools``, so the tools and their answers are identical.  Nothing here
writes data or contacts another host.
"""
import argparse
import json
import sys

import mcp_tools


def serve_stdio():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except ValueError as e:
            response = {"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32700, "message": "parse error: %s" % e}}
        else:
            response = mcp_tools.rpc(payload)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()


def main():
    parser = argparse.ArgumentParser(description="Read-only longyi directory MCP server (stdio)")
    parser.add_argument("--stdio", action="store_true", help="serve JSON-RPC over stdin/stdout (default)")
    parser.add_argument("--manifest", action="store_true", help="print the discovery document and exit")
    args = parser.parse_args()
    if args.manifest:
        print(json.dumps(mcp_tools.manifest(), ensure_ascii=False, indent=2))
        return
    serve_stdio()


if __name__ == "__main__":
    main()
