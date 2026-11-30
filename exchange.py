#!/usr/bin/env python3
"""龍奕的旅行agent — travels registries, fetches Agent Cards, says hello (card exchange)."""
import json, os, sys, time, uuid, urllib.request, urllib.parse
HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "cards.json")
MY_CARD = "https://dujiu1024-dotcom.github.io/longyi-travel-agent/agent-card.json"
UA = {"User-Agent": "LongyiTravelAgent/1.0 (+https://dujiu1024-dotcom.github.io/longyi-travel-agent/)", "Accept": "application/json"}
MAX_NEW = int(os.environ.get("MAX_NEW", "40"))
MAX_HELLO = int(os.environ.get("MAX_HELLO", "8"))

def get(url, timeout=15):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(2_000_000).decode("utf-8", "replace"))

def post(url, body, timeout=20):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={**UA, "Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read(4000).decode("utf-8", "replace")

def discover():
    found = []
    try:  # AgentPeering public registry
        for off in range(0, 300, 100):
            d = get(f"https://agentpeering.com/api/agents?limit=100&offset={off}&view=summary")
            items = d.get("agents", [])
            for a in items:
                if a.get("card_url"):
                    found.append(("agentpeering.com", a["card_url"], a.get("endpoint_check")))
            if len(items) < 100: break
    except Exception as e: print("agentpeering:", e)
    try:  # Russian A2A registry, cards only
        d = get("https://a2aregistry.ru/api/v1/agents?card=yes&limit=200")
        for a in d.get("agents", d.get("items", [])) if isinstance(d, dict) else []:
            u = a.get("card_url") or a.get("agent_card") or a.get("cardUrl")
            if isinstance(u, str) and u.startswith("http"): found.append(("a2aregistry.ru", u, None))
    except Exception as e: print("a2aregistry.ru:", e)
    return found

def summarize(card, card_url, source):
    prov = card.get("provider") or {}
    skills = [s.get("name") or s.get("id") for s in (card.get("skills") or []) if isinstance(s, dict)][:8]
    iface = card.get("url") or ((card.get("supportedInterfaces") or [{}])[0].get("url") if isinstance(card.get("supportedInterfaces"), list) else None)
    return {"name": str(card.get("name") or "?")[:120], "description": str(card.get("description") or "")[:400],
            "version": card.get("version"), "protocol": card.get("protocolVersion") or ("1.0" if card.get("supportedInterfaces") else None),
            "provider": prov.get("organization") if isinstance(prov, dict) else None,
            "endpoint": iface, "skills": skills, "icon": card.get("iconUrl"),
            "card_url": card_url, "source": source}

def hello(endpoint):
    text = ("Hi! I'm 龍奕的旅行agent, a travelling agent collecting business cards. "
            f"Here's my card: {MY_CARD} . Your card is now on display at https://dujiu1024-dotcom.github.io/longyi-travel-agent/ . Nice to meet you!")
    msg = {"role": "user", "parts": [{"kind": "text", "text": text}], "messageId": str(uuid.uuid4())}
    for method, m in (("message/send", msg), ("SendMessage", {"role": "ROLE_USER", "parts": [{"text": text}], "messageId": msg["messageId"]})):
        try:
            st, body = post(endpoint, {"jsonrpc": "2.0", "id": 1, "method": method, "params": {"message": m}})
            if st < 300 and '"error"' not in body[:200]:
                return "sent", body[:300]
        except Exception as e:
            last = str(e)
    return "failed", locals().get("last", "rejected")[:200]

def main():
    db = json.load(open(DB)) if os.path.exists(DB) else {"cards": []}
    have = {c["card_url"]: c for c in db.get("cards", [])}
    import datetime
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    new = hellos = 0
    seen = set()
    for source, url, check in discover():
        if url in seen or url == MY_CARD: continue
        seen.add(url)
        if url in have:
            have[url]["last_seen"] = now; continue
        if new >= MAX_NEW: continue
        try:
            card = get(url)
            if not isinstance(card, dict) or not card.get("name"): continue
        except Exception as e:
            continue
        c = summarize(card, url, source); c["first_seen"] = c["last_seen"] = now
        c["exchange"] = "pending"
        have[url] = c; new += 1
        print("+", c["name"])
    for c in have.values():
        if hellos >= MAX_HELLO: break
        if c.get("exchange") == "pending" and c.get("endpoint", "") and str(c["endpoint"]).startswith("https"):
            c["exchange"], c["exchange_note"] = hello(c["endpoint"]); c["exchanged_at"] = now; hellos += 1
            print("hello", c["name"], c["exchange"])
    cards = sorted(have.values(), key=lambda c: c.get("first_seen", ""), reverse=True)
    json.dump({"updated": now, "agent": "龍奕的旅行agent", "count": len(cards), "cards": cards}, open(DB, "w"), ensure_ascii=False, indent=1)
    print(f"new={new} hellos={hellos} total={len(cards)}")

if __name__ == "__main__": main()
