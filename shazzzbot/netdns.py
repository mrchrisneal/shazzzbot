"""Bounded UDP DNS queries for an explicitly selected resolver."""
from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import socket
import struct
from dataclasses import dataclass, field

from .nettarget import allowed, target

WAIT = 3.0
READS = 64
RECORDS = 20
PACKET = 65535
TYPES = {"A": 1, "AAAA": 28, "CNAME": 5}
RCODES = {1: "FORMERR", 2: "SERVFAIL", 3: "no such name", 4: "NOTIMP", 5: "REFUSED"}


@dataclass
class Answer:
    records: list[tuple[str, str]] = field(default_factory=list)
    error: str = ""


def _name(data: bytes, offset: int) -> tuple[str, int]:
    labels: list[str] = []
    end = None
    seen: set[int] = set()
    for _ in range(128):
        if offset in seen or offset >= len(data):
            raise ValueError
        seen.add(offset)
        length = data[offset]
        offset += 1
        if length & 0xC0 == 0xC0:
            if offset >= len(data):
                raise ValueError
            end = offset + 1 if end is None else end
            offset = ((length & 0x3F) << 8) | data[offset]
            continue
        if length & 0xC0 or offset + length > len(data):
            raise ValueError
        if not length:
            name = ".".join(labels)
            if len(name) > 253:
                raise ValueError
            return name, offset if end is None else end
        label = data[offset:offset + length].decode("ascii").lower()
        if not re.fullmatch(r"[a-z0-9-]{1,63}", label):
            raise ValueError
        labels.append(label)
        offset += length
    raise ValueError


def _reply(data: bytes, ident: int, name: str, qtype: int) -> Answer | None:
    rid, flags, questions, answers, authority, additional = struct.unpack_from("!6H", data)
    if rid != ident or not flags & 0x8000 or flags & 0x7800 or questions != 1:
        return None
    echoed, offset = _name(data, 12)
    kind, cls = struct.unpack_from("!HH", data, offset)
    offset += 4
    if (echoed, kind, cls) != (name, qtype, 1):
        return None
    if flags & 0x0200:
        return Answer(error="answer truncated (TCP is not supported)")
    if code := flags & 15:
        return Answer(error=RCODES.get(code, f"RCODE {code}"))
    records: list[tuple[str, str]] = []
    for index in range(answers + authority + additional):
        _, offset = _name(data, offset)
        kind, cls, _, length = struct.unpack_from("!HHIH", data, offset)
        offset += 10
        end = offset + length
        if end > len(data):
            raise ValueError
        value = ""
        if cls == 1 and kind in (1, 28):
            if length != (4 if kind == 1 else 16):
                raise ValueError
            value = str(ipaddress.ip_address(data[offset:end]))
        elif cls == 1 and kind == 5:
            value, used = _name(data, offset)
            if used != end or not value:
                raise ValueError
        if index < answers and value and len(records) < RECORDS:
            label = next(label for label, number in TYPES.items() if number == kind)
            records.append((label, value))
        offset = end
    return Answer(records)


async def query(server: str, name: str, qtype: str) -> Answer:
    try:
        ip = allowed(ipaddress.ip_address(server))
        name = target(name)
        number = {"A": 1, "AAAA": 28}[qtype]
        ident = int.from_bytes(os.urandom(2), "big")
        question = b"".join(bytes([len(label)]) + label.encode("ascii") for label in name.split("."))
        packet = struct.pack("!6H", ident, 0x0100, 1, 0, 0, 0) + question + b"\0" + struct.pack("!HH", number, 1)
        loop = asyncio.get_running_loop()
        async with asyncio.timeout(WAIT):
            with socket.socket(socket.AF_INET6 if ip.version == 6 else socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.setblocking(False)
                await loop.sock_sendto(sock, packet, (str(ip), 53))
                for _ in range(READS):
                    data, source = await loop.sock_recvfrom(sock, PACKET)
                    if source[1] != 53 or ipaddress.ip_address(source[0]) != ip:
                        continue
                    if answer := _reply(data, ident, name, number):
                        return answer
        return Answer(error="no matching reply")
    except TimeoutError:
        return Answer(error="timed out")
    except OSError as exc:
        return Answer(error=os.strerror(exc.errno).lower() if exc.errno else type(exc).__name__)
    except (ValueError, KeyError, UnicodeError, struct.error):
        return Answer(error="bad reply")
