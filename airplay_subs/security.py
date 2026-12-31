"""Security helpers: SSRF guard, HMAC URL signing, and local-client checks."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets
import socket
import urllib.parse


class SecurityError(ValueError):
    """Raised when an upstream URL or client request violates policy."""


def get_lan_ip() -> str:
    """Return this host's primary LAN IPv4 address (falls back to 127.0.0.1)."""
    for target in (("10.0.0.1", 80), ("192.168.1.1", 80), ("8.8.8.8", 80)):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(target)
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
        except OSError:
            pass
        finally:
            s.close()
    return "127.0.0.1"


def get_local_host_ips() -> set[str]:
    """Return IP addresses belonging to this machine (loopback + current LAN IP)."""
    ips = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}
    lan = get_lan_ip()
    if lan:
        ips.add(lan)
        ips.add(f"::ffff:{lan}")
    return ips


def is_local_client(client_ip: str) -> bool:
    """True if ``client_ip`` is loopback or this machine's own LAN interface."""
    if not client_ip:
        return False
    if client_ip in get_local_host_ips():
        return True
    try:
        ip = ipaddress.ip_address(client_ip)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        return ip.is_loopback
    except ValueError:
        return False


def validate_upstream_url(url: str, *, allow_private: bool = False) -> str:
    """Validate an upstream URL against SSRF rules.

    - Only ``http`` and ``https`` schemes are permitted.
    - Embedded userinfo (``user:pass@host``) is rejected.
    - When ``allow_private`` is False (default), every resolved DNS address must
      be globally routable (rejects loopback, RFC1918, link-local / IMDS
      ``169.254.169.254``, multicast, and unspecified ranges).
    """
    if not url or not isinstance(url, str):
        raise SecurityError("Empty URL")
    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.scheme.lower() not in ("http", "https"):
        raise SecurityError(f"Unsupported URL scheme: {parsed.scheme!r}")
    if not parsed.hostname:
        raise SecurityError("URL is missing a hostname")
    if parsed.username or parsed.password:
        raise SecurityError("URL credentials are not allowed")

    if not allow_private:
        host = parsed.hostname
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise SecurityError(f"Could not resolve upstream host {host!r}: {exc}") from exc
        if not infos:
            raise SecurityError(f"Upstream host {host!r} resolved to no addresses")
        for info in infos:
            addr_str = info[4][0].split("%", 1)[0]
            ip = ipaddress.ip_address(addr_str)
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            if not ip.is_global:
                raise SecurityError(
                    f"Blocked non-public upstream address {ip} for {host!r} "
                    "(pass --allow-private-upstream to enable LAN upstreams)"
                )
    return url.strip()


class UrlSigner:
    """Per-process HMAC-SHA256 signer binding proxied URLs to a session ID."""

    def __init__(self, key: bytes | None = None) -> None:
        self._key = key if key is not None else secrets.token_bytes(32)

    def sign(self, sid: str, url: str) -> str:
        msg = f"{sid}|{url}".encode("utf-8")
        return hmac.new(self._key, msg, hashlib.sha256).hexdigest()[:24]

    def verify(self, sid: str, url: str, sig: str) -> bool:
        if not sig or not isinstance(sig, str):
            return False
        expected = self.sign(sid, url)
        return hmac.compare_digest(expected, sig)
