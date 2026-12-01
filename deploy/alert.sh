#!/usr/bin/env bash
# One alert sink for systemd OnFailure= and for probe.sh.
# Always exits 0 so a broken webhook never turns into a restart/alert loop.
#
# Usage: alert.sh <unit-or-label> [message]
# Env (from /etc/longyi-alert.env):
#   ALERT_WEBHOOK_URL      optional; generic {"text": ...} or Feishu bot
#   ALERT_WEBHOOK_FORMAT   text (default) | feishu
#   ALERT_COOLDOWN_SEC     suppress repeats for the same label (default 600)
set -u

unit=${1:-unknown}
message=${2:-}
case "$unit" in
  *.*) ;;
  *) unit="$unit.service" ;;
esac

host=$(hostname -s 2>/dev/null || hostname)
now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
if [ -z "$message" ]; then
  message="unit failed: $unit on $host at $now"
  if command -v systemctl >/dev/null 2>&1; then
    message="$message
$(systemctl status "$unit" --no-pager -n 12 2>&1 | tail -n 12)"
  fi
fi

logger -t longyi-alert "$message" 2>/dev/null || true
printf '%s\n' "$message" >&2

state_dir=${ALERT_STATE_DIR:-/run/longyi-alert}
cooldown=${ALERT_COOLDOWN_SEC:-600}
case "$cooldown" in ''|*[!0-9]*) cooldown=600 ;; esac
mkdir -p "$state_dir" 2>/dev/null || true
key=$(printf '%s' "$unit" | LC_ALL=C tr -c 'A-Za-z0-9._-' '_')
stamp_file="$state_dir/$key.last"
now_s=$(date +%s)
if [ -f "$stamp_file" ]; then
  last=$(cat "$stamp_file" 2>/dev/null || echo 0)
  case "$last" in ''|*[!0-9]*) last=0 ;; esac
  if [ $((now_s - last)) -lt "$cooldown" ]; then
    echo "alert for $unit suppressed (cooldown ${cooldown}s)" >&2
    exit 0
  fi
fi
printf '%s\n' "$now_s" >"$stamp_file" 2>/dev/null || true

url=${ALERT_WEBHOOK_URL:-}
if [ -z "$url" ]; then
  echo "ALERT_WEBHOOK_URL not set; alert kept in journal only" >&2
  exit 0
fi

py=${ALERT_PYTHON:-python3}
fmt=${ALERT_WEBHOOK_FORMAT:-text}
payload=$(printf '%s' "$message" | "$py" -c '
import json, sys
text = sys.stdin.read()
if sys.argv[1] == "feishu":
    print(json.dumps({"msg_type": "text", "content": {"text": text}}, ensure_ascii=False))
else:
    print(json.dumps({"text": text}, ensure_ascii=False))
' "$fmt" 2>/dev/null) || payload=""
if [ -z "$payload" ]; then
  echo "failed to build alert payload" >&2
  exit 0
fi

if ! curl -fsS --max-time 10 -H 'Content-Type: application/json' -d "$payload" "$url" >/dev/null 2>&1; then
  echo "alert webhook failed: $url" >&2
fi
exit 0
