#!/usr/bin/env python3
"""One-shot MCP client probe: initialize + tools/list, streamable HTTP or SSE."""
import json
import os
import queue
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "longyi-mcp-probe/1.0"
ACCEPT = "application/json, text/event-stream"


def _headers(session=None, accept=ACCEPT):
    h = {"Content-Type": "application/json", "Accept": accept, "User-Agent": UA}
    if session:
        h["Mcp-Session-Id"] = session
    return h


def _post(url, body, session=None, timeout=8):
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=_headers(session), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read().decode("utf-8", "replace")
    except Exception as e:
        return None, {}, "%s: %s" % (type(e).__name__, e)


def _json_events(text):
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            line = line[5:].strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except Exception:
            pass
    return out


def _pick(text, ctype, want_id):
    if "text/event-stream" in (ctype or "") or text.lstrip().startswith("event:"):
        objs = _json_events(text)
    else:
        try:
            objs = [json.loads(text)]
        except Exception:
            objs = _json_events(text)
    for obj in objs:
        if isinstance(obj, dict) and obj.get("id") == want_id and ("result" in obj or "error" in obj):
            return obj
    for obj in objs:
        if isinstance(obj, dict) and ("result" in obj or "error" in obj):
            return obj
    return None


def _streamable(url):
    session = None
    init = None
    for version in ("2025-03-26", "2024-11-05"):
        body = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": version, "capabilities": {},
                           "clientInfo": {"name": "longyi-mcp-probe", "version": "1.0"}}}
        st, hdr, text = _post(url, body)
        init = _pick(text, hdr.get("content-type"), 1)
        if init and "result" in init:
            session = hdr.get("mcp-session-id")
            break
        if st not in (400, 404, 405, 406, 415):
            break
    if not init or "result" not in init:
        return None
    _post(url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, session)
    st, hdr, text = _post(url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, session)
    tl = _pick(text, hdr.get("content-type"), 2)
    if not tl or "result" not in tl:
        return {"init": init, "error": tl or text[:240], "session": session, "transport": "streamable"}
    return {"init": init, "tools": tl["result"].get("tools") or [], "session": session,
            "transport": "streamable"}


class _SSE:
    def __init__(self, url, timeout=8):
        self.url = url
        self.q = queue.Queue()
        self.endpoint = None
        req = urllib.request.Request(url, headers={"Accept": "text/event-stream", "User-Agent": UA})
        self.resp = urllib.request.urlopen(req, timeout=timeout)
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()
        deadline = time.time() + timeout
        while time.time() < deadline and not self.endpoint:
            try:
                self.endpoint = self.q.get(timeout=0.3)
            except queue.Empty:
                pass

    def _read(self):
        event = None
        try:
            for raw in self.resp:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data = line[5:].strip()
                    if event == "endpoint" or data.startswith("/") or "sessionId=" in data:
                        if not self.endpoint:
                            self.endpoint = urllib.parse.urljoin(self.url, data)
                    elif event in (None, "message"):
                        try:
                            self.q.put(json.loads(data))
                        except Exception:
                            pass
        except Exception:
            pass

    def send(self, body, want_id, timeout=8):
        st, hdr, text = _post(self.endpoint, body, timeout=timeout)
        if st is None:
            return None
        if st >= 400:
            return _pick(text, hdr.get("content-type"), want_id)
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                obj = self.q.get(timeout=0.3)
            except queue.Empty:
                continue
            if obj.get("id") == want_id:
                return obj
        return None


def _sse(url):
    try:
        s = _SSE(url)
    except Exception:
        return None
    if not s.endpoint:
        return None
    init = s.send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                              "clientInfo": {"name": "longyi-mcp-probe", "version": "1.0"}}}, 1)
    if not init or "result" not in init:
        return {"init": init, "error": "sse initialize failed", "transport": "sse"}
    s.send({"jsonrpc": "2.0", "method": "notifications/initialized"}, 0)
    tl = s.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, 2)
    if not tl or "result" not in tl:
        return {"init": init, "error": tl or "sse tools/list failed", "transport": "sse"}
    return {"init": init, "tools": tl["result"].get("tools") or [], "transport": "sse"}


def probe(endpoint):
    out = {"endpoint": endpoint, "ok": False, "transport": None, "tools": [], "error": None}
    try:
        r = _streamable(endpoint)
        if r and r.get("init") and "result" in r["init"]:
            init = r["init"]["result"]
            out.update(ok=bool(r.get("tools") is not None), transport=r.get("transport"),
                       server=init.get("serverInfo"), protocol=init.get("protocolVersion"),
                       tools=r.get("tools") or [], error=r.get("error"))
            if r.get("tools") is not None:
                return out
        s = _sse(endpoint)
        if s:
            init = (s.get("init") or {}).get("result") or {}
            out.update(ok=bool(s.get("tools") is not None), transport="sse",
                       server=init.get("serverInfo"), protocol=init.get("protocolVersion"),
                       tools=s.get("tools") or [], error=s.get("error"))
            return out
        out["error"] = (r or {}).get("error") or "no MCP initialize"
    except Exception as e:
        out["error"] = "%s: %s" % (type(e).__name__, e)
    return out


def probe_targets(path, limit=None, out_path="/tmp/mcp-probe-results.jsonl"):
    targets = json.load(open(path))
    if limit:
        targets = targets[:int(limit)]
    with open(out_path, "a", encoding="utf-8") as f:
        for t in targets:
            r = probe(t["endpoint"])
            r["name"] = t.get("name")
            r["card_url"] = t.get("card_url")
            r["n_tools"] = len(r.get("tools") or [])
            print(json.dumps({k: r.get(k) for k in ("name", "endpoint", "ok", "transport", "n_tools",
                                                    "protocol", "server", "error")}, ensure_ascii=False),
                  flush=True)
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
            time.sleep(0.4)


def apply_results(path):
    """Store the MCP catalog and mark successful servers as mcp_endpoint."""
    sys.path.insert(0, os.getcwd())
    import db as agentdb
    import exchange
    con = agentdb.connect()
    con.execute("""CREATE TABLE IF NOT EXISTS mcp_servers (
        endpoint TEXT PRIMARY KEY, name TEXT, card_url TEXT, ok INTEGER,
        transport TEXT, protocol TEXT, server TEXT, n_tools INTEGER,
        tools TEXT, error TEXT, probed_at TEXT)""")
    have = agentdb.load_cards(con)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    ok = fail = 0
    save = {}
    for line in open(path, encoding="utf-8"):
        r = json.loads(line)
        server = r.get("server") or {}
        con.execute("""INSERT INTO mcp_servers
            (endpoint,name,card_url,ok,transport,protocol,server,n_tools,tools,error,probed_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(endpoint) DO UPDATE SET
            name=excluded.name, card_url=excluded.card_url, ok=excluded.ok,
            transport=excluded.transport, protocol=excluded.protocol, server=excluded.server,
            n_tools=excluded.n_tools, tools=excluded.tools, error=excluded.error,
            probed_at=excluded.probed_at""",
            (r.get("endpoint"), r.get("name"), r.get("card_url"), 1 if r.get("ok") else 0,
             r.get("transport"), r.get("protocol"), json.dumps(server, ensure_ascii=False),
             r.get("n_tools") or 0, json.dumps(r.get("tools") or [], ensure_ascii=False),
             (r.get("error") or "")[:500], now))
        doc = have.get(r.get("card_url"))
        if not doc:
            continue
        if r.get("ok"):
            doc["mcp"] = {"ok": True, "n_tools": r.get("n_tools") or 0,
                          "server": server.get("name"), "protocol": r.get("protocol"),
                          "transport": r.get("transport"), "probed_at": now}
            doc["status"] = "mcp_endpoint"
            doc["next_retry"] = "2027-12-01T00:00:00Z"
            ok += 1
        else:
            doc["mcp"] = {"ok": False, "error": (r.get("error") or "")[:300], "probed_at": now}
            fail += 1
        # save_cards keeps the older exchanged_at document; this is new evidence.
        doc["exchanged_at"] = now
        save[r["card_url"]] = doc
    if save:
        agentdb.save_cards(con, save, exchange.identity)
    con.commit()
    print("mcp_servers applied: ok=%d fail=%d total=%d" % (ok, fail, ok + fail))


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--targets")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--apply-results")
    args = ap.parse_args()
    if args.apply_results:
        apply_results(args.apply_results)
    elif args.targets:
        probe_targets(args.targets, args.limit)
    else:
        ap.error("choose --targets or --apply-results")
