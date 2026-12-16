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
WEB_SERVICE=longyi-travel-agent
WORKER_SERVICE=longyi-travel-agent-worker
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

# Capture the running checkout before reset --hard. Reading it afterwards made
# every BK/REV say "unknown", so rollback.sh could not restore REPO_DIR's deploy
# helpers used by backup/probe/monitor/alert units.
PREV_REV=${DEPLOY_PREV_REV:-$(git -C "$REPO_DIR" rev-parse HEAD 2>/dev/null || echo unknown)}
export DEPLOY_PREV_REV="$PREV_REV"

log "pull $BRANCH"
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
  DEPLOY_PINNED=1 DEPLOY_REEXECUTED=1 exec bash "$REPO_DIR/deploy/deploy.sh" "$@"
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
  \( -name '*.py' -o -name '*.service' -o -name 'worker-loop' -o -name 'agent-card.json' -o -name 'requirements.txt' -o -name 'requirements.lock' \) \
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
mkdir -p "$BK"
tar -czf "$BK/static.tar.gz" -C "$STATIC_DIR" .
( cd "$APP_DIR" && tar -czf "$BK/app-code.tar.gz" \
    ./*.py ./*.html agent-card.json requirements.txt requirements.lock DEPLOY.md LICENSE SECURITY.md \
    deploy cards.html en/cards.html )
echo "backup: $BK"
# The /etc files this deploy overwrites (Caddyfile, units, signing-key drop-in,
# sudoers, logrotate, journald) get a rollback point for the same reason static
# and app code do: without one, a failed release leaves a new unit or drop-in in
# place and the "previous release" never actually comes back. rollback.sh owns
# the file list so the snapshot and the restore cannot drift apart.
if ! bash "$SNAP/deploy/rollback.sh" --snapshot-system "$BK"; then
  die "cannot snapshot system config into $BK; refusing to deploy without a rollback point"
fi
snapshot_sqlite() {
  # Assign separately: in bash, all variables in one `local a=$1 b=$a` statement
  # are expanded before the assignments take effect, tripping `set -u`.
  local name src dest
  name=$1
  src=$2
  dest="$BK/${name}.db"
  [ -f "$src" ] || die "pre-deploy snapshot: missing $name at $src"
  "$APP_DIR/.venv/bin/python" - "$src" "$dest" "$REV" <<'PY'
import json, os, sqlite3, sys, time
src, dest, rev = sys.argv[1:4]
if os.path.exists(dest):
    raise SystemExit("snapshot already exists: " + dest)
s = sqlite3.connect(src, timeout=60)
d = sqlite3.connect(dest)
try:
    s.backup(d)
    result = d.execute("PRAGMA integrity_check").fetchone()[0]
    if result != "ok":
        raise SystemExit("integrity_check failed: " + result)
finally:
    d.close(); s.close()
print(json.dumps({"database": os.path.basename(dest), "bytes": os.path.getsize(dest),
                  "integrity": "ok", "revision": rev,
                  "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}))
PY
}
snapshot_sqlite agent.db "${AGENT_DB_PATH:-$APP_DIR/data/agent.db}"
if [ -f "${X402_PAYMENTS_DB:-$APP_DIR/data/payments.db}" ]; then
  snapshot_sqlite payments.db "${X402_PAYMENTS_DB:-$APP_DIR/data/payments.db}"
else
  die "pre-deploy snapshot: payments.db is required (set X402_PAYMENTS_DB or create it before deploy)"
fi
printf 'previous_revision=%s\nnew_revision=%s\n' "$PREV_REV" "$REV" > "$BK/REV"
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
for f in "$SNAP"/*.py "$SNAP"/sitefacts.py "$SNAP"/agent-card.json "$SNAP"/requirements.txt "$SNAP"/requirements.lock \
         "$SNAP"/DEPLOY.md "$SNAP"/LICENSE "$SNAP"/SECURITY.md "$SNAP"/*.html; do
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
for f in selfcheck_page.html browser_smoke.js alert.sh feishu_alert.py worker-loop \
         verify_record.py rollback.sh migrate_verification_versions.py; do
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
for u in "$WEB_SERVICE.service" "$WORKER_SERVICE.service" longyi-backup.service longyi-backup.timer \
         longyi-alert@.service longyi-probe.service longyi-probe.timer \
         longyi-maintenance.service longyi-maintenance.timer \
         longyi-selfcheck.service longyi-selfcheck.timer \
         longyi-monitor.service longyi-monitor.timer \
         longyi-restore-drill.service longyi-restore-drill.timer; do
  install -m 644 -o root -g root "$SNAP/deploy/$u" "/etc/systemd/system/$u"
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
cp -a /etc/caddy/Caddyfile "$BK/Caddyfile"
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
    STATIC_DIR="$STATIC_DIR" APP_DIR="$APP_DIR" "$APP_DIR/.venv/bin/python" \
      "$SNAP/deploy/stamp_site_facts.py" || die "stamp_site_facts.py failed"
    printf '%s\n' "$(static_input_hash)" > "$STATIC_HASH_FILE"
    chown longyi:longyi "$STATIC_HASH_FILE"
  else
    echo "warning: static build failed; the worker will retry on its next lap" >&2
  fi
else
  echo "card inputs unchanged; skipped full detail-page rebuild"
  # The product version can change without card inputs; always refresh facts.
  STATIC_DIR="$STATIC_DIR" APP_DIR="$APP_DIR" "$APP_DIR/.venv/bin/python" \
    "$SNAP/deploy/stamp_site_facts.py" || die "stamp_site_facts.py failed"
fi

# Worker (longyi-roamer, group longyi) also signs probe records; keep the key
# group-readable only, never world-readable.
chmod 640 "$APP_DIR/data/verification_key.pem" 2>/dev/null || true
# Backup status contains only timestamps, exit codes and commit hashes. Let
# the unprivileged selfcheck read it when .git refs are root-only 0600.
if [ -f "$APP_DIR/data/backup-status.json" ]; then
  chgrp longyi "$APP_DIR/data/backup-status.json" 2>/dev/null || true
  chmod 640 "$APP_DIR/data/backup-status.json" 2>/dev/null || true
fi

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
if ! SMOKE_BASE=${SMOKE_BASE:-https://longyiagent.online} SMOKE_BROWSER="$SMOKE_BROWSER" \
       APP_DIR="$APP_DIR" REPO_DIR="$REPO_DIR" bash "$SNAP/deploy/smoke.sh"; then
  log "smoke failed; rolling back static, app code and system config"
  # The backup was taken before install, so this restores the last serving
  # release. A rollback that only partly succeeds must not be reported as a
  # rollback: rollback.sh exits non-zero and names the steps that failed.
  if ! BK="$BK" STATIC_DIR="$STATIC_DIR" APP_DIR="$APP_DIR" REPO_DIR="$REPO_DIR" \
         WEB_SERVICE="$WEB_SERVICE" WORKER_SERVICE="$WORKER_SERVICE" \
         bash "$SNAP/deploy/rollback.sh"; then
    die "smoke failed AND rollback reported failed steps; the host needs manual recovery (backup: $BK, failed revision: $REV)"
  fi
  # "Every restore step ran" is not the same claim as "the previous release is
  # serving". Rollback is only reported as done after the same gate passes
  # against the restored release; a rollback nobody verified is a guess.
  if SMOKE_BASE=${SMOKE_BASE:-https://longyiagent.online} SMOKE_BROWSER="$SMOKE_BROWSER" \
       APP_DIR="$APP_DIR" REPO_DIR="$REPO_DIR" bash "$SNAP/deploy/smoke.sh"; then
    die "smoke failed; rolled back to the previous release and the post-rollback smoke passed (new revision $REV was not activated)"
  fi
  die "smoke failed; ROLLBACK INCOMPLETE: files were restored but the previous release still fails smoke; the host needs manual recovery (backup: $BK, failed revision: $REV)"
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
