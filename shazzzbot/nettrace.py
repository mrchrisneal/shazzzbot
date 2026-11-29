"""UDP traceroute through Linux's unprivileged socket error queue."""
from __future__ import annotations

import asyncio
import errno
import ipaddress
import os
import socket
import struct
from dataclasses import dataclass, field

from .nettarget import Address, allowed

HOPS = 20
WAIT = 1.0
TOTAL = 25.0
POLL = 0.001  # ponytail: hop times are this coarse; loop.add_reader on POLLERR if finer is needed
READS = 64
PORT = 33434
PAYLOAD = bytes(8)
IP_RECVERR = getattr(socket, "IP_RECVERR", 11)
IPV6_RECVERR = getattr(socket, "IPV6_RECVERR", 25)


@dataclass
class Hop:
    number: int
    address: str = ""
    ms: float | None = None
    reached: bool = False
    error: str = ""


@dataclass
class Trace:
    hops: list[Hop] = field(default_factory=list)
    error: str = ""

    @property
    def reached(self) -> bool:
        return any(hop.reached for hop in self.hops)


def _error(ancillary: list[tuple[int, int, bytes]], ip: Address, hop: int, ms: float) -> Hop | None:
    v6 = ip.version == 6
    level, option = (socket.IPPROTO_IPV6, IPV6_RECVERR) if v6 else (socket.IPPROTO_IP, IP_RECVERR)
    for c_level, c_type, data in ancillary:
        if (c_level, c_type) != (level, option) or len(data) < (44 if v6 else 32):
            continue
        error, origin, kind, code, _, _, _ = struct.unpack_from("=IBBBBII", data)
        family = struct.unpack_from("=H", data, 16)[0]
        if origin != (3 if v6 else 2) or family != (socket.AF_INET6 if v6 else socket.AF_INET):
            continue
        address = ipaddress.ip_address(data[24:40] if v6 else data[20:24])
        if address.is_unspecified or address.is_multicast:
            continue
        if kind == (3 if v6 else 11) and code == 0:
            return Hop(hop, str(address), ms)
        if kind == (1 if v6 else 3):
            reached = error == errno.ECONNREFUSED and code == (4 if v6 else 3) and address == ip
            return Hop(hop, str(address), ms, reached, "" if reached else f"unreachable (code {code})")
    return None


async def _hop(ip: Address, hop: int) -> Hop:
    v6 = ip.version == 6
    family = socket.AF_INET6 if v6 else socket.AF_INET
    level, hops, option = ((socket.IPPROTO_IPV6, socket.IPV6_UNICAST_HOPS, IPV6_RECVERR) if v6 else
                           (socket.IPPROTO_IP, socket.IP_TTL, IP_RECVERR))
    loop = asyncio.get_running_loop()
    with socket.socket(family, socket.SOCK_DGRAM, socket.IPPROTO_UDP) as sock:
        sock.setblocking(False)
        sock.setsockopt(level, hops, hop)
        sock.setsockopt(level, option, 1)
        started = loop.time()
        async with asyncio.timeout(WAIT):
            await loop.sock_sendto(sock, PAYLOAD, (str(ip), PORT + hop))
            reads = 0
            while reads < READS:
                try:
                    data, ancillary, flags, source = sock.recvmsg(64, 256, socket.MSG_ERRQUEUE | socket.MSG_DONTWAIT)
                except BlockingIOError:
                    await asyncio.sleep(POLL)
                    continue
                reads += 1
                if (flags & (socket.MSG_CTRUNC | socket.MSG_TRUNC) or len(data) > len(PAYLOAD)
                        or data != PAYLOAD[:len(data)] or len(source) < 2):
                    continue
                try:
                    matches = ipaddress.ip_address(source[0]) == ip and source[1] == PORT + hop
                except ValueError:
                    continue
                if matches and (result := _error(ancillary, ip, hop, (loop.time() - started) * 1000)):
                    return result
    return Hop(hop)


async def trace(address: str, budget: float | None = None) -> Trace:
    ip = allowed(ipaddress.ip_address(address))
    result = Trace()
    duration = TOTAL if budget is None else min(TOTAL, max(0, budget))
    if duration <= 0:
        return Trace(error="time limit")
    try:
        async with asyncio.timeout(duration):
            for number in range(1, HOPS + 1):
                try:
                    hop = await _hop(ip, number)
                except TimeoutError:
                    hop = Hop(number)
                result.hops.append(hop)
                if hop.reached or hop.error:
                    break
    except TimeoutError:
        result.error = "time limit"
    except OSError as exc:
        result.error = os.strerror(exc.errno).lower() if exc.errno else type(exc).__name__
    return result
