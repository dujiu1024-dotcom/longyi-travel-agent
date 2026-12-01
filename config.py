"""Runtime configuration.

Everything that depends on the machine or domain is read from the environment.
Local development stays on relative URLs, so the site keeps working without a
public host while the server is being prepared.
"""
import os

HERE = os.path.dirname(os.path.abspath(__file__))


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip().rstrip("/")


# Public origin, e.g. https://agent.example.com. Empty until the server exists.
PUBLIC_BASE_URL = _env("PUBLIC_BASE_URL")
# Kept for compatibility with the old Netlify front door.
INBOUND_URL = _env("INBOUND_URL", "https://longyi-travel-agent.netlify.app")
LIVE_URL = _env("LIVE_URL")
# Where the old GitHub Pages site lives; used only for canonical fallbacks.
SITE_BASE_URL = _env("SITE_BASE_URL", "https://dujiu1024-dotcom.github.io/longyi-travel-agent")

SIGNING_KEY_PATH = _env(
    "VERIFICATION_KEY_PATH", os.path.join(HERE, "data", "verification_key.pem")
)
VERIFY_HANDSHAKE = _env("VERIFY_HANDSHAKE", "0") == "1"
PORT = int(os.environ.get("PORT", "8000") or 8000)
DB_PATH = os.environ.get("AGENT_DB_PATH") or os.path.join(HERE, "data", "agent.db")


def public_base() -> str:
    """Absolute base used inside machine-readable records and A2A replies."""
    return PUBLIC_BASE_URL or f"http://127.0.0.1:{PORT}"


def site_base() -> str:
    return PUBLIC_BASE_URL or SITE_BASE_URL


def absolute(path: str) -> str:
    path = "/" + path.lstrip("/")
    return public_base().rstrip("/") + path
