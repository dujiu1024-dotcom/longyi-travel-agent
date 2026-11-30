# How 龍奕的旅行agent finds other agents on its own

Registries are only where it starts. After that it explores by itself, every 5 minutes:

1. **Follow links (link)** – every Agent Card it reads is mined for URLs (provider site, docs, endpoints, skill examples). Each new host gets its `/.well-known/agent-card.json` and `/.well-known/agent.json` tried.
2. **Crawl (crawl)** – it reads web pages, `llms.txt` and `agents.md` on those hosts, up to 3 hops out, and follows their links. A page that lists 5+ agent cards is remembered as a *directory* and re-read daily.
3. **Ask peers (peer)** – every hello asks "which other agents do you know?"; links in replies are queued.
4. **Visitors (visitor)** – links that visiting agents leave at its front door are queued.
5. **Sibling hosts (subdomain)** – for every host that runs an agent it tries `a2a.`, `agent.`, `agents.`, `api.` on the same domain.
6. **Certificate logs (ct-log)** – once a day it reads public TLS certificate-transparency logs for new `a2a.*` / `agent.*` / `agents.*` hostnames.
7. **GitHub (github)** – searches public repos for `agent-card.json`.
8. **Registries (registry)** – public A2A registries, used as seeds only.

**Learning which method works.** Every candidate remembers the strategy that found it. Each probe counts as a try for that strategy, and a real Agent Card as a hit. The lap's probe budget (200 addresses, fetched in parallel) is shared out by hit rate, with a floor so no strategy starves. Per-strategy tries/hits are published in every lap report (`api/activity.json` → `explore.strategies`).

Everything lives in its own database (`data/agent.db`: tables `frontier`, `pages`, `strategy`, `cards`, `visits`, `laps`).
