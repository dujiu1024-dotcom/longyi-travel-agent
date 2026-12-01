#!/usr/bin/env bash
# One-command deploy: pin -> snapshot -> back up -> test -> install atomically -> restart.
# The repo is the single source of truth; runtime data (data/, api/, cards.json) is never overwritten.
set -euo pipefail

# --- pin the running script -------------------------------------------------
# `git reset --hard` rewrites the working tree while bash is still reading this
# file. Re-exec from a private copy first so a deploy can never edit itself.
if [ "${DEPLOY_PINNED:-}" != "1" ]; then
  PIN="/tmp/longyi-deploy-run-$$.sh"
  cp "$0" "$PIN"
  chmod 700 "$PIN"
  DEPLOY_PINNED=1 exec bash "$PIN" "$@"
fi
trap 'rm -f "$0" 2>/dev/null || true; rm -rf "${SNAP:-/nonexistent}" 2>/dev/null || true' EXIT

REPO_DIR=${REPO_DIR:-/srv/longyi-travel-agent-src}
BRANCH=${DEPLOY_BRANCH:-main}
STATIC_DIR=${STATIC_DIR:-/srv/longyi-travel-agent}
APP_DIR=${APP_DIR:-/srv/longyi-travel-agent-app}
BACKUP_DIR=${BACKUP_DIR:-/srv/backups}
WEB_SERVICE=longyi-travel-agent
WORKER_SERVICE=longyi-travel-agent-worker

WEB_FILES=(
  index.html cards.html visits.html verify.html startups.html demand.html api.html stats.html
  site.css site.js worldmap.css worldmap.js openapi.json robots.txt llms.txt METHOD.md for-ai.md agent-card.json
  .well-known/agent-card.json
)

log() { printf '\n== %s\n' "$*"; }

[ "$(id -u)" = 0 ] || { echo "deploy.sh must run as root" >&2; exit 1; }
[ -d "$REPO_DIR/.git" ] || { echo "no git checkout at $REPO_DIR" >&2; exit 1; }
[ -d "$STATIC_DIR" ] || { echo "missing $STATIC_DIR" >&2; exit 1; }
[ -d "$APP_DIR" ] || { echo "missing $APP_DIR" >&2; exit 1; }

log "pull $BRANCH"
git -C "$REPO_DIR" fetch --prune origin "$BRANCH"
git -C "$REPO_DIR" checkout -q "$BRANCH"
git -C "$REPO_DIR" reset --hard -q "origin/$BRANCH"
REV=$(git -C "$REPO_DIR" rev-parse --short HEAD)
echo "revision: $REV"

# Everything below installs from this immutable snapshot, not from the working
# tree that the next pull (or another process) could change mid-run.
SNAP=$(mktemp -d /tmp/longyi-snap-XXXXXX)
git -C "$REPO_DIR" archive "$REV" | tar -x -C "$SNAP"
[ -s "$SNAP/server.py" ] || { echo "snapshot is empty" >&2; exit 1; }

STAMP=$(date +%Y%m%d-%H%M%S)
BK="$BACKUP_DIR/$STAMP"
mkdir -p "$BK"
tar -czf "$BK/static.tar.gz" -C "$STATIC_DIR" .
( cd "$APP_DIR" && tar -czf "$BK/app-code.tar.gz" ./*.py requirements.txt DEPLOY.md )
echo "backup: $BK"

log "unit tests (gate)"
if ! ( cd "$SNAP" && VERIFICATION_KEY_PATH="$(mktemp -d)/test_key.pem" PUBLIC_BASE_URL="https://agent.test" \
        "$APP_DIR/.venv/bin/python" -m unittest discover -s tests -v ); then
  echo "tests failed; nothing was installed" >&2
  exit 1
fi

OLD_CODE=$(cat "$APP_DIR/.code.sha" 2>/dev/null || echo none)
NEW_CODE=$(cd "$SNAP" && sha256sum ./*.py | sha256sum | cut -d' ' -f1)

put() {  # put <src> <dst> <mode> -- atomic replace, readers never see a partial file
  local tmp="$2.deploy.$$"
  install -m "$3" -o root -g root "$1" "$tmp"
  mv -f "$tmp" "$2"
}

log "sync static"
for f in "${WEB_FILES[@]}"; do
  put "$SNAP/$f" "$STATIC_DIR/$f" 444
done
install -d -m 555 -o root -g root "$STATIC_DIR/fonts"
rsync -a "$SNAP/fonts/" "$STATIC_DIR/fonts/"
find "$STATIC_DIR" -type d -exec chmod 555 {} +
find "$STATIC_DIR" -type f ! -name '*.deploy.*' -exec chmod 444 {} +
find "$STATIC_DIR" -type f ! -name '*.deploy.*' -exec chown root:root {} +

log "sync app code"
for f in "$SNAP"/*.py "$SNAP/requirements.txt" "$SNAP/DEPLOY.md"; do
  put "$f" "$APP_DIR/$(basename "$f")" 444
done
rm -rf "$APP_DIR/__pycache__"

log "install units"
for u in "$WEB_SERVICE.service" "$WORKER_SERVICE.service" longyi-backup.service longyi-backup.timer \
         longyi-watchdog.service longyi-watchdog.timer longyi-alert@.service; do
  install -m 644 -o root -g root "$SNAP/deploy/$u" "/etc/systemd/system/$u"
done
systemctl daemon-reload
systemctl enable "$WEB_SERVICE" "$WORKER_SERVICE" >/dev/null 2>&1 || true
systemctl enable --now longyi-backup.timer >/dev/null 2>&1 || true
systemctl enable --now longyi-watchdog.timer >/dev/null 2>&1 || true

log "install caddy config"
cp -a /etc/caddy/Caddyfile "$BK/Caddyfile"
put "$SNAP/deploy/Caddyfile" /etc/caddy/Caddyfile 644
if ! caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/tmp/caddy-validate.log 2>&1; then
  cat /tmp/caddy-validate.log >&2
  cp -a "$BK/Caddyfile" /etc/caddy/Caddyfile
  echo "caddy validation failed; config restored" >&2
  exit 1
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

log "restart services"
systemctl restart "$WEB_SERVICE"
systemctl reload caddy
# The worker is only restarted when application code changed. A static/Caddy
# deploy must not kill the lap it is currently running.
if [ "$OLD_CODE" != "$NEW_CODE" ]; then
  systemctl try-restart "$WORKER_SERVICE" >/dev/null 2>&1 || true
  printf '%s\n' "$NEW_CODE" > "$APP_DIR/.code.sha"
  echo "worker restarted (app code changed)"
else
  echo "worker left running (no app code change)"
fi

log "health check"
ok=0
for _ in $(seq 1 15); do
  if curl -fsS --max-time 3 http://127.0.0.1:8000/healthz; then ok=1; echo; break; fi
  sleep 1
done
if [ "$ok" != 1 ]; then
  journalctl -u "$WEB_SERVICE" -n 40 --no-pager
  echo "health check failed" >&2
  exit 1
fi

echo "deployed $REV at $(date -Is)"
