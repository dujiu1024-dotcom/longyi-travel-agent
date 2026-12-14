#!/usr/bin/env bash
# One-command deploy: pin -> snapshot -> back up -> test -> install atomically -> restart -> smoke.
# The repo is the single source of truth; runtime data (data/, api/, cards.json) is never overwritten.
# Restarts are gated by an application-code hash: static/Caddy-only deploys restart nothing.
set -euo pipefail

# --- one deploy lock, one path ---------------------------------------------
# Two different lock filenames do not exclude each other.  A caller that still
# uses a second path would deploy concurrently and overwrite this release, so
# refuse anything except the canonical path.
CANONICAL_DEPLOY_LOCK=/var/lock/longyi-deploy.lock
DEPLOY_LOCK=${DEPLOY_LOCK:-$CANONICAL_DEPLOY_LOCK}
if [ "$DEPLOY_LOCK" != "$CANONICAL_DEPLOY_LOCK" ]; then
  echo "refusing to deploy: DEPLOY_LOCK=$DEPLOY_LOCK; the only supported path is $CANONICAL_DEPLOY_LOCK" >&2
  echo "two lock paths do not exclude each other; remove the alternate lock from the caller." >&2
  exit 1
fi
other_lock=$(env | sed 's/^[^=]*=//' \
  | grep -oE '/[^[:space:]]*deploy[^[:space:]]*\.lock' \
  | grep -vx "$CANONICAL_DEPLOY_LOCK" | head -1 || true)
if [ -n "$other_lock" ]; then
  echo "refusing to deploy: environment references another deploy lock: $other_lock" >&2
  echo "the only supported path is $CANONICAL_DEPLOY_LOCK" >&2
  exit 1
fi

# --- pin the running script -------------------------------------------------
# `git reset --hard` rewrites the working tree while bash is still reading this
# file. Re-exec from a private copy first so a deploy can never edit itself.
if [ "${DEPLOY_PINNED:-}" != "1" ]; then
  PIN="/tmp/longyi-deploy-run-$$.sh"
  cp "$0" "$PIN"
  chmod 700 "$PIN"
  DEPLOY_PINNED=1 DEPLOY_PIN_PATH="$PIN" exec bash "$PIN" "$@"
fi
trap 'if [ -n "${DEPLOY_PIN_PATH:-}" ]; then rm -f "$DEPLOY_PIN_PATH" 2>/dev/null || true; fi; rm -rf "${SNAP:-/nonexistent}" 2>/dev/null || true' EXIT

REPO_DIR=${REPO_DIR:-/srv/longyi-travel-agent-src}
BRANCH=${DEPLOY_BRANCH:-main}
STATIC_DIR=${STATIC_DIR:-/srv/longyi-travel-agent}
APP_DIR=${APP_DIR:-/srv/longyi-travel-agent-app}
BACKUP_DIR=${BACKUP_DIR:-/srv/backups}
RESTART_LOG=${RESTART_LOG:-/var/lib/longyi-deploy/restarts.log}
STATE_DIR=$(dirname "$RESTART_LOG")
# One append-only record per deploy attempt: the snapshot (and the revision it
# was taken at) and every rollback outcome.  "Rolled back" is only evidence if
# the restore steps and the post-rollback smoke result are written down.
SNAPSHOT_LOG=${SNAPSHOT_LOG:-$STATE_DIR/snapshots.log}
ROLLBACK_LOG=${ROLLBACK_LOG:-$STATE_DIR/rollbacks.log}
WEB_SERVICE=longyi-travel-agent
WORKER_SERVICE=longyi-travel-agent-worker
# Every unit this script owns.  The same list is backed up, installed and
# restored, so a rollback cannot leave a half-updated systemd unit behind.
UNITS=(
  "$WEB_SERVICE.service" "$WORKER_SERVICE.service" longyi-backup.service longyi-backup.timer
  longyi-alert@.service longyi-probe.service longyi-probe.timer
  longyi-maintenance.service longyi-maintenance.timer
  longyi-selfcheck.service longyi-selfcheck.timer
  longyi-monitor.service longyi-monitor.timer
  longyi-restore-drill.service longyi-restore-drill.timer
)
# Real-browser console smoke is part of the gate by default. Set
# SMOKE_BROWSER=0 only for a host deliberately without Node/Chromium.
SMOKE_BROWSER=${SMOKE_BROWSER:-1}

WEB_FILES=(
  index.html cards.html visits.html verify.html startups.html demand.html api.html stats.html atlas.html
  site.css site.js heartbeat.js worldmap.css worldmap.js openapi.json robots.txt llms.txt llms-full.txt ai.txt METHOD.md for-ai.md agent-card.json pricing.html ai-crawlers.html onboarding.html onboarding.md
  favicon.ico favicon-16.png favicon-32.png apple-touch-icon.png icon-192.png icon-512.png maskable-192.png maskable-512.png logo-mark.png og-image.png manifest.webmanifest
  .well-known/agent-card.json .well-known/agent.json .well-known/server.json server.json 5120e40f7bb7d33467b5018a3d6f1f7d.txt .well-known/allagents-proof.txt
  googlea8c787c5315de5a3.html baidu_verify_codeva-vAkTTaevx1.html BingSiteAuth.xml
  yandex_a12a7ff2a46bdbd.html yandex_a121a7ff2a46dbdb.html
)

log() { printf '\n== %s\n' "$*"; }
die() { echo "$*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "deploy.sh must run as root"
[ -d "$REPO_DIR/.git" ] || die "no git checkout at $REPO_DIR"
[ -d "$STATIC_DIR" ] || die "missing $STATIC_DIR"
[ -d "$APP_DIR" ] || die "missing $APP_DIR"
[ -x "$APP_DIR/.venv/bin/python" ] || die "missing venv python at $APP_DIR/.venv/bin/python"

# One deploy at a time.  Two concurrent runs would interleave the pull, the
# static sync and the restarts; the lock is held for the whole script.
mkdir -p "$(dirname "$DEPLOY_LOCK")"
exec 9>"$DEPLOY_LOCK"
flock -n 9 || die "another deploy holds $DEPLOY_LOCK; refusing to run concurrently"
LOCK_INODE=$(stat -c %i "$DEPLOY_LOCK" 2>/dev/null || echo "?")
echo "deploy lock: $DEPLOY_LOCK (inode $LOCK_INODE, pid $$)"

log "pull $BRANCH"
# The revision that is serving right now, captured before the reset.  The first
# execution resets and then re-execs, so it is handed to the re-exec through the
# environment; otherwise the rollback target would read back as the new revision.
PREV_REV=${DEPLOY_PREV_REV:-$(git -C "$REPO_DIR" rev-parse --short HEAD 2>/dev/null || echo unknown)}
echo "previous revision: $PREV_REV"
git -C "$REPO_DIR" fetch --prune origin "$BRANCH"
git -C "$REPO_DIR" checkout -q "$BRANCH"
git -C "$REPO_DIR" reset --hard -q "origin/$BRANCH"
REV=$(git -C "$REPO_DIR" rev-parse --short HEAD)
echo "revision: $REV"

# The first execution is pinned only to survive `git reset --hard`. Once the
# new revision is checked out, re-exec its deploy entrypoint under the same
# lock. Otherwise script/unit changes lag by one release because the old copy
# keeps running for the whole deployment.
if [ "${DEPLOY_REEXECUTED:-}" != "1" ] && ! cmp -s "$0" "$REPO_DIR/deploy/deploy.sh"; then
  echo "switching to deploy script from $REV"
  DEPLOY_PINNED=1 DEPLOY_REEXECUTED=1 DEPLOY_PREV_REV="$PREV_REV" exec bash "$REPO_DIR/deploy/deploy.sh" "$@"
fi

# Everything below installs from this immutable snapshot, not from the working
# tree that the next pull (or another process) could change mid-run.
SNAP=$(mktemp -d /tmp/longyi-snap-XXXXXX)
git -C "$REPO_DIR" archive "$REV" | tar -x -C "$SNAP"
[ -s "$SNAP/server.py" ] || die "snapshot is empty"

# Application/runtime code includes deployment Python helpers and unit files:
# a change to backup_export.py or a systemd resource limit must not be skipped.
# The hash is written only after a successful deploy, so failure retries it.
if command -v sha256sum >/dev/null 2>&1; then
  hash_files=(sha256sum)
else
  hash_files=(shasum -a 256)
fi
APP_HASH=$(cd "$SNAP" && find . -type f \
  \( -name '*.py' -o -name '*.service' -o -name 'worker-loop' -o -name 'requirements.txt' -o -name 'requirements.lock' \) \
  -not -path './tests/*' -exec "${hash_files[@]}" {} + | sort -k2 \
  | "${hash_files[@]}" | cut -d' ' -f1)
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

STAMP=$(date +%Y%m%d-%H%M%S)
BK="$BACKUP_DIR/$STAMP"
mkdir -p "$BK" || die "cannot create backup directory $BK"
log "snapshot $BK (revision $PREV_REV -> $REV)"
# Nothing below this point is reversible unless the snapshot exists, so every
# archive failure aborts the deploy instead of leaving a silently partial one.
tar -czf "$BK/static.tar.gz" -C "$STATIC_DIR" . \
  || die "backup failed: cannot archive $STATIC_DIR; refusing to deploy without a rollback point"
# App snapshot covers what the install steps touch: top-level code, the deploy
# helpers installed into $APP_DIR/deploy, the English mirror and the generated
# detail pages in a/ (those change when the card data is rebuilt).
app_items=()
for f in "$APP_DIR"/*.py "$APP_DIR"/requirements.txt "$APP_DIR"/requirements.lock \
         "$APP_DIR"/DEPLOY.md "$APP_DIR"/LICENSE "$APP_DIR"/SECURITY.md \
         "$APP_DIR"/pricing.html "$APP_DIR"/onboarding.html "$APP_DIR"/onboarding.md \
         "$APP_DIR"/cards.html; do
  if [ -e "$f" ]; then app_items+=("$(basename "$f")"); fi
done
for d in a en deploy; do
  if [ -d "$APP_DIR/$d" ]; then app_items+=("$d"); fi
done
[ "${#app_items[@]}" -gt 0 ] || die "backup failed: nothing to archive under $APP_DIR"
tar -czf "$BK/app-code.tar.gz" -C "$APP_DIR" "${app_items[@]}" \
  || die "backup failed: cannot archive app code under $APP_DIR; refusing to deploy"
# Caddyfile and systemd units are installed by this script, so they must be part
# of the same snapshot; otherwise a rollback leaves a new proxy/unit config
# running with old code.
[ -f /etc/caddy/Caddyfile ] || die "backup failed: /etc/caddy/Caddyfile missing; rollback could not restore it"
cp -a /etc/caddy/Caddyfile "$BK/Caddyfile" || die "backup failed: cannot copy /etc/caddy/Caddyfile"
install -d -m 700 "$BK/system" || die "backup failed: cannot create $BK/system"
printf '%s\n' "${UNITS[@]}" > "$BK/units.list" || die "backup failed: cannot write $BK/units.list"
for u in "${UNITS[@]}"; do
  if [ -f "/etc/systemd/system/$u" ]; then
    cp -a "/etc/systemd/system/$u" "$BK/system/$u" || die "backup failed: systemd unit $u"
  fi
done
for unit in "$WEB_SERVICE" "$WORKER_SERVICE"; do
  conf="/etc/systemd/system/$unit.service.d/signing-key.conf"
  if [ -f "$conf" ]; then
    install -d -m 700 "$BK/system/$unit.service.d" || die "backup failed: $unit.service.d"
    cp -a "$conf" "$BK/system/$unit.service.d/signing-key.conf" || die "backup failed: $conf"
  fi
done
for pair in "longyi-selfcheck.sudoers:/etc/sudoers.d/longyi-selfcheck" \
            "longyi-logrotate:/etc/logrotate.d/longyi"; do
  name=${pair%%:*}; src=${pair#*:}
  if [ -f "$src" ]; then
    cp -a "$src" "$BK/system/$name" || die "backup failed: $src"
  fi
done
echo "backup: $BK"
# Each release snapshot contains the whole static tree (~20MB); keep only the
# newest few so /srv does not fill up over months of deploys.
BACKUP_KEEP=${BACKUP_KEEP:-5}
if [ -d "$BACKUP_DIR" ]; then
  ls -1dt "$BACKUP_DIR"/*/ 2>/dev/null | tail -n +$((BACKUP_KEEP + 1)) | xargs -r rm -rf
fi

log "unit tests (deploy gate)"
if ! ( cd "$SNAP" && PYTHONDONTWRITEBYTECODE=1 VERIFICATION_KEY_PATH="$(mktemp -d)/test_key.pem" \
        PUBLIC_BASE_URL="https://agent.test" "$APP_DIR/.venv/bin/python" -m unittest discover -s tests -v ); then
  die "unit tests failed; nothing was installed"
fi

# Online SQLite snapshot, taken with the services still running and before any
# install step.  sqlite3's backup API gives a consistent copy without stopping
# the web process; the file is never restored automatically (it is the forensic
# rollback point for data, not a reason to overwrite newer rows).
log "database snapshot"
snapshot_sqlite() {
  local name=$1 src="$APP_DIR/data/$1" dst="$BK/$1"
  if [ ! -f "$src" ]; then
    echo "snapshot: $src does not exist; skipped" >&2
    return 0
  fi
  if "$APP_DIR/.venv/bin/python" - "$src" "$dst" <<'PY'
import sqlite3, sys

src, dst = sys.argv[1], sys.argv[2]
source = sqlite3.connect("file:%s?mode=ro" % src, uri=True, timeout=30)
target = sqlite3.connect(dst)
try:
    with target:
        source.backup(target)
finally:
    target.close()
    source.close()
PY
  then
    echo "snapshot: $BK/$name"
  else
    die "database snapshot failed: $name; refusing to deploy without a rollback point"
  fi
}
snapshot_sqlite agent.db
snapshot_sqlite payments.db
{
  printf 'revision=%s\n' "$REV"
  printf 'previous_revision=%s\n' "$PREV_REV"
  printf 'app_code_sha256=%s\n' "$APP_HASH"
  printf 'taken_at=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
} > "$BK/manifest.txt" || die "backup failed: cannot write $BK/manifest.txt"
mkdir -p "$STATE_DIR" || die "cannot create $STATE_DIR"
printf '%s\tsnapshot\trevision=%s\tprevious=%s\tbackup=%s\n' \
  "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$REV" "$PREV_REV" "$BK" >> "$SNAPSHOT_LOG" \
  || die "cannot append to $SNAPSHOT_LOG; a snapshot without a record is not evidence"
echo "snapshot recorded: $SNAPSHOT_LOG ($REV, previous $PREV_REV)"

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

log "static card index"
# An empty index removes the only crawlable in-page links to thousands of card
# details. Fail the release instead of silently shipping an empty marker block.
APP_DIR="$APP_DIR" STATIC_DIR="$STATIC_DIR" "$APP_DIR/.venv/bin/python" "$SNAP/deploy/build_cards_index.py" \
  || die "build_cards_index.py failed; refusing to ship an empty crawlable directory"
"$APP_DIR/.venv/bin/python" - "$STATIC_DIR/cards.html" <<'PY' || die "static card index validation failed"
import re, sys
page = open(sys.argv[1], encoding="utf-8").read()
m = re.search(r"<!--STATIC_CARDS_START-->(.*?)<!--STATIC_CARDS_END-->", page, re.S)
n = len(re.findall(r'<a href="a/[A-Za-z0-9._-]+\.html">', m.group(1))) if m else 0
if n < 100:
    raise SystemExit("only %d crawlable card links" % n)
print("static card links:", n)
PY
chmod 444 "$STATIC_DIR/cards.html"

log "english mirror (home + directory)"
# The smoke gate reads /en/ right after this; if the mirror build fails silently
# (e.g. it cannot read a source page) smoke sees a stale or missing /en/ and rolls
# back a good release. Fail the deploy here instead of masking it with `|| true`.
STATIC_DIR="$STATIC_DIR" "$APP_DIR/.venv/bin/python" "$SNAP/deploy/build_en_mirror.py" \
  || die "build_en_mirror.py failed; not installing (a missing/stale /en/ mirror would fail smoke later)"
install -d -m 775 -o longyi -g longyi "$APP_DIR/en"
install -m 664 -o longyi -g longyi "$STATIC_DIR/cards.html" "$APP_DIR/cards.html"
install -m 664 -o longyi -g longyi "$STATIC_DIR/en/cards.html" "$APP_DIR/en/cards.html"

log "sync app code"
# Worker runs as longyi-roamer, not root; APP_DIR root + a/ need to be owned
# by longyi so fsutil.atomic_write (tempfile.mkstemp) can create sibling .tmp-*
# files during sitegen.  These two lines are the root cause of the 2026-12-10
# 1.5h outage where sitegen failed with PermissionError on /srv/.../.tmp-xxx.
install -d -m 775 -o longyi -g longyi "$APP_DIR"
install -d -m 775 -o longyi -g longyi "$APP_DIR/a"
for f in "$SNAP"/*.py "$SNAP/requirements.txt" "$SNAP/requirements.lock" "$SNAP/DEPLOY.md" "$SNAP/LICENSE" "$SNAP/SECURITY.md" "$SNAP/pricing.html" "$SNAP/onboarding.html" "$SNAP/onboarding.md"; do
  put "$f" "$APP_DIR/$(basename "$f")" 444
done
rm -rf "$APP_DIR/__pycache__"
# The self-check module renders its health page from this template and reuses
# the browser smoke script; both live next to the app at runtime.
# Directory must be writable during put loop; files are still 555 after install.
# install -d -m 555 here used to silently block new files (worker-loop,
# monitor.sh) from ever being copied in — the root cause of the 2026-12-10
# exit-127 crash loop where systemd ExecStart pointed to a file that never
# reached APP_DIR/deploy.
install -d -m 755 -o root -g root "$APP_DIR/deploy"
for f in selfcheck_page.html browser_smoke.js alert.sh feishu_alert.py worker-loop; do
  put "$SNAP/deploy/$f" "$APP_DIR/deploy/$f" 555
done
rm -f "$APP_DIR/alert.py" "$APP_DIR/watchdog.py"   # retired in favour of deploy/alert.sh + probe.sh

log "install units"
# Root creates the cooldown dir; group longyi (web + worker) must be able to
# write stamps, and setgid keeps new stamps in the same group.
install -d -m 2775 -o root -g longyi /var/lib/longyi-alert
# Narrow permission for the one self-heal action that needs root.
if [ -f "$SNAP/deploy/longyi-selfcheck.sudoers" ]; then
  install -m 440 -o root -g root "$SNAP/deploy/longyi-selfcheck.sudoers" /etc/sudoers.d/longyi-selfcheck
  visudo -cf /etc/sudoers.d/longyi-selfcheck >/dev/null || {
    rm -f /etc/sudoers.d/longyi-selfcheck
    die "invalid selfcheck sudoers drop-in"
  }
fi
for u in "${UNITS[@]}"; do
  install -m 644 -o root -g root "$SNAP/deploy/$u" "/etc/systemd/system/$u" \
    || die "cannot install systemd unit $u"
done
# Encrypted signing-key credentials are a drop-in, not baked into the base
# units: a host without /etc/longyi keys keeps starting on the legacy key, and
# a rollback still starts. Install it only when both 0600 source files exist.
for unit in "$WEB_SERVICE" "$WORKER_SERVICE"; do
  dropin="/etc/systemd/system/$unit.service.d"
  if [ -f /etc/longyi/verification_key.pem.enc ] && [ -f /etc/longyi/verification-key.pass ]; then
    install -d -m 755 -o root -g root "$dropin"
    put "$SNAP/deploy/signing-key.conf" "$dropin/signing-key.conf" 644
  else
    rm -f "$dropin/signing-key.conf"
  fi
done
# The previous watchdog timer is superseded by the probe; remove it so only one runs.
for old in longyi-watchdog.timer longyi-watchdog.service; do
  systemctl disable --now "$old" >/dev/null 2>&1 || true
  rm -f "/etc/systemd/system/$old"
done
if [ -f "$SNAP/deploy/longyi-logrotate" ]; then
  put "$SNAP/deploy/longyi-logrotate" /etc/logrotate.d/longyi 644
fi
if [ -f "$SNAP/deploy/longyi-journald.conf" ]; then
  install -d -m 755 /etc/systemd/journald.conf.d
  put "$SNAP/deploy/longyi-journald.conf" /etc/systemd/journald.conf.d/longyi-size.conf 644
  systemctl restart systemd-journald
fi
systemctl daemon-reload
systemctl enable "$WEB_SERVICE" "$WORKER_SERVICE" >/dev/null 2>&1 || true
systemctl enable --now longyi-backup.timer >/dev/null 2>&1 || true
systemctl enable --now longyi-probe.timer >/dev/null 2>&1 || true
systemctl enable --now longyi-maintenance.timer >/dev/null 2>&1 || true
systemctl enable --now longyi-selfcheck.timer >/dev/null 2>&1 || true
systemctl enable --now longyi-monitor.timer >/dev/null 2>&1 || true
systemctl enable --now longyi-restore-drill.timer >/dev/null 2>&1 || true

log "install caddy config"
put "$SNAP/deploy/Caddyfile" /etc/caddy/Caddyfile 644
if ! caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/tmp/caddy-validate.log 2>&1; then
  cat /tmp/caddy-validate.log >&2
  cp -a "$BK/Caddyfile" /etc/caddy/Caddyfile
  die "caddy validation failed; config restored"
fi

REQ_FILE="$APP_DIR/requirements.lock"
[ -f "$REQ_FILE" ] || REQ_FILE="$APP_DIR/requirements.txt"
REQ_SHA=$(sha256sum "$REQ_FILE" | cut -d' ' -f1)
if [ "$(cat "$APP_DIR/.requirements.sha" 2>/dev/null || true)" != "$REQ_SHA" ]; then
  log "install python requirements"
  sudo -u longyi "$APP_DIR/.venv/bin/pip" install -q -r "$REQ_FILE"
  printf '%s\n' "$REQ_SHA" > "$APP_DIR/.requirements.sha"
  chown longyi:longyi "$APP_DIR/.requirements.sha"
fi

log "syntax check"
for f in "$APP_DIR"/*.py; do
  "$APP_DIR/.venv/bin/python" -c 'import sys; compile(open(sys.argv[1]).read(), sys.argv[1], "exec")' "$f"
done

log "detail pages + full JSON exports"
# The worker already regenerates these after card changes. A docs/payment-only
# deploy must not spend minutes rewriting 6000 detail pages. Hash the actual
# card data plus generators/templates that affect their output.
static_input_hash() {
  (cd "$APP_DIR" && find . -maxdepth 1 -type f \
    \( -name 'cards.json' -o -name 'exchange.py' -o -name 'sitegen.py' \) \
    -exec sha256sum {} + | sort -k2 | sha256sum | cut -d' ' -f1)
}
STATIC_INPUT_HASH=$(static_input_hash)
STATIC_HASH_FILE="$APP_DIR/.static-input.sha"
if [ "${FORCE_STATIC_BUILD:-0}" = 1 ] || [ "$(cat "$STATIC_HASH_FILE" 2>/dev/null || true)" != "$STATIC_INPUT_HASH" ] \
   || [ ! -s "$APP_DIR/api/cards-lite.json" ]; then
  if ( cd "$APP_DIR" && sudo -u longyi-roamer "$APP_DIR/.venv/bin/python" -c \
          'import json, exchange; exchange.build_static(json.load(open("cards.json", encoding="utf-8")))' ); then
    printf '%s\n' "$(static_input_hash)" > "$STATIC_HASH_FILE"
    chown longyi:longyi "$STATIC_HASH_FILE"
  else
    echo "warning: static build failed; the worker will retry on its next lap" >&2
  fi
else
  echo "card inputs unchanged; skipped full detail-page rebuild"
fi

# Worker (longyi-roamer, group longyi) also signs probe records; keep the key
# group-readable only, never world-readable.
chmod 640 "$APP_DIR/data/verification_key.pem" 2>/dev/null || true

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
run_smoke() {
  SMOKE_BASE=${SMOKE_BASE:-https://longyiagent.online} SMOKE_BROWSER="$SMOKE_BROWSER" \
    APP_DIR="$APP_DIR" REPO_DIR="$REPO_DIR" bash "$SNAP/deploy/smoke.sh"
}

# Rollback is part of the gate, not a best-effort afterthought: every restore
# step reports its own failure, every outcome is appended to $ROLLBACK_LOG, and
# the previous release has to pass smoke again before the release is declared
# rolled back.  Nothing here is allowed to fail silently.
ROLLBACK_ERRORS=0
POST_ROLLBACK_SMOKE=0
rollback_record() {  # rollback_record <ok|fail> <message>
  if ! printf '%s\trollback-%s\t%s\tfrom=%s\tto=%s\n' \
       "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" "$2" "$REV" "$PREV_REV" >> "$ROLLBACK_LOG" 2>/dev/null; then
    echo "ROLLBACK ERROR: cannot append the rollback record to $ROLLBACK_LOG" >&2
  fi
}
rollback_note() {
  ROLLBACK_ERRORS=$((ROLLBACK_ERRORS + 1))
  echo "ROLLBACK ERROR: $*" >&2
  rollback_record fail "$*"
}
rollback_ok() { rollback_record ok "$*"; }

restore_archive() {  # restore_archive <archive> <dir> <label>
  local archive=$1 dir=$2 label=$3
  if [ ! -s "$archive" ]; then
    rollback_note "$label: snapshot $archive is missing"
    return 0
  fi
  if tar -xzf "$archive" -C "$dir" --overwrite; then
    rollback_ok "$label restored from $archive"
  else
    rollback_note "$label: tar failed for $archive (restore is partial)"
  fi
}

rollback() {
  local unit rel dest name src pair
  rollback_record start "backup=$BK"
  # The snapshot was taken before install, so it holds the last serving release.
  log "rollback: static tree"
  restore_archive "$BK/static.tar.gz" "$STATIC_DIR" "static tree"
  find "$STATIC_DIR" -type d -exec chmod 555 {} + || rollback_note "static tree: chmod directories failed"
  find "$STATIC_DIR" -type f ! -name '*.deploy.*' -exec chmod 444 {} + || rollback_note "static tree: chmod files failed"
  find "$STATIC_DIR" -type f ! -name '*.deploy.*' -exec chown root:root {} + || rollback_note "static tree: chown failed"

  log "rollback: app code, deploy helpers, a/ and en/"
  restore_archive "$BK/app-code.tar.gz" "$APP_DIR" "app code"
  chmod 444 "$APP_DIR"/*.py "$APP_DIR"/requirements.txt "$APP_DIR"/requirements.lock \
    "$APP_DIR"/DEPLOY.md "$APP_DIR"/LICENSE "$APP_DIR"/SECURITY.md \
    "$APP_DIR"/pricing.html "$APP_DIR"/onboarding.html "$APP_DIR"/onboarding.md \
    || rollback_note "app code: chmod failed"
  rm -rf "$APP_DIR/__pycache__" || rollback_note "app code: cannot remove __pycache__"

  log "rollback: Caddyfile"
  if [ -s "$BK/Caddyfile" ]; then
    if cp -a "$BK/Caddyfile" /etc/caddy/Caddyfile; then
      if caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/tmp/caddy-validate-rollback.log 2>&1; then
        rollback_ok "Caddyfile restored and validates"
      else
        cat /tmp/caddy-validate-rollback.log >&2
        rollback_note "restored Caddyfile fails caddy validate"
      fi
    else
      rollback_note "cannot restore /etc/caddy/Caddyfile from $BK/Caddyfile"
    fi
  else
    rollback_note "Caddyfile: snapshot $BK/Caddyfile is missing"
  fi

  log "rollback: systemd units"
  if [ -s "$BK/units.list" ]; then
    while IFS= read -r unit; do
      [ -n "$unit" ] || continue
      if [ -f "$BK/system/$unit" ]; then
        install -m 644 -o root -g root "$BK/system/$unit" "/etc/systemd/system/$unit" \
          || rollback_note "unit $unit: cannot restore"
      elif [ -e "/etc/systemd/system/$unit" ]; then
        # The unit did not exist before this release, so rollback removes it.
        if ! systemctl disable --now "$unit" >/dev/null 2>&1; then
          echo "rollback: $unit was not enabled/active; removing its file" >&2
        fi
        rm -f "/etc/systemd/system/$unit" || rollback_note "unit $unit: cannot remove"
      fi
    done < "$BK/units.list"
  else
    rollback_note "systemd units: $BK/units.list is missing"
  fi
  for unit in "$WEB_SERVICE" "$WORKER_SERVICE"; do
    rel="$unit.service.d/signing-key.conf"
    dest="/etc/systemd/system/$rel"
    if [ -f "$BK/system/$rel" ]; then
      install -D -m 644 -o root -g root "$BK/system/$rel" "$dest" \
        || rollback_note "drop-in $rel: cannot restore"
    elif [ -e "$dest" ]; then
      rm -f "$dest" || rollback_note "drop-in $rel: cannot remove"
    fi
  done
  for pair in "longyi-selfcheck.sudoers:/etc/sudoers.d/longyi-selfcheck" \
              "longyi-logrotate:/etc/logrotate.d/longyi"; do
    name=${pair%%:*}; dest=${pair#*:}
    if [ -f "$BK/system/$name" ]; then
      cp -a "$BK/system/$name" "$dest" || rollback_note "config $dest: cannot restore"
    elif [ -e "$dest" ]; then
      rm -f "$dest" || rollback_note "config $dest: cannot remove"
    fi
  done
  if [ -f /etc/sudoers.d/longyi-selfcheck ]; then
    visudo -cf /etc/sudoers.d/longyi-selfcheck >/dev/null || rollback_note "restored sudoers drop-in is invalid"
  fi
  systemctl daemon-reload || rollback_note "systemctl daemon-reload failed"

  log "rollback: services on the restored code"
  systemctl restart "$WEB_SERVICE" || rollback_note "restart $WEB_SERVICE failed"
  if systemctl is-active --quiet "$WORKER_SERVICE"; then
    systemctl try-restart "$WORKER_SERVICE" >/dev/null 2>&1 || rollback_note "try-restart $WORKER_SERVICE failed"
  fi
  systemctl reload caddy || rollback_note "caddy reload failed"

  log "post-rollback smoke (must prove $PREV_REV still serves)"
  if run_smoke; then
    POST_ROLLBACK_SMOKE=1
    rollback_ok "post-rollback smoke passed"
  else
    rollback_note "post-rollback smoke failed"
  fi

  if [ "$ROLLBACK_ERRORS" -eq 0 ] && [ "$POST_ROLLBACK_SMOKE" -eq 1 ]; then
    die "smoke failed; rolled back to $PREV_REV and the post-rollback smoke passed (revision $REV was not activated). Evidence: $ROLLBACK_LOG"
  fi
  die "smoke failed; ROLLBACK INCOMPLETE: ${ROLLBACK_ERRORS} restore error(s), post-rollback smoke ok=$POST_ROLLBACK_SMOKE; manual action required. Evidence: $ROLLBACK_LOG"
}

if ! run_smoke; then
  log "smoke failed; rolling back $REV -> $PREV_REV"
  rollback
fi

printf '%s\n' "$APP_HASH" > "$APP_HASH_FILE"
chmod 644 "$APP_HASH_FILE"
chown root:root "$APP_HASH_FILE"

log "indexnow"
# Do not re-submit the whole 15k-URL sitemap on every deploy. The worker already
# enqueues material card/page changes; announce only stable entry points here.
"$APP_DIR/.venv/bin/python" "$SNAP/deploy/indexnow.py" \
  --url https://longyiagent.online/ \
  --url https://longyiagent.online/cards.html \
  --url https://longyiagent.online/verify.html \
  --url https://longyiagent.online/for-ai.md \
  --url https://longyiagent.online/llms.txt \
  --url https://longyiagent.online/sitemap_index.xml || true

echo "deployed $REV at $(date -Is)"
