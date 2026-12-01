#!/usr/bin/env bash
# External-style liveness probe: public endpoints, atlas, www, TLS certificate
# expiry and disk headroom. Backup freshness is checked when the private backup
# checkout is present. Failures are sent through deploy/alert.sh and exit non-zero.
#
# Run from the VPS via longyi-probe.timer, or from another host:
#   PROBE_LOCAL_SERVICES=0 BACKUP_REPO= bash deploy/probe.sh
set -uo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
BASE=${PROBE_BASE:-https://longyiagent.online}
ATLAS=${PROBE_ATLAS:-https://atlas.longyiagent.online}
WWW=${PROBE_WWW:-https://www.longyiagent.online}
CERT_HOSTS=${PROBE_CERT_HOSTS:-longyiagent.online atlas.longyiagent.online}
CERT_MIN_DAYS=${PROBE_CERT_MIN_DAYS:-14}
DISK_PATHS=${PROBE_DISK_PATHS:-/ /srv}
DISK_MAX_PCT=${PROBE_DISK_MAX_PCT:-85}
BACKUP_REPO=${BACKUP_REPO:-/srv/longyi-backup}
BACKUP_MAX_AGE_HOURS=${PROBE_BACKUP_MAX_AGE_HOURS:-72}
LOCAL_SERVICES=${PROBE_LOCAL_SERVICES:-0}
LOCAL_UNITS=${PROBE_LOCAL_UNITS:-longyi-travel-agent longyi-travel-agent-worker longyi-backup.timer}
PY=${PROBE_PYTHON:-python3}

failures=()
fail() { failures+=("$1"); printf 'FAIL: %s\n' "$1" >&2; }
ok() { printf 'ok: %s\n' "$1"; }

# 1. public health endpoint
health=$(curl -fsS --max-time 10 "$BASE/healthz" 2>/dev/null || true)
if [ -z "$health" ]; then
  fail "healthz unreachable: $BASE/healthz"
elif ! printf '%s' "$health" | "$PY" -c 'import json,sys; d=json.load(sys.stdin); assert d.get("ok") is True' 2>/dev/null; then
  fail "healthz does not report ok=true"
else
  ok "healthz"
  # worker heartbeat is published by /healthz; a stale roamer must page someone.
  if printf '%s' "$health" | "$PY" -c 'import json,sys; d=json.load(sys.stdin); w=d.get("worker") or {}; assert w and not w.get("stale")' 2>/dev/null; then
    ok "worker heartbeat"
  else
    fail "worker heartbeat stale or missing in /healthz"
  fi
fi

# 2. atlas host and its Caddy-local Bing verification file
xml=$(curl -fsS --max-time 10 "$ATLAS/BingSiteAuth.xml" 2>/dev/null || true)
if printf '%s' "$xml" | grep -q '<user>07C7E67A3DB76642F8A1A4F2F87221CC</user>'; then
  ok "atlas /BingSiteAuth.xml"
else
  fail "atlas /BingSiteAuth.xml missing or wrong"
fi

# 3. www permanent redirect
redirect=$(curl -sS -o /dev/null -w '%{http_code} %{redirect_url}' --max-time 10 "$WWW/" 2>/dev/null || true)
code=${redirect%% *}
location=${redirect#* }
case "$code" in
  301|302|307|308)
    case "$location" in
      https://longyiagent.online/*) ok "www redirect" ;;
      *) fail "www redirects to unexpected location: ${location:-<empty>}" ;;
    esac
    ;;
  *) fail "www did not redirect (HTTP ${code:-000})" ;;
esac

# 4. TLS certificate expiry (Caddy renews automatically; alert before it matters)
if command -v openssl >/dev/null 2>&1; then
  for host in $CERT_HOSTS; do
    end=$(echo | timeout 15 openssl s_client -servername "$host" -connect "$host:443" 2>/dev/null \
      | openssl x509 -noout -enddate 2>/dev/null | sed 's/^notAfter=//')
    if [ -z "$end" ]; then
      fail "certificate for $host unreadable"
      continue
    fi
    exp=$(date -d "$end" +%s 2>/dev/null || echo 0)
    if [ "$exp" -le 0 ]; then
      fail "certificate for $host has an unparseable expiry: $end"
      continue
    fi
    days=$(( (exp - $(date +%s)) / 86400 ))
    if [ "$days" -lt "$CERT_MIN_DAYS" ]; then
      fail "certificate for $host expires in ${days}d (< ${CERT_MIN_DAYS}d)"
    else
      ok "certificate $host (${days}d left)"
    fi
  done
else
  fail "openssl not found; cannot check certificates"
fi

# 5. disk headroom
for mp in $DISK_PATHS; do
  [ -d "$mp" ] || continue
  pct=$(df -P "$mp" 2>/dev/null | awk 'NR==2 {gsub("%", "", $5); print $5}')
  case "$pct" in
    ''|*[!0-9]*) fail "disk usage for $mp unreadable"; continue ;;
  esac
  if [ "$pct" -gt "$DISK_MAX_PCT" ]; then
    fail "disk $mp at ${pct}% (> ${DISK_MAX_PCT}%)"
  else
    ok "disk $mp ${pct}%"
  fi
done

# 6. backup freshness (skip when the checkout is absent, e.g. external probe host)
if [ -d "$BACKUP_REPO/.git" ]; then
  last=$(git -C "$BACKUP_REPO" log -1 --format=%ct 2>/dev/null || echo 0)
  case "$last" in ''|*[!0-9]*) last=0 ;; esac
  if [ "$last" -le 0 ]; then
    fail "backup repository has no commit: $BACKUP_REPO"
  else
    age_h=$(( ($(date +%s) - last) / 3600 ))
    if [ "$age_h" -gt "$BACKUP_MAX_AGE_HOURS" ]; then
      fail "last backup is ${age_h}h old (> ${BACKUP_MAX_AGE_HOURS}h)"
    else
      ok "last backup ${age_h}h old"
    fi
  fi
else
  echo "skip: backup checkout not present at $BACKUP_REPO"
fi

# 7. systemd units (only on the VPS; the unit sets PROBE_LOCAL_SERVICES=1)
if [ "$LOCAL_SERVICES" = 1 ]; then
  if command -v systemctl >/dev/null 2>&1; then
    for unit in $LOCAL_UNITS; do
      if systemctl is-active --quiet "$unit"; then
        ok "unit $unit active"
      else
        fail "unit $unit is not active"
      fi
    done
  else
    fail "systemctl not found but PROBE_LOCAL_SERVICES=1"
  fi
fi

if [ ${#failures[@]} -gt 0 ]; then
  summary="probe failed on $(hostname -s 2>/dev/null || hostname): $(printf '%s; ' "${failures[@]}")"
  ALERT_COOLDOWN_SEC="${ALERT_COOLDOWN_SEC:-600}" bash "$SCRIPT_DIR/alert.sh" longyi-probe "$summary" || true
  exit 1
fi
echo "probe: all checks passed"
