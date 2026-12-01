#!/usr/bin/env bash
# Incremental text backup of the agent database into a private git repository.
# Text (JSONL) only: no .db binary is copied or committed.
set -euo pipefail

REPO=${BACKUP_REPO:-/srv/longyi-backup}
SRC=${SRC_DIR:-/srv/longyi-travel-agent-src}
DB=${BACKUP_DB:-/srv/longyi-travel-agent-app/data/agent.db}
KEY=${BACKUP_KEY:-/srv/longyi-travel-agent-app/data/verification_key.pem}
REMOTE=${BACKUP_REMOTE:-git@github.com:dujiu1024-dotcom/longyi-backup.git}
BRANCH=${BACKUP_BRANCH:-main}
SSH_KEY=${BACKUP_SSH_KEY:-/root/.ssh/longyi_backup}

mkdir -p "$REPO/export" "$REPO/keys"
if [ ! -d "$REPO/.git" ]; then
  git -C "$REPO" init -q -b "$BRANCH"
  git -C "$REPO" remote add origin "$REMOTE"
fi
printf '*.db\n*.db-wal\n*.db-shm\n*.sqlite\n*.sqlite3\n' >"$REPO/.gitignore"

python3 "$SRC/deploy/backup_export.py" "$REPO/export"

# private key lives on the server only; the repository is private
if [ -f "$KEY" ]; then
  install -m 600 -o root -g root "$KEY" "$REPO/keys/verification_key.pem"
fi

if git -C "$REPO" ls-files | grep -Eq '\.(db|db-wal|db-shm|sqlite|sqlite3)$'; then
  echo "refusing to continue: a database binary is tracked in $REPO" >&2
  exit 1
fi

git -C "$REPO" add -A
if git -C "$REPO" diff --cached --quiet; then
  echo "no changes to back up"
  exit 0
fi
git -C "$REPO" -c user.name="longyi-backup" \
  -c user.email="backup@longyiagent.online" \
  commit -q -m "backup $(date -u +%Y-%m-%dT%H:%M:%SZ)"
GIT_SSH_COMMAND="ssh -i $SSH_KEY -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new" \
  git -C "$REPO" push -q -u origin "$BRANCH"
echo "backup pushed: $(git -C "$REPO" rev-parse --short HEAD)"
