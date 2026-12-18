"""Runtime configuration.

Everything that depends on the machine or domain is read from the environment.
Local development stays on relative URLs, so the site keeps working without a
public host while the server is being prepared.
"""
import json
import os
import sys
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip().rstrip("/")


# Public origin, e.g. https://agent.example.com. Empty until the server exists.
PUBLIC_BASE_URL = _env("PUBLIC_BASE_URL")
# Kept for compatibility with the old Netlify front door.
INBOUND_URL = _env("INBOUND_URL", "https://longyiagent.online")
LIVE_URL = _env("LIVE_URL")
# Public site origin used for canonical fallbacks when PUBLIC_BASE_URL is unset.
SITE_BASE_URL = _env("SITE_BASE_URL", "https://longyiagent.online")

SIGNING_KEY_PATH = _env(
    "VERIFICATION_KEY_PATH", os.path.join(HERE, "data", "verification_key.pem")
)
# The active signing key is stored encrypted (AES-256-CBC + PBKDF2, same format as
# deploy/backup.sh) and is only decrypted in memory.  Under systemd the encrypted
# key and its passphrase are exposed through LoadCredential; CREDENTIALS_DIRECTORY
# is then set by systemd and both files stay 0600 root at rest.
_CREDENTIALS_DIR = os.environ.get("CREDENTIALS_DIRECTORY") or ""
SIGNING_KEY_ENC_PATH = _env(
    "VERIFICATION_KEY_ENC_PATH",
    os.path.join(_CREDENTIALS_DIR, "verification-key.pem.enc") if _CREDENTIALS_DIR
    else os.path.join(HERE, "data", "verification_key.pem.enc"),
)
SIGNING_KEY_PASSPHRASE_FILE = _env(
    "VERIFICATION_KEY_PASSPHRASE_FILE",
    os.path.join(_CREDENTIALS_DIR, "verification-key.pass") if _CREDENTIALS_DIR else "",
)
SIGNING_KEYRING_PATH = _env(
    "VERIFICATION_KEYRING_PATH", os.path.join(HERE, "data", "verification_keys.json")
)
# True when the process was told (explicitly or by systemd) to use an encrypted
# key.  In that mode a missing key is fatal instead of silently generating a new
# plaintext one and invalidating every existing record.
SIGNING_KEY_ENCRYPTED = bool(
    os.environ.get("VERIFICATION_KEY_ENC_PATH") or _CREDENTIALS_DIR
)
VERIFY_HANDSHAKE = _env("VERIFY_HANDSHAKE", "0") == "1"
LONGYI_ENV = _env("LONGYI_ENV", "")


def production_mode() -> bool:
    """Fail-closed production detector; local/test runners may use temp keys."""
    if LONGYI_ENV in ("production", "prod"):
        return True
    if LONGYI_ENV in ("test", "testing", "development", "dev"):
        return False
    if "unittest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ:
        return False
    host = (urllib.parse.urlparse(PUBLIC_BASE_URL).hostname or "").lower()
    return PUBLIC_BASE_URL.startswith("https://") and bool(host) and host not in (
        "agent.test", "localhost", "127.0.0.1") and not host.endswith((".test", ".invalid"))
# Internal sales/ops endpoints. Keep this separate from payment and signing keys.
# The legacy probe secret is accepted only as a temporary compatibility fallback;
# production should set OPS_ADMIN_TOKEN explicitly.
OPS_ADMIN_TOKEN = _env("OPS_ADMIN_TOKEN")
OPS_ADMIN_TOKEN_PREVIOUS = _env("OPS_ADMIN_TOKEN_PREVIOUS")
PROBE_AUTH_SECRET = _env("PROBE_AUTH_SECRET")
# Set true only after all clients use OPS_ADMIN_TOKEN; disables the legacy fallback.
STRICT_OPS_TOKENS = os.environ.get("STRICT_OPS_TOKENS", "0") == "1"
# Dedicated key for privacy-preserving IP fingerprints. When unset, the web
# process derives a separate HMAC key from its signing private key. This is
# intentionally not the payment session secret or ops token.
IP_HASH_SECRET = _env("IP_HASH_SECRET")
PORT = int(os.environ.get("PORT", "8000") or 8000)
DB_PATH = os.environ.get("AGENT_DB_PATH") or os.path.join(HERE, "data", "agent.db")

# --- free-surface freshness lag -------------------------------------------
# The free surface is a mirror magnet: anything published there gets copied
# wholesale.  It therefore publishes nothing fresher than this many days; the
# paid skills sell the current record and its freshness.  0 disables the lag and
# restores latest-version behaviour everywhere (the rollback switch).
PUBLIC_SNAPSHOT_LAG_DAYS = int(os.environ.get("PUBLIC_SNAPSHOT_LAG_DAYS", "7") or 0)

# --- x402 paid skills (Base mainnet, USDC) --------------------------------
# The receive-only address is the only public half of the collection wallet.
# Its encrypted private key lives outside the app (see deploy/init_payment_wallet.py).
X402_PAY_ADDRESS = _env("X402_PAY_ADDRESS")
X402_NETWORK = _env("X402_NETWORK", "base")
X402_CHAIN_ID = int(_env("X402_CHAIN_ID", "8453") or 8453)
X402_ASSET = _env("X402_ASSET", "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913")
X402_ASSET_NAME = _env("X402_ASSET_NAME", "USD Coin")
X402_ASSET_VERSION = _env("X402_ASSET_VERSION", "2")
X402_PAYMENTS_DB = _env("X402_PAYMENTS_DB", os.path.join(HERE, "data", "payments.db"))
# HMAC key for X-PAYMENT-SESSION tokens.  Kept separate from every other secret.
X402_SESSION_SECRET = _env("X402_SESSION_SECRET")
X402_SESSION_TTL = int(_env("X402_SESSION_TTL", "86400") or 86400)
X402_CREDIT_TTL = int(_env("X402_CREDIT_TTL", "2592000") or 2592000)

# Third-party settlement.  This server never signs or broadcasts transfers: it
# forwards the payer's EIP-3009 authorization to a facilitator that submits it
# on-chain.  Empty URL disables paid settlement (paid routes return 503).
X402_FACILITATOR_URL = _env("X402_FACILITATOR_URL")
X402_FACILITATOR_TIMEOUT = int(_env("X402_FACILITATOR_TIMEOUT", "20") or 20)
X402_FACILITATOR_KEY_FILE = _env("X402_FACILITATOR_KEY_FILE")
X402_FACILITATOR_KEY_HEADER = _env("X402_FACILITATOR_KEY_HEADER", "Authorization")
X402_RPC_URL = _env("X402_RPC_URL", "https://mainnet.base.org")
X402_RECEIPT_TIMEOUT = int(_env("X402_RECEIPT_TIMEOUT", "60") or 60)
X402_CONFIRMATIONS_REQUIRED = int(_env("X402_CONFIRMATIONS_REQUIRED", "1") or 1)

# Visits that must not count as visitors: our own boxes, smoke tests and the
# owner's browser. The browser marks itself by opening /stats.html?me=<token>
# (or by carrying the own=1 cookie/localStorage flag); IPs and fingerprints are
# the fallback for requests that arrive before the marker is set.
SELF_IPS = {x.strip() for x in (os.environ.get("TRAFFIC_SELF_IPS") or "").split(",") if x.strip()} | {
    "43.130.59.73",      # this server
    "223.160.160.94",    # diagnostic machine (also the 5 fake Googlebot hits)
    "223.80.212.116",    # owner's home broadband
    "198.135.36.164",    # owner's Shinagawa proxy: ui-preview + python polling + owner browser
}
# Fingerprints are sha256(ip)[:12], the same value stored in traffic.jsonl.
SELF_FPS = {x.strip() for x in (os.environ.get("TRAFFIC_SELF_FPS") or "").split(",") if x.strip()}
# When set, ?me=<token> (or X-Own-Token) is the only way to mint the marker.
OWN_TOKEN = _env("TRAFFIC_OWN_TOKEN")
SELF_UA_NEEDLES = ("headlesschrome", "playwright", "longyi-smoke", "longyi-verify",
                   "longyinetworkcruiser", "longyiselfcheck", "ui-preview")

_AGENT_CARD_VERSION = None


def agent_card_version() -> str:
    """Published product/card version, never a page-local literal."""
    global _AGENT_CARD_VERSION
    if _AGENT_CARD_VERSION is None:
        _AGENT_CARD_VERSION = ""
        for rel in ("agent-card.json", os.path.join(".well-known", "agent-card.json")):
            try:
                with open(os.path.join(HERE, rel), encoding="utf-8") as f:
                    doc = json.load(f)
            except (OSError, ValueError):
                continue
            if isinstance(doc, dict) and doc.get("version"):
                _AGENT_CARD_VERSION = str(doc["version"])
                break
    return _AGENT_CARD_VERSION


def public_base() -> str:
    """Absolute base used inside machine-readable records and A2A replies."""
    return PUBLIC_BASE_URL or f"http://127.0.0.1:{PORT}"


def site_base() -> str:
    return PUBLIC_BASE_URL or SITE_BASE_URL


def absolute(path: str) -> str:
    path = "/" + path.lstrip("/")
    return public_base().rstrip("/") + path
