#!/usr/bin/env bash
# Incremental text backup of the agent database into a private git repository,
# plus a local daily/monthly archive with retention.
# Text (JSONL) only: no .db binary is copied or committed. Payment tables are
# exported in full under export/payments; raw visitor traffic logs are omitted.
set -euo pipefail

REPO=${BACKUP_REPO:-/srv/longyi-backup}
SRC=${SRC_DIR:-/srv/longyi-travel-agent-src}
DB=${BACKUP_DB:-/srv/longyi-travel-agent-app/data/agent.db}
DATA=${BACKUP_DATA:-$(dirname "$DB")}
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
ARCHIVE_ROOT=${BACKUP_ARCHIVE_ROOT:-/var/backups/longyi-agent}
DAILY_KEEP=${BACKUP_DAILY_KEEP:-90}
MONTHLY_KEEP=${BACKUP_MONTHLY_KEEP:-12}

# Every run leaves one journal line with the real exit code, so timer-triggered
# executions are auditable even when journald rotates the rest.
finish() {
  rc=$?
  printf 'backup finished at %s exit=%s\n' "$(date -Is)" "$rc"
}
trap finish EXIT

mkdir -p "$REPO/export" "$REPO/keys" "$REPO/files"
if [ ! -d "$REPO/.git" ]; then
  git -C "$REPO" init -q -b "$BRANCH"
  git -C "$REPO" remote add origin "$REMOTE"
fi
printf '*.db\n*.db-wal\n*.db-shm\n*.sqlite\n*.sqlite3\nkeys/verification_key.pem\n' >"$REPO/.gitignore"

python3 "$SRC/deploy/backup_export.py" "$REPO/export"

# Runtime state needed for recovery. Raw traffic and browser beacons are
# short-lived anti-abuse logs, not durable business state, and can contain IPs.
# Do not create fresh remote copies; remove files copied by older versions.
for f in indexnow-queue.json selfcheck-state.json selfcheck-report.json; do
  if [ -f "$DATA/$f" ]; then
    install -m 0640 "$DATA/$f" "$REPO/files/$f"
  fi
done
rm -f "$REPO/files/traffic.jsonl" "$REPO/files/human.jsonl"
git -C "$REPO" rm --cached -q --ignore-unmatch -- files/traffic.jsonl files/human.jsonl
echo "state files: $(ls -1 "$REPO/files" 2>/dev/null | tr '\n' ' ')"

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

# Local archive on the same host: 90 daily snapshots plus one per month for a
# year.  Written before the git push so a push failure cannot erase the local
# copy.  The daily directory is keyed by date, so repeated runs in one day
# replace that day's snapshot instead of growing the count.
day=$(date +%F)
month=$(date +%Y-%m)
daily_dir="$ARCHIVE_ROOT/daily/$day"
monthly_dir="$ARCHIVE_ROOT/monthly/$month"
mkdir -p "$daily_dir"
tmp="$daily_dir/backup.tar.gz.tmp"
tar -czf "$tmp" -C "$REPO" export files keys
mv -f "$tmp" "$daily_dir/backup.tar.gz"
if [ ! -d "$monthly_dir" ]; then
  mkdir -p "$monthly_dir"
  cp -a "$daily_dir/." "$monthly_dir/"
fi
# Directory names are YYYY-MM-DD / YYYY-MM, so lexical order is chronological.
ls -1d "$ARCHIVE_ROOT"/daily/*/ 2>/dev/null | sort | head -n -"$DAILY_KEEP" | xargs -r rm -rf || true
ls -1d "$ARCHIVE_ROOT"/monthly/*/ 2>/dev/null | sort | head -n -"$MONTHLY_KEEP" | xargs -r rm -rf || true
echo "local archive: $daily_dir ($(du -sh "$daily_dir" | cut -f1)); daily=$(ls -1d "$ARCHIVE_ROOT"/daily/*/ 2>/dev/null | wc -l) monthly=$(ls -1d "$ARCHIVE_ROOT"/monthly/*/ 2>/dev/null | wc -l)"

git -C "$REPO" add -A
if git -C "$REPO" diff --cached --quiet; then
  # Keep an empty commit so "last backup" freshness reflects the run itself,
  # not whether the text export happened to change.
  git -C "$REPO" -c user.name="longyi-backup" \
    -c user.email="backup@longyiagent.online" \
    commit -q --allow-empty -m "backup $(date -u +%Y-%m-%dT%H:%M:%SZ) (no data change)"
else
  git -C "$REPO" -c user.name="longyi-backup" \
    -c user.email="backup@longyiagent.online" \
    commit -q -m "backup $(date -u +%Y-%m-%dT%H:%M:%SZ)"
fi
GIT_SSH_COMMAND="ssh -i $SSH_KEY -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new" \
  git -C "$REPO" push -q -u origin "$BRANCH"
echo "backup pushed: $(git -C "$REPO" rev-parse --short HEAD)"
