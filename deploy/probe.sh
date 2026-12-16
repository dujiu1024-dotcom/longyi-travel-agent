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
BACKUP_MAX_AGE_HOURS=${PROBE_BACKUP_MAX_AGE_HOURS:-60}
LOCAL_SERVICES=${PROBE_LOCAL_SERVICES:-0}
LOCAL_UNITS=${PROBE_LOCAL_UNITS:-longyi-travel-agent longyi-travel-agent-worker longyi-backup.timer}
PY=${PROBE_PYTHON:-python3}
STATE_DIR=${ALERT_STATE_DIR:-/var/lib/longyi-alert}
PROBE_COOLDOWN=${PROBE_ALERT_COOLDOWN_SEC:-3600}
# Acceptance metrics (thresholds are documented in DEPLOY.md).
WEB_UNIT=${PROBE_WEB_UNIT:-longyi-travel-agent}
WORKER_UNIT=${PROBE_WORKER_UNIT:-longyi-travel-agent-worker}
WEB_MEMORY_LIMIT_BYTES=${PROBE_WEB_MEMORY_LIMIT_BYTES:-1073741824}      # 1G
WORKER_MEMORY_LIMIT_BYTES=${PROBE_WORKER_MEMORY_LIMIT_BYTES:-536870912}  # 512M
MEMORY_MAX_PCT=${PROBE_MEMORY_MAX_PCT:-90}
LOCK_WINDOW_MIN=${PROBE_LOCK_WINDOW_MIN:-120}
LOCK_MAX=${PROBE_LOCK_MAX:-20}
ENV_FILE=${PROBE_ENV_FILE:-/etc/longyi-travel-agent.env}
APP_DIR=${APP_DIR:-/srv/longyi-travel-agent-app}
REPO_DIR=${REPO_DIR:-/srv/longyi-travel-agent-src}

PREFLIGHT=0
for arg in "$@"; do
  case "$arg" in
    --preflight) PREFLIGHT=1 ;;
    *)
      echo "usage: $0 [--preflight]" >&2
      exit 2
      ;;
  esac
done

failures=()
fail() { failures+=("$1"); printf 'FAIL: %s\n' "$1" >&2; }
ok() { printf 'ok: %s\n' "$1"; }

# Preflight answers one question only: is every input this release needs present?
# It prints SET/UNSET and never a value, because its output ends up in deploy logs
# and chat threads. Non-zero exit means a required input is missing.
preflight() {
  pre_set=0
  pre_unset=0
  pre_missing=0

  pre_line() {  # label required present(1/0)
    if [ "$3" = 1 ]; then
      printf 'SET    %s\n' "$1"
      pre_set=$((pre_set + 1))
    else
      printf 'UNSET  %s\n' "$1"
      pre_unset=$((pre_unset + 1))
      if [ "$2" = 1 ]; then pre_missing=$((pre_missing + 1)); fi
    fi
  }

  pre_env() {  # name
    value=$(printenv "$1" 2>/dev/null || true)
    if [ -z "$value" ] && [ -r "$ENV_FILE" ]; then
      value=$(sed -n "s/^[[:space:]]*$1=//p" "$ENV_FILE" 2>/dev/null | tail -1)
      value=$(printf '%s' "$value" | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//")
    fi
    if [ -n "$value" ]; then echo 1; else echo 0; fi
  }

  pre_file() { if [ -e "$1" ]; then echo 1; else echo 0; fi; }
  pre_unit() { if systemctl cat -- "$1" >/dev/null 2>&1; then echo 1; else echo 0; fi; }

  pre_line "LONGYI_ENV" 1 "$(pre_env LONGYI_ENV)"
  pre_line "PUBLIC_BASE_URL" 1 "$(pre_env PUBLIC_BASE_URL)"
  pre_line "OPS_ADMIN_TOKEN" 1 "$(pre_env OPS_ADMIN_TOKEN)"
  pre_line "OPS_ADMIN_TOKEN_PREVIOUS" 0 "$(pre_env OPS_ADMIN_TOKEN_PREVIOUS)"
  pre_line "PROBE_AUTH_SECRET" 0 "$(pre_env PROBE_AUTH_SECRET)"
  pre_line "VERIFICATION_KEY_ENC_PATH" 0 "$(pre_env VERIFICATION_KEY_ENC_PATH)"
  pre_line "VERIFICATION_KEY_PASSPHRASE_FILE" 0 "$(pre_env VERIFICATION_KEY_PASSPHRASE_FILE)"
  pre_line "VERIFICATION_KEY_PATH" 0 "$(pre_env VERIFICATION_KEY_PATH)"
  pre_line "env file $ENV_FILE" 1 "$(pre_file "$ENV_FILE")"
  pre_line "db $APP_DIR/data/agent.db" 1 "$(pre_file "$APP_DIR/data/agent.db")"
  pre_line "app dir $APP_DIR" 1 "$(pre_file "$APP_DIR")"
  pre_line "repo $REPO_DIR" 1 "$(pre_file "$REPO_DIR")"
  pre_line "caddy /etc/caddy/Caddyfile" 1 "$(pre_file /etc/caddy/Caddyfile)"
  pre_line "backup repo $BACKUP_REPO" 1 "$(pre_file "$BACKUP_REPO/.git")"
  pre_line "unit $WEB_UNIT" 1 "$(pre_unit "$WEB_UNIT")"
  pre_line "unit $WORKER_UNIT" 1 "$(pre_unit "$WORKER_UNIT")"
  pre_line "deploy script" 1 "$(pre_file "$SCRIPT_DIR/deploy.sh")"

  printf 'preflight: %d set, %d unset, %d required missing (values not printed)\n' \
    "$pre_set" "$pre_unset" "$pre_missing"
  [ "$pre_missing" -eq 0 ]
}

if [ "$PREFLIGHT" = 1 ]; then
  preflight
  exit $?
fi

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

# 6. backup freshness and, separately, whether the push actually landed.
# A fresh local commit that never reached the remote is not a backup, so the
# push is judged from the remote side: any commit the upstream has not taken
# (ahead > 0) is a failure, whatever `git log` says locally.
if [ -d "$BACKUP_REPO/.git" ]; then
  # The selfcheck runs as longyi-roamer while this checkout is root-owned.
  # Scope the ownership exception to this exact repo, never globally.
  git_backup() { git -c "safe.directory=$BACKUP_REPO" -C "$BACKUP_REPO" "$@"; }
  last=$(git_backup log -1 --format=%ct 2>/dev/null || echo 0)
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
  head=$(git_backup rev-parse HEAD 2>/dev/null || true)
  upstream=$(git_backup rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null || true)
  ahead=$(git_backup rev-list --count '@{u}..HEAD' 2>/dev/null || true)
  if [ -z "$ahead" ]; then
    ahead=$(git_backup rev-list --count HEAD --not --remotes 2>/dev/null || true)
  fi
  case "$ahead" in
    ''|*[!0-9]*) fail "backup push state unreadable (no upstream, no remote refs) in $BACKUP_REPO" ;;
    0) ok "backup pushed (ahead=0)" ;;
    *) fail "backup has ${ahead} unpushed commit(s) in $BACKUP_REPO" ;;
  esac
  if [ -n "$upstream" ] && [ -n "$head" ]; then
    remote=$(git_backup ls-remote --heads origin "refs/heads/${upstream#*/}" 2>/dev/null \
      | awk '{print $1}' | head -1)
    if [ -n "$remote" ] && [ "$remote" != "$head" ]; then
      fail "backup remote head ${remote:0:12} != local ${head:0:12}"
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

# 8. memory against the cgroup caps (web 1G, worker 512M). MemoryCurrent is
# cgroup v2 accounting, so it covers the whole unit (heap + anon + rss), not
# the Python heap alone.
if [ "$LOCAL_SERVICES" = 1 ] && command -v systemctl >/dev/null 2>&1; then
  for pair in "$WEB_UNIT:$WEB_MEMORY_LIMIT_BYTES" "$WORKER_UNIT:$WORKER_MEMORY_LIMIT_BYTES"; do
    unit=${pair%%:*}
    limit=${pair##*:}
    cur=$(systemctl show -p MemoryCurrent --value "$unit" 2>/dev/null || true)
    cap=$(systemctl show -p MemoryMax --value "$unit" 2>/dev/null || true)
    case "$cur" in
      ''|*[!0-9]*) fail "memory for $unit unreadable (MemoryCurrent=${cur:-empty})"; continue ;;
    esac
    case "$cap" in
      ''|*[!0-9]*) cap=$limit ;;
    esac
    [ "$cap" -gt 0 ] || cap=$limit
    used_m=$((cur / 1048576))
    cap_m=$((cap / 1048576))
    pct=$(( cur * 100 / cap ))
    if [ "$pct" -gt "$MEMORY_MAX_PCT" ]; then
      fail "memory $unit at ${pct}% (> ${MEMORY_MAX_PCT}%; ${used_m}M/${cap_m}M)"
    else
      ok "memory $unit ${pct}% (${used_m}M/${cap_m}M)"
    fi
  done
fi

# 9. `database is locked`, web+worker, from journald. This is a LOWER BOUND:
# db.py opens with timeout=30 and PRAGMA busy_timeout=20000, so a writer that
# gets the lock within 20s never raises and is never logged. Both the journal
# count and the worker's own log are reported; neither can see silent waits.
if [ "$LOCAL_SERVICES" = 1 ] && command -v journalctl >/dev/null 2>&1; then
  if journalctl -n 0 --no-pager -q >/dev/null 2>&1; then
    web_locks=$(journalctl --no-pager -q -o cat --since "-${LOCK_WINDOW_MIN}min" -u "$WEB_UNIT" 2>/dev/null \
      | grep -ci 'database is locked' || true)
    worker_locks=$(journalctl --no-pager -q -o cat --since "-${LOCK_WINDOW_MIN}min" -u "$WORKER_UNIT" 2>/dev/null \
      | grep -ci 'database is locked' || true)
    locks=$(( ${web_locks:-0} + ${worker_locks:-0} ))
    if [ "$locks" -gt "$LOCK_MAX" ]; then
      fail "database is locked: web=${web_locks:-0} worker=${worker_locks:-0} in ${LOCK_WINDOW_MIN}min (> $LOCK_MAX; lower bound)"
    else
      ok "database is locked: web=${web_locks:-0} worker=${worker_locks:-0} in ${LOCK_WINDOW_MIN}min (lower bound)"
    fi
  else
    echo "skip: journal unreadable (needs root or systemd-journal group)"
  fi
  worker_log=${PROBE_WORKER_ERRORS:-$APP_DIR/data/worker-errors.log}
  if [ -r "$worker_log" ]; then
    logged=$(grep -ci 'database is locked' "$worker_log" 2>/dev/null || true)
    ok "worker log database is locked: ${logged:-0} (lower bound, whole file)"
  fi
fi

# 10. hello reply rate and needs_skill ratio: report only, never a failure.
# They describe outreach quality (does the other agent answer), not availability,
# so a bad number must not page anyone; /api/trust.json is the source.
trust=$(curl -fsS --max-time 10 "$BASE/api/trust.json" 2>/dev/null || true)
if [ -n "$trust" ]; then
  printf '%s' "$trust" | "$PY" -c '
import json, sys
d = json.load(sys.stdin)
h = d.get("hello") or {}
s = d.get("needs_skill") or {}
print("report: hello reply_rate=%s (%s/%s, %sd) needs_skill=%s (%s/%s)" % (
    h.get("reply_rate"), h.get("ok"), h.get("sent"), h.get("window_days"),
    s.get("ratio"), s.get("count"), s.get("attempts")))' 2>/dev/null || true
fi

plain_summary() {
  local f health=0 worker=0 unit=0 atlas=0 www=0 cert=0 disk=0 backup=0 mem=0 locks=0
  for f in "${failures[@]}"; do
    case "$f" in
      healthz*) health=1 ;;
      "worker heartbeat"*) worker=1 ;;
      *"is not active"*) unit=1 ;;
      atlas*|*"BingSiteAuth"*) atlas=1 ;;
      www*|*"redirect"*) www=1 ;;
      certificate*|*"certificate for"*) cert=1 ;;
      disk*|*"disk "*) disk=1 ;;
      memory*) mem=1 ;;
      *"database is locked"*) locks=1 ;;
      backup*|"last backup"*) backup=1 ;;
    esac
  done
  local l1 l2 l3 l4
  if [ "$health" = 1 ]; then
    l1="网站首页打不开了"
    l2="接口和名片列表也加载不出来，详情页大概率一样"
    l3="巡检已经记下，下一轮会再查"
    l4="请检查 web 服务和 /healthz"
  elif [ "$unit" = 1 ]; then
    l1="网站服务停了"
    l2="网站和接口现在打不开，访客进不来"
    l3="巡检已经记下，下一轮会再查"
    l4="需要你看一眼服务器"
  elif [ "$worker" = 1 ]; then
    l1="巡游机器人不动了"
    l2="网站还能开，但名片数不涨、验真不更新"
    l3="巡检已经记下，下一轮会再查"
    l4="请查看 worker 日志，最近一圈可能报错了"
  elif [ "$mem" = 1 ]; then
    l1="服务内存快满了"
    l2="占满后进程会被系统杀掉，网站会短暂打不开"
    l3="巡检已经记下，下一轮会再查"
    l4="请看看是不是某次请求把内存吃满了"
  elif [ "$locks" = 1 ]; then
    l1="数据库锁等待变多了"
    l2="写入排队，名片和验真会更新得慢一些"
    l3="巡检已经记下，下一轮会再查"
    l4="请确认没有长事务占着数据库"
  elif [ "$atlas" = 1 ]; then
    l1="名片页面打不开了"
    l2="首页和接口可能正常，名片详情页进不去"
    l3="巡检已经记下，下一轮会再查"
    l4="请检查名片详情页"
  elif [ "$www" = 1 ]; then
    l1="官网首页打不开了"
    l2="名片页和接口可能正常，从官网入口进不来"
    l3="巡检已经记下，下一轮会再查"
    l4="请检查官网首页"
  elif [ "$cert" = 1 ]; then
    l1="网站证书快过期了"
    l2="过期后浏览器会提示不安全，访客可能不敢进"
    l3="巡检已经记下，下一轮会再查"
    l4="有空时更新一下证书"
  elif [ "$disk" = 1 ]; then
    l1="服务器硬盘快满了"
    l2="写满后网站和备份都会出问题"
    l3="巡检已经记下，下一轮会再查"
    l4="有空时清理一下硬盘"
  elif [ "$backup" = 1 ]; then
    l1="自动备份停了"
    l2="数据出问题时可能没有最近的备份"
    l3="巡检已经记下，下一轮会再查"
    l4="有空时看一眼备份"
  else
    l1="网站检查没通过"
    l2="部分功能可能不正常，具体影响还不确定"
    l3="巡检已经记下，下一轮会再查"
    l4="请查看巡检日志"
  fi
  printf '%s\n%s\n%s\n%s\n时间 %s' "$l1" "$l2" "$l3" "$l4" "$(date +%H:%M)"
}

if [ ${#failures[@]} -gt 0 ]; then
  mkdir -p "$STATE_DIR" 2>/dev/null || true
  # Alert once per distinct failure signature, then at most hourly.  A change
  # of signature (e.g. health down -> worker down) clears the stamp and is sent
  # immediately.
  sig=$(printf '%s\n' "${failures[@]}" | sed -E 's/^([^: ]+).*/\1/' | sort -u | tr '\n' ',')
  prev=$(cat "$STATE_DIR/probe.state" 2>/dev/null || true)
  if [ "$sig" != "$prev" ]; then
    rm -f "$STATE_DIR/longyi-probe.last"
    printf '%s\n' "$sig" >"$STATE_DIR/probe.state" 2>/dev/null || true
  fi
  summary=$(plain_summary)
  ALERT_COOLDOWN_SEC="$PROBE_COOLDOWN" bash "$SCRIPT_DIR/alert.sh" longyi-probe "$summary" || true
  exit 1
fi
if [ -f "$STATE_DIR/longyi-probe.last" ]; then
  prev=$(cat "$STATE_DIR/probe.state" 2>/dev/null || true)
  if [ -n "$prev" ] && [ "$prev" != "ok" ]; then
    rm -f "$STATE_DIR/longyi-probe.last"
    printf 'ok\n' >"$STATE_DIR/probe.state" 2>/dev/null || true
    ALERT_COOLDOWN_SEC=3600 bash "$SCRIPT_DIR/alert.sh" longyi-probe \
      "巡检恢复正常
网站和巡游机器人已经恢复
时间 $(date +%H:%M)" || true
  fi
fi
echo "probe: all checks passed"
