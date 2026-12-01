#!/usr/bin/env bash
# One-command deploy: pull -> unit tests -> backup -> sync static -> sync app code -> smoke.
# Repo is the single source of truth; runtime data (data/, api/, cards.json) is never overwritten.
#
# Restarts are gated by an application-code hash: a static-only or Caddy-only deploy
# never restarts the web app or the roamer worker.
set -euo pipefail

# ---------------------------------------------------------------------------
# Run from an immutable copy. `git reset --hard` below replaces files under
# $REPO_DIR, including this script; bash reads scripts incrementally, so an
# in-place replacement can make later steps disappear without an error.
# ---------------------------------------------------------------------------
if [ "${DEPLOY_FIXED_COPY:-0}" != "1" ]; then
  fixed_dir=$(mktemp -d "${TMPDIR:-/tmp}/longyi-deploy.XXXXXX")
  install -m 700 "$0" "$fixed_dir/deploy.sh"
  export DEPLOY_FIXED_COPY=1
  export DEPLOY_FIXED_DIR="$fixed_dir"
  exec "$fixed_dir/deploy.sh" "$@"
fi
trap 'rm -rf "${DEPLOY_FIXED_DIR:-}"' EXIT

REPO_DIR=${REPO_DIR:-/srv/longyi-travel-agent-src}
BRANCH=${DEPLOY_BRANCH:-main}
STATIC_DIR=${STATIC_DIR:-/srv/longyi-travel-agent}
APP_DIR=${APP_DIR:-/srv/longyi-travel-agent-app}
BACKUP_DIR=${BACKUP_DIR:-/srv/backups}
RESTART_LOG=${RESTART_LOG:-/var/lib/longyi-deploy/restarts.log}
WEB_SERVICE=longyi-travel-agent
WORKER_SERVICE=longyi-travel-agent-worker

WEB_FILES=(
  index.html cards.html visits.html verify.html startups.html demand.html api.html stats.html
  site.css site.js worldmap.css worldmap.js openapi.json robots.txt llms.txt METHOD.md for-ai.md agent-card.json
  .well-known/agent-card.json
)

log() { printf '\n== %s\n' "$*"; }
die() { echo "$*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "deploy.sh must run as root"
[ -d "$REPO_DIR/.git" ] || die "no git checkout at $REPO_DIR"
[ -d "$STATIC_DIR" ] || die "missing $STATIC_DIR"
[ -d "$APP_DIR" ] || die "missing $APP_DIR"
[ -x "$APP_DIR/.venv/bin/python" ] || die "missing venv python at $APP_DIR/.venv/bin/python"

log "pull $BRANCH"
git -C "$REPO_DIR" fetch --prune origin "$BRANCH"
git -C "$REPO_DIR" checkout -q "$BRANCH"
git -C "$REPO_DIR" reset --hard -q "origin/$BRANCH"
REV=$(git -C "$REPO_DIR" rev-parse --short HEAD)
echo "revision: $REV"

# Application code = top-level python modules + pinned requirements. The hash is
# written only after a successful deploy, so a failed deploy retries the restart.
mapfile -t APP_CODE_FILES < <(cd "$REPO_DIR" && printf '%s\n' *.py requirements.txt | LC_ALL=C sort)
APP_HASH=$(cd "$REPO_DIR" && sha256sum "${APP_CODE_FILES[@]}" | sha256sum | awk '{print $1}')
APP_HASH_FILE="$APP_DIR/.app-code.sha"
PREV_HASH=$(cat "$APP_HASH_FILE" 2>/dev/null || true)
APP_CHANGED=0
[ "$PREV_HASH" = "$APP_HASH" ] || APP_CHANGED=1
echo "app code: $APP_HASH (changed=$APP_CHANGED)"

record_restart() {
  mkdir -p "$(dirname "$RESTART_LOG")"
  printf '%s\t%s\t%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" "$REV" >>"$RESTART_LOG"
  chmod 644 "$RESTART_LOG" 2>/dev/null || true
}

log "unit tests (deploy gate)"
if ! ( cd "$REPO_DIR" && PYTHONDONTWRITEBYTECODE=1 "$APP_DIR/.venv/bin/python" -m unittest discover -s tests -v ); then
  die "unit tests failed; deploy aborted"
fi

STAMP=$(date +%Y%m%d-%H%M%S)
BK="$BACKUP_DIR/$STAMP"
mkdir -p "$BK"
tar -czf "$BK/static.tar.gz" -C "$STATIC_DIR" .
( cd "$APP_DIR" && tar -czf "$BK/app-code.tar.gz" ./*.py requirements.txt DEPLOY.md )
echo "backup: $BK"

log "sync static"
for f in "${WEB_FILES[@]}"; do
  install -m 444 -o root -g root "$REPO_DIR/$f" "$STATIC_DIR/$f"
done
install -d -m 555 -o root -g root "$STATIC_DIR/fonts"
rsync -a "$REPO_DIR/fonts/" "$STATIC_DIR/fonts/"
find "$STATIC_DIR" -type d -exec chmod 555 {} +
find "$STATIC_DIR" -type f -exec chmod 444 {} +
find "$STATIC_DIR" -type f -exec chown root:root {} +

log "sync app code"
for f in "$REPO_DIR"/*.py "$REPO_DIR/requirements.txt" "$REPO_DIR/DEPLOY.md"; do
  install -m 444 -o root -g root "$f" "$APP_DIR/"
done
rm -rf "$APP_DIR/__pycache__"

install -m 644 -o root -g root "$REPO_DIR/deploy/$WEB_SERVICE.service" "/etc/systemd/system/$WEB_SERVICE.service"
install -m 644 -o root -g root "$REPO_DIR/deploy/$WORKER_SERVICE.service" "/etc/systemd/system/$WORKER_SERVICE.service"
install -m 644 -o root -g root "$REPO_DIR/deploy/longyi-backup.service" "/etc/systemd/system/longyi-backup.service"
install -m 644 -o root -g root "$REPO_DIR/deploy/longyi-backup.timer" "/etc/systemd/system/longyi-backup.timer"
install -m 644 -o root -g root "$REPO_DIR/deploy/longyi-alert@.service" "/etc/systemd/system/longyi-alert@.service"
install -m 644 -o root -g root "$REPO_DIR/deploy/longyi-probe.service" "/etc/systemd/system/longyi-probe.service"
install -m 644 -o root -g root "$REPO_DIR/deploy/longyi-probe.timer" "/etc/systemd/system/longyi-probe.timer"
systemctl daemon-reload
systemctl enable "$WEB_SERVICE" "$WORKER_SERVICE" >/dev/null 2>&1 || true
systemctl enable --now longyi-backup.timer >/dev/null 2>&1 || true
systemctl enable --now longyi-probe.timer >/dev/null 2>&1 || true

log "install caddy config"
cp -a /etc/caddy/Caddyfile "$BK/Caddyfile"
install -m 644 -o root -g root "$REPO_DIR/deploy/Caddyfile" /etc/caddy/Caddyfile
if ! caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/tmp/caddy-validate.log 2>&1; then
  cat /tmp/caddy-validate.log >&2
  cp -a "$BK/Caddyfile" /etc/caddy/Caddyfile
  die "caddy validation failed; config restored"
fi

REQ_SHA=$(sha256sum "$APP_DIR/requirements.txt" | cut -d' ' -f1)
if [ "$(cat "$APP_DIR/.requirements.sha" 2>/dev/null || true)" != "$REQ_SHA" ]; then
  log "install python requirements"
  sudo -u longyi "$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"
  printf '%s\n' "$REQ_SHA" > "$APP_DIR/.requirements.sha"
  chown longyi:longyi "$APP_DIR/.requirements.sha"
fi

log "syntax check"
for f in "$APP_DIR"/*.py; do
  "$APP_DIR/.venv/bin/python" -c 'import sys; compile(open(sys.argv[1]).read(), sys.argv[1], "exec")' "$f"
done

if [ "$APP_CHANGED" = 1 ]; then
  log "restart services (application code changed)"
  systemctl restart "$WEB_SERVICE"
  record_restart "$WEB_SERVICE"
  if systemctl is-active --quiet "$WORKER_SERVICE"; then
    if systemctl try-restart "$WORKER_SERVICE" >/dev/null 2>&1; then
      record_restart "$WORKER_SERVICE"
    else
      echo "warning: try-restart $WORKER_SERVICE failed; deploy continues" >&2
    fi
  fi
else
  log "application code unchanged; web/worker not restarted"
fi
systemctl reload caddy

log "post-deploy smoke tests"
APP_DIR="$APP_DIR" REPO_DIR="$REPO_DIR" bash "$REPO_DIR/deploy/smoke.sh"

printf '%s\n' "$APP_HASH" > "$APP_HASH_FILE"
chmod 644 "$APP_HASH_FILE"
chown root:root "$APP_HASH_FILE"

echo "deployed $REV at $(date -Is)"
