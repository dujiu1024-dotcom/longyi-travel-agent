#!/usr/bin/env bash
# Incremental text backup of the agent database into a private git repository,
# plus a local daily/monthly archive with retention.
# Text (JSONL) only: no .db binary is copied or committed. Payment tables are
# exported in full under export/payments; raw visitor traffic logs are omitted.
set -euo pipefail

REPO=${BACKUP_REPO:-/srv/longyi-backup}
SRC=${SRC_DIR:-${SRC:-/srv/longyi-travel-agent-src}}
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
RETENTION_DAYS=${BACKUP_RETENTION_DAYS:-180}
STATUS_FILE=${BACKUP_STATUS_FILE:-$DATA/backup-status.json}
STARTED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)
ISO_NOW() { date -u +%Y-%m-%dT%H:%M:%SZ; }
PUSHED_AT=""
PUSHED_HEAD=""
ARCHIVED_AT=""

# Write only operational timestamps/counters, never credentials or DB rows.
write_status() {
  local rc=$1
  local ok=false
  [ "$rc" -eq 0 ] && ok=true
  mkdir -p "$(dirname "$STATUS_FILE")"
  STATUS_FILE="$STATUS_FILE" RC="$rc" OK="$ok" STARTED_AT="$STARTED_AT" \
  PUSHED_AT="$PUSHED_AT" PUSHED_HEAD="$PUSHED_HEAD" \
  ARCHIVED_AT="$ARCHIVED_AT" RETENTION_DAYS="$RETENTION_DAYS" \
  python3 - <<'PY'
import json, os, tempfile
path = os.environ["STATUS_FILE"]
previous = {}
try:
    with open(path, encoding="utf-8") as f:
        previous = json.load(f)
except Exception:
    pass
rc = int(os.environ["RC"])
doc = dict(previous)
doc.update({
    "ok": os.environ["OK"] == "true",
    "last_attempt_at": os.environ["STARTED_AT"],
    "last_exit_code": rc,
    "retention_days": int(os.environ["RETENTION_DAYS"] or 0),
})
if rc == 0:
    doc["last_success_at"] = os.environ["STARTED_AT"]
if os.environ.get("PUSHED_AT"):
    doc["last_push_success_at"] = os.environ["PUSHED_AT"]
if os.environ.get("PUSHED_HEAD"):
    doc["last_push_head"] = os.environ["PUSHED_HEAD"]
if os.environ.get("ARCHIVED_AT"):
    doc["last_local_archive_at"] = os.environ["ARCHIVED_AT"]
fd, tmp = tempfile.mkstemp(prefix=".backup-status-", dir=os.path.dirname(path))
try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(doc, f, sort_keys=True)
        f.write("\n")
    os.chmod(tmp, 0o640)
    try:
        import grp
        os.chown(tmp, -1, grp.getgrnam("longyi").gr_gid)
    except (KeyError, PermissionError):
        pass  # non-root test hosts may not have the production group
    os.replace(tmp, path)
finally:
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
PY
}

# Every run leaves one journal line and a timestamp status with the real exit
# code, so timer execution and /api/trust.json are auditable.
finish() {
  rc=$?
  write_status "$rc" || printf 'WARNING: could not write backup status\n' >&2
  printf 'backup finished at %s exit=%s\n' "$(ISO_NOW)" "$rc"
}
trap finish EXIT

mkdir -p "$REPO/export" "$REPO/keys" "$REPO/files"
if [ ! -d "$REPO/.git" ]; then
  git -C "$REPO" init -q -b "$BRANCH"
  git -C "$REPO" remote add origin "$REMOTE"
fi
printf '*.db\n*.db-wal\n*.db-shm\n*.sqlite\n*.sqlite3\nkeys/verification_key.pem\n' >"$REPO/.gitignore"

BACKUP_PYTHON=${BACKUP_PYTHON:-python3}
"$BACKUP_PYTHON" "$SRC/deploy/backup_export.py" "$REPO/export"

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
ARCHIVED_AT=$(ISO_NOW)
if [ ! -d "$monthly_dir" ]; then
  mkdir -p "$monthly_dir"
  cp -a "$daily_dir/." "$monthly_dir/"
fi
# Directory names are YYYY-MM-DD / YYYY-MM, so lexical order is chronological.
if [ "$DAILY_KEEP" -gt 0 ]; then
  while IFS= read -r old; do [ -n "$old" ] && rm -rf -- "$old"; done \
    < <(ls -1d "$ARCHIVE_ROOT"/daily/*/ 2>/dev/null | sort | head -n -"$DAILY_KEEP")
fi
if [ "$MONTHLY_KEEP" -gt 0 ]; then
  while IFS= read -r old; do [ -n "$old" ] && rm -rf -- "$old"; done \
    < <(ls -1d "$ARCHIVE_ROOT"/monthly/*/ 2>/dev/null | sort | head -n -"$MONTHLY_KEEP")
fi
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
PUSHED_AT=$(ISO_NOW)
PUSHED_HEAD=$(git -C "$REPO" rev-parse HEAD)
echo "backup pushed: ${PUSHED_HEAD:0:12}"
