#!/usr/bin/env python3
"""Rotate the Ed25519 verification signing key without invalidating old records.

The new private key is stored with the same scheme as deploy/backup.sh:
AES-256-CBC + PBKDF2 (200000 iterations) + salt, with the passphrase read from a
0600 file.  The old public key is kept in a keyring so records signed before the
rotation still verify by their own `signature.key_id`.

This script does not deploy anything. Run it, then deploy the code that can read
the encrypted key and the keyring.

Example:
  python3 deploy/rotate_key.py \
    --old-key /srv/longyi-travel-agent-app/data/verification_key.pem \
    --out-enc /etc/longyi/verification_key.pem.enc \
    --pass-file /etc/longyi/verification-key.pass --create-pass \
    --keyring /srv/longyi-travel-agent-app/data/verification_keys.json \
    --old-key-archive /root/key-rotation/verification_key.old.pem.enc

Prints one JSON object: old_key_id, new_key_id and the paths written.
"""
import argparse
import base64
import datetime
import json
import os
import secrets
import subprocess
import sys
import tempfile

ITERATIONS = "200000"


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def key_id_for(public_raw: bytes) -> str:
    import hashlib
    return hashlib.sha256(public_raw).hexdigest()[:16]


def load_private(path: str, password: bytes | None = None):
    from cryptography.hazmat.primitives import serialization
    with open(path, "rb") as f:
        return serialization.load_pem_private_key(f.read(), password=password)


def public_raw_of(private) -> bytes:
    from cryptography.hazmat.primitives import serialization
    return private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )


def private_pem_of(private) -> bytes:
    from cryptography.hazmat.primitives import serialization
    return private.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def encrypt_pem(pem: bytes, out_path: str, pass_file: str) -> str:
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    fd, tmp_in = tempfile.mkstemp(prefix=".rotate-plain-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(pem)
        os.chmod(tmp_in, 0o600)
        tmp_out = out_path + ".tmp"
        subprocess.run(
            ["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", ITERATIONS, "-salt",
             "-in", tmp_in, "-out", tmp_out, "-pass", "file:" + pass_file],
            check=True, capture_output=True,
        )
        os.chmod(tmp_out, 0o600)
        os.replace(tmp_out, out_path)
    finally:
        try:
            os.unlink(tmp_in)
        except OSError:
            pass
    return out_path


def decrypt_pem(path: str, pass_file: str) -> bytes:
    proc = subprocess.run(
        ["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", ITERATIONS,
         "-in", path, "-pass", "file:" + pass_file],
        check=True, capture_output=True,
    )
    return proc.stdout


def read_keyring(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except FileNotFoundError:
        return {}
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


def write_keyring(path: str, keys: dict) -> str:
    entries = [e for e in keys.values() if isinstance(e, dict) and e.get("key_id")]
    entries.sort(key=lambda e: (e.get("status") != "active", e.get("created_at") or ""))
    doc = {"schema": "longyi.verification-keyring/v1", "keys": entries}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    return path


def entry_for(public_raw: bytes, status: str, created_at: str,
              retired_at: str = "") -> dict:
    return {
        "alg": "Ed25519",
        "key_id": key_id_for(public_raw),
        "public_key_b64": base64.b64encode(public_raw).decode(),
        "public_key_hex": public_raw.hex(),
        "status": status,
        "created_at": created_at,
        **({"retired_at": retired_at} if retired_at else {}),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--old-key", required=True, help="current plaintext PEM private key")
    ap.add_argument("--out-enc", required=True, help="encrypted PEM output for the new key")
    ap.add_argument("--pass-file", required=True, help="passphrase file (created with --create-pass)")
    ap.add_argument("--create-pass", action="store_true", help="create the passphrase file if absent")
    ap.add_argument("--keyring", required=True, help="public keyring JSON (old + new keys)")
    ap.add_argument("--old-key-archive", default="", help="optional encrypted archive of the old key")
    ap.add_argument("--force", action="store_true", help="overwrite an existing encrypted key")
    args = ap.parse_args(argv)

    if os.path.exists(args.out_enc) and not args.force:
        raise SystemExit("refusing to overwrite %s (use --force)" % args.out_enc)

    if args.create_pass and not os.path.exists(args.pass_file):
        os.makedirs(os.path.dirname(args.pass_file), exist_ok=True)
        fd = os.open(args.pass_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(secrets.token_urlsafe(48) + "\n")
    if not os.path.isfile(args.pass_file):
        raise SystemExit("passphrase file not found: %s" % args.pass_file)
    os.chmod(args.pass_file, 0o600)

    old_private = load_private(args.old_key)
    old_raw = public_raw_of(old_private)
    old_kid = key_id_for(old_raw)

    keys = read_keyring(args.keyring)
    for entry in keys.values():
        if entry.get("status") == "active":
            entry["status"] = "retired"
            entry.setdefault("retired_at", now_iso())
    old_entry = dict(keys.get(old_kid) or {})
    old_entry.update(entry_for(old_raw, "retired",
                               old_entry.get("created_at") or now_iso(),
                               old_entry.get("retired_at") or now_iso()))
    keys[old_kid] = old_entry

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    new_private = Ed25519PrivateKey.generate()
    new_raw = public_raw_of(new_private)
    new_kid = key_id_for(new_raw)
    encrypt_pem(private_pem_of(new_private), args.out_enc, args.pass_file)

    # Prove the archive decrypts to the same key before touching the keyring.
    from cryptography.hazmat.primitives import serialization
    check = serialization.load_pem_private_key(
        decrypt_pem(args.out_enc, args.pass_file), password=None)
    if public_raw_of(check) != new_raw:
        raise SystemExit("verification failed: encrypted key does not round-trip")

    keys[new_kid] = entry_for(new_raw, "active", now_iso())
    write_keyring(args.keyring, keys)

    if args.old_key_archive:
        encrypt_pem(private_pem_of(old_private), args.old_key_archive, args.pass_file)

    print(json.dumps({
        "ok": True,
        "old_key_id": old_kid,
        "new_key_id": new_kid,
        "encrypted_key": args.out_enc,
        "passphrase_file": args.pass_file,
        "keyring": args.keyring,
        "old_key_archive": args.old_key_archive or None,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
