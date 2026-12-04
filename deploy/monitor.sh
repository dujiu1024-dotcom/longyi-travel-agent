#!/usr/bin/env bash
# Health monitor for the roamer worker. Run by longyi-monitor.timer.
#
# Watches three things and only pages when something is actually wrong:
#   1. Service liveness  - agent / worker / caddy must be "active".
#   2. Worker heartbeat  - the worker must have logged a hello recently.
#   3. Coverage sanity   - verified coverage must not fall, pending must not explode.
#
# Normal operation is silent (exit 0, no message) so a healthy fleet stays quiet.
# Any problem goes through alert.sh, which dedupes and rate-limits (default 1h
# cooldown per label), so a stuck condition pages once, not every tick.
#
# Daily digest: when LONGYI_MONITOR_DIGEST=1 the script also emits one
# coverage snapshot per day (state file gates it to once per calendar day).
#
# Coverage baseline is the value recorded at the P1 deploy (2026-12-04, verified
# 1182/4135 = 28.6%). We compare against the previous monitor run, not the
# baseline, so normal day-to-day growth never alarms.
set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="/srv/longyi-travel-agent-app"
DB="$APP_DIR/data/agent.db"
STATE_DIR="/var/lib/longyi-monitor"
STATE_FILE="$STATE_DIR/prev_metrics"
DIGEST_FILE="$STATE_DIR/last_digest"
ALERT="$HERE/alert.sh"
ENV_FILE="/etc/longyi-travel-agent.env"

mkdir -p "$STATE_DIR" 2>/dev/null || true

log() { logger -t longyi-monitor "$*" 2>/dev/null || echo "$*" >&2; }

# Load FEISHU_* so alert.sh can deliver via the app bot.
if [ -r "$ENV_FILE" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
fi

fire() {
  # fire <label> <message>
  log "alert: $1 - $2"
  bash "$ALERT" "$1" "$2" >/dev/null 2>&1 || true
}

# --------------------------------------------------------------------------
# 1) Service liveness
# --------------------------------------------------------------------------
DOWN=""
for svc in longyi-travel-agent longyi-travel-agent-worker caddy; do
  state="$(systemctl is-active "$svc" 2>/dev/null || echo inactive)"
  if [ "$state" != "active" ]; then
    DOWN="$DOWN $svc=$state"
  fi
done
if [ -n "$DOWN" ]; then
  fire "monitor-services" "roamer services down:$DOWN — check systemctl status + journalctl -u"
fi

# --------------------------------------------------------------------------
# 2) Worker heartbeat (must have sent a hello in the last N minutes)
# --------------------------------------------------------------------------
HEARTBEAT_MIN="${LONGYI_MONITOR_HEARTBEAT_MIN:-60}"
# Any roamer activity counts as a heartbeat: a hello pass (whatever its result),
# a recheck, an explore pass or a sitegen all show the worker is alive and
# making progress.  Only a fully silent window is a stuck worker.  A 60min
# window spans at least one full lap (a lap runs ~15-30min), so a quiet gap
# between laps can no longer false-positive as "0 handshakes".
recent="$(sudo journalctl -u longyi-travel-agent-worker --since "-${HEARTBEAT_MIN}min" \
            --no-pager -o cat 2>/dev/null | grep -cE "hello |recheck |explore:|sitegen:")" || recent=0
if [ "${recent:-0}" -eq 0 ]; then
  fire "monitor-heartbeat" \
    "worker sent 0 handshakes in the last ${HEARTBEAT_MIN}min — roamer may be stuck (check journalctl -u longyi-travel-agent-worker)"
fi

# --------------------------------------------------------------------------
# 3) Coverage + pending sanity
# --------------------------------------------------------------------------
metrics="$(sudo python3 - "$DB" <<'PY' 2>/dev/null
import sqlite3, sys
db = sqlite3.connect("file:%s?mode=ro" % sys.argv[1], uri=True)
c = db.cursor()
total = c.execute("select count(*) from cards").fetchone()[0]
verified = c.execute("select count(*) from verifications where result='verified'").fetchone()[0]
by = dict(c.execute("select exchange, count(*) from cards group by exchange"))
pending = by.get("pending", 0)
transient = by.get("transient", 0)
sent = by.get("sent", 0)
cov = (100.0 * verified / total) if total else 0.0
print("%d %d %.2f %d %d %d" % (total, verified, cov, pending, transient, sent))
PY
)" || metrics=""
if [ -z "$metrics" ]; then
  fire "monitor-db" "could not read agent.db for coverage metrics — is the app dir healthy?"
  exit 0
fi
read -r TOTAL VERIFIED COV PENDING TRANSIENT SENT <<< "$metrics"

# Coverage regression: alarm only on a real drop vs the previous tick (>2pp),
# so the normal ~0.xx pp growth between ticks never fires.
if [ -r "$STATE_FILE" ]; then
  read -r P_TOTAL P_VERIFIED P_COV P_PENDING P_TRANSIENT P_SENT <<< "$(cat "$STATE_FILE")"
  drop=$(awk -v a="$P_COV" -v b="$COV" 'BEGIN{ d=a-b; printf "%.2f", d }')
  too_low=$(awk -v d="$drop" 'BEGIN{ print (d < -2.0) ? 1 : 0 }')
  if [ "$too_low" = "1" ]; then
    fire "monitor-coverage" \
      "verified coverage DROPPED ${drop}pp (${P_COV}% -> ${COV}%) — investigate recent handshakes / verification results"
  fi
fi

# Pending backlog: warn if it grows far beyond the last tick. Draining should
# shrink it; a large jump means discovery is outrunning the handshake budget.
if [ -r "$STATE_FILE" ]; then
  pgrow=$(awk -v a="$PENDING" -v b="${P_PENDING:-0}" 'BEGIN{ printf "%d", a-b }')
  if [ "$pgrow" -ge 300 ]; then
    fire "monitor-pending" \
      "pending backlog grew by ${pgrow} (now ${PENDING}, was ${P_PENDING}) — discovery outrunning handshake budget"
  fi
fi

printf '%s %s %s %s %s %s\n' "$TOTAL" "$VERIFIED" "$COV" "$PENDING" "$TRANSIENT" "$SENT" > "$STATE_FILE"

# --------------------------------------------------------------------------
# 4) Daily digest (one coverage snapshot per day, LONGYI_MONITOR_DIGEST=1)
# --------------------------------------------------------------------------
today="$(date +%Y-%m-%d)"
if [ "${LONGYI_MONITOR_DIGEST:-1}" = "1" ] && [ "$(cat "$DIGEST_FILE" 2>/dev/null)" != "$today" ]; then
  msg="roamer daily snapshot (${today})
cards=${TOTAL}  verified=${VERIFIED}  coverage=${COV}%
pending=${PENDING}  transient=${TRANSIENT}  sent=${SENT}
P1 deployed 2026-12-04 baseline: 28.6% (1182/4135)"
  log "digest: ${COV}% (${VERIFIED}/${TOTAL})"
  fire "monitor-digest" "$msg"
  printf '%s' "$today" > "$DIGEST_FILE"
fi

exit 0