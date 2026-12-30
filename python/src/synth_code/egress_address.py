"""Where a listed name really leads: only to an address of the public internet (SUB-1525).

A name on the list can be made to point at this computer, at the network around it or at a cloud's metadata
service. So the proxy looks the name up itself, checks every address, and connects to one that it checked. The
name is not looked up a second time, and a later change of it moves nothing.
"""

from __future__ import annotations

import socket
from collections.abc import Callable, Sequence
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
from typing import Final

from .egress_refusal import EgressFault, EgressRefused
from .limits import LIMITS

__all__ = ("Lookup", "is_public", "look_up", "open_public")

Address = IPv4Address | IPv6Address
Lookup = Callable[[str, int], Sequence[Address]]
# Azure answers with the machine's own settings here, although the address looks public.
_METADATA: Final = frozenset({ip_address("168.63.129.16")})
_NAT64: Final = ip_network("64:ff9b::/96")
# 6to4 and Teredo carry an IPv4 address of their own choice.
_TUNNELS: Final = (ip_network("2002::/16"), ip_network("2001::/32"))


def is_public(address: Address) -> bool:
    if isinstance(address, IPv6Address):
        if address.ipv4_mapped is not None:
            return is_public(address.ipv4_mapped)
        if address in _NAT64:
            return is_public(IPv4Address(int(address) & 0xFFFFFFFF))
        if any(address in tunnel for tunnel in _TUNNELS):
            return False
    return address.is_global and not (address.is_multicast or address.is_reserved or address in _METADATA)


def look_up(host: str, port: int) -> Sequence[Address]:
    found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return tuple(dict.fromkeys(ip_address(entry[4][0]) for entry in found))


def open_public(host: str, port: int, *, lookup: Lookup = look_up) -> socket.socket:
    """A connection to HOST. One address that is not public refuses them all. Raises EgressRefused."""
    try:
        addresses = lookup(host, port)
    except (OSError, UnicodeError, ValueError) as error:
        raise EgressRefused(EgressFault.NAME_NOT_FOUND, host, port) from error
    if not addresses:
        raise EgressRefused(EgressFault.NAME_NOT_FOUND, host, port)
    if not all(map(is_public, addresses)):
        raise EgressRefused(EgressFault.ADDRESS_NOT_PUBLIC, host, port)
    failed: OSError | None = None
    for address in addresses:
        try:
            return socket.create_connection((str(address), port), timeout=LIMITS.egress_connect_seconds)
        except OSError as error:
            failed = error
    raise EgressRefused(EgressFault.CONNECT_FAILED, host, port) from failed
