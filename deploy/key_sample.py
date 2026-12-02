#!/usr/bin/env python3
"""Verify verification records by the key id they name.

Two uses:
  * sample the requested number of records signed before and after a rotation;
  * `--all` re-verify every record in the live database (post-deploy regression).

The pre-rotation set comes from a snapshot taken before the deploy, because
re-checks replace rows in the live table.  Verification uses the public keyring,
so old records verify with the retired key and new records with the active key.

Example:
  python3 deploy/key_sample.py --db /srv/.../data/agent.db \
    --keyring /srv/.../data/verification_keys.json \
    --pre-snapshot /root/key-rotation/pre_records.json \
    --old-key-id 65e40f195157674e --new-key-id <new> --n 100 --seed 20261202 --all
"""
import argparse
import base64
import copy
import hashlib
import json
import random
import sqlite3
import sys


def canonical(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def read_keyring(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        doc = json.load(f)
    keys = doc.get("keys") if isinstance(doc, dict) else None
    out = {}
    if isinstance(keys, list):
        for entry in keys:
            if isinstance(entry, dict) and entry.get("key_id") and entry.get("public_key_b64"):
                out[str(entry["key_id"])] = entry
    elif isinstance(keys, dict):
        for kid, entry in keys.items():
            if isinstance(entry, dict) and entry.get("public_key_b64"):
                entry = dict(entry)
                entry.setdefault("key_id", str(kid))
                out[str(kid)] = entry
    return out


def records_from_db(path: str) -> list:
    con = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    try:
        rows = con.execute("SELECT record FROM verifications ORDER BY id").fetchall()
    finally:
        con.close()
    out = []
    for (raw,) in rows:
        try:
            out.append(json.loads(raw))
        except Exception:
            pass
    return out


def records_from_snapshot(path: str) -> list:
    with open(path, encoding="utf-8") as f:
        doc = json.load(f)
    if isinstance(doc, dict):
        doc = doc.get("records") or []
    return [r for r in doc if isinstance(r, dict)]


def verify_one(record: dict, keys: dict) -> dict:
    sig = record.get("signature") or {}
    kid = str(sig.get("key_id") or "")
    if sig.get("alg") != "Ed25519":
        return {"ok": False, "key_id": kid, "reason": "unsupported algorithm"}
    entry = keys.get(kid)
    if not entry:
        return {"ok": False, "key_id": kid, "reason": "unknown key_id"}
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        public = Ed25519PublicKey.from_public_bytes(base64.b64decode(entry["public_key_b64"]))
        signed = copy.deepcopy(record)
        signed.pop("signature", None)
        if isinstance(signed.get("evidence"), dict):
            signed["evidence"].pop("raw", None)
        hashed = copy.deepcopy(signed)
        if isinstance(hashed.get("evidence"), dict):
            hashed["evidence"].pop("sha256", None)
        if hashlib.sha256(canonical(hashed)).hexdigest() != (record.get("evidence") or {}).get("sha256"):
            return {"ok": False, "key_id": kid, "reason": "evidence sha256 mismatch"}
        public.verify(base64.b64decode(sig.get("value") or ""), canonical(signed))
    except Exception as e:
        return {"ok": False, "key_id": kid, "reason": "%s: %s" % (type(e).__name__, str(e)[:120])}
    return {"ok": True, "key_id": kid}


def sample(records: list, n: int, seed: int) -> list:
    ordered = sorted(records, key=lambda r: str(r.get("id") or ""))
    if len(ordered) <= n:
        return ordered
    return random.Random(seed).sample(ordered, n)


def check_batch(records: list, keys: dict) -> dict:
    failures = []
    passed = 0
    for rec in records:
        result = verify_one(rec, keys)
        if result["ok"]:
            passed += 1
        else:
            failures.append({"id": rec.get("id"), "key_id": result.get("key_id"),
                             "reason": result.get("reason")})
    return {"sampled": len(records), "passed": passed,
            "failed": len(failures), "failures": failures[:20],
            "ids": [r.get("id") for r in records]}


def by_key(records: list) -> dict:
    out = {}
    for rec in records:
        kid = str((rec.get("signature") or {}).get("key_id") or "")
        out[kid] = out.get(kid, 0) + 1
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", required=True, help="live agent.db")
    ap.add_argument("--keyring", required=True, help="public keyring JSON")
    ap.add_argument("--pre-snapshot", default="", help="records captured before rotation")
    ap.add_argument("--old-key-id", default="")
    ap.add_argument("--new-key-id", default="")
    ap.add_argument("--n", type=int, default=100)
    ap.add_argument("--seed", type=int, default=20261202)
    ap.add_argument("--all", action="store_true", help="also verify every live record")
    ap.add_argument("--out", default="", help="write the JSON result here")
    args = ap.parse_args(argv)

    keys = read_keyring(args.keyring)
    live = records_from_db(args.db)
    result = {
        "ok": True,
        "seed": args.seed,
        "keyring_key_ids": sorted(keys),
        "live_records": len(live),
        "live_by_key": by_key(live),
    }

    def run_batch(records, label):
        batch = check_batch(records, keys)
        result[label] = batch
        if batch["failed"]:
            result["ok"] = False

    pre = records_from_snapshot(args.pre_snapshot) if args.pre_snapshot else []
    if args.pre_snapshot:
        old = pre
        if args.old_key_id:
            old = [r for r in pre if str((r.get("signature") or {}).get("key_id")) == args.old_key_id]
        result["pre_available"] = len(old)
        run_batch(sample(old, args.n, args.seed), "pre_rotation")

    if args.new_key_id:
        post = [r for r in live if str((r.get("signature") or {}).get("key_id")) == args.new_key_id]
        result["post_available"] = len(post)
        run_batch(sample(post, args.n, args.seed), "post_rotation")

    if args.all:
        # Verify every pre-rotation record (even rows later replaced in the live
        # table) plus every current row: old and new key ids both get covered.
        full = list(live) + list(pre)
        run_batch(sorted(full, key=lambda r: (str(r.get("id") or ""),
                                              str((r.get("signature") or {}).get("key_id") or ""))),
                  "full_regression")

    text = json.dumps(result, ensure_ascii=False, indent=2)
    print(text)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
