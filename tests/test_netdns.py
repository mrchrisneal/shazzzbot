import asyncio
import errno
import ipaddress
import socket
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from shazzzbot import netdns as D


def encoded(name):
    return b"".join(bytes([len(label)]) + label.encode() for label in name.split(".")) + b"\0"


def question(name="nas.example", kind=1):
    return encoded(name) + struct.pack("!HH", kind, 1)


def record(kind, value, owner=b"\xc0\x0c"):
    return owner + struct.pack("!HHIH", kind, 1, 60, len(value)) + value


def reply(records=(), flags=0x8180, ident=123, name="nas.example", kind=1):
    return struct.pack("!6H", ident, flags, 1, len(records), 0, 0) + question(name, kind) + b"".join(records)


@pytest.fixture
def wire(monkeypatch):
    class Sock:
        closed = False

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.closed = True

        def setblocking(self, value):
            assert value is False

    sock = Sock()
    factory = lambda *args: sock
    monkeypatch.setattr(D, "socket", SimpleNamespace(socket=factory, AF_INET=socket.AF_INET,
                                                   AF_INET6=socket.AF_INET6, SOCK_DGRAM=socket.SOCK_DGRAM))
    monkeypatch.setattr(D.os, "urandom", lambda n: (123).to_bytes(n, "big"))

    async def run(packets, server="192.0.2.53", kind="A", send_error=None):
        loop = asyncio.get_running_loop()
        send = AsyncMock(side_effect=send_error)
        recv = AsyncMock(side_effect=packets)
        monkeypatch.setattr(loop, "sock_sendto", send)
        monkeypatch.setattr(loop, "sock_recvfrom", recv)
        answer = await D.query(server, "nas.example", kind)
        return answer, send, recv

    return sock, run


def test_query_encodes_one_question_and_parses_all_supported_records(wire):
    sock, run = wire
    records = [record(1, ipaddress.ip_address("192.0.2.10").packed),
               record(28, ipaddress.ip_address("2001:db8::10").packed),
               record(5, encoded("other.example")), record(16, b"ignored")]
    answer, send, _ = asyncio.run(run([(reply(records), ("192.0.2.53", 53))]))
    assert answer == D.Answer([("A", "192.0.2.10"), ("AAAA", "2001:db8::10"), ("CNAME", "other.example")])
    assert send.await_args.args == (sock, struct.pack("!6H", 123, 0x100, 1, 0, 0, 0) + question(),
                                    ("192.0.2.53", 53))
    assert sock.closed


def test_query_ipv6_aaaa_and_compressed_cname(wire):
    sock, run = wire
    answer, _, _ = asyncio.run(run([(reply([record(5, b"\xc0\x0c")], kind=28),
                                    ("2001:db8::53", 53, 0, 0))], "2001:db8::53", "AAAA"))
    assert answer == D.Answer([("CNAME", "nas.example")]) and sock.closed


@pytest.mark.parametrize("bad", [reply(ident=124), reply(name="other.example"), reply(kind=28),
                                  reply(flags=0x100), reply(flags=0x8980),
                                  struct.pack("!6H", 123, 0x8180, 0, 0, 0, 0)])
def test_query_drops_unmatched_packets_before_a_valid_reply(wire, bad):
    _, run = wire
    good = reply([record(1, b"\xc0\x00\x02\x01")])
    packets = [(bad, ("192.0.2.53", 53)), (good, ("192.0.2.54", 53)),
               (good, ("192.0.2.53", 54)), (good, ("192.0.2.53", 53))]
    answer, _, recv = asyncio.run(run(packets))
    assert answer == D.Answer([("A", "192.0.2.1")]) and recv.await_count == 4


@pytest.mark.parametrize("flags,error", [(0x8183, "no such name"), (0x8182, "SERVFAIL"), (0x8185, "REFUSED"),
                                         (0x8181, "FORMERR"), (0x8184, "NOTIMP"), (0x8186, "RCODE 6"),
                                         (0x8380, "answer truncated (TCP is not supported)")])
def test_query_reports_dns_errors(wire, flags, error):
    sock, run = wire
    answer, _, _ = asyncio.run(run([(reply(flags=flags), ("192.0.2.53", 53))]))
    assert answer == D.Answer(error=error) and sock.closed


@pytest.mark.parametrize("packet", [b"short", reply()[:-1], reply([record(1, b"x")]),
                                    reply([record(28, b"x")]), reply([record(5, b"\xc0\xff")]),
                                    reply([record(5, b"\xc0")]), reply([record(5, b"\xc0\x0cX")]),
                                    reply([record(5, b"\0")]), reply([record(1, b"1234")])[:-1],
                                    reply([record(5, b"\x01_\0")]), reply([record(5, b"\x01\xff\0")]),
                                    reply([record(5, b"\x40")]),
                                    struct.pack("!6H", 123, 0x8180, 1, 0, 0, 0) + b"\xc0\x0c"])
def test_malformed_packets_are_clean_errors(wire, packet):
    sock, run = wire
    answer, _, _ = asyncio.run(run([(packet, ("192.0.2.53", 53))]))
    assert answer == D.Answer(error="bad reply") and sock.closed


def test_name_bounds_hop_limit_and_full_name_length():
    with pytest.raises(ValueError):
        D._name(b"\x01a" * 128 + b"\0", 0)
    with pytest.raises(ValueError):
        D._name(encoded(".".join(["a" * 63] * 5)), 0)
    assert D._name(b"\x03NAS\0", 0) == ("nas", 5)


def test_record_cap_does_not_hide_malformed_tail(wire):
    _, run = wire
    rows = [record(1, ipaddress.ip_address(f"192.0.2.{i}").packed) for i in range(1, 25)]
    answer, _, _ = asyncio.run(run([(reply(rows), ("192.0.2.53", 53))]))
    assert len(answer.records) == 20 and answer.records[-1] == ("A", "192.0.2.20")
    answer, _, _ = asyncio.run(run([(reply([*rows, record(1, b"x")]), ("192.0.2.53", 53))]))
    assert answer == D.Answer(error="bad reply")


def test_additional_records_are_checked_but_not_displayed(wire):
    _, run = wire
    packet = struct.pack("!6H", 123, 0x8180, 1, 0, 0, 1) + question() + record(1, b"\xc0\x00\x02\x01")
    answer, _, _ = asyncio.run(run([(packet, ("192.0.2.53", 53))]))
    assert answer == D.Answer()
    answer, _, _ = asyncio.run(run([(packet[:-1], ("192.0.2.53", 53))]))
    assert answer == D.Answer(error="bad reply")


def test_timeout_read_cap_send_errors_and_socket_close(wire, monkeypatch):
    sock, run = wire
    answer, _, _ = asyncio.run(run([TimeoutError()]))
    assert answer.error == "timed out" and sock.closed
    monkeypatch.setattr(D, "READS", 1)
    answer, _, _ = asyncio.run(run([(reply(ident=2), ("192.0.2.53", 53))]))
    assert answer.error == "no matching reply"
    answer, _, _ = asyncio.run(run([], send_error=OSError(errno.ENETUNREACH, "private detail")))
    assert answer.error == "network is unreachable" and sock.closed
    answer, _, _ = asyncio.run(run([], send_error=OSError("private detail")))
    assert answer.error == "OSError"


def test_total_timeout_and_cancellation_close_socket(wire, monkeypatch):
    sock, _ = wire
    monkeypatch.setattr(D, "WAIT", 0.01)

    async def slow():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "sock_sendto", AsyncMock())
        monkeypatch.setattr(loop, "sock_recvfrom", AsyncMock(side_effect=lambda *_args: None))

        async def held(*_args):
            await asyncio.sleep(10)

        monkeypatch.setattr(loop, "sock_recvfrom", held)
        assert (await D.query("192.0.2.53", "nas.example", "A")).error == "timed out"
        assert sock.closed
        sock.closed = False
        task = asyncio.create_task(D.query("192.0.2.53", "nas.example", "A"))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(slow())
    assert sock.closed
