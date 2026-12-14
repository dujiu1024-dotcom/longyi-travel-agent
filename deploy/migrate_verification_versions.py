#!/usr/bin/env python3
"""CLI for the non-destructive verification_versions migration.

Usage (after a deployment snapshot and with the service in maintenance):
  python3 deploy/migrate_verification_versions.py --db /path/agent.db \
      --snapshot-dir /path/pre-migration --strict

The snapshot uses SQLite's online backup API.  Existing verification rows are
never modified.  Re-running is safe and only inserts missing payload hashes.
"""
import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import credential_versions  # noqa: E402
import verification  # noqa: E402


def read_archive(path):
    """Accept one record, a list, an export wrapper, or JSONL; never print secrets."""
    with open(path, encoding="utf-8") as f:
        text = f.read().strip()
    docs = []
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            if isinstance(value.get("records"), list):
                docs = value["records"]
            else:
                docs = [value]
        elif isinstance(value, list):
            docs = value
    except json.JSONDecodeError:
        for line in text.splitlines():
            if line.strip():
                value = json.loads(line)
                if isinstance(value, dict):
                    docs.append(value)
    for doc in docs:
        # Backup export rows are {"id":..., "record": "{...json...}"}.
        if isinstance(doc.get("record"), str):
            doc = json.loads(doc["record"])
        if isinstance(doc.get("record"), dict):
            doc = doc["record"]
        if isinstance(doc, dict) and doc.get("subject") and doc.get("signature"):
            yield doc


def import_archive(con, paths, *, strict=False, verify_signatures=True):
    out = {"files": len(paths), "total": 0, "inserted": 0, "existing": 0,
           "failed": 0, "failures": []}
    for path in paths:
        for record in read_archive(path):
            out["total"] += 1
            ev = credential_versions.verify_evidence(record)
            sig = verification.verify_record(record) if verify_signatures else {"ok": True}
            if not ev["ok"] or not sig.get("ok"):
                out["failed"] += 1
                reason = ev.get("reason") or sig.get("reason")
                out["failures"].append({"id": record.get("id"), "reason": reason})
                if strict:
                    raise ValueError("archive verification failed for %s: %s" % (
                        record.get("id"), reason))
                continue
            meta = credential_versions.append(con, record)
            out["inserted" if meta["inserted"] else "existing"] += 1
    con.commit()
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=os.environ.get("AGENT_DB_PATH") or
                    os.path.join(ROOT, "data", "agent.db"))
    ap.add_argument("--snapshot-dir", default="",
                    help="required unless --no-snapshot is explicitly set")
    ap.add_argument("--no-snapshot", action="store_true",
                    help="explicitly skip the pre-migration snapshot (not for production)")
    ap.add_argument("--strict", action="store_true",
                    help="abort on evidence/signature failure instead of reporting")
    ap.add_argument("--no-signatures", action="store_true",
                    help="verify evidence hashes only; use when old public keys are unavailable")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--archive-json", action="append", default=[],
                    help="JSON/JSONL file containing historical records to append without changing latest")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if not args.no_snapshot and not args.snapshot_dir:
        ap.error("--snapshot-dir is required unless --no-snapshot is explicit")
    snapshot = None
    if not args.no_snapshot:
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        destination = os.path.join(args.snapshot_dir, "agent-%s.db" % stamp)
        snapshot = credential_versions.snapshot_sqlite(args.db, destination)

    import runtime_metrics
    con = runtime_metrics.connect(args.db, timeout=60)
    try:
        con.execute("PRAGMA busy_timeout=60000")
        result = credential_versions.migrate_current(
            con, strict=args.strict, verify_signatures=not args.no_signatures,
            limit=args.limit)
        result["archive"] = import_archive(
            con, args.archive_json, strict=args.strict,
            verify_signatures=not args.no_signatures) if args.archive_json else None
    finally:
        con.close()
    result["snapshot"] = snapshot
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        print("migrated total={total} inserted={inserted} existing={existing} "
              "evidence_failed={evidence_failed} signature_failed={signature_failed} "
              "unknown_key={unknown_key} versions={versions}".format(**result))
        for failure in result["failures"][:20]:
            print("FAIL", failure.get("id"), failure.get("reason"))
    archive_failed = (result.get("archive") or {}).get("failed", 0)
    return 1 if (result["evidence_failed"] or result["signature_failed"]
                 or result["unknown_key"] or archive_failed) else 0


if __name__ == "__main__":
    raise SystemExit(main())
