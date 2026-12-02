#!/usr/bin/env bash
# One alert sink for systemd OnFailure= and for probe.sh.
# Always exits 0 so a broken webhook never turns into a restart/alert loop.
#
# Usage: alert.sh <unit-or-label> [message]
# Delivery order:
#   1. Feishu app bot via feishu_alert.py when FEISHU_APP_ID,
#      FEISHU_APP_SECRET and FEISHU_ALERT_CHAT_ID are all set
#   2. ALERT_WEBHOOK_URL (generic {"text": ...} or Feishu custom bot)
#   3. journal / stderr only
# Env:
#   FEISHU_APP_ID / FEISHU_APP_SECRET / FEISHU_ALERT_CHAT_ID
#   FEISHU_ALERT_SCRIPT    path to feishu_alert.py (default: next to this script)
#   ALERT_WEBHOOK_URL      optional; generic {"text": ...} or Feishu bot
#   ALERT_WEBHOOK_FORMAT   text (default) | feishu
#   ALERT_COOLDOWN_SEC     repeat window for the same label (default 600)
#   ALERT_MAX_REPEATS      send at most N repeats per window (default 5)
set -u

unit=${1:-unknown}
message=${2:-}
case "$unit" in
  *.*) ;;
  *) unit="$unit.service" ;;
esac

service_name="一个后台服务"
service_purpose="后台任务"
service_impact="后台任务可能受影响"
case "$unit" in
  longyi-travel-agent.service)
    service_name="网站服务"
    service_purpose="给访客打开网站和接口"
    service_impact="网站和接口现在打不开" ;;
  longyi-travel-agent-worker.service)
    service_name="巡游机器人"
    service_purpose="发现新名片、做验真"
    service_impact="网站还能打开，但名片数不涨、验真不更新" ;;
  longyi-probe.service)
    service_name="网站巡检"
    service_purpose="定时检查网站是否正常"
    service_impact="网站出问题时可能没人及时发现" ;;
  longyi-selfcheck.service)
    service_name="自检机器人"
    service_purpose="核对页面和后台数据是否一致"
    service_impact="数据对不上也不会有人发现" ;;
  longyi-backup.service|longyi-backup.timer)
    service_name="自动备份"
    service_purpose="每天备份网站数据"
    service_impact="数据出问题时可能没有最近的备份" ;;
  longyi-src-watch.service)
    service_name="自动部署"
    service_purpose="把新代码同步上线"
    service_impact="新版本发不出去" ;;
esac

if [ -z "$message" ]; then
  restart_line="自动重启没成功"
  user_line="需要你看一眼服务器"
  if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet "$unit" 2>/dev/null; then
    restart_line="刚刚自动重启成功了，服务已恢复"
    user_line="不用管"
  fi
  message="${service_name}停了
它负责${service_purpose}，${service_impact}
${restart_line}
${user_line}
时间 $(date +%H:%M)"
fi

state_dir=${ALERT_STATE_DIR:-/var/lib/longyi-alert}
cooldown=${ALERT_COOLDOWN_SEC:-600}
case "$cooldown" in ''|*[!0-9]*) cooldown=600 ;; esac
max_repeats=${ALERT_MAX_REPEATS:-5}
case "$max_repeats" in ''|*[!0-9]*) max_repeats=5 ;; esac
# The stamp files are written by root (alert@), longyi (web) and longyi-roamer
# (worker/selfcheck).  A group-writable dir plus umask 002 keeps every stamp
# writable by the next user; /run was root-only and made every alert log an error.
umask 002
if ! mkdir -p "$state_dir" 2>/dev/null || [ ! -w "$state_dir" ]; then
  fallback="/tmp/longyi-alert-$(id -u)"
  mkdir -p "$fallback" 2>/dev/null || true
  echo "alert state dir $state_dir not writable; using $fallback" >&2
  state_dir="$fallback"
fi
key=$(printf '%s' "$unit" | LC_ALL=C tr -c 'A-Za-z0-9._-' '_')
stamp_file="$state_dir/$key.last"
now_s=$(date +%s)
count=1
if [ -f "$stamp_file" ]; then
  read -r last saved_count <"$stamp_file" 2>/dev/null || true
  case "$last" in ''|*[!0-9]*) last=0 ;; esac
  case "$saved_count" in ''|*[!0-9]*) saved_count=1 ;; esac
  if [ $((now_s - last)) -lt "$cooldown" ]; then
    count=$((saved_count + 1))
    if [ "$count" -gt "$max_repeats" ]; then
      echo "alert for $unit merged (repeat $count within cooldown)" >&2
      exit 0
    fi
    if [ "$count" -ge 3 ]; then
      esc="，已经升级提醒"
    else
      esc="，还没升级，继续观察"
    fi
    message=$(printf '%s\n' "$message" | awk -v n="$count" -v esc="$esc" '
      NR == 1 { print "还是那个问题，第 " n " 次"; next }
      NR == 3 { print $0 esc; next }
      { print }
    ')
  fi
fi
printf '%s %s\n' "$now_s" "$count" >"$stamp_file" 2>/dev/null || true

logger -t longyi-alert "$message" 2>/dev/null || true
printf '%s\n' "$message" >&2

py=${ALERT_PYTHON:-python3}

# systemd units that do not load the app env (alert@, probe) can still deliver
# through the app bot; the file is root-only, so this only succeeds for root.
if [ "${ALERT_SKIP_ENV_FILE:-0}" != "1" ] && [ -z "${FEISHU_APP_ID:-}" ] && [ -r /etc/longyi-travel-agent.env ]; then
  set -a
  # shellcheck disable=SC1091
  . /etc/longyi-travel-agent.env
  set +a
fi

feishu_script=${FEISHU_ALERT_SCRIPT:-$(dirname "$0")/feishu_alert.py}
if [ -n "${FEISHU_APP_ID:-}" ] && [ -n "${FEISHU_APP_SECRET:-}" ] && [ -n "${FEISHU_ALERT_CHAT_ID:-}" ] && [ -f "$feishu_script" ]; then
  out=$("$py" "$feishu_script" "$message" 2>&1)
  rc=$?
  if [ $rc -eq 0 ]; then
    echo "alert sent via feishu: $out" >&2
    exit 0
  fi
  echo "feishu alert failed (rc=$rc): $out" >&2
fi

url=${ALERT_WEBHOOK_URL:-}
if [ -z "$url" ]; then
  echo "no Feishu app env and ALERT_WEBHOOK_URL not set; alert kept in journal only" >&2
  exit 0
fi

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
