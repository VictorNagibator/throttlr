"""Turning a client address into a limiter key, shared by the web integrations."""

from __future__ import annotations

import functools
import ipaddress
import logging

__all__ = ["ip_key", "validate_prefixes"]

logger = logging.getLogger("throttlr")

# Logged once per process: a server that never reports client addresses would
# otherwise log on every request.
_warned_unknown = False


def validate_prefixes(ipv4_prefix: int, ipv6_prefix: int) -> None:
    """Reject prefix lengths that are not valid for their address family."""
    for name, value, bits in (("ipv4_prefix", ipv4_prefix, 32), ("ipv6_prefix", ipv6_prefix, 128)):
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"{name} must be an int, got {type(value).__name__}")
        if not 1 <= value <= bits:
            raise ValueError(f"{name} must be between 1 and {bits}, got {value}")


def ip_key(host: str | None, *, ipv4_prefix: int = 32, ipv6_prefix: int = 64) -> str:
    """Key a client by its address, or by the network it belongs to.

    IPv6 clients are keyed by their ``/64`` by default: that is the usual
    allocation for one subscriber, and keying by the full address would let a
    single client pick a fresh address, and a fresh quota, for every request.
    IPv4-mapped IPv6 addresses (``::ffff:203.0.113.7``, as a dual-stack socket
    reports IPv4 clients) count as the IPv4 address they carry.

    Args:
        host: The address reported by the server, or ``None`` if there is none.
        ipv4_prefix: Network bits that identify an IPv4 client.
        ipv6_prefix: Network bits that identify an IPv6 client.

    Returns:
        ``ip:<address>`` for a full-length prefix, ``ip:<network>/<bits>``
        otherwise. A host that is not an IP address (a Unix socket path, the
        ``testclient`` of Starlette's test client) is used verbatim, and a
        missing one becomes ``ip:unknown``: all such requests share one limit.
    """
    global _warned_unknown
    if not host:
        if not _warned_unknown:
            _warned_unknown = True
            logger.warning(
                "the server reports no client address, so every such request shares the "
                "limit of the key 'ip:unknown'; is the app behind a Unix socket or a "
                "proxy the server does not trust?"
            )
        return "ip:unknown"
    return _address_key(host, ipv4_prefix, ipv6_prefix)


# Parsing an IPv6 address and its network took longer than the whole hit on the
# memory backend, and clients send many requests from one address. Bounded, so
# a flood of distinct addresses only costs the parsing it cost before.
@functools.lru_cache(maxsize=4096)
def _address_key(host: str, ipv4_prefix: int, ipv6_prefix: int) -> str:
    """Compute the key of :func:`ip_key` for a host that is not empty."""
    try:
        address = ipaddress.ip_address(host.split("%", 1)[0])  # drop an IPv6 zone id
    except ValueError:
        return f"ip:{host}"
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    bits = ipv4_prefix if address.version == 4 else ipv6_prefix
    if bits == address.max_prefixlen:
        return f"ip:{address}"
    network = ipaddress.ip_network((address, bits), strict=False)
    return f"ip:{network}"
