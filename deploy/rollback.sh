#!/usr/bin/env bash
# Restore the release that was serving before a failed deploy gate.
#
# deploy.sh calls this when post-deploy smoke fails:
#   BK=<backup stamp> STATIC_DIR=... APP_DIR=... bash deploy/rollback.sh
#
# Two modes:
#   --snapshot-system <backup-dir>   record the /etc files deploy.sh overwrites
#   (default)                        restore static, app code and those /etc files
#
# Why this is a script and not an inline block: the previous inline rollback ran
# with `|| true` on every step, so a failed tar or a failed restart was invisible
# and the deploy reported a rollback that had not happened. Here every step is
# recorded, a failed step is printed by name, and any failure makes the script
# exit non-zero. Every step still runs after a failure: a fully attempted
# rollback is recoverable, a half-restored host is not.
set -uo pipefail

STATIC_DIR=${STATIC_DIR:-/srv/longyi-travel-agent}
APP_DIR=${APP_DIR:-/srv/longyi-travel-agent-app}
# backup/probe/monitor/alert/restore-drill units execute deploy scripts from
# this checkout, not APP_DIR. Leaving it at the failed revision would leave a
# mixed release even after the web/worker rollback reports success.
REPO_DIR=${REPO_DIR:-/srv/longyi-travel-agent-src}
BK=${BK:-}
WEB_SERVICE=${WEB_SERVICE:-longyi-travel-agent}
WORKER_SERVICE=${WORKER_SERVICE:-longyi-travel-agent-worker}
# Tests point SYS_ROOT at a fixture tree; production leaves it at /.
SYS_ROOT=${SYS_ROOT:-/}
SYSTEMCTL=${SYSTEMCTL:-systemctl}
CADDY=${CADDY:-caddy}

# Every file deploy.sh installs into APP_DIR. A restore that misses one leaves a
# mixed release (old server.py with a new requirements.lock), so the check below
# is part of the contract, not a nicety.
APP_FILES=(
  requirements.txt requirements.lock
  DEPLOY.md LICENSE SECURITY.md
  pricing.html onboarding.html onboarding.md
  sitefacts.py agent-card.json
)

# Every path deploy.sh overwrites under /. Listed here once: --snapshot-system
# writes the ones that exist, rollback deletes the ones that did not exist
# before the failed release (e.g. a newly added signing-key drop-in must not
# survive a rollback) and restores the rest.
SYS_FILES=(
  etc/caddy/Caddyfile
  etc/sudoers.d/longyi-selfcheck
  etc/logrotate.d/longyi
  etc/systemd/journald.conf.d/longyi-size.conf
  etc/systemd/system/longyi-travel-agent.service
  etc/systemd/system/longyi-travel-agent-worker.service
  etc/systemd/system/longyi-backup.service
  etc/systemd/system/longyi-backup.timer
  etc/systemd/system/longyi-alert@.service
  etc/systemd/system/longyi-probe.service
  etc/systemd/system/longyi-probe.timer
  etc/systemd/system/longyi-maintenance.service
  etc/systemd/system/longyi-maintenance.timer
  etc/systemd/system/longyi-selfcheck.service
  etc/systemd/system/longyi-selfcheck.timer
  etc/systemd/system/longyi-monitor.service
  etc/systemd/system/longyi-monitor.timer
  etc/systemd/system/longyi-restore-drill.service
  etc/systemd/system/longyi-restore-drill.timer
  etc/systemd/system/longyi-travel-agent.service.d/signing-key.conf
  etc/systemd/system/longyi-travel-agent-worker.service.d/signing-key.conf
)

failures=()
failed() {
  failures+=("$1")
  printf 'rollback: FAILED: %s\n' "$1" >&2
}
note() { printf 'rollback: %s\n' "$*"; }
sys_root() {
  local root=${SYS_ROOT:-/}
  root=${root%/}
  printf '%s' "${root:-/}"
}
sys_path() {
  local root
  root=$(sys_root)
  printf '%s/%s' "${root%/}" "$1"
}

snapshot_system() {
  local dir=$1 root manifest present=() rel
  root=$(sys_root)
  mkdir -p "$dir" || { failed "cannot create backup directory $dir"; return 0; }
  manifest="$dir/system.manifest"
  : >"$manifest" || { failed "cannot write $manifest"; return 0; }
  for rel in "${SYS_FILES[@]}"; do
    if [ -e "$(sys_path "$rel")" ]; then
      present+=("$rel")
      printf '%s\n' "$rel" >>"$manifest"
    fi
  done
  rm -f "$dir/system.tar.gz"
  if [ ${#present[@]} -gt 0 ]; then
    tar -czf "$dir/system.tar.gz" -C "$root" "${present[@]}" \
      || { failed "cannot archive /etc files into $dir/system.tar.gz"; return 0; }
    note "snapshot: ${#present[@]} /etc file(s) -> $dir/system.tar.gz"
  else
    note "snapshot: no /etc files present to archive"
  fi
  return 0
}

restore_static() {
  local tar="$BK/static.tar.gz"
  [ -s "$tar" ] || { failed "missing static backup $tar"; return 0; }
  tar -xzf "$tar" -C "$STATIC_DIR" \
    || { failed "cannot restore static tree from $tar"; return 0; }
  find "$STATIC_DIR" -type d -exec chmod 555 {} + 2>/dev/null \
    || failed "cannot set directory modes under $STATIC_DIR"
  find "$STATIC_DIR" -type f ! -name '*.deploy.*' -exec chmod 444 {} + 2>/dev/null \
    || failed "cannot set file modes under $STATIC_DIR"
  if [ "$(id -u)" = 0 ]; then
    find "$STATIC_DIR" -type f ! -name '*.deploy.*' -exec chown root:root {} + 2>/dev/null \
      || failed "cannot chown static tree in $STATIC_DIR"
  else
    note "not root: skipped chown of $STATIC_DIR"
  fi
  note "restored static tree from $tar"
}

restore_app() {
  local tar="$BK/app-code.tar.gz" f py
  [ -s "$tar" ] || { failed "missing app-code backup $tar"; return 0; }
  tar -xzf "$tar" -C "$APP_DIR" \
    || { failed "cannot restore app code from $tar"; return 0; }
  # Remove runtime helpers introduced by the failed release when possible;
  # restoring the previous deploy/ directory from the same archive prevents a
  # mixed rollback of smoke/signature/migration helpers.
  if [ -d "$APP_DIR/deploy" ]; then
    tar -tzf "$tar" 2>/dev/null | grep -E '^deploy/' | while IFS= read -r f; do
      [ -n "$f" ] && chmod 555 "$APP_DIR/$f" 2>/dev/null || true
    done
  fi
  rm -rf "$APP_DIR/__pycache__"
  for f in "${APP_FILES[@]}"; do
    [ -s "$APP_DIR/$f" ] || failed "app file missing after restore: $f"
  done
  py=0
  for f in "$APP_DIR"/*.py; do
    [ -s "$f" ] && py=$((py + 1))
  done
  [ "$py" -gt 0 ] || failed "no python module restored into $APP_DIR"
  chmod 444 "$APP_DIR"/*.py "${APP_FILES[@]/#/$APP_DIR/}" 2>/dev/null \
    || failed "cannot set read-only modes on restored app files"
  note "restored app code from $tar ($py module(s))"
}

restore_repo() {
  local rev="" line
  if [ ! -f "$BK/REV" ]; then
    failed "missing $BK/REV; cannot restore REPO_DIR deploy helpers"
    return 0
  fi
  while IFS= read -r line; do
    case "$line" in
      previous_revision=*) rev=${line#previous_revision=} ;;
    esac
  done < "$BK/REV"
  if [ -z "$rev" ] || [ "$rev" = unknown ]; then
    failed "BK/REV has no previous_revision; refusing to claim REPO_DIR was rolled back"
    return 0
  fi
  if [ ! -d "$REPO_DIR/.git" ]; then
    failed "REPO_DIR is not a git checkout: $REPO_DIR"
    return 0
  fi
  if ! git -C "$REPO_DIR" cat-file -e "$rev^{commit}" 2>/dev/null; then
    if ! git -C "$REPO_DIR" fetch --prune origin >/dev/null 2>&1 \
       || ! git -C "$REPO_DIR" cat-file -e "$rev^{commit}" 2>/dev/null; then
      failed "previous revision $rev is unavailable in $REPO_DIR"
      return 0
    fi
  fi
  # Never discard a manual hotfix silently. Automated deploys have a clean
  # checkout; a dirty tree during an operator-initiated rollback needs either
  # explicit confirmation or a recoverable stash.
  if [ -n "$(git -C "$REPO_DIR" status --porcelain --untracked-files=no 2>/dev/null)" ]; then
    if [ "${ROLLBACK_ALLOW_DIRTY_REPO:-0}" != 1 ]; then
      failed "REPO_DIR has uncommitted tracked changes; commit/stash them or set ROLLBACK_ALLOW_DIRTY_REPO=1 to stash automatically"
      return 0
    fi
    stash_msg="longyi-rollback-$(date -u +%Y%m%dT%H%M%SZ)-$rev"
    if ! git -C "$REPO_DIR" stash push -m "$stash_msg" >/dev/null 2>&1; then
      failed "cannot stash dirty REPO_DIR changes; refusing to reset"
      return 0
    fi
    note "saved tracked REPO_DIR changes in git stash: $stash_msg"
  fi
  # Untracked runtime data under data/ and local logs are deliberately left
  # alone; only tracked source/deploy scripts are reset.
  if ! git -C "$REPO_DIR" reset --hard "$rev" >/dev/null 2>&1; then
    failed "cannot reset REPO_DIR to $rev"
    return 0
  fi
  note "restored REPO_DIR deploy helpers to $rev"
}

restore_system() {
  local root manifest rel restored=0 removed=0
  root=$(sys_root)
  manifest="$BK/system.manifest"
  if [ ! -f "$manifest" ]; then
    note "no /etc snapshot in $BK: leaving system config as installed"
    return 0
  fi
  if [ -e "$BK/system.tar.gz" ]; then
    tar -xzf "$BK/system.tar.gz" -C "$root" \
      || { failed "cannot restore /etc files from $BK/system.tar.gz"; return 0; }
  fi
  for rel in "${SYS_FILES[@]}"; do
    if grep -qxF "$rel" "$manifest"; then
      [ -e "$(sys_path "$rel")" ] && restored=$((restored + 1)) \
        || failed "system file missing after restore: /$rel"
    elif [ -e "$(sys_path "$rel")" ]; then
      # Installed by the failed release only; the previous release never had it.
      rm -f "$(sys_path "$rel")" || failed "cannot remove new file added by the failed release: /$rel"
      removed=$((removed + 1))
    fi
  done
  note "restored /etc files ($restored restored, $removed removed)"
  if [ -e "$(sys_path etc/caddy/Caddyfile)" ]; then
    "$CADDY" validate --config "$(sys_path etc/caddy/Caddyfile)" --adapter caddyfile >/dev/null 2>&1 \
      || failed "restored Caddyfile does not validate"
  fi
}

restart_services() {
  "$SYSTEMCTL" daemon-reload || failed "systemctl daemon-reload"
  "$SYSTEMCTL" restart "$WEB_SERVICE" || failed "systemctl restart $WEB_SERVICE"
  "$SYSTEMCTL" try-restart "$WORKER_SERVICE" || failed "systemctl try-restart $WORKER_SERVICE"
  "$SYSTEMCTL" reload caddy || failed "systemctl reload caddy"
  note "services: $WEB_SERVICE restarted, $WORKER_SERVICE try-restarted, caddy reloaded"
}

main() {
  if [ "${1:-}" = "--snapshot-system" ]; then
    [ -n "${2:-}" ] || { echo "usage: rollback.sh --snapshot-system <backup-dir>" >&2; exit 2; }
    snapshot_system "$2"
  else
    [ -n "$BK" ] || { echo "rollback: BK (the deploy backup stamp) is required" >&2; exit 2; }
    [ -d "$BK" ] || { echo "rollback: backup directory $BK does not exist" >&2; exit 2; }
    [ -d "$STATIC_DIR" ] || { echo "rollback: static directory $STATIC_DIR does not exist" >&2; exit 2; }
    [ -d "$APP_DIR" ] || { echo "rollback: app directory $APP_DIR does not exist" >&2; exit 2; }
    restore_static
    restore_app
    restore_repo
    restore_system
    restart_services
  fi
  if [ ${#failures[@]} -gt 0 ]; then
    printf '\nrollback: INCOMPLETE (%d step(s) failed, backup %s):\n' "${#failures[@]}" "${BK:-<snapshot>}" >&2
    printf '  - %s\n' "${failures[@]}" >&2
    exit 1
  fi
  note "ok (backup ${BK:-<snapshot>})"
  exit 0
}

main "$@"
