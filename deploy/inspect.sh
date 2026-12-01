#!/usr/bin/env bash
# Ops inspection for the last 24 hours.
#
# Metrics:
#   starts        systemd "Started <unit>" events
#   failed_exits  unit failures / non-zero main exits; for the worker also
#                 every lap that finished with rc != 0
#   deploy        restarts caused by deploy.sh (listed separately, from
#                 /var/lib/longyi-deploy/restarts.log), so a deploy is not
#                 mistaken for a crash loop
#
# Run: bash deploy/inspect.sh
set -uo pipefail

WINDOW=${INSPECT_WINDOW:-"24 hours ago"}
UNITS=${INSPECT_UNITS:-"longyi-travel-agent longyi-travel-agent-worker longyi-backup.service"}
RESTART_LOG=${RESTART_LOG:-/var/lib/longyi-deploy/restarts.log}

if ! command -v journalctl >/dev/null 2>&1; then
  echo "inspect.sh needs journalctl (run it on the VPS)" >&2
  exit 1
fi

# ISO cutoff for both journalctl (via $WINDOW) and the deploy restart log.
cutoff=$(date -u -d "$WINDOW" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || true)
if [ -z "$cutoff" ]; then
  cutoff=$(date -u -v-24H +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || true)
fi

count_starts() {
  local unit=$1 n
  # journalctl -u already scopes the window to this unit; systemd logs starts as
  # "Started <description>." (the description, not the unit name).
  n=$(journalctl -u "$unit" --since "$WINDOW" --no-pager -o cat 2>/dev/null \
    | grep -c '^Started ' 2>/dev/null || true)
  echo "${n:-0}"
}

count_failures() {
  local unit=$1 n laps=0
  n=$(journalctl -u "$unit" --since "$WINDOW" --no-pager 2>/dev/null \
    | grep -Ec 'Failed with result|Main process exited, code=exited, status=[1-9]|Main process exited, code=dumped|Main process exited, code=killed, (signal=(SEGV|ABRT|KILL|BUS|FPE)|status=(6|7|8|9|11)/(ABRT|BUS|FPE|KILL|SEGV))' 2>/dev/null || true)
  n=${n:-0}
  if [ "$unit" = "longyi-travel-agent-worker" ]; then
    laps=$(journalctl -u "$unit" --since "$WINDOW" --no-pager 2>/dev/null \
      | grep -Ec 'lap finished rc=[1-9]' 2>/dev/null || true)
    laps=${laps:-0}
    n=$((n + laps))
  fi
  echo "$n"
}

count_deploy_restarts() {
  local unit=$1
  [ -f "$RESTART_LOG" ] || { echo 0; return; }
  [ -n "$cutoff" ] || { echo 0; return; }
  awk -v c="$cutoff" -v u="$unit" 'BEGIN { FS="\t" } $1 >= c && $2 == u { n++ } END { print n + 0 }' "$RESTART_LOG" 2>/dev/null || echo 0
}

printf '== Longyi inspection: last 24 hours (since %s) ==\n\n' "${cutoff:-unknown}"
printf '%-32s %8s %12s %8s\n' "unit" "starts" "failed_exits" "deploy"
printf '%-32s %8s %12s %8s\n' "--------------------------------" "--------" "------------" "--------"
for unit in $UNITS; do
  printf '%-32s %8s %12s %8s\n' \
    "$unit" "$(count_starts "$unit")" "$(count_failures "$unit")" "$(count_deploy_restarts "$unit")"
done

printf '\nDeploy-caused restarts:\n'
if [ -f "$RESTART_LOG" ] && [ -n "$cutoff" ]; then
  lines=$(awk -v c="$cutoff" 'BEGIN { FS="\t" } $1 >= c { printf "  %s  %s  rev=%s\n", $1, $2, $3 }' "$RESTART_LOG" 2>/dev/null || true)
else
  lines=""
fi
if [ -n "$lines" ]; then
  printf '%s\n' "$lines"
else
  echo "  (none)"
fi

echo
echo "Notes: failed_exits for the worker includes 'lap finished rc!=0'."
echo "       deploy restarts come from $RESTART_LOG."
