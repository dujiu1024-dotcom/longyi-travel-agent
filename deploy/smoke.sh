#!/usr/bin/env bash
# Post-deploy smoke tests. Any failed assertion exits non-zero so deploy.sh stops.
#
# Defaults target production. For a staging box or local check:
#   SMOKE_BASE=http://127.0.0.1:8000 SMOKE_SKIP_EDGE=1 bash deploy/smoke.sh
set -uo pipefail

BASE=${SMOKE_BASE:-https://longyiagent.online}
ATLAS=${SMOKE_ATLAS:-https://atlas.longyiagent.online}
WWW=${SMOKE_WWW:-https://www.longyiagent.online}
APP_DIR=${APP_DIR:-/srv/longyi-travel-agent-app}
REPO_DIR=${REPO_DIR:-/srv/longyi-travel-agent-src}
TIMEOUT=${SMOKE_TIMEOUT:-15}
HEALTH_WAIT=${SMOKE_HEALTH_WAIT:-20}
SKIP_EDGE=${SMOKE_SKIP_EDGE:-0}
OPS_ENV_FILE=${OPS_ENV_FILE:-/etc/longyi-travel-agent.env}

PY=${SMOKE_PYTHON:-}
if [ -z "$PY" ] && [ -x "$APP_DIR/.venv/bin/python" ]; then
  PY="$APP_DIR/.venv/bin/python"
fi
if [ -z "$PY" ]; then
  PY=$(command -v python3 || true)
fi

failures=()
checks_ok=0
checks_skipped=0
fail() { failures+=("$1"); printf 'FAIL: %s\n' "$1" >&2; }
ok() { checks_ok=$((checks_ok + 1)); printf 'ok: %s\n' "$1"; }
# A skipped check is not a pass: it says out loud which assertion did not run and
# why, so a host installed straight from the env template is not rolled back over
# a value the template deliberately leaves empty.
skip() { checks_skipped=$((checks_skipped + 1)); printf 'skip: %s\n' "$1"; }

# Fetch a page until EVERY needle is present (or attempts run out), then print it.
# Pages read straight after the web restart can be transiently partial: non-empty
# but missing a needle. Retrying only while the body is empty would not help — a
# partial page fails one needle and rolls back a good release. This retries the
# whole fetch until all needles land (or attempts run out, returning the last
# body so the caller reports the real missing needle). Judgement criteria
# unchanged.
fetch_page_all() {
  local url=$1; shift
  local body i needle missing
  for i in 1 2 3 4 5; do
    body=$(curl -fsS --max-time "$TIMEOUT" "$url" 2>/dev/null || true)
    if [ -n "$body" ]; then
      missing=""
      for needle in "$@"; do
        if ! grep -qF -- "$needle" <<<"$body"; then
          missing="$needle"
          break
        fi
      done
      if [ -z "$missing" ]; then
        printf '%s' "$body"
        return 0
      fi
    fi
    sleep 1
  done
  # exhausted: return the last body so the caller reports the real missing needle
  printf '%s' "$body"
  return 0
}

json_check() {
  local url=$1 expr=$2 label=${3:-$1} body auth=${4:-}
  local -a auth_header=()
  if [ -n "$auth" ]; then
    auth_header=(-H "Authorization: Bearer $auth")
  fi
  # Bash 3.2 (macOS) treats an empty array expansion under `set -u` as unbound.
  # The + guard expands to zero arguments when there is no Authorization header.
  if ! body=$(curl -fsS --max-time "$TIMEOUT" \
       ${auth_header[@]+"${auth_header[@]}"} "$url" 2>/dev/null); then
    fail "$label: GET $url failed"
    return 0
  fi
  if [ -z "$PY" ]; then
    fail "$label: python3 not available for JSON assertion"
    return 0
  fi
  if printf '%s' "$body" | "$PY" -c "import json,sys; d=json.load(sys.stdin); assert $expr" 2>/dev/null; then
    ok "$label"
  else
    fail "$label: assertion failed ($expr)"
  fi
}

# /healthz is the first gate: wait for the web service to come back after a restart.
health_body=""
for _ in $(seq 1 "$HEALTH_WAIT"); do
  if health_body=$(curl -fsS --max-time 5 "$BASE/healthz" 2>/dev/null); then
    break
  fi
  sleep 1
done
if [ -z "$health_body" ]; then
  fail "healthz: not reachable at $BASE/healthz after ${HEALTH_WAIT}s"
elif [ -z "$PY" ]; then
  fail "healthz: python3 not available for JSON assertion"
elif printf '%s' "$health_body" | "$PY" -c 'import json,sys; d=json.load(sys.stdin); assert d.get("ok") is True and isinstance(d.get("cards"), int) and d["cards"] > 0' 2>/dev/null; then
  ok "healthz"
else
  fail "healthz: ok/cards assertion failed"
fi

# Internal ops APIs must never be anonymously readable. The deploy shell reads
# the service environment locally; the token is not printed or put in a URL.
OPS_TOKEN=${OPS_ADMIN_TOKEN:-}
if [ -z "$OPS_TOKEN" ] && [ -r "$OPS_ENV_FILE" ]; then
  OPS_TOKEN=$("$PY" - "$OPS_ENV_FILE" <<'PY'
import sys
token = ""
for raw in open(sys.argv[1], encoding="utf-8"):
    line = raw.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    key, value = line.split("=", 1)
    if key.strip() in ("OPS_ADMIN_TOKEN", "PROBE_AUTH_SECRET"):
        value = value.strip().strip('"').strip("'")
        if key.strip() == "OPS_ADMIN_TOKEN" and value:
            token = value
            break
        if value and not token:
            token = value
print(token)
PY
)
fi
for path in "/api/actions" "/api/intel.json"; do
  code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time "$TIMEOUT" "$BASE$path" 2>/dev/null || true)
  if [ "$code" = 401 ]; then
    ok "$path anonymously rejected"
  else
    fail "$path: expected anonymous HTTP 401, got ${code:-000}"
  fi
done
if [ -z "$OPS_TOKEN" ]; then
  # Empty is not a pass: a fresh production install must configure this secret.
  # Local fixtures that intentionally omit authorized checks must opt out with
  # SMOKE_ALLOW_MISSING_OPS_TOKEN=1, and the skip is still reported separately.
  if [ "${SMOKE_ALLOW_MISSING_OPS_TOKEN:-0}" = 1 ]; then
    skip "ops APIs authorized checks skipped by explicit SMOKE_ALLOW_MISSING_OPS_TOKEN=1"
  else
    fail "ops APIs: no OPS_ADMIN_TOKEN/PROBE_AUTH_SECRET available; refusing to treat missing authorized smoke as success"
  fi
else
  json_check "$BASE/api/intel.json" 'isinstance(d.get("candidates"), list)' "api/intel.json (authorized)" "$OPS_TOKEN"
  json_check "$BASE/api/actions?per=1" 'isinstance(d.get("items"), list)' "api/actions (authorized)" "$OPS_TOKEN"
fi

# Key APIs that the pages and A2A callers depend on.
json_check "$BASE/api/verifications.json" 'd.get("count") >= len(d.get("records") or []) and d.get("count") > 0 and d.get("returned") == len(d.get("records") or [])' "api/verifications.json"
json_check "$BASE/api/trust.json" 'isinstance(d.get("score"), int)' "api/trust.json"
json_check "$BASE/.well-known/verification-key.json" 'd.get("alg") == "Ed25519" and bool(d.get("key_id"))' "verification-key.json"
json_check "$BASE/agent-card.json" 'isinstance(d.get("url"), str) and d["url"].endswith("/a2a")' "agent-card.json"
json_check "$BASE/c/smoke/agent-card.json" 'isinstance(d.get("url"), str) and d["url"].endswith("/a2a")' "personal return address"
json_check "$BASE/a2a" 'isinstance(d.get("methods"), list) and bool(d["methods"])' "a2a"
json_check "$BASE/api/authorization" 'set(d.get("states") or []) == {"not_requested","requested","authorized","denied","sandbox"} and str(d.get("policy") or "").endswith("/policy")' "api/authorization"

# /onboarding is rendered by the Python app from APP_DIR, not just copied to
# the static tree. A missing runtime copy otherwise becomes a 502 that the
# browser page list does not cover.
onboarding_body=$(fetch_page_all "$BASE/onboarding" 'agent-card.json' 'cards-lite.json')
if grep -qF 'agent-card.json' <<<"$onboarding_body" && grep -qF 'cards-lite.json' <<<"$onboarding_body"; then
  ok "/onboarding"
else
  fail "/onboarding: missing runtime template or expected content"
fi

# MCP: read-only discovery + JSON-RPC over Streamable HTTP.
mcp_call() {
  local payload=$1 expr=$2 label=$3 body
  if ! body=$(curl -fsS --max-time "$TIMEOUT" -X POST "$BASE/mcp" \
       -H 'Content-Type: application/json' \
       -H 'Accept: application/json, text/event-stream' \
       --data "$payload" 2>/dev/null); then
    fail "$label: POST $BASE/mcp failed"
    return 0
  fi
  if [ -z "$PY" ]; then
    fail "$label: python3 not available for JSON assertion"
    return 0
  fi
  if printf '%s' "$body" | "$PY" -c "import json,sys; d=json.load(sys.stdin); assert $expr" 2>/dev/null; then
    ok "$label"
  else
    fail "$label: assertion failed ($expr)"
  fi
}
json_check "$BASE/.well-known/mcp.json" 'str(d.get("transport",{}).get("url") or "").endswith("/mcp") and len(d.get("tools") or []) == 5' "mcp discovery"
json_check "$BASE/.well-known/x402" 'd.get("x402Version") == 2 and d.get("kind") == "resource-server" and len(d.get("resources") or []) == 6' "x402 discovery"
mcp_call '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"smoke","version":"1"}}}' 'd["result"]["serverInfo"]["name"] == "longyi-directory"' "mcp initialize"
mcp_call '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' 'len(d["result"]["tools"]) == 5' "mcp tools/list"
mcp_call '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"directory_stats","arguments":{}}}' 'd["result"]["structuredContent"]["total"] > 0 and bool(d["result"]["structuredContent"]["data_as_of"])' "mcp directory_stats"
mcp_call '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"search_cards","arguments":{"limit":1}}}' 'isinstance(d["result"]["structuredContent"].get("items"), list)' "mcp search_cards"

# The policy page is a working entry, not prose: both languages and the
# control/link forms must be present in the served HTML.
policy_body=$(fetch_page_all "$BASE/policy" 'class="zh"' 'class="en"' 'not_requested' 'requested' 'authorized' 'denied' 'sandbox' 'L1' 'L2' 'L3' '/control' '/authorize' '/deny' '/stop')
if [ -z "$policy_body" ]; then
  fail "/policy: not reachable"
else
  for needle in 'class="zh"' 'class="en"' 'not_requested' 'requested' 'authorized' 'denied' 'sandbox' 'L1' 'L2' 'L3' '/control' '/authorize' '/deny' '/stop'; do
    if grep -q "$needle" <<<"$policy_body"; then
      ok "/policy has $needle"
    else
      fail "/policy: missing $needle"
    fi
  done
fi

# Paid skills: pricing page is bilingual, machine price list is complete, and
# the existing free API still needs no payment. The paid endpoint must answer
# 402 with an accepts entry when called without a receipt.
pricing_body=$(fetch_page_all "$BASE/pricing" 'card_lookup' 'card_verify' 'stats_snapshot' 'batch_status' 'x402_check' 'pricing_intel' 'class="zh"' 'class="en"' 'X-PAYMENT' 'EIP-3009' 'Base' '$0.02' '$0.03' '$0.01')
if [ -z "$pricing_body" ]; then
  fail "/pricing: not reachable"
else
  for needle in 'card_lookup' 'card_verify' 'stats_snapshot' 'batch_status' 'x402_check' 'pricing_intel' 'class="zh"' 'class="en"' 'X-PAYMENT' 'EIP-3009' 'Base'; do
    if grep -qF -- "$needle" <<<"$pricing_body"; then
      ok "/pricing has $needle"
    else
      fail "/pricing: missing $needle"
    fi
  done
  for price in '$0.02' '$0.03' '$0.01'; do
    if grep -qF -- "$price" <<<"$pricing_body"; then
      ok "/pricing shows $price"
    else
      fail "/pricing: missing price $price"
    fi
  done
fi
json_check "$BASE/api/pricing.json" 'bool(d.get("pay_to")) and len(d.get("skus") or []) == 6 and "EIP-3009" in str(d.get("settlement",{}).get("mechanism","")) and bool(d.get("settlement",{}).get("facilitator"))' "api/pricing.json (facilitator configured)"
json_check "$BASE/api/cards?per=1" 'isinstance(d.get("items"), list)' "free api/cards unchanged"
paid_out=$(curl -sS --max-time "$TIMEOUT" -w '\n%{http_code}' -X POST "$BASE/api/paid/stats" \
  -H 'Content-Type: application/json' -d '{}' 2>/dev/null || true)
paid_code=${paid_out##*$'\n'}
paid_body=${paid_out%$'\n'*}
if [ "$paid_code" = 402 ] && printf '%s' "$paid_body" | "$PY" -c 'import json,sys; d=json.load(sys.stdin); a=d.get("accepts") or []; assert a and a[0].get("maxAmountRequired") == "10000" and bool(a[0].get("payTo"))' 2>/dev/null; then
  ok "paid skill returns 402 with accepts"
else
  fail "paid skill: expected 402 + accepts, got HTTP ${paid_code:-000}"
fi
get_paid=$(curl -sS --max-time "$TIMEOUT" -w '\n%{http_code}' "$BASE/api/paid/lookup" 2>/dev/null || true)
get_code=${get_paid##*$'\n'}
get_body=${get_paid%$'\n'*}
if [ "$get_code" = 402 ] && printf '%s' "$get_body" | "$PY" -c 'import json,sys; d=json.load(sys.stdin); a=d.get("accepts") or []; assert a and a[0].get("maxAmountRequired") == "20000" and bool(a[0].get("payTo"))' 2>/dev/null; then
  ok "paid skill answers GET probe with 402"
else
  fail "paid GET probe: expected 402 + accepts, got HTTP ${get_code:-000}"
fi

# Detail pages and verification credentials are the surfaces other sites and
# agents cite by URL. HTTP 200 alone does not make one usable: a page whose
# <title> is empty or whose JSON-LD does not parse is invisible to a search
# engine and to an agent that reads structure, not prose. Each check below is
# three separate assertions so a failure names what actually broke.
structured_check() {
  local path=$1 label=$2 code body title bodyfile
  bodyfile=$(mktemp "${TMPDIR:-/tmp}/longyi-smoke-body-XXXXXX") || {
    fail "$label $path: cannot create a temporary file"
    return 0
  }
  code=$(curl -sS -o "$bodyfile" -w '%{http_code}' --max-time "$TIMEOUT" "$BASE$path" 2>/dev/null || true)
  body=$(cat "$bodyfile" 2>/dev/null || true)
  rm -f "$bodyfile"
  if [ "$code" != 200 ]; then
    fail "$label $path: HTTP ${code:-000}"
    return 0
  fi
  ok "$label $path: HTTP 200"
  if [ -z "$PY" ]; then
    fail "$label $path: python3 not available for title/JSON-LD assertion"
    return 0
  fi
  title=$(printf '%s' "$body" | "$PY" -c 'import re,sys; m=re.search(r"<title[^>]*>(.*?)</title>", sys.stdin.read(), re.S | re.I); print((m.group(1) if m else "").strip())' 2>/dev/null || true)
  if [ -n "$title" ]; then
    ok "$label $path: title $(printf '%s' "$title" | cut -c1-40)"
  else
    fail "$label $path: empty or missing <title>"
  fi
  if printf '%s' "$body" | "$PY" -c 'import json,re,sys
blocks = re.findall(r"<script[^>]*type=\"application/ld\+json\"[^>]*>(.*?)</script>",
                    sys.stdin.read(), re.S | re.I)
assert blocks, "no application/ld+json block"
for block in blocks:
    json.loads(block)
' 2>/dev/null; then
    ok "$label $path: JSON-LD parses"
  else
    fail "$label $path: missing or unparseable JSON-LD"
  fi
}

# Two detail pages, from the runtime tree first and the checkout second.
detail_slugs() {
  local dir
  for dir in "$APP_DIR/a" "$REPO_DIR/a"; do
    [ -d "$dir" ] || continue
    find "$dir" -maxdepth 1 -type f -name '*.html' 2>/dev/null | LC_ALL=C sort \
      | while IFS= read -r f; do basename "$f"; done
  done | awk '!seen[$0]++'
}
slugs=$(detail_slugs | head -n 2)
if [ "$(printf '%s\n' "$slugs" | grep -c . || true)" -lt 2 ]; then
  fail "/a/: fewer than two detail pages to smoke (looked in $APP_DIR/a and $REPO_DIR/a)"
else
  while IFS= read -r slug; do
    structured_check "/a/$slug" "/a/ detail"
  done <<<"$slugs"
fi

# Two verification credentials: the stable URL an outside site cites.
ver_body=$(curl -fsS --max-time "$TIMEOUT" "$BASE/api/verifications.json" 2>/dev/null || true)
ver_ids=$(printf '%s' "$ver_body" | "$PY" -c 'import json,sys
try:
    doc = json.load(sys.stdin)
except Exception:
    raise SystemExit(0)
out = []
for rec in doc.get("records") or []:
    rid = str(rec.get("id") or "")
    if rid and rid not in out:
        out.append(rid)
print("\n".join(out[:2]))' 2>/dev/null || true)
if [ "$(printf '%s\n' "$ver_ids" | grep -c . || true)" -lt 2 ]; then
  fail "/v/: fewer than two verification records in api/verifications.json to smoke"
else
  while IFS= read -r rid; do
    structured_check "/v/$rid" "/v/ credential"
  done <<<"$ver_ids"
fi

# Real Ed25519 + evidence-hash verification and a deliberate tamper check.
# This must never be replaced by "record contains a signature.key_id".
VERIFY_RECORD="$REPO_DIR/deploy/verify_record.py"
if [ ! -f "$VERIFY_RECORD" ]; then VERIFY_RECORD="$APP_DIR/deploy/verify_record.py"; fi
if [ ! -f "$VERIFY_RECORD" ] && [ -f "$(dirname "$0")/verify_record.py" ]; then
  VERIFY_RECORD="$(dirname "$0")/verify_record.py"
fi
if [ -f "$VERIFY_RECORD" ] && [ -n "$PY" ]; then
  if "$PY" "$VERIFY_RECORD" --base "$BASE" --timeout "$TIMEOUT" \
       --status-module "$APP_DIR" --status-module "$REPO_DIR"; then
    ok "signature: real record hash + Ed25519 + /v/ status"
  else
    fail "signature: real verification gate failed"
  fi
  if "$PY" "$VERIFY_RECORD" --self-test-tamper >/dev/null 2>&1; then
    ok "signature: tampered payload rejected"
  else
    fail "signature: tamper self-test did not reject the modified record"
  fi
else
  fail "signature: verify_record.py or python unavailable (required release gate)"
fi

# English mirror: home, directory and the same card page must be English.
for path in "/en/" "/en/cards.html"; do
  code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time "$TIMEOUT" "$BASE$path" 2>/dev/null || true)
  [ "$code" = 200 ] && ok "en mirror $path" || fail "en mirror: $path returned HTTP ${code:-000}"
done
first_slug=$(printf '%s\n' "$slugs" | head -n 1)
if [ -n "$first_slug" ]; then
  body=$(curl -fsS --max-time "$TIMEOUT" "$BASE/en/a/$first_slug" 2>/dev/null || true)
  if grep -q 'data-l="en"' <<<"$body"; then
    ok "/en/a/ card mirror"
  else
    fail "/en/a/: $first_slug is missing or not forced to English"
  fi
fi

# Search-engine ownership files must survive every static sync. These are public
# verification documents, not secrets; a 404 blocks Search Console/Baidu audits.
for pair in \
  "/googlea8c787c5315de5a3.html google-site-verification:" \
  "/baidu_verify_codeva-vAkTTaevx1.html 9e5f567393cfff60a83cd3f3359267da" \
  "/yandex_a12a7ff2a46bdbd.html a12a7ff2a46bdbd"; do
  set -- $pair
  path=$1 needle=$2
  body=$(curl -fsS --max-time "$TIMEOUT" "$BASE$path" 2>/dev/null || true)
  if grep -qF "$needle" <<<"$body"; then
    ok "search verification $path"
  else
    fail "search verification $path missing or wrong"
  fi
done

# The directory must expose real detail links in the initial HTML. Sitemap-only
# discovery and a JS grid are not substitutes for crawlable internal links.
cards_body=$(curl -fsS --compressed --max-time 60 "$BASE/cards.html" 2>/dev/null || true)
MIN_STATIC_CARD_LINKS=${SMOKE_MIN_STATIC_CARD_LINKS:-100}
if [ -n "$cards_body" ] && MIN_LINKS="$MIN_STATIC_CARD_LINKS" "$PY" -c 'import os,re,sys; s=sys.stdin.read(); m=re.search(r"<!--STATIC_CARDS_START-->(.*?)<!--STATIC_CARDS_END-->",s,re.S); n=len(re.findall(r"href=\"a/[^\"]+\.html\"",m.group(1))) if m else 0; assert n >= int(os.environ["MIN_LINKS"]), n' <<<"$cards_body" 2>/dev/null; then
  ok "cards.html crawlable static index (>= $MIN_STATIC_CARD_LINKS)"
else
  fail "cards.html static detail links missing or below $MIN_STATIC_CARD_LINKS"
fi

# Brand assets: every icon/manifest the pages reference must be served, not 404.
asset_check() {
  local path=$1 want=$2 code ctype
  code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time "$TIMEOUT" "$BASE$path" 2>/dev/null || true)
  if [ "$code" != 200 ]; then
    fail "asset $path: HTTP ${code:-000}"
    return 0
  fi
  ctype=$(curl -sSI --max-time "$TIMEOUT" "$BASE$path" 2>/dev/null | tr -d '\r' | awk -F': ' 'tolower($1)=="content-type"{print $2; exit}')
  case "$ctype" in
    $want*) ok "asset $path" ;;
    *) fail "asset $path: unexpected content-type ${ctype:-<empty>}" ;;
  esac
}
for pair in \
  "/favicon.ico image/" \
  "/favicon-16.png image/png" \
  "/favicon-32.png image/png" \
  "/apple-touch-icon.png image/png" \
  "/icon-192.png image/png" \
  "/icon-512.png image/png" \
  "/maskable-192.png image/png" \
  "/maskable-512.png image/png" \
  "/logo-mark.png image/png" \
  "/og-image.png image/png" \
  "/manifest.webmanifest application/manifest+json"; do
  asset_check $pair
done
# The HTML must declare the brand assets, including the English mirror.
# The brand refs are read straight after the web restart, so a single fetch can
# catch a transient partial page mid-restart. fetch_page_all retries the whole
# page until every needle is present before failing.
for page in "/" "/en/"; do
  body=$(fetch_page_all "$BASE$page" 'rel="icon"' 'apple-touch-icon' 'rel="manifest"' '/logo-mark.png')
  for needle in 'rel="icon"' 'apple-touch-icon' 'rel="manifest"' '/logo-mark.png'; do
    if grep -q "$needle" <<<"$body"; then
      ok "brand refs $page ($needle)"
    else
      fail "brand refs $page: missing $needle"
    fi
  done
done
home=$(curl -fsS --max-time "$TIMEOUT" "$BASE/" 2>/dev/null || true)
if grep -q 'property="og:image" content="https://longyiagent.online/og-image.png"' <<<"$home"; then
  ok "og:image"
else
  fail "og:image missing on home"
fi

if [ "$SKIP_EDGE" != 1 ]; then
  # atlas host: the Caddy-local Bing verification file is deterministic.
  xml=$(curl -fsS --max-time "$TIMEOUT" "$ATLAS/BingSiteAuth.xml" 2>/dev/null || true)
  if grep -q '<user>07C7E67A3DB76642F8A1A4F2F87221CC</user>' <<<"$xml"; then
    ok "atlas /BingSiteAuth.xml"
  else
    fail "atlas: /BingSiteAuth.xml missing or has the wrong user id"
  fi

  # The atlas upstream can take a moment to reconnect after a restart; retry
  # 5xx/000 before treating it as a real failure.
  for _ in 1 2 3; do
    code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time "$TIMEOUT" "$ATLAS/" 2>/dev/null || true)
    case "$code" in
      2??|3??|4??) break ;;
      *) sleep 2 ;;
    esac
  done
  case "$code" in
    2??|3??|4??) ok "atlas host responds (HTTP $code)" ;;
    *) fail "atlas: host did not respond (HTTP ${code:-000})" ;;
  esac

  # www must permanently redirect to the apex domain.
  redirect=$(curl -sS -o /dev/null -w '%{http_code} %{redirect_url}' --max-time "$TIMEOUT" "$WWW/" 2>/dev/null || true)
  code=${redirect%% *}
  location=${redirect#* }
  case "$code" in
    301|302|307|308)
      case "$location" in
        https://longyiagent.online/*) ok "www redirect ($code -> $location)" ;;
        *) fail "www: redirects to unexpected location: ${location:-<empty>}" ;;
      esac
      ;;
    *) fail "www: expected a permanent redirect, got HTTP ${code:-000}" ;;
  esac
fi

# Real-browser console check: catches a ReferenceError that leaves a page blank,
# which an HTTP 200 check cannot see. It needs Node + Chrome, so it is opt-in
# on servers (production hosts are headless and may not have either). Run it
# from a workstation with: node deploy/browser_smoke.js --base "$BASE"
BROWSER_JS="$(dirname "$0")/browser_smoke.js"
CHROME_BIN=${SMOKE_CHROME:-}
if [ -z "$CHROME_BIN" ]; then
  for c in google-chrome google-chrome-stable chromium chromium-browser; do
    if command -v "$c" >/dev/null 2>&1; then CHROME_BIN=$(command -v "$c"); break; fi
  done
fi
if [ -z "$CHROME_BIN" ] && [ -d /opt/ms-playwright ]; then
  CHROME_BIN=$(find /opt/ms-playwright -maxdepth 4 -type f -name chrome -perm -u+x 2>/dev/null | head -1)
fi
if [ "${SMOKE_BROWSER:-0}" = 1 ]; then
  # Warm the traffic aggregation: its first run after a restart can take tens
  # of seconds, and the stats page fetches it on load.
  curl -sS --max-time 90 "$BASE/api/traffic" >/dev/null 2>&1 || true
  # The detail and credential pages checked above are also loaded in a real
  # browser: a ReferenceError in their shared site.js leaves them blank while
  # still answering HTTP 200.
  EXTRA_PAGES=""
  for slug in $slugs; do
    EXTRA_PAGES="${EXTRA_PAGES:+$EXTRA_PAGES,}/a/$slug"
  done
  for rid in $ver_ids; do
    EXTRA_PAGES="${EXTRA_PAGES:+$EXTRA_PAGES,}/v/$rid"
  done
  if ! command -v node >/dev/null 2>&1 || [ -z "$CHROME_BIN" ] || [ ! -f "$BROWSER_JS" ]; then
    fail "browser smoke: SMOKE_BROWSER=1 but Node/Chrome/browser_smoke.js is missing"
  else
    browser_ok=1
    # Both languages: the policy and every page must render cleanly when the
    # browser asks for Chinese and when it asks for English.
    for smoke_lang in zh-CN en-US; do
      browser_args=(--base "$BASE" --chrome "$CHROME_BIN" --lang "$smoke_lang")
      if [ -n "$EXTRA_PAGES" ]; then
        browser_args+=(--extra "$EXTRA_PAGES")
      fi
      if ! NODE_PATH="${NODE_PATH:-/opt/browser-smoke/node_modules}" \
           node "$BROWSER_JS" "${browser_args[@]}"; then
        browser_ok=0
        fail "browser smoke ($smoke_lang): console error or uncaught exception on a page"
      fi
    done
    [ "$browser_ok" = 1 ] && ok "browser console (all pages, zh-CN + en-US, incl. /policy, /en/, /a/ and /v/)"
  fi
fi

# Always print the assertion count, pass or fail: "N checks" is how a release
# reviewer tells a 3-assertion smoke from a 60-assertion one, and how a failed
# deploy report proves the gate actually ran.
total=$((checks_ok + ${#failures[@]}))
if [ ${#failures[@]} -gt 0 ]; then
  printf '\nSMOKE FAILED (%d check(s)):\n' "${#failures[@]}" >&2
  printf '  - %s\n' "${failures[@]}" >&2
  printf 'smoke: passed=%d failed=%d skipped=%d total=%d (%d/%d passed)\n' \
    "$checks_ok" "${#failures[@]}" "$checks_skipped" "$total" \
    "$checks_ok" "$total" >&2
  exit 1
fi
printf 'smoke: passed=%d failed=0 skipped=%d total=%d\n' \
  "$checks_ok" "$checks_skipped" "$total"
