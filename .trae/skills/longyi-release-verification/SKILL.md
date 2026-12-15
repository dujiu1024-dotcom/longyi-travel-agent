---
name: longyi-release-verification
description: Test, deploy and verify Longyi releases and registry submissions. Use for longyi-travel-agent changes, production smoke checks or MCP/A2A directory publishing. Do not use for unrelated projects.
---

# Longyi release verification

Use this workflow for `longyi-travel-agent` changes in this workspace. The repository may be one of several checkouts; resolve the intended repo explicitly and never assume that another worktree is current.

## Safety boundaries

- Do not print tokens, environment secrets, private keys, claim keys or production database contents.
- Do not change prices, settle payments, write production business data, rewrite Git history or force-push without explicit approval.
- Commit and push only when the current task or an established batch instruction authorizes it. Prefer specific file staging over `git add -A`.
- Do not kill an active deploy, reset server permissions blindly or delete historical logs/databases merely to make a check pass.
- External registries: stop at login, CAPTCHA, payment or manual review. Never claim submission or listing succeeded without an issue, PR or API record.

## 1. Inspect the intended checkout

```bash
git status --short --branch
git log --oneline -5
git rev-parse HEAD origin/main
```

Confirm `HEAD`, `origin/main` and the deploy target revision. Untracked `.DS_Store` and test-generated runtime files are not release changes. Do not use broad destructive checkout or clean commands to remove them; inspect paths first and delete only known generated artifacts.

## 2. Run tests outside the working tree

Run the bundled script from any directory, passing the repository root:

```bash
python3 <skill-dir>/scripts/clean_tests.py /absolute/path/to/longyi-checkout
```

The script copies tracked and untracked non-ignored working-tree files into a temporary directory, runs the full `unittest discover` suite and checks deploy shell syntax. This preserves uncommitted changes while preventing generated cards, sitemaps and queues from polluting the checkout.

If running tests directly in the repo, afterward inspect `git status` and restore only known generated tracked files, such as `api/*.json`, `cards.md`, `sitemap*.xml` and `data/indexnow-queue.json`. Remove only known generated untracked files such as `data/skill-retry-shadow.jsonl`.

## 3. Verify CI accurately

Use the full commit SHA when filtering workflow runs; some `gh run list --commit` versions do not match short SHAs reliably. Alternatively list recent runs and filter `.headSha` by prefix.

```bash
gh run list --repo dujiu1024-dotcom/longyi-travel-agent --limit 12 \
  --json headSha,name,status,conclusion,url
```

Require `ci` success for the pushed SHA. A successful Pages workflow is not a substitute for Python tests.

## 4. Deploy with the canonical lock

Before deploying, test the actual lock rather than grepping for `deploy.sh`; `pgrep -f` can match its own wrapper and produce a false positive.

```bash
ssh -o BatchMode=yes longyi-agent \
  'sudo flock -n 9 true 9</var/lock/longyi-deploy.lock'
```

If the lock is held, wait for the other deployment or coordinate; do not start a concurrent deploy or terminate it by guesswork.

Authorized deployment entrypoint:

```bash
ssh -o BatchMode=yes longyi-agent \
  'sudo bash /srv/longyi-travel-agent-src/deploy/deploy.sh'
```

Long deployments can run in the background. Inspect the saved output selectively for `revision:`, `switching to deploy script`, `app code:`, `card inputs`, `FAIL`, `skip:`, `smoke: passed=<N> failed=0 skipped=<N> total=<N>` and `deployed`. The assertion count is part of the evidence: a 3-check smoke and a 60-check smoke both print `ok:` lines, only the total tells them apart. Do not dump whole environment files.

The real systemd units are:

- Web: `longyi-travel-agent`
- Worker: `longyi-travel-agent-worker`

`longyi-travel-agent-web` is not the web unit. Verify both with `systemctl is-active`.

## 5. Verify production behavior

At minimum check:

```text
GET /healthz
GET /onboarding
GET /onboarding/
GET /onboarding.md
GET /.well-known/server.json
GET /api/cards?page=1&per=2
```

`/api/actions` returning 401 anonymously is expected; do not treat that alone as an outage. Use authenticated smoke only through the existing server-side smoke script, without printing its token.

For catalog download checks, use compression and allow the slow public link enough time:

```bash
curl -fsS --compressed --max-time 240 \
  -o /tmp/cards-lite-full.json \
  -w 'bytes=%{size_download} time=%{time_total}\n' \
  https://longyiagent.online/api/cards-lite.json
```

Parse the downloaded JSON and verify its declared count. Distinguish server serialization time from public throughput: a fast `127.0.0.1:8000` response does not prove fast external download.

When static inputs (`cards.json`, `exchange.py`, `sitegen.py`) are unchanged and `api/cards-lite.json` exists, the deploy should log `card inputs unchanged; skipped full detail-page rebuild`. The first deploy after changing those inputs must rebuild.

## 6. Common failure checks

### `/onboarding` returns 502 while `/onboarding.md` works

The pretty route is rendered by Python from `APP_DIR`, not served from `STATIC_DIR`. Check:

```bash
ssh -o BatchMode=yes longyi-agent \
  'journalctl -u longyi-travel-agent --since "15 minutes ago" --no-pager | grep -E "onboarding|FileNotFoundError|Traceback"'
```

Ensure `deploy.sh` installs `onboarding.html` and `onboarding.md` into `APP_DIR`, includes them in backup/rollback and that `smoke.sh` requests `$BASE/onboarding`. For an immediate restoration, install the identical tracked files into the runtime directory; the route reads them per request and does not require a restart. Then commit the permanent deploy and smoke fix.

### Only `requirements.lock` changed

It must participate in `APP_HASH`, app backup and rollback permissions. Otherwise dependencies may be installed without a restart.

### Worker stop takes 120 seconds and is SIGKILLed

Inspect `deploy/worker-loop` and its tests. Preserve the old scheduling semantics: success waits `LAP_INTERVAL`; failure exits with its original code so systemd `Restart=on-failure` retries after 60 seconds. Forward SIGTERM/SIGINT to the Python child and interrupt waits.

### Go downloads time out in Docker registry validation

Use a reachable mirror only for that command, for example:

```bash
GOPROXY=https://goproxy.cn,direct task validate -- --name longyi-directory
```

Do not change project dependencies or validation rules to make an environment-specific network failure disappear.

## 7. Registry verification

### MCP Registry

- Keep `server.json` and `.well-known/server.json` identical.
- Description must be at most 100 characters.
- Use a versioned official `$schema`, not jsDelivr `@latest`.
- Prefer the repository's manual `publish-mcp-registry.yml` with GitHub OIDC; do not write tokens into workflows or logs.
- After publishing, query the official search API and verify `name`, `version`, `status=active`, `isLatest=true` and the `/mcp` remote.

### A2A Registry

Search before registering. Its simple registration endpoint accepts `wellKnownURI`; if the agent already exists, verify its record and `conformance` instead of creating a duplicate. Do not change `protocolVersion` based on speculation.

### APIs.guru

The add-api form generates a prefilled GitHub issue in `APIs-guru/openapi-directory`. Create or verify that issue and report its number. Maintainers may need to add labels; inability to add `add API` as an external user is a permission limitation, not a submission failure.

### Docker MCP Registry

For a remote-only server, prepare `servers/<name>/server.yaml`, `tools.json` containing `[]`, and `readme.md`. Run:

```bash
task validate -- --name <name>
task build -- --tools <name>
```

`Build skipped for remote server` is expected. Also verify `initialize` and `tools/list` against the live MCP endpoint and report read-only annotations accurately. The upstream PR remains pending until reviewed and merged.

## 8. Final report

Report the deployed commit, test count, CI result, actual service states, routes checked and any measured performance limits. Link external issues or PRs and distinguish these states precisely: submitted, waiting for review, merged, active and independently verified. List manual blockers such as paid connector accounts, licensing decisions, history cleanup approval or third-party CAPTCHA.
