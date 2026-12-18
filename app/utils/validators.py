import ipaddress
import os
import re
import socket
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_FILENAME_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def normalize_email(email: str) -> str:
    """Normalize email address consistently (strip whitespace and lowercase)."""
    return email.strip().lower()


def mask_email(email: str) -> str:
    """Mask an email address for safe UI display without exposing the full local part."""
    cleaned = email.strip()
    if "@" not in cleaned:
        return "***"
    local, domain = cleaned.split("@", 1)
    if len(local) <= 1:
        masked_local = "*"
    elif len(local) == 2:
        masked_local = f"{local[0]}*"
    elif len(local) <= 4:
        masked_local = f"{local[0]}{'*' * (len(local) - 2)}{local[-1]}"
    else:
        stars = "*" * min(5, len(local) - 2)
        masked_local = f"{local[0]}{local[1]}{stars}{local[-1]}"
    return f"{masked_local}@{domain}"


def sanitize_filename(filename: str, fallback: str = "upload.bin") -> str:
    """Prevent path traversal and unsafe characters in user-provided filenames."""
    base = Path(os.path.basename(filename.replace("\\", "/"))).name
    cleaned = _FILENAME_SAFE_RE.sub("_", base).strip("._")
    if not cleaned:
        return fallback
    return cleaned[:120]


def validate_timezone_name(tz_name: str) -> str:
    """Validate that a timezone string is a known IANA timezone."""
    try:
        ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Unsupported timezone: {tz_name}") from exc
    return tz_name


def assert_no_mongo_operators(value: Any, *, _depth: int = 0) -> None:
    """Recursively reject MongoDB query operators (keys starting with '$' or containing '.')."""
    if _depth > 20:
        raise ValueError("Payload nesting exceeds maximum allowed depth")
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("Invalid object key type")
            if key.startswith("$") or "." in key or "\x00" in key:
                raise ValueError(f"Disallowed key detected: {key}")
            assert_no_mongo_operators(item, _depth=_depth + 1)
    elif isinstance(value, list):
        for item in value:
            assert_no_mongo_operators(item, _depth=_depth + 1)


def _is_forbidden_ip(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str)
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_external_url(
    url: str,
    *,
    allowed_schemes: tuple[str, ...] = ("https",),
    resolve_dns: bool = True,
) -> str:
    """Validate an external URL against SSRF vectors (private/loopback/metadata IPs)."""
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in allowed_schemes:
        raise ValueError(f"URL scheme must be one of {allowed_schemes}")
    if not parsed.netloc or not parsed.hostname:
        raise ValueError("URL must include a valid hostname")
    if parsed.username or parsed.password:
        raise ValueError("URL credentials are not allowed")

    hostname = parsed.hostname.lower().strip("[]")
    if hostname in {"localhost", "metadata.google.internal"} or hostname.endswith(".local"):
        raise ValueError("Access to local or internal hostnames is forbidden")

    # Direct IP literal check
    try:
        if _is_forbidden_ip(hostname):
            raise ValueError("Access to private or loopback IP addresses is forbidden")
        return url.strip()
    except ValueError as exc:
        if "forbidden" in str(exc):
            raise

    if resolve_dns:
        try:
            addr_info = socket.getaddrinfo(hostname, parsed.port or 443, proto=socket.IPPROTO_TCP)
        except OSError as exc:
            raise ValueError(f"Could not resolve hostname: {hostname}") from exc
        for _, _, _, _, sockaddr in addr_info:
            ip_addr = str(sockaddr[0])
            if _is_forbidden_ip(ip_addr):
                raise ValueError("Resolved IP address is private or loopback")

    return url.strip()
