#!/usr/bin/env bash
# Incremental text backup of the agent database into a private git repository.
# Text (JSONL) only: no .db binary is copied or committed.
set -euo pipefail

REPO=${BACKUP_REPO:-/srv/longyi-backup}
SRC=${SRC_DIR:-/srv/longyi-travel-agent-src}
DB=${BACKUP_DB:-/srv/longyi-travel-agent-app/data/agent.db}
if [ -n "${BACKUP_KEY:-}" ]; then
  KEY=$BACKUP_KEY
elif [ -f "${VERIFICATION_KEY_ENC_PATH:-/etc/longyi/verification_key.pem.enc}" ]; then
  KEY=${VERIFICATION_KEY_ENC_PATH:-/etc/longyi/verification_key.pem.enc}
else
  KEY=/srv/longyi-travel-agent-app/data/verification_key.pem
fi
KEYRING=${BACKUP_KEYRING:-/srv/longyi-travel-agent-app/data/verification_keys.json}
KEY_PASS=${BACKUP_KEY_PASSPHRASE:-}
PASS_FILE=${BACKUP_KEY_PASSPHRASE_FILE:-/root/.config/longyi-backup-key-pass}
if [ -z "$KEY_PASS" ] && [ -r "$PASS_FILE" ]; then
  KEY_PASS=$(cat "$PASS_FILE")
fi
REMOTE=${BACKUP_REMOTE:-git@github.com:dujiu1024-dotcom/longyi-backup.git}
BRANCH=${BACKUP_BRANCH:-main}
SSH_KEY=${BACKUP_SSH_KEY:-/root/.ssh/longyi_backup}

mkdir -p "$REPO/export" "$REPO/keys"
if [ ! -d "$REPO/.git" ]; then
  git -C "$REPO" init -q -b "$BRANCH"
  git -C "$REPO" remote add origin "$REMOTE"
fi
printf '*.db\n*.db-wal\n*.db-shm\n*.sqlite\n*.sqlite3\nkeys/verification_key.pem\n' >"$REPO/.gitignore"

python3 "$SRC/deploy/backup_export.py" "$REPO/export"

# Never commit the signing key in plaintext.  With BACKUP_KEY_PASSPHRASE set,
# keep an AES-256 archive; without it, skip the key entirely.  The restore
# drill treats a missing key as "unverified", not as a failed restore.
git -C "$REPO" rm --cached -q keys/verification_key.pem 2>/dev/null || true
rm -f "$REPO/keys/verification_key.pem"
if [ -f "$KEY" ]; then
  case "$KEY" in
    *.enc)
      # Already encrypted with the same AES-256/PBKDF2 scheme; copy as-is.
      umask 077
      install -m 600 "$KEY" "$REPO/keys/verification_key.pem.enc"
      echo "backup key: encrypted archive keys/verification_key.pem.enc"
      ;;
    *)
      if [ -n "$KEY_PASS" ] && command -v openssl >/dev/null 2>&1; then
        umask 077
        BACKUP_KEY_PASSPHRASE="$KEY_PASS" openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt \
          -in "$KEY" -out "$REPO/keys/verification_key.pem.enc" \
          -pass env:BACKUP_KEY_PASSPHRASE
        echo "backup key: encrypted archive keys/verification_key.pem.enc"
      else
        echo "WARNING: BACKUP_KEY_PASSPHRASE not set; signing key was not backed up" >&2
      fi
      ;;
  esac
else
  echo "WARNING: signing key not found at $KEY" >&2
fi
if [ -f "$KEYRING" ]; then
  install -m 644 "$KEYRING" "$REPO/keys/verification_keys.json"
  echo "backup keyring: keys/verification_keys.json (public keys)"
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
