#!/usr/bin/env bash
# Restore drill: prove the newest backup can rebuild the service.
# Checks the deploy tarballs (static + app code), the live database integrity, and
# the text backup repo's freshness. Read-only: nothing in production is touched.
set -euo pipefail

BACKUP_DIR=${BACKUP_DIR:-/srv/backups}
APP_DIR=${APP_DIR:-/srv/longyi-travel-agent-app}
BACKUP_REPO=${BACKUP_REPO:-/srv/longyi-backup}
MAX_BACKUP_HOURS=${MAX_BACKUP_HOURS:-48}

fail() { echo "FAIL: $*" >&2; exit 1; }

LATEST=""
while IFS= read -r d; do
  if [ -f "$d/static.tar.gz" ] && [ -f "$d/app-code.tar.gz" ]; then LATEST="$d"; break; fi
done < <(find "$BACKUP_DIR" -maxdepth 1 -mindepth 1 -type d 2>/dev/null | sort -r)
[ -n "$LATEST" ] || fail "no deploy backup (static.tar.gz + app-code.tar.gz) under $BACKUP_DIR"
echo "latest backup: $LATEST"

TMP=$(mktemp -d /tmp/longyi-restore-XXXXXX)
trap 'rm -rf "$TMP"' EXIT

tar -xzf "$LATEST/static.tar.gz" -C "$TMP" 2>/dev/null || fail "static.tar.gz cannot be extracted"
[ -s "$TMP/index.html" ] || fail "restored static tree has no index.html"
[ -s "$TMP/site.css" ] || fail "restored static tree has no site.css"
echo "PASS static archive ($(find "$TMP" -type f | wc -l) files)"

mkdir -p "$TMP/app"
tar -xzf "$LATEST/app-code.tar.gz" -C "$TMP/app" 2>/dev/null || fail "app-code.tar.gz cannot be extracted"
[ -s "$TMP/app/server.py" ] || fail "restored app code has no server.py"
"$APP_DIR/.venv/bin/python" -m compileall -q "$TMP/app" >/dev/null || fail "restored app code does not compile"
echo "PASS app archive compiles"

"$APP_DIR/.venv/bin/python" - "$APP_DIR/data/agent.db" <<'PY' || exit 1
import sqlite3, sys
path = sys.argv[1]
con = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
ok = con.execute("PRAGMA integrity_check").fetchone()[0]
if ok != "ok":
    print("FAIL: sqlite integrity:", ok); sys.exit(1)
cards = con.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
verif = con.execute("SELECT COUNT(*) FROM verifications").fetchone()[0]
if cards <= 0 or verif <= 0:
    print("FAIL: empty database (%d cards, %d verifications)" % (cards, verif)); sys.exit(1)
print("PASS database integrity (%d cards, %d verifications)" % (cards, verif))
PY

[ -d "$BACKUP_REPO/.git" ] || fail "backup repo $BACKUP_REPO is missing"
COMMIT_TS=$(git -C "$BACKUP_REPO" log -1 --format=%ct)
AGE_H=$(( ( $(date +%s) - COMMIT_TS ) / 3600 ))
[ "$AGE_H" -le "$MAX_BACKUP_HOURS" ] || fail "backup repo last commit is ${AGE_H}h old (max ${MAX_BACKUP_HOURS}h)"
[ -s "$BACKUP_REPO/export/cards.jsonl" ] || fail "backup repo has no export/cards.jsonl"
echo "PASS backup repo commit ${AGE_H}h old ($(git -C "$BACKUP_REPO" rev-parse --short HEAD))"

echo "restore drill passed"
