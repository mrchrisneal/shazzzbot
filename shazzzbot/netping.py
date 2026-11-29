"""ICMP echo through an unprivileged datagram socket: no raw socket, no capability, no subprocess."""
from __future__ import annotations

import asyncio
import errno
import ipaddress
import os
import socket
import struct
from dataclasses import dataclass, field

COUNT = 4
GAP = 0.2
WAIT = 1.0
READS = 64
PACKET = 1500
_UNAVAILABLE = {errno.EPERM, errno.EACCES, errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT}


class Unavailable(Exception):
    """The kernel refuses ICMP datagram sockets here (ping_group_range, or no IPv6)."""


@dataclass
class Result:
    sent: int = 0
    ms: list[float] = field(default_factory=list)
    error: str = ""


def _socket(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> socket.socket:
    v6 = ip.version == 6
    family, proto = (socket.AF_INET6, socket.IPPROTO_ICMPV6) if v6 else (socket.AF_INET, socket.IPPROTO_ICMP)
    try:
        sock = socket.socket(family, socket.SOCK_DGRAM, proto)
    except OSError as e:
        if e.errno in _UNAVAILABLE:
            raise Unavailable(f"IPv{ip.version}, {errno.errorcode.get(e.errno or 0, 'unknown')}") from e
        raise
    sock.setblocking(False)
    return sock


async def ping(address: str) -> Result:
    """COUNT echo requests GAP apart; a reply counts only within WAIT of its own request."""
    ip = ipaddress.ip_address(address)
    request, reply = (128, 129) if ip.version == 6 else (8, 0)
    loop = asyncio.get_running_loop()
    nonce, result, sent = os.urandom(16), Result(), {}
    with _socket(ip) as sock:

        start = loop.time()

        async def send() -> None:
            for seq in range(COUNT):
                await asyncio.sleep(max(0.0, start + seq * GAP - loop.time()))
                body = struct.pack("!H", seq)
                sent[seq] = loop.time()  # before the send: a reply can arrive before sock_sendto returns
                result.sent += 1
                try:  # checksum and identifier are filled in by the kernel
                    await loop.sock_sendto(sock, struct.pack("!BBHHH", request, 0, 0, 0, seq) + nonce + body,
                                           (str(ip), 0))
                except OSError as e:
                    del sent[seq]
                    result.sent -= 1
                    result.error = os.strerror(e.errno or 0).lower() if e.errno else type(e).__name__
                    return

        sender = loop.create_task(send())
        try:
            deadline = start + (COUNT - 1) * GAP + WAIT
            answered: set[int] = set()
            for _ in range(READS):
                left = deadline - loop.time()
                if left <= 0 or (sender.done() and len(answered) == len(sent)):
                    break
                try:
                    data, source = await asyncio.wait_for(loop.sock_recvfrom(sock, PACKET), left)
                except TimeoutError:
                    break
                except OSError:  # a queued ICMP error; READS bounds a stream of them
                    continue
                now = loop.time()
                if len(data) != 26 or data[0] != reply or data[1] != 0 or data[8:24] != nonce:
                    continue
                seq = struct.unpack("!H", data[6:8])[0]
                if (data[24:26] != data[6:8] or seq not in sent or seq in answered
                        or now > sent[seq] + WAIT or ipaddress.ip_address(source[0]) != ip):
                    continue
                answered.add(seq)
                result.ms.append((now - sent[seq]) * 1000)
        finally:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
    return result
