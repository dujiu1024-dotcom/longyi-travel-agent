"""Append-only credential versions and non-destructive migration.

``verifications`` remains the latest-per-subject projection for existing APIs.
``verification_versions`` stores the complete signed payload for every distinct
version.  The old ``v_<subject hash>`` id is therefore a *latest alias*; the
separate ``version_id`` addresses one immutable payload forever.

Only citation/access metadata is added at HTTP response time and is not part of
the stored signed record.  Any change to the signed payload is a new version;
re-applying an identical payload is idempotent and does not create a version.
"""
from __future__ import annotations

import copy
import datetime
import hashlib
import json
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS verification_versions (
    subject_id TEXT NOT NULL,
    version_no INTEGER NOT NULL,
    version_id TEXT NOT NULL UNIQUE,
    subject_url TEXT NOT NULL,
    record_sha256 TEXT NOT NULL,
    evidence_sha256 TEXT,
    key_id TEXT,
    checked_at TEXT,
    created_at TEXT NOT NULL,
    record TEXT NOT NULL,
    PRIMARY KEY(subject_id, version_no),
    UNIQUE(subject_id, record_sha256)
);
CREATE INDEX IF NOT EXISTS idx_verification_versions_subject
    ON verification_versions(subject_id, version_no DESC);
CREATE INDEX IF NOT EXISTS idx_verification_versions_checked
    ON verification_versions(checked_at DESC);
CREATE TRIGGER IF NOT EXISTS verification_versions_no_update
BEFORE UPDATE ON verification_versions
BEGIN
    SELECT RAISE(ABORT, 'verification versions are append-only');
END;
CREATE TRIGGER IF NOT EXISTS verification_versions_no_delete
BEFORE DELETE ON verification_versions
BEGIN
    SELECT RAISE(ABORT, 'verification versions are append-only');
END;
CREATE TRIGGER IF NOT EXISTS verification_versions_no_replace
BEFORE INSERT ON verification_versions
WHEN EXISTS (
    SELECT 1 FROM verification_versions
    WHERE version_id=NEW.version_id
       OR (subject_id=NEW.subject_id AND record_sha256=NEW.record_sha256)
)
BEGIN
    SELECT RAISE(ABORT, 'verification versions cannot be replaced or duplicated');
END;
"""


def canonical(record) -> bytes:
    return json.dumps(record, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def payload_hash(record) -> str:
    return hashlib.sha256(canonical(record)).hexdigest()


def version_id_for(record) -> str:
    return "v_" + payload_hash(record)


def subject_id_for(record) -> str:
    rid = str(record.get("id") or "")
    if rid:
        return rid
    url = str((record.get("subject") or {}).get("url") or "").strip()
    return "v_" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def ensure_schema(con: sqlite3.Connection) -> None:
    """Apply additive schema statements without executescript's implicit COMMIT.

    ``executescript`` commits any open transaction first, which would release
    upsert's BEGIN IMMEDIATE write lock and could commit a caller's unrelated
    work. complete_statement keeps trigger bodies containing semicolons intact.
    """
    pending = []
    for line in SCHEMA.splitlines(keepends=True):
        pending.append(line)
        statement = "".join(pending)
        if sqlite3.complete_statement(statement):
            if statement.strip():
                con.execute(statement)
            pending = []
    remainder = "".join(pending).strip()
    if remainder:
        con.execute(remainder)


def _row_to_meta(row) -> dict:
    keys = ("subject_id", "version_no", "version_id", "subject_url",
            "record_sha256", "evidence_sha256", "key_id", "checked_at", "created_at")
    return dict(zip(keys, row))


def get_version(con, version_id: str):
    try:
        row = con.execute(
            "SELECT record FROM verification_versions WHERE version_id=?",
            (str(version_id),)).fetchone()
    except sqlite3.OperationalError:
        return None
    return json.loads(row[0]) if row else None


def version_meta(con, version_id: str):
    row = con.execute(
        "SELECT subject_id,version_no,version_id,subject_url,record_sha256,"
        "evidence_sha256,key_id,checked_at,created_at "
        "FROM verification_versions WHERE version_id=?", (version_id,)).fetchone()
    return _row_to_meta(row) if row else None


def latest_meta(con, subject_id: str):
    """Metadata for the current subject alias, not merely the last imported row.

    Archive imports can append an older payload after a newer one; version_no is
    an insertion sequence and must not move the latest pointer.
    """
    row = None
    try:
        current = con.execute(
            "SELECT v.record FROM verifications v JOIN verification_versions s "
            "ON s.subject_id=? AND s.subject_url=v.subject_url LIMIT 1",
            (subject_id,)).fetchone()
        if current and current[0]:
            sha = payload_hash(json.loads(current[0]))
            row = con.execute(
                "SELECT subject_id,version_no,version_id,subject_url,record_sha256,"
                "evidence_sha256,key_id,checked_at,created_at "
                "FROM verification_versions WHERE subject_id=? AND record_sha256=?",
                (subject_id, sha)).fetchone()
    except (sqlite3.OperationalError, ValueError, TypeError):
        row = None
    if row is None:
        row = con.execute(
            "SELECT subject_id,version_no,version_id,subject_url,record_sha256,"
            "evidence_sha256,key_id,checked_at,created_at "
            "FROM verification_versions WHERE subject_id=? "
            "ORDER BY version_no DESC LIMIT 1", (subject_id,)).fetchone()
    return _row_to_meta(row) if row else None


def append(con, record: dict, *, created_at: str | None = None) -> dict:
    """Append one distinct payload; return version metadata and inserted flag.

    The caller owns commit so the version row and latest projection can update
    atomically.  Concurrent writers are protected by the subject unique key and
    a retry around the version number allocation.
    """
    ensure_schema(con)
    # citation is response-time embed metadata, never part of the signed payload.
    record = copy.deepcopy(record)
    record.pop("citation", None)
    subject_id = subject_id_for(record)
    # Keep the internal DB key distinct for redacted/private targets while the
    # signed public subject URL stays empty. Avoid importing verification here.
    subject_url = str((record.get("subject") or {}).get("url") or "").strip()
    if not subject_url:
        subject_url = "withheld:" + subject_id
    sha = payload_hash(record)
    vid = version_id_for(record)
    existing = con.execute(
        "SELECT subject_id,version_no,version_id,subject_url,record_sha256,"
        "evidence_sha256,key_id,checked_at,created_at "
        "FROM verification_versions WHERE subject_id=? AND record_sha256=?",
        (subject_id, sha)).fetchone()
    if existing:
        return dict(_row_to_meta(existing), inserted=False)
    raw = json.dumps(record, ensure_ascii=False)
    evidence = record.get("evidence") or {}
    sig = record.get("signature") or {}
    checked = (record.get("check") or {}).get("checked_at")
    stamp = created_at or datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    for attempt in range(5):
        row = con.execute(
            "SELECT COALESCE(MAX(version_no),0)+1 FROM verification_versions "
            "WHERE subject_id=?", (subject_id,)).fetchone()
        number = int(row[0])
        try:
            con.execute(
                "INSERT INTO verification_versions "
                "(subject_id,version_no,version_id,subject_url,record_sha256,"
                "evidence_sha256,key_id,checked_at,created_at,record) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (subject_id, number, vid, subject_url, sha,
                 evidence.get("sha256"), sig.get("key_id"), checked, stamp, raw))
            meta = {
                "subject_id": subject_id, "version_no": number, "version_id": vid,
                "subject_url": subject_url, "record_sha256": sha,
                "evidence_sha256": evidence.get("sha256"), "key_id": sig.get("key_id"),
                "checked_at": checked, "created_at": stamp,
            }
            return dict(meta, inserted=True)
        except sqlite3.IntegrityError:
            # A concurrent writer may have allocated the same number, or an
            # identical payload.  Re-read before retrying the sequence.
            existing = con.execute(
                "SELECT subject_id,version_no,version_id,subject_url,record_sha256,"
                "evidence_sha256,key_id,checked_at,created_at "
                "FROM verification_versions WHERE subject_id=? AND record_sha256=?",
                (subject_id, sha)).fetchone()
            if existing:
                return dict(_row_to_meta(existing), inserted=False)
            if attempt == 4:
                raise
            time.sleep(0.05 * (attempt + 1))
    raise sqlite3.IntegrityError("could not allocate credential version")


def verify_evidence(record: dict) -> dict:
    """Check the unsigned evidence hash without requiring a public key."""
    import verification
    try:
        signed = json.loads(json.dumps(record, ensure_ascii=False))
        signed.pop("signature", None)
        # citation is response-time presentation metadata, attached after signing.
        signed.pop("citation", None)
        if isinstance(signed.get("evidence"), dict):
            signed["evidence"].pop("raw", None)
            signed["evidence"].pop("sha256", None)
        want = verification.sha256_hex(verification.canonical(signed))
        got = (record.get("evidence") or {}).get("sha256")
        return {"ok": bool(got) and want == got, "reason": "" if want == got else
                "evidence sha256 mismatch"}
    except Exception as exc:
        return {"ok": False, "reason": "%s: %s" % (type(exc).__name__, str(exc)[:120])}


def migrate_current(con, *, strict: bool = False, verify_signatures: bool = True,
                    limit: int | None = None) -> dict:
    """Copy every current/latest row into the append-only table without signing.

    Existing rows are never updated or deleted.  Safe to rerun: identical
    payload hashes are skipped.  ``strict`` aborts before commit when evidence
    or an available signature fails; callers should still have a DB snapshot.
    """
    ensure_schema(con)
    rows = con.execute(
        "SELECT id,record,created_at FROM verifications ORDER BY subject_url").fetchall()
    if limit:
        rows = rows[:int(limit)]
    out = {"total": len(rows), "inserted": 0, "existing": 0,
           "evidence_failed": 0, "signature_failed": 0, "unknown_key": 0,
           "failures": []}
    pending = []
    for rid, raw, created_at in rows:
        try:
            record = json.loads(raw)
        except Exception as exc:
            out["evidence_failed"] += 1
            out["failures"].append({"id": rid, "reason": "invalid JSON"})
            if strict:
                raise
            continue
        ev = verify_evidence(record)
        sig = {"ok": None}
        unknown_key = False
        if verify_signatures:
            import verification
            sig = verification.verify_record(record)
            if not sig.get("ok"):
                unknown_key = "unknown key_id" in str(sig.get("reason") or "")
                if unknown_key:
                    out["unknown_key"] += 1
                else:
                    out["signature_failed"] += 1
        if not ev["ok"]:
            out["evidence_failed"] += 1
            out["failures"].append({"id": rid, "reason": ev.get("reason")})
            if strict:
                raise ValueError("evidence verification failed for %s: %s" % (rid, ev.get("reason")))
        if verify_signatures and sig.get("ok") is False:
            # Count this row once; unknown keys are also failures in strict mode.
            if not any(f.get("id") == rid for f in out["failures"]):
                out["failures"].append({"id": rid, "reason": sig.get("reason")})
            if strict:
                raise ValueError("signature verification failed for %s: %s" % (
                    rid, sig.get("reason")))
        try:
            meta = append(con, record, created_at=created_at)
        except Exception as exc:
            out["failures"].append({"id": rid, "reason": "%s: %s" % (
                type(exc).__name__, str(exc)[:160])})
            if strict:
                raise
            continue
        out["inserted" if meta["inserted"] else "existing"] += 1
        pending.append(rid)
    con.commit()
    out["committed"] = True
    out["versions"] = con.execute("SELECT COUNT(*) FROM verification_versions").fetchone()[0]
    return out


def snapshot_sqlite(source_path: str, destination_path: str) -> dict:
    """Consistent online backup plus integrity check; never overwrites a file."""
    import os
    if os.path.exists(destination_path):
        raise FileExistsError("snapshot already exists: %s" % destination_path)
    os.makedirs(os.path.dirname(os.path.abspath(destination_path)), exist_ok=True)
    src = sqlite3.connect(source_path, timeout=30)
    dst = sqlite3.connect(destination_path)
    try:
        src.backup(dst)
        result = dst.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise RuntimeError("snapshot integrity_check: %s" % result)
        return {"path": destination_path, "integrity": result,
                "bytes": os.path.getsize(destination_path)}
    finally:
        dst.close()
        src.close()
