#!/usr/bin/env python3
"""Independent signature gate for a published verification record.

`smoke.sh` used to prove only that /api/verifications.json returned rows and
that a record carried a key_id.  That cannot catch a corrupted record, a wrong
key or a page that prints a different status.  This script takes one real
record and verifies it end to end:

    GET /api/verifications.json?limit=...   pick a signed record
    GET /api/verifications/<id>.json        full record as published
    GET /.well-known/verification-key.json  public key named by key_id
    recompute evidence SHA-256 and the Ed25519 signature locally
    GET /v/<id>                             page must show the same status

Exit codes: 0 = one record verified and its page agrees, 1 = the gate failed
(the caller rolls the release back).  It reads only public HTTP surfaces; it
does not open the database or import server.py.

Usage:
    verify_record.py --base https://longyiagent.online \
        --status-module /srv/longyi-travel-agent-app --status-module /srv/longyi-travel-agent-src
"""
import argparse
import base64
import copy
import hashlib
import html
import importlib.util
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

UA = "LongyiReleaseGate/1.0 (+signature smoke)"
# Fields the server adds to the published record *after* signing.  They are not
# covered by the signature, so a verifier has to drop them before canonicalising.
UNSIGNED_ADDITIONS = ("citation", "snapshot")
# evidence.raw is attached after signing; evidence.sha256 is blanked when the
# hash of the signed body is computed.
POST_SIGN_FIELDS = ("raw",)


def canonical(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def fetch(url: str, timeout: float, retries: int = 1, accept: str = "*/*") -> str:
    last = None
    for attempt in range(max(1, retries)):
        if attempt:
            time.sleep(1)
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept,
                                                   "Cache-Control": "no-cache"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001 - report the last transport error
            last = e
    raise RuntimeError("%s: %s: %s" % (url, type(last).__name__, last))


def fetch_json(url: str, timeout: float, retries: int = 1) -> dict:
    return json.loads(fetch(url, timeout, retries, "application/json"))


def signed_view(record: dict):
    """Return (signed, hashed): the exact bodies covered by the signature."""
    signed = copy.deepcopy(record)
    signed.pop("signature", None)
    for key in UNSIGNED_ADDITIONS:
        signed.pop(key, None)
    if isinstance(signed.get("evidence"), dict):
        for key in POST_SIGN_FIELDS:
            signed["evidence"].pop(key, None)
    hashed = copy.deepcopy(signed)
    if isinstance(hashed.get("evidence"), dict):
        hashed["evidence"].pop("sha256", None)
    return signed, hashed


def verify_signature(record: dict, keydoc: dict):
    """Return (ok, reason, key_id) for one published record."""
    sig = record.get("signature") or {}
    kid = str(sig.get("key_id") or "")
    if sig.get("alg") != "Ed25519":
        return False, "signature algorithm is %r, not Ed25519" % sig.get("alg"), kid
    keys = {str(e.get("key_id")): e for e in (keydoc.get("keys") or [])
            if isinstance(e, dict) and e.get("key_id")}
    entry = keys.get(kid)
    if entry is None and str(keydoc.get("key_id") or "") == kid and keydoc.get("public_key_b64"):
        entry = keydoc
    if entry is None:
        return False, "key_id %s is not published in /.well-known/verification-key.json" % (kid or "<empty>"), kid
    signed, hashed = signed_view(record)
    got = str((record.get("evidence") or {}).get("sha256") or "")
    want = hashlib.sha256(canonical(hashed)).hexdigest()
    if got != want:
        return False, "evidence sha256 mismatch: recomputed %s, record says %s" % (want[:16], got[:16] or "<empty>"), kid
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        public = Ed25519PublicKey.from_public_bytes(base64.b64decode(entry["public_key_b64"]))
        public.verify(base64.b64decode(sig.get("value") or ""), canonical(signed))
    except ModuleNotFoundError:
        return False, "cryptography is not installed; the signature gate cannot run", kid
    except Exception as e:  # noqa: BLE001 - any failure is a failed gate
        return False, "Ed25519 signature does not verify (%s: %s)" % (type(e).__name__, str(e)[:120]), kid
    return True, "", kid


def load_status_module(dirs):
    """Import the site's status.py so the page check uses its vocabulary."""
    for directory in dirs:
        if not directory:
            continue
        path = os.path.join(directory, "status.py")
        if not os.path.isfile(path):
            continue
        spec = importlib.util.spec_from_file_location("longyi_release_gate_status", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module, path
    return None, ""


def status_block(page: str) -> str:
    match = re.search(r'<div class="stats">(.*?)<p class="lede"', page, re.S)
    return match.group(1) if match else ""


def check_page_status(page: str, record: dict, vstatus):
    """Return (ok, reason, status_key) for the rendered /v/<id> page."""
    check = record.get("check") or {}
    raw = str(check.get("status") or "")
    if raw and raw not in vstatus.STATUS and raw not in vstatus.LEGACY:
        return False, "record status %r is not in status.py" % raw, raw
    key = vstatus.key(raw or check.get("result"))
    meta = vstatus.meta(key)
    rid = str(record.get("id") or "")
    if rid and rid not in page:
        return False, "page does not carry record id %s" % rid, key
    block = status_block(page)
    if not block:
        return False, "page has no status block", key
    if "<b>%s</b>" % html.escape(meta["zh"]) not in block:
        return False, "page status label is not %r (record status %s)" % (meta["zh"], key), key
    if 'data-en="%s"' % key not in block:
        return False, "page does not declare status key %r" % key, key
    return True, "", key


def tamper_self_test() -> bool:
    """Prove the verifier rejects changed evidence and a wrong signature."""
    import base64 as b64
    import cryptography.hazmat.primitives.serialization as serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    kid = "self-test"
    record = {
        "id": "v_selftest", "subject": {"url": "https://example.test/card.json"},
        "check": {"status": "verified", "result": "verified"},
        "evidence": {"sha256": ""}, "signature": {"alg": "Ed25519", "key_id": kid, "value": ""},
        "citation": {"html": "added after signing"},
    }
    _, hashed = signed_view(record)
    record["evidence"]["sha256"] = hashlib.sha256(canonical(hashed)).hexdigest()
    signed, _ = signed_view(record)
    record["signature"]["value"] = b64.b64encode(private.sign(canonical(signed))).decode()
    keydoc = {"keys": [{"key_id": kid, "public_key_b64": b64.b64encode(public).decode()}]}
    if not verify_signature(record, keydoc)[0]:
        return False
    changed = copy.deepcopy(record)
    changed["evidence"]["excerpt"] = "tampered"
    if verify_signature(changed, keydoc)[0]:
        return False
    wrong = copy.deepcopy(record)
    wrong["signature"]["value"] = b64.b64encode(Ed25519PrivateKey.generate().sign(b"wrong")).decode()
    return not verify_signature(wrong, keydoc)[0]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="verify one published verification record")
    parser.add_argument("--self-test-tamper", action="store_true",
                        help="run the local positive/tamper self-test and exit")
    parser.add_argument("--base", default=os.environ.get("SMOKE_BASE") or "https://longyiagent.online")
    parser.add_argument("--status-module", action="append", default=[],
                        help="directory holding the site's status.py (repeatable)")
    parser.add_argument("--timeout", type=float, default=15.0)
    parser.add_argument("--attempts", type=int, default=8,
                        help="try at most this many signed records before failing")
    args = parser.parse_args(argv)
    if args.self_test_tamper:
        ok = tamper_self_test()
        print("PASS tamper self-test" if ok else "FAIL tamper self-test")
        return 0 if ok else 1
    base = args.base.rstrip("/")

    try:
        listing = fetch_json(base + "/api/verifications.json?limit=20", args.timeout)
        keydoc = fetch_json(base + "/.well-known/verification-key.json", args.timeout, retries=2)
    except Exception as e:  # noqa: BLE001
        print("FAIL cannot read verification listing or key document: %s" % e)
        return 1
    rows = [r for r in (listing.get("records") or []) if isinstance(r, dict)]
    if not rows:
        print("FAIL no verification records published at %s/api/verifications.json" % base)
        return 1

    vstatus, status_path = load_status_module(args.status_module)
    if vstatus is None:
        print("FAIL status.py not found in %s; cannot bind the page status to the record"
              % (", ".join(d for d in args.status_module if d) or "<no --status-module>"))
        return 1

    candidates = [r for r in rows if str((r.get("signature") or {}).get("alg")) == "Ed25519"]
    if not candidates:
        algs = sorted({str((r.get("signature") or {}).get("alg")) for r in rows})
        print("FAIL no Ed25519 record in the newest %d records (found algorithms: %s); "
              "an HMAC record cannot be publicly verified" % (len(rows), ", ".join(algs)))
        return 1

    reasons = []
    for row in candidates[: max(1, args.attempts)]:
        rid = str(row.get("id") or "")
        if not rid:
            reasons.append("record without id")
            continue
        try:
            record = fetch_json("%s/api/verifications/%s.json" % (base, rid), args.timeout)
        except Exception as e:  # noqa: BLE001
            reasons.append("%s: cannot fetch record: %s" % (rid, e))
            continue
        ok, reason, kid = verify_signature(record, keydoc)
        if not ok:
            reasons.append("%s: %s" % (rid, reason))
            continue
        try:
            page = fetch(base + "/v/" + rid, args.timeout, retries=3, accept="text/html")
        except Exception as e:  # noqa: BLE001
            reasons.append("%s: cannot fetch page: %s" % (rid, e))
            continue
        ok, reason, key = check_page_status(page, record, vstatus)
        if not ok:
            # A valid signature with a page that shows another status is a
            # release blocker, not a transient; do not hide it behind a retry.
            print("FAIL %s: %s" % (rid, reason))
            return 1
        evidence = str((record.get("evidence") or {}).get("sha256") or "")
        print("PASS signature+status: record %s, key %s, status %s, evidence %s"
              % (rid, kid, key, evidence[:16]))
        print("  evidence sha256 recomputed, Ed25519 signature verified with the key "
              "published for %s, /v/%s shows status %r from %s"
              % (kid, rid, key, status_path))
        return 0

    print("FAIL no published record verified (%d attempt(s)): %s"
          % (len(reasons), "; ".join(reasons[-3:]) or "no candidate"))
    return 1


if __name__ == "__main__":
    sys.exit(main())
