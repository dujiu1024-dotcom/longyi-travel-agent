"""Outbound URL guard.

Everything that fetches a URL supplied by a card, an index, a sitemap or an A2A
message goes through here first.  The rules are deliberately narrow:

* only http/https;
* only ports 80 and 443 (override with VERIFY_ALLOWED_PORTS for local tests);
* the literal host and *every* address it resolves to must be globally
  routable (no loopback, RFC1918, link-local, CGNAT, metadata, multicast...);
* redirects are re-validated hop by hop by the caller, never auto-followed.

`resolve()` is also used by the atlas so DNS lookups cannot hang a worker lap.
"""
import ipaddress
import os
import socket
import threading
from urllib.parse import urljoin, urlparse

DEFAULT_PORTS = (80, 443)
REDIRECT_CODES = (301, 302, 303, 307, 308)


def _configured_ports():
    raw = (os.environ.get("VERIFY_ALLOWED_PORTS") or "").strip()
    if not raw:
        return DEFAULT_PORTS
    out = []
    for part in raw.split(","):
        try:
            port = int(part.strip())
        except ValueError:
            continue
        if 0 < port < 65536:
            out.append(port)
    return tuple(out) or DEFAULT_PORTS


def _allow_local():
    # Kept for local development only; production must not set this.
    return os.environ.get("VERIFY_ALLOW_LOCAL") == "1"


def is_public_ip(value) -> bool:
    try:
        ip = ipaddress.ip_address(str(value))
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_global) and not ip.is_multicast


def resolve(host, port=None, timeout=3.0):
    """Resolve with a wall-clock bound; returns a list of IP strings.

    ``socket.getaddrinfo`` has no timeout parameter and ignores
    ``socket.setdefaulttimeout``, so a stuck resolver would otherwise stall a
    request or worker thread forever.  The lookup runs in a daemon thread.
    """
    box = {}

    def work():
        try:
            box["ok"] = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        except Exception as exc:  # noqa: BLE001 - surfaced to the caller
            box["err"] = exc

    t = threading.Thread(target=work, name="dns-guard", daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise ValueError("dns timeout")
    if "err" in box:
        raise ValueError("dns failure: %s" % box["err"])
    infos = box.get("ok") or []
    ips = []
    for info in infos:
        try:
            ips.append(str(ipaddress.ip_address(info[4][0])))
        except (ValueError, IndexError):
            continue
    if not ips:
        raise ValueError("no address")
    return ips


def resolve_public(host, port=None, timeout=3.0):
    """Like ``resolve`` but reject if any resolved address is not public."""
    if _allow_local():
        return resolve(host, port, timeout)
    try:
        ip = ipaddress.ip_address(str(host))
    except ValueError:
        ip = None
    if ip is not None:
        if not is_public_ip(ip):
            raise ValueError("non-public address")
        return [str(ip)]
    ips = resolve(host, port, timeout)
    if not all(is_public_ip(ip) for ip in ips):
        raise ValueError("host resolves to a non-public address")
    return ips


def _host_allowed(host: str) -> bool:
    host = (host or "").strip().lower().rstrip(".")
    if not host or len(host) > 253:
        return False
    if host in ("localhost",) or host.endswith((".local", ".internal", ".localhost", ".home.arpa")):
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        # A hostname must contain at least one dot.
        return "." in host


def is_public_url(url, allowed_ports=None) -> bool:
    """True only when ``url`` points at a public http(s) host on an allowed port."""
    if _allow_local():
        return True
    try:
        u = urlparse((url or "").strip())
        if u.scheme not in ("http", "https") or not u.hostname:
            return False
        if u.username or u.password:
            return False
        if not _host_allowed(u.hostname):
            return False
        try:
            port = u.port
        except ValueError:
            return False
        if port is None:
            port = 443 if u.scheme == "https" else 80
        ports = allowed_ports or _configured_ports()
        if port not in ports:
            return False
        resolve_public(u.hostname, port)
        return True
    except Exception:
        return False


def redirect_target(current_url: str, location: str) -> str:
    """Absolute, validated redirect target or '' if it must not be followed."""
    if not location:
        return ""
    target = urljoin(current_url, location)
    return target if is_public_url(target) else ""
