#!/usr/bin/env bash
# Backup restore drill.
#
# Clones (or reuses) a checkout of the private backup repo, rebuilds a throwaway
# SQLite database from its text export, then checks row counts, evidence hashes
# and Ed25519 signatures. The live database is never opened.
#
# Run on the VPS:
#   sudo bash deploy/backup_restore_drill.sh
#
# Run against an existing checkout / different key:
#   DRILL_SRC=/tmp/longyi-backup DRILL_PYTHON=$PWD/.venv/bin/python \
#     bash deploy/backup_restore_drill.sh
#
# Exit status is non-zero when a count or a verification record does not check out.
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
DRILL_REMOTE=${BACKUP_REMOTE:-git@github.com:dujiu1024-dotcom/longyi-backup.git}
DRILL_BRANCH=${BACKUP_BRANCH:-main}
DRILL_SRC=${DRILL_SRC:-}
DRILL_KEEP=${DRILL_KEEP:-0}
DRILL_MIN_VERIFICATIONS=${DRILL_MIN_VERIFICATIONS:-1}
DRILL_ALLOW_UNVERIFIED=${DRILL_ALLOW_UNVERIFIED:-0}

PY=${DRILL_PYTHON:-}
if [ -z "$PY" ] && [ -x /srv/longyi-travel-agent-app/.venv/bin/python ]; then
  PY=/srv/longyi-travel-agent-app/.venv/bin/python
fi
if [ -z "$PY" ]; then
  PY=$(command -v python3 || true)
fi
[ -n "$PY" ] || { echo "python3 not found" >&2; exit 1; }

work=$(mktemp -d "${TMPDIR:-/tmp}/longyi-restore-drill.XXXXXX")
cleanup() {
  if [ "${DRILL_KEEP:-0}" = 1 ]; then
    echo "kept drill files in $work" >&2
  else
    rm -rf "$work"
  fi
}
trap cleanup EXIT

if [ -n "$DRILL_SRC" ]; then
  [ -d "$DRILL_SRC/.git" ] || { echo "DRILL_SRC is not a git checkout: $DRILL_SRC" >&2; exit 1; }
  src=$DRILL_SRC
else
  src="$work/backup"
  ssh_key=${DRILL_SSH_KEY:-/root/.ssh/longyi_backup}
  if [ -f "$ssh_key" ]; then
    export GIT_SSH_COMMAND="ssh -i $ssh_key -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
  fi
  echo "cloning $DRILL_REMOTE ($DRILL_BRANCH)"
  git clone --depth 1 --branch "$DRILL_BRANCH" "$DRILL_REMOTE" "$src"
fi

export_dir="$src/export"
[ -d "$export_dir" ] || { echo "missing export directory: $export_dir" >&2; exit 1; }

db="$work/restored.db"
payments_db="$work/restored-payments.db"
key="$src/keys/verification_key.pem"
keyring="$src/keys/verification_keys.json"
args=("$export_dir" "$db" "--min-verifications" "$DRILL_MIN_VERIFICATIONS")
if [ -f "$keyring" ]; then
  args+=("--keyring" "$keyring")
fi
if [ -f "$key" ]; then
  args+=("--key" "$key")
fi
if [ "$DRILL_ALLOW_UNVERIFIED" != 1 ]; then
  args+=("--require-signatures")
fi
if [ ! -f "$key" ] && [ ! -f "$keyring" ] && [ "$DRILL_ALLOW_UNVERIFIED" != 1 ]; then
  echo "no public keyring or private key; set DRILL_ALLOW_UNVERIFIED=1 only for legacy drills" >&2
  exit 1
fi
if [ -f "$export_dir/payments/_tables.json" ]; then
  args+=("--payments-db" "$payments_db")
else
  echo "warning: no payments export in this backup; payment restore was not checked" >&2
fi

echo "restoring $export_dir -> $db"
set +e
"$PY" "$SCRIPT_DIR/backup_restore.py" "${args[@]}"
rc=$?
set -e

if [ "$rc" -ne 0 ]; then
  echo "restore drill FAILED (exit $rc)" >&2
  exit "$rc"
fi
echo "restore drill passed"
