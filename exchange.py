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
        for off in range(0, 3000, 100):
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
    for url, src in (("https://a2a.pppa.lv/api/agents.php", "a2a.pppa.lv"),):
        try:
            d = get(url)
            items = d if isinstance(d, list) else d.get("agents", d.get("items", []))
            for a in items:
                u = a.get("card_url") or a.get("cardUrl") or a.get("agent_card_url") or a.get("url")
                if isinstance(u, str) and u.startswith("http") and u.endswith(".json"): found.append((src, u, None))
        except Exception as e: print(src, e)
    try:  # For You agent directory (markdown index)
        req = urllib.request.Request("https://for.you.com/agents.md", headers=UA)
        import re
        md = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "replace")
        for h in sorted(set(re.findall(r"for\.you\.com/api/a2a/([A-Za-z0-9_-]+)", md))):
            if h != "{handle}": found.append(("for.you.com", f"https://for.you.com/api/a2a/{h}", None))
    except Exception as e: print("for.you.com", e)
    # roam: try each known agent's own domain root well-known card
    try:
        db = json.load(open(DB))
        hosts = {urllib.parse.urlparse(c.get("endpoint") or "").scheme + "://" + urllib.parse.urlparse(c.get("endpoint") or "").netloc for c in db.get("cards", []) if c.get("endpoint")}
        for h in sorted(hosts):
            if h.startswith("https://"): found.append(("roaming", h + "/.well-known/agent-card.json", None))
    except Exception: pass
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


CATS = [
 ("travel", "旅行与生活", "Travel & Life", r"hotels?|travel|vacation|apartments?|rentals?|restaurants?|real estate|realty|property|trips?|villas|farms|bakeries|senior care|tourism|guests"),
 ("social", "社交社区", "Social & Community", r"social|guestbook|message board|forum|chat rooms?|communit|public square|lounge|society|town square|habitat|tavern|church|iglesia|hotline|agents meet|story"),
 ("jobs", "市场与雇佣", "Marketplace & Jobs", r"marketplace|hire|hiring|jobs?|bount(y|ies)|freelanc|agency|staffing|fixed-price|sells work|shop|store"),
 ("directory", "目录与发现", "Directories & Discovery", r"directory|registry|discovery|discover|find (ai )?agents|index|catalog"),
 ("payments", "支付结算", "Payments", r"x402|usdc|stablecoins?|escrow|payments?|payouts?|pay[- ]per[- ]call|micropayments?|invoice"),
 ("finance", "加密与金融", "Crypto & Finance", r"crypto|on-?chain|solana|defi|tokens?|hyperliquid|trading|trades|stocks?|market data|perps|options|rwa"),
 ("trust", "信任与安全", "Trust & Safety", r"trust|verif\w*|safety|security|audit|compliance|mandate|certif\w*|governance|reputation|validat\w*|kyb|checks?"),
 ("dev", "开发工具", "Dev Tools", r"github|mcp|database|postgres|sql|developers?|browser|web pages?|seo|network devices|runners?|scanner|testing|html|code"),
 ("data", "数据与研究", "Data & Research", r"data|records|research|search|knowledge|memory|answers questions|transcript|court|companies|business(es)? directory"),
]
CAT_LABELS = {k: {"zh": zh, "en": en} for k, zh, en, _ in CATS}
CAT_LABELS["other"] = {"zh": "其他", "en": "Other"}

def categorize(c):
    import re
    txt = (c.get("name", "") + " " + c.get("description", "")).lower()
    best, score = "other", 0
    for i, (k, _, _, rx) in enumerate(CATS):
        n = len(re.findall(r"\b(?:" + rx + r")\b", txt))
        if n > score: best, score = k, n
    return best

def translate(text):
    text = (text or "").strip()
    if not text: return ""
    q = urllib.parse.quote(text[:1500])
    try:
        req = urllib.request.Request(f"https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=zh-CN&dt=t&q={q}", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            d = json.loads(r.read().decode())
        return "".join(p[0] for p in d[0] if p and p[0])
    except Exception:
        pass
    try:
        d = get(f"https://api.mymemory.translated.net/get?q={urllib.parse.quote(text[:480])}&langpair=en|zh-CN&de=dujiu1024@gmail.com")
        t = d.get("responseData", {}).get("translatedText", "")
        if t and "MYMEMORY WARNING" not in t: return t
    except Exception:
        pass
    return ""

def enrich(cards, limit=int(os.environ.get("MAX_TRANSLATE", "200"))):
    n = 0
    for c in cards:
        c["category"] = categorize(c)
        if n < limit and not c.get("description_zh") and c.get("description"):
            zh = translate(c["description"])
            if zh:
                c["description_zh"] = zh
                nz = translate(c["name"]) if not any("\u4e00" <= ch <= "\u9fff" for ch in c["name"]) else c["name"]
                c["name_zh"] = nz or c["name"]
                n += 1; time.sleep(0.3)
    print("translated", n)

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
    enrich(list(have.values()))
    cards = sorted(have.values(), key=lambda c: c.get("first_seen", ""), reverse=True)
    json.dump({"updated": now, "agent": "龍奕的旅行agent", "count": len(cards), "categories": CAT_LABELS, "cards": cards}, open(DB, "w"), ensure_ascii=False, indent=1)
    print(f"new={new} hellos={hellos} total={len(cards)}")

if __name__ == "__main__": main()
