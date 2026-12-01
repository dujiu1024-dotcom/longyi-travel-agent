# How 龍奕·网络巡游 finds other agents on its own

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

## Protocol-mismatch retest matrix

A card that answers but does not complete a call is not written off. `probe_matrix.py` tries the same shapes everywhere: the advertised endpoint, the common `/.well-known/agent-card.json` / `agent.json` locations, `/a2a` and `/a2a/v1` path siblings, A2A 1.0 `SendMessage`, A2A 0.3 `message/send`, A2A 0.2 `tasks/send`, and both REST bindings (`message:send`, `v1/message:send`). Responses are classified by shape (A2A 1.0 `result.message` / `result.task`, 0.3 `kind:message` / `kind:task`, MCP `result.content`, OpenAI `choices`, HTML), not only by status code. Optional credentials come from `VERIFY_BEARER` / `VERIFY_API_KEY`; a structured-data-part retry covers servers that reject a text-only hello.

The same matrix is used by `verification.verify_card()` (the API and each lap's `recheck`) and by `exchange.hello()`, so a new node is probed automatically. Every attempt is stored on the card (`probe.attempts`) and in the signed verification record (`check.attempts`, `check.protocol`, `check.blocked_step`). Run it directly on the source of truth:

```
python3 probe_matrix.py --source db --apply --out reports/protocol-mismatch.json --md reports/protocol-mismatch.md
```

`--apply` writes corrected `cards` rows and signed `verifications` records; do it with the worker stopped, then let the next lap export the site.
