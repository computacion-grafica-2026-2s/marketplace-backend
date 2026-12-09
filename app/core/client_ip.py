"""Single decision point for the client IP used by rate limiters.

Default (no ``TRUSTED_PROXY_SECRET``): the TCP peer address; ``X-Forwarded-For`` is never read.

With a secret configured, a request is "from the trusted proxy" only when it carries exactly one
``X-Proxy-Secret`` header whose value equals the secret (constant-time comparison). Only then is
``X-Forwarded-For`` consulted: the LAST element of the list is the client address (the one appended
by the nearest hop, i.e. the trusted proxy; earlier elements are client-controlled). If it is not a
valid IPv4/IPv6 address, or the header is missing, the TCP peer address is used. The secret and its
header are never logged or echoed.
"""

import hmac
import ipaddress
from collections.abc import Iterable

from pydantic import SecretStr

PROXY_SECRET_HEADER = "x-proxy-secret"
FORWARDED_FOR_HEADER = "x-forwarded-for"
UNKNOWN_CLIENT = "unknown"
# Longest textual IPv6 address with an embedded IPv4 part is 45 characters.
_MAX_IP_LENGTH = 45


def _header_values(headers: Iterable[tuple[bytes, bytes]], name: str) -> list[bytes]:
    wanted = name.encode("ascii")
    return [value for key, value in headers if key.lower() == wanted]


def _is_trusted_proxy(headers: Iterable[tuple[bytes, bytes]], secret: SecretStr) -> bool:
    values = _header_values(headers, PROXY_SECRET_HEADER)
    if len(values) != 1:  # absent or duplicated: not trusted
        return False
    return hmac.compare_digest(values[0], secret.get_secret_value().encode("utf-8"))


def _forwarded_client(headers: Iterable[tuple[bytes, bytes]]) -> str | None:
    lines = _header_values(headers, FORWARDED_FOR_HEADER)
    if not lines:
        return None
    # Several header lines are equivalent to one comma-joined list (RFC 9110, 5.3).
    last = b",".join(lines).decode("latin-1").rsplit(",", 1)[-1].strip()
    if not last or len(last) > _MAX_IP_LENGTH or "%" in last:
        return None
    try:
        return str(ipaddress.ip_address(last))
    except ValueError:
        return None


def resolve_client_ip(
    headers: Iterable[tuple[bytes, bytes]], peer: str | None, trusted_proxy_secret: SecretStr | None
) -> str:
    """The client IP for rate limiting. ``headers`` are the raw ASGI header pairs."""
    if trusted_proxy_secret is not None:
        pairs = list(headers)
        if _is_trusted_proxy(pairs, trusted_proxy_secret):
            forwarded = _forwarded_client(pairs)
            if forwarded is not None:
                return forwarded
    return peer or UNKNOWN_CLIENT
