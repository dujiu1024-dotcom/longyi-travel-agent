#!/usr/bin/env python3
"""Rebuild a throwaway SQLite database from the text export made by backup_export.py.

The export is deterministic JSONL + schema.sql + _tables.json. This script:
  * recreates the schema,
  * inserts every row from the JSONL files,
  * checks restored row counts against _tables.json,
  * recomputes each verification record's evidence hash,
  * verifies Ed25519 signatures when the private key is supplied.

It never touches the live database. Refuses to overwrite an existing DB unless
--force is given.

Usage:
  python3 deploy/backup_restore.py <export_dir> <new_db> [--key key.pem]
                                  [--min-verifications 1] [--allow-empty] [--force]
"""
import argparse
import base64
import copy
import hashlib
import json
import os
import re
import sqlite3
import sys

INTERNAL_TABLE = re.compile(r"(?is)^\s*CREATE\s+TABLE\s+(IF\s+NOT\s+EXISTS\s+)?[\"`\[]?sqlite_")


def canonical(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def decode(value):
    if isinstance(value, dict) and set(value) == {"__b64__"}:
        return base64.b64decode(value["__b64__"])
    return value


def quote(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def load_rows(path):
    rows = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def restore(export_dir: str, db_path: str, force: bool) -> dict:
    schema_path = os.path.join(export_dir, "schema.sql")
    counts_path = os.path.join(export_dir, "_tables.json")
    if not os.path.isfile(schema_path):
        raise SystemExit("missing %s" % schema_path)
    if not os.path.isfile(counts_path):
        raise SystemExit("missing %s" % counts_path)
    if os.path.exists(db_path) and not force:
        raise SystemExit("refusing to overwrite %s (use --force)" % db_path)
    if os.path.exists(db_path):
        os.remove(db_path)

    with open(counts_path, encoding="utf-8") as f:
        all_expected = json.load(f)
    # sqlite_sequence is created implicitly by AUTOINCREMENT tables and cannot be
    # created or counted as a user table. Everything else must match exactly.
    expected = {t: v for t, v in all_expected.items() if not t.startswith("sqlite_")}
    with open(schema_path, encoding="utf-8") as f:
        schema_sql = f.read()
    statements = [s.strip() for s in schema_sql.split(";\n") if s.strip()]
    statements = [s for s in statements if not INTERNAL_TABLE.match(s)]
    # backup_export.py orders sqlite_master by type/name, so indexes can precede
    # their tables. Create tables first, then indexes, then everything else.
    def schema_rank(stmt):
        if re.match(r"(?is)^\s*CREATE\s+TABLE", stmt):
            return 0
        if re.match(r"(?is)^\s*CREATE\s+(UNIQUE\s+)?INDEX", stmt):
            return 1
        return 2
    statements.sort(key=schema_rank)
    con = sqlite3.connect(db_path)
    try:
        con.executescript(";\n".join(statements) + ";\n")
        restored = {}
        for table, want in sorted(expected.items()):
            path = os.path.join(export_dir, table + ".jsonl")
            if not os.path.isfile(path):
                restored[table] = 0
                continue
            rows = load_rows(path)
            for row in rows:
                cols = sorted(row)
                sql = "INSERT INTO %s (%s) VALUES (%s)" % (
                    quote(table),
                    ", ".join(quote(c) for c in cols),
                    ", ".join("?" for _ in cols),
                )
                con.execute(sql, [decode(row[c]) for c in cols])
            restored[table] = len(rows)
        con.commit()

        actual = {t: con.execute("SELECT COUNT(*) FROM %s" % quote(t)).fetchone()[0]
                  for t in expected}
    finally:
        con.close()

    return {"expected": expected, "restored": restored, "actual": actual}


def verify_records(db_path: str, key_path: str | None, keyring_path: str | None = None) -> dict:
    public = None
    keys = {}
    key_note = "no key supplied"
    if keyring_path:
        try:
            with open(keyring_path, encoding="utf-8") as f:
                doc = json.load(f)
            entries = doc.get("keys") if isinstance(doc, dict) else doc
            for entry in entries or []:
                if isinstance(entry, dict) and entry.get("key_id") and entry.get("public_key_b64"):
                    keys[str(entry["key_id"])] = entry
            key_note = "public keyring: %d keys" % len(keys)
        except Exception as e:
            key_note = "keyring unreadable: %s: %s" % (type(e).__name__, str(e)[:120])
    if key_path:
        try:
            from cryptography.hazmat.primitives import serialization

            with open(key_path, "rb") as f:
                raw = f.read()
            try:
                key = serialization.load_pem_private_key(raw, password=None)
                public = key.public_key()
                key_note = "private key"
            except Exception:
                public = serialization.load_pem_public_key(raw)
                key_note = "public key"
        except Exception as e:  # missing cryptography or unreadable key
            if not keys:
                key_note = "unverified: %s: %s" % (type(e).__name__, str(e)[:120])

    con = sqlite3.connect(db_path)
    try:
        rows = con.execute("SELECT id, record FROM verifications").fetchall()
    finally:
        con.close()

    total = len(rows)
    hashes_ok = signatures_ok = unverified = 0
    invalid = []
    for rid, record_text in rows:
        try:
            record = json.loads(record_text)
        except Exception:
            invalid.append({"id": rid, "reason": "record is not JSON"})
            continue

        signed = copy.deepcopy(record)
        signed.pop("signature", None)
        if isinstance(signed.get("evidence"), dict):
            signed["evidence"].pop("raw", None)  # raw evidence is added after signing

        hashed = copy.deepcopy(signed)
        if isinstance(hashed.get("evidence"), dict):
            hashed["evidence"].pop("sha256", None)
        want = hashlib.sha256(canonical(hashed)).hexdigest()
        got = (record.get("evidence") or {}).get("sha256")
        if want != got:
            invalid.append({"id": rid, "reason": "evidence sha256 mismatch"})
            continue
        hashes_ok += 1

        sig = record.get("signature") or {}
        entry = keys.get(str(sig.get("key_id") or ""))
        if entry:
            try:
                from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

                ring_public = Ed25519PublicKey.from_public_bytes(
                    base64.b64decode(entry["public_key_b64"]))
                ring_public.verify(base64.b64decode(sig.get("value") or ""), canonical(signed))
                signatures_ok += 1
            except Exception as e:
                invalid.append({"id": rid, "reason": "signature keyring: %s" % type(e).__name__})
        elif sig.get("alg") != "Ed25519" or public is None:
            unverified += 1
            continue
        else:
            try:
                public.verify(base64.b64decode(sig.get("value") or ""), canonical(signed))
                signatures_ok += 1
            except Exception as e:
                invalid.append({"id": rid, "reason": "signature: %s" % type(e).__name__})

    return {
        "total": total,
        "hashes_ok": hashes_ok,
        "signatures_ok": signatures_ok,
        "unverified": unverified,
        "invalid": invalid,
        "key": key_note,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("export_dir")
    ap.add_argument("db_path")
    ap.add_argument("--key", default=None)
    ap.add_argument("--keyring", default=None,
                    help="public verification_keys.json; verifies active and retired keys")
    ap.add_argument("--require-signatures", action="store_true",
                    help="fail when any record has no usable Ed25519 signature")
    ap.add_argument("--min-verifications", type=int, default=1)
    ap.add_argument("--allow-empty", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--payments-db", default=None,
                    help="also restore export/payments into this new SQLite DB")
    args = ap.parse_args(argv)

    result = restore(args.export_dir, args.db_path, args.force)
    mismatched = [t for t in result["expected"] if result["actual"].get(t) != result["expected"][t]]
    checks = verify_records(args.db_path, args.key, args.keyring)

    ok = not mismatched and not checks["invalid"]
    if args.require_signatures and checks["unverified"]:
        ok = False
    if not args.allow_empty and checks["total"] < args.min_verifications:
        ok = False

    out = {
        "ok": ok,
        "db": args.db_path,
        "tables": result["actual"],
        "expected_tables": result["expected"],
        "mismatched_tables": mismatched,
        "total_rows": sum(result["actual"].values()),
        "verifications": checks,
    }
    if args.payments_db:
        payments_dir = os.path.join(args.export_dir, "payments")
        if not os.path.isfile(os.path.join(payments_dir, "_tables.json")):
            raise SystemExit("missing payments backup: %s" % payments_dir)
        pay = restore(payments_dir, args.payments_db, args.force)
        pay_mismatched = [t for t in pay["expected"]
                          if pay["actual"].get(t) != pay["expected"][t]]
        con = sqlite3.connect(args.payments_db)
        try:
            quick_check = con.execute("PRAGMA quick_check").fetchone()[0]
            fk_violations = list(con.execute("PRAGMA foreign_key_check"))
        finally:
            con.close()
        pay_ok = not pay_mismatched and quick_check == "ok" and not fk_violations
        ok = ok and pay_ok
        out["ok"] = ok
        out["payments"] = {
            "db": args.payments_db,
            "tables": pay["actual"],
            "mismatched_tables": pay_mismatched,
            "quick_check": quick_check,
            "foreign_key_violations": fk_violations,
        }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
