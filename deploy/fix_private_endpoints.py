#!/usr/bin/env python3
"""One-off production fix: mark cards with localhost/private endpoints as terminal.

Run on the prod host, then re-run selfcheck to confirm internal_leak is clean.

  sudo python3 deploy/fix_private_endpoints.py
  sudo systemctl restart longyi-travel-agent
  curl https://longyiagent.online/api/selfcheck.json | python3 -c "import json,sys;d=json.load(sys.stdin);print([c for c in d['checks'] if c['id']=='internal_leak'][0]['summary'])"
"""
import json, os, re, sqlite3, sys, urllib.parse, time

DB = os.environ.get("AGENT_DB_PATH") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "data", "agent.db")
DB = os.path.abspath(DB)


def _is_private_endpoint(url):
    if not url:
        return False
    try:
        hp = urllib.parse.urlparse(str(url)).hostname or ""
    except Exception:
        hp = ""
    if not hp:
        return False
    hp_l = hp.lower().rstrip(".")
    if hp_l in ("localhost", "0.0.0.0"):
        return True
    if hp_l == "::1":
        return True
    parts = hp_l.split(".")
    if len(parts) == 4 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
        if parts[0] in ("10", "127", "192"):
            return True
        if parts[0] == "172" and 16 <= int(parts[1]) <= 31:
            return True
    if hp_l.endswith(".ts.net") and hp_l.startswith("localhost-"):
        return True
    return False


def main():
    print(f"DB path: {DB}")
    if not os.path.exists(DB):
        print("ERROR: DB not found", file=sys.stderr)
        sys.exit(1)

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    # Count candidates BEFORE
    before = []
    for (card_url, doc_json) in con.execute("SELECT card_url, doc FROM cards"):
        try:
            doc = json.loads(doc_json)
        except Exception:
            continue
        if _is_private_endpoint(doc.get("endpoint") or ""):
            before.append((card_url, doc.get("name"), doc.get("endpoint"), doc.get("terminal")))

    print(f"\nFound {len(before)} cards with private endpoint:")
    for url, name, ep, term in before:
        print(f"  {'[already terminal]' if term else '[live]':<18} {name!r:40s} {ep}")

    if not before:
        print("\nNothing to fix.")
        con.close()
        return

    # UPDATE: set terminal=True on all private-endpoint cards (idempotent)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    updated = 0
    for (card_url, doc_json) in con.execute("SELECT card_url, doc FROM cards"):
        try:
            doc = json.loads(doc_json)
        except Exception:
            continue
        ep = doc.get("endpoint") or ""
        if not _is_private_endpoint(ep):
            continue
        if doc.get("terminal") and doc.get("terminal_reason") == "private_endpoint":
            continue  # already fixed
        doc["terminal"] = True
        doc["terminal_reason"] = "private_endpoint"
        doc["terminal_set_at"] = now
        con.execute(
            "UPDATE cards SET name=?, endpoint=?, exchange=?, first_seen=?, last_seen=?, doc=? WHERE card_url=?",
            (doc.get("name"), doc.get("endpoint"), doc.get("exchange"),
             doc.get("first_seen"), doc.get("last_seen"),
             json.dumps(doc, ensure_ascii=False), card_url))
        updated += 1
        print(f"  fixed: {doc.get('name')} ({card_url})")

    con.commit()
    print(f"\nUpdated {updated} rows.")

    # Quick re-verify
    remaining = 0
    for (card_url, doc_json) in con.execute("SELECT card_url, doc FROM cards"):
        try:
            doc = json.loads(doc_json)
        except Exception:
            continue
        ep = doc.get("endpoint") or ""
        if _is_private_endpoint(ep) and not doc.get("terminal"):
            remaining += 1
            print(f"  STILL NON-TERMINAL: {doc.get('name')} -> {ep}")

    print(f"Remaining live private-endpoint cards: {remaining}")

    con.close()
    print("\nDone. Restart services to pick up changes:")
    print("  sudo systemctl restart longyi-travel-agent")
    print("  sudo systemctl restart longyi-travel-agent-worker")


if __name__ == "__main__":
    main()
