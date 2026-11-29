"""Network check targets: one validated host name or address. Nothing here reaches a shell."""
from __future__ import annotations

import asyncio
import ipaddress
import re
import socket

NAME = 253
RESOLVE_WAIT = 3.0
_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_BROADCAST = ipaddress.IPv4Address("255.255.255.255")
Address = ipaddress.IPv4Address | ipaddress.IPv6Address


def allowed(ip: Address) -> Address:
    """The address to probe, or ValueError. LAN and private addresses are allowed on purpose."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_link_local or (isinstance(ip, ipaddress.IPv6Address) and ip.scope_id):
        raise ValueError(f"Link-local IPv{ip.version} addresses are not supported.")
    if ip.is_unspecified or ip.is_multicast or ip == _BROADCAST:
        raise ValueError("That address cannot be checked (unspecified, multicast or broadcast).")
    return ip


def target(text: str) -> str:
    """A canonical host name or address, or ValueError with a reason safe to show the user."""
    text = text.strip().lower()
    if "%" in text:
        raise ValueError("Link-local IPv6 addresses are not supported.")
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        pass
    else:
        return str(allowed(ip))
    name = text.removesuffix(".")
    labels = name.split(".")
    if (not name or len(name) > NAME or not all(_LABEL.fullmatch(label) for label in labels)
            or not any(c.isalpha() for c in labels[-1])):
        raise ValueError("Give a host name (letters, digits, hyphens and dots) or an IP address.")
    return name


async def resolve(name: str) -> list[str]:
    """Probe-safe addresses, IPv4 first. OSError or TimeoutError when the name does not resolve; ValueError
    when every address it resolves to is excluded."""
    try:
        literal = ipaddress.ip_address(name)
    except ValueError:
        literal = None
    if literal is not None:
        return [str(allowed(literal))]
    infos = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(name, None, type=socket.SOCK_DGRAM),
                                   RESOLVE_WAIT)
    found: dict[str, int] = {}
    for *_, sockaddr in infos:
        try:
            ip = allowed(ipaddress.ip_address(sockaddr[0]))
        except ValueError:
            continue
        found.setdefault(str(ip), ip.version)
    if not found:
        raise ValueError("It resolves only to addresses that cannot be checked.")
    return sorted(found, key=found.__getitem__)
