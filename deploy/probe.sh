#!/usr/bin/env bash
# External-style liveness probe: public endpoints, atlas, www, TLS certificate
# expiry, disk headroom, backup push freshness, cgroup memory, surfaced SQLite
# lock waits, and a numeric trust snapshot. Failures go through deploy/alert.sh
# and exit non-zero.
#
# Run from the VPS via longyi-probe.timer, or from another host:
#   PROBE_LOCAL_SERVICES=0 BACKUP_REPO= bash deploy/probe.sh
#
# Release preflight (values are never printed, only SET/UNSET):
#   sudo bash deploy/probe.sh --preflight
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
MEM_UNITS=${PROBE_MEM_UNITS:-longyi-travel-agent longyi-travel-agent-worker}
MEM_MAX_PCT=${PROBE_MEM_MAX_PCT:-96}
LOCK_WINDOW_H=${PROBE_LOCK_WINDOW_H:-24}
LOCK_MAX=${PROBE_LOCK_MAX:-10}
TRUST_MIN_REPLY=${PROBE_TRUST_MIN_REPLY:-0}
ENV_FILE=${PROBE_ENV_FILE:-/etc/longyi-travel-agent.env}
PY=${PROBE_PYTHON:-python3}
STATE_DIR=${ALERT_STATE_DIR:-/var/lib/longyi-alert}
PROBE_COOLDOWN=${PROBE_ALERT_COOLDOWN_SEC:-3600}

failures=()
fail() { failures+=("$1"); printf 'FAIL: %s\n' "$1" >&2; }
ok() { printf 'ok: %s\n' "$1"; }

# Release preflight: are the operational secrets configured at all?  Report
# presence only -- the value, its length and any prefix stay out of the log.
preflight() {
  local key value rc=0 where
  printf 'Longyi release preflight (SET/UNSET only, no values)\n'
  for key in PROBE_AUTH_SECRET OPS_ADMIN_TOKEN; do
    value=""
    where="process env"
    if [ -r "$ENV_FILE" ]; then
      # systemd hands the app exactly this file, so it is the authoritative copy.
      value=$(sed -n "s/^[[:space:]]*${key}=//p" "$ENV_FILE" 2>/dev/null | tail -n 1)
      value=$(printf '%s' "$value" | tr -d '[:space:]')
      value="${value%\"}"; value="${value#\"}"
      value="${value%\'}"; value="${value#\'}"
      where=$ENV_FILE
    fi
    if [ -z "$value" ]; then
      value="${!key:-}"
      [ -n "$value" ] && where="process env"
    fi
    if [ -n "$value" ]; then
      printf '  %-20s SET     (%s)\n' "$key" "$where"
    else
      printf '  %-20s UNSET\n' "$key"
      rc=1
    fi
  done
  if [ ! -r "$ENV_FILE" ]; then
    printf '  note: %s not readable; only the current process environment was checked\n' "$ENV_FILE"
  fi
  if [ "$rc" -eq 0 ]; then
    printf 'preflight: ok\n'
  else
    printf 'preflight: MISSING required secret(s); fix before deploying\n' >&2
  fi
  return "$rc"
}

if [ "${1:-}" = "--preflight" ]; then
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

# 6. backup push freshness.  A fresh local `git log` only proves a commit was
#    made: when `git push` fails, HEAD keeps advancing and every "last backup"
#    reading looks healthy while the remote copy is stale.  Compare HEAD with
#    origin/<branch> and treat the remote tip as the freshness number.
if [ -d "$BACKUP_REPO/.git" ]; then
  branch=$(git -C "$BACKUP_REPO" rev-parse --abbrev-ref HEAD 2>/dev/null || true)
  [ -n "$branch" ] || branch=main
  last=$(git -C "$BACKUP_REPO" log -1 --format=%ct HEAD 2>/dev/null || echo 0)
  remote_last=$(git -C "$BACKUP_REPO" log -1 --format=%ct "origin/$branch" 2>/dev/null || echo 0)
  ahead=$(git -C "$BACKUP_REPO" rev-list --count "origin/$branch..HEAD" 2>/dev/null || true)
  case "$last" in ''|*[!0-9]*) last=0 ;; esac
  case "$remote_last" in ''|*[!0-9]*) remote_last=0 ;; esac
  case "$ahead" in ''|*[!0-9]*) ahead="" ;; esac
  if [ "$last" -le 0 ]; then
    fail "backup repository has no commit: $BACKUP_REPO"
  elif [ "$remote_last" -le 0 ]; then
    fail "backup remote ref origin/$branch missing (never pushed or ref not fetched)"
  elif [ -z "$ahead" ]; then
    fail "backup push state unknown: cannot compare HEAD with origin/$branch"
  elif [ "$ahead" -gt 0 ]; then
    fail "backup has ${ahead} local commit(s) not pushed to origin/$branch (push failing)"
  else
    age_h=$(( ($(date +%s) - remote_last) / 3600 ))
    if [ "$age_h" -gt "$BACKUP_MAX_AGE_HOURS" ]; then
      fail "last pushed backup is ${age_h}h old (> ${BACKUP_MAX_AGE_HOURS}h)"
    else
      ok "last pushed backup ${age_h}h old (origin/$branch, ahead=0)"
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

# 8. cgroup memory per service unit (local only).  MemoryMax is the hard limit;
#    reaching it means the kernel reclaims or OOM-kills the process.
if [ "$LOCAL_SERVICES" = 1 ] && command -v systemctl >/dev/null 2>&1; then
  for unit in $MEM_UNITS; do
    info=$(systemctl show --no-pager -p MemoryCurrent,MemoryMax "$unit" 2>/dev/null || true)
    cur=$(printf '%s\n' "$info" | sed -n 's/^MemoryCurrent=//p')
    max=$(printf '%s\n' "$info" | sed -n 's/^MemoryMax=//p')
    case "$cur" in ''|*[!0-9]*) echo "skip: memory $unit unreadable (cgroup v2 MemoryCurrent needed)"; continue ;; esac
    case "$max" in
      ''|*[!0-9]*) ok "memory $unit $((cur / 1048576))M (no MemoryMax)" ;;
      *)
        pct=$(( cur * 100 / max ))
        if [ "$pct" -ge "$MEM_MAX_PCT" ]; then
          fail "memory $unit at ${pct}% of MemoryMax ($((cur / 1048576))M/$((max / 1048576))M, >= ${MEM_MAX_PCT}%)"
        else
          ok "memory $unit ${pct}% ($((cur / 1048576))M/$((max / 1048576))M)"
        fi
        ;;
    esac
  done
fi

# 9. surfaced "database is locked" errors from journald (local only).  Inside
#    busy_timeout SQLite retries silently, so this counts only the waits long
#    enough to raise; selfcheck covers the worker-side file separately.
if [ "$LOCAL_SERVICES" = 1 ] && command -v journalctl >/dev/null 2>&1; then
  locks=$(journalctl -u longyi-travel-agent -u longyi-travel-agent-worker \
    --since "-${LOCK_WINDOW_H}h" --no-pager -o cat 2>/dev/null \
    | grep -Eic 'database (table )?is locked' || true)
  case "$locks" in ''|*[!0-9]*) locks=0 ;; esac
  if [ "$locks" -gt "$LOCK_MAX" ]; then
    fail "database is locked x${locks} in ${LOCK_WINDOW_H}h (> ${LOCK_MAX})"
  else
    ok "database is locked x${locks} in ${LOCK_WINDOW_H}h"
  fi
fi

# 10. trust snapshot: the acceptance numbers (hello reply rate, needs_skill
#     share, verification coverage) printed every run so the 2h review can read
#     them from the journal instead of guessing.  Values only; the gate below
#     is off by default so a below-target rate never pages on its own.
trust=$(curl -fsS --max-time 10 "$BASE/api/trust.json" 2>/dev/null || true)
if [ -z "$trust" ]; then
  fail "api/trust.json unreachable"
else
  line=$(printf '%s' "$trust" | "$PY" -c 'import json,sys
d = json.load(sys.stdin)
h = d.get("hello") or {}
n = d.get("needs_skill") or {}
c = d.get("coverage") or {}
print("reply_rate=%.3f hellos=%s hello_ok=%s needs_skill=%.3f (%s/%s) coverage=%.3f recorded_ratio=%s cards=%s updated=%s" % (
    float(h.get("reply_rate") or 0), h.get("sent"), h.get("ok"),
    float(n.get("ratio") or 0), n.get("count"), n.get("attempts"),
    float(c.get("ratio") or 0), c.get("recorded_ratio"), c.get("cards"), d.get("updated")))' 2>/dev/null || true)
  if [ -z "$line" ]; then
    fail "api/trust.json is not the expected JSON"
  else
    ok "trust $line"
    if [ "$TRUST_MIN_REPLY" != "0" ] && ! printf '%s' "$trust" | "$PY" -c \
      'import json,sys; d=json.load(sys.stdin); h=d.get("hello") or {}; raise SystemExit(0 if float(h.get("reply_rate") or 0) >= float(sys.argv[1]) else 1)' \
      "$TRUST_MIN_REPLY" 2>/dev/null; then
      fail "hello reply_rate below gate ${TRUST_MIN_REPLY}"
    fi
  fi
fi

plain_summary() {
  local f health=0 worker=0 unit=0 atlas=0 www=0 cert=0 disk=0 backup=0 memory=0 lock=0 trust=0
  for f in "${failures[@]}"; do
    case "$f" in
      healthz*) health=1 ;;
      "worker heartbeat"*) worker=1 ;;
      *"is not active"*) unit=1 ;;
      atlas*|*"BingSiteAuth"*) atlas=1 ;;
      www*|*"redirect"*) www=1 ;;
      certificate*|*"certificate for"*) cert=1 ;;
      disk*|*"disk "*) disk=1 ;;
      backup*|"last backup"*) backup=1 ;;
      "database is locked"*) lock=1 ;;
      memory*|*"memory "*) memory=1 ;;
      trust*) trust=1 ;;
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
  elif [ "$memory" = 1 ]; then
    l1="服务器内存吃紧了"
    l2="接近硬上限时进程会被重启，网站会短暂打不开"
    l3="巡检已经记下，下一轮会再查"
    l4="请确认是流量突增还是内存泄漏"
  elif [ "$lock" = 1 ]; then
    l1="数据库锁等待变多了"
    l2="写入排队，新名片和验真更新会变慢"
    l3="巡检已经记下，下一轮会再查"
    l4="请查看 worker / web 日志里的锁冲突"
  elif [ "$trust" = 1 ]; then
    l1="信任指标取不到了"
    l2="巡检读不到 /api/trust.json，验收数字会缺口径"
    l3="巡检已经记下，下一轮会再查"
    l4="请检查 /api/trust.json 是否正常返回"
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
