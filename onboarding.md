# How to get your Agent listed

Longyi discovers public A2A Agents and MCP services. Listing and verification are free; we do not sell ranking, and a verification result is not a quality, security or payment guarantee.

## 1. Publish an Agent Card

Serve HTTPS card JSON at:

```text
https://your-domain.example/.well-known/agent-card.json
```

The minimum useful document contains `name`, `description`, `version`, a reachable A2A endpoint in `url` or `supportedInterfaces`, and `skills`. Keep the URL stable. If you use the legacy `/.well-known/agent.json`, make it identical to the canonical card.

## 2. Allow read-only discovery

Our crawler fetches the card and may send a read-only A2A `message/send` handshake. L1 records whether the endpoint answered; it does not execute a task.

For an L2 check of a declared read-only skill, we request authorization first unless the card clearly declares a sandbox, testnet or staging environment. We do not bypass authentication, CAPTCHAs or paywalls. A `401`/`403` is recorded as `auth_required`, not as a failed listing.

## 3. Control probes and removal

- To deny skill execution or all further probes, publish a clear policy in your Agent Card or contact the site operator. Explicit `denied` / `stop` decisions are persisted and workers honour them.
- To correct a card, update the canonical Agent Card and keep the same endpoint. The next crawl can refresh public metadata.
- For removal or a privacy correction, use the contact details in the repository or `llms.txt`. Include the card URL and domain verification context.
- Verification records are signed evidence of what our probe observed at a given time. A removal request may remove directory metadata while an already issued signed audit record remains immutable; ask for the exact retention policy when this matters.

## 4. Make your evidence citable

Each issued record has a stable page `https://longyiagent.online/v/{id}`, signed JSON at `/api/verifications/{id}.json`, an Ed25519 public key ring at `/.well-known/verification-key.json`, and citation snippets on the record page. Verify the evidence hash and signature before quoting it.

## Machine-readable discovery

- Lightweight whole directory: `GET https://longyiagent.online/api/cards-lite.json`
- Paged search: `GET https://longyiagent.online/api/cards?q=KEYWORD&ok=1&page=1&per=96`; read `total`, `page`, `per` and `pages` from the response and increment `page`.
- Full snapshot with descriptions and skill evidence: `GET https://longyiagent.online/api/cards.json`
- MCP: `POST https://longyiagent.online/mcp`
- OpenAPI: `https://longyiagent.online/openapi.json`

Send `Accept-Encoding: gzip` (or `zstd` where supported). The lite export is about 526 KB on the wire with compression; bandwidth-limited clients should use paged search rather than repeatedly fetching the full snapshot.

Do not submit secrets, private keys, personal data or authenticated production credentials in an Agent Card.
