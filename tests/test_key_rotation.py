"""Key rotation: encrypted key storage and per-key-id verification.

The old public key must stay usable after the active private key is replaced.
These tests do not touch the live key or database.
"""
import base64
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

os.environ.setdefault("PUBLIC_BASE_URL", "https://agent.test")

import config  # noqa: E402
import verification  # noqa: E402


def card(url, name="Peer"):
    return {
        "name": name,
        "card_url": url,
        "endpoint": url,
        "exchange": "sent",
        "exchanged_at": "2026-12-02T00:00:00Z",
        "first_seen": "2026-12-02T00:00:00Z",
        "last_seen": "2026-12-02T00:00:00Z",
    }


def new_private():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    return Ed25519PrivateKey.generate()


def public_raw(private):
    from cryptography.hazmat.primitives import serialization
    return private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw)


def write_pem(private, path):
    from cryptography.hazmat.primitives import serialization
    with open(path, "wb") as f:
        f.write(private.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption()))


class KeyRotationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.saved = (config.SIGNING_KEY_PATH, config.SIGNING_KEY_ENC_PATH,
                      config.SIGNING_KEY_PASSPHRASE_FILE, config.SIGNING_KEYRING_PATH,
                      config.SIGNING_KEY_ENCRYPTED)
        config.SIGNING_KEY_PATH = os.path.join(self.dir, "key.pem")
        config.SIGNING_KEY_ENC_PATH = os.path.join(self.dir, "key.pem.enc")
        config.SIGNING_KEY_PASSPHRASE_FILE = os.path.join(self.dir, "key.pass")
        config.SIGNING_KEYRING_PATH = os.path.join(self.dir, "keys.json")
        config.SIGNING_KEY_ENCRYPTED = False
        verification._KEY_CACHE.clear()

    def tearDown(self):
        (config.SIGNING_KEY_PATH, config.SIGNING_KEY_ENC_PATH,
         config.SIGNING_KEY_PASSPHRASE_FILE, config.SIGNING_KEYRING_PATH,
         config.SIGNING_KEY_ENCRYPTED) = self.saved
        verification._KEY_CACHE.clear()
        self.tmp.cleanup()

    def test_encrypted_key_roundtrip(self):
        private = new_private()
        write_pem(private, config.SIGNING_KEY_PATH)
        with open(config.SIGNING_KEY_PASSPHRASE_FILE, "w", encoding="utf-8") as f:
            f.write("test-passphrase\n")
        os.chmod(config.SIGNING_KEY_PASSPHRASE_FILE, 0o600)

        expected = verification.key_id_for(public_raw(private))
        with open(config.SIGNING_KEY_PATH, "rb") as f:
            verification.encrypt_private_pem(
                f.read(), config.SIGNING_KEY_ENC_PATH,
                config.SIGNING_KEY_PASSPHRASE_FILE)
        self.assertEqual(os.stat(config.SIGNING_KEY_ENC_PATH).st_mode & 0o777, 0o600)

        config.SIGNING_KEY_ENCRYPTED = True
        verification._KEY_CACHE.clear()
        self.assertEqual(verification._load_key()[3], expected)

        rec = verification.build_record(card("https://encrypted.test/card.json"))
        self.assertEqual(rec["signature"]["key_id"], expected)
        self.assertTrue(verification.verify_record(rec, {expected: {
            "key_id": expected, "alg": "Ed25519",
            "public_key_b64": base64.b64encode(public_raw(private)).decode(),
            "status": "active"}})["ok"])

    def test_missing_encrypted_key_is_fatal(self):
        config.SIGNING_KEY_ENCRYPTED = True
        verification._KEY_CACHE.clear()
        with self.assertRaises(RuntimeError):
            verification._load_key()

    def test_retired_and_active_keys_verify_by_key_id(self):
        old = new_private()
        new = new_private()
        old_raw, new_raw = public_raw(old), public_raw(new)
        old_kid, new_kid = verification.key_id_for(old_raw), verification.key_id_for(new_raw)

        verification.write_keyring({
            old_kid: {"alg": "Ed25519", "key_id": old_kid,
                      "public_key_b64": base64.b64encode(old_raw).decode(),
                      "public_key_hex": old_raw.hex(), "status": "retired",
                      "created_at": "2026-12-01T00:00:00Z",
                      "retired_at": "2026-12-02T00:00:00Z"},
            new_kid: {"alg": "Ed25519", "key_id": new_kid,
                      "public_key_b64": base64.b64encode(new_raw).decode(),
                      "public_key_hex": new_raw.hex(), "status": "active",
                      "created_at": "2026-12-02T00:00:00Z"},
        })

        write_pem(old, config.SIGNING_KEY_PATH)
        verification._KEY_CACHE.clear()
        old_rec = verification.build_record(card("https://old.test/card.json"))

        write_pem(new, config.SIGNING_KEY_PATH)
        verification._KEY_CACHE.clear()
        new_rec = verification.build_record(card("https://new.test/card.json"))

        self.assertEqual(old_rec["signature"]["key_id"], old_kid)
        self.assertEqual(new_rec["signature"]["key_id"], new_kid)
        old_result = verification.verify_record(old_rec)
        new_result = verification.verify_record(new_rec)
        self.assertTrue(old_result["ok"], old_result)
        self.assertTrue(new_result["ok"], new_result)
        self.assertEqual(old_result["status"], "retired")
        self.assertEqual(new_result["status"], "active")

        doc = verification.public_key_doc()
        self.assertEqual(doc["key_id"], new_kid)
        self.assertIn(old_kid, doc["retired_key_ids"])
        self.assertEqual({k["key_id"] for k in doc["keys"]}, {old_kid, new_kid})

    def test_unknown_key_id_does_not_fall_back_to_active(self):
        private = new_private()
        write_pem(private, config.SIGNING_KEY_PATH)
        verification._KEY_CACHE.clear()
        rec = verification.build_record(card("https://unknown.test/card.json"))
        rec["signature"]["key_id"] = "0000000000000000"
        result = verification.verify_record(rec)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "unknown key_id")

    def test_tampered_record_fails(self):
        private = new_private()
        write_pem(private, config.SIGNING_KEY_PATH)
        verification._KEY_CACHE.clear()
        rec = verification.build_record(card("https://tamper.test/card.json"))
        rec["subject"]["name"] = "Tampered"
        result = verification.verify_record(rec)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "evidence sha256 mismatch")


if __name__ == "__main__":
    unittest.main()
