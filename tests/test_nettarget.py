import asyncio
import ipaddress
import socket

import pytest

from shazzzbot import netping
from shazzzbot import nettarget as T

# --- target() ---

@pytest.mark.parametrize("text, want", [
    ("Tower.Local.", "tower.local"), ("  nas  ", "nas"), ("a-b.example.com", "a-b.example.com"),
    ("203.0.113.10", "203.0.113.10"), ("2001:DB8::1", "2001:db8::1"),
    ("::ffff:192.0.2.1", "192.0.2.1"), ("x" * 63 + ".com", "x" * 63 + ".com"),
    (".".join(["a" * 61] * 4) + ".io", ".".join(["a" * 61] * 4) + ".io"),
])
def test_target_accepts_names_and_addresses(text, want):
    assert T.target(text) == want


@pytest.mark.parametrize("text", [
    "", ".", "-c 5 host", "a b", "host;rm", "@x", "x/y", "x:80", "256.1.1.1", "1.2.3", "0.0.0.0", "::",
    "224.0.0.1", "ff02::1", "255.255.255.255", "fe80::1", "fe80::1%eth0", "169.254.169.254",
    "::ffff:a9fe:a9fe", "x" * 64 + ".com",
    ".".join(["a" * 63] * 4) + ".io", "-host", "host-", "a..b", "host_name", "host.1-2", "caf\u00e9.com", "$(id)",
])
def test_target_rejects_everything_else(text):
    with pytest.raises(ValueError):
        T.target(text)


def test_allowed_unwraps_mapped_addresses():
    assert T.allowed(ipaddress.ip_address("::ffff:192.0.2.1")) == ipaddress.ip_address("192.0.2.1")
    with pytest.raises(ValueError):
        T.allowed(ipaddress.ip_address("::ffff:0.0.0.0"))


# --- resolve() ---

def info(address):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    return (family, socket.SOCK_DGRAM, 17, "", (address, 0))


def fake_dns(monkeypatch, answers=None, error=None, delay=0.0):
    async def getaddrinfo(self, host, port, **kwargs):
        await asyncio.sleep(delay)
        if error:
            raise error
        return [info(a) for a in answers]

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", getaddrinfo)


def test_resolve_orders_ipv4_first_unwraps_and_dedupes(monkeypatch):
    fake_dns(monkeypatch, ["2001:db8::1", "192.0.2.2", "::ffff:192.0.2.2", "224.0.0.1", "fe80::5", "192.0.2.3"])
    assert asyncio.run(T.resolve("nas")) == ["192.0.2.2", "192.0.2.3", "2001:db8::1"]


def test_resolve_refuses_names_that_reach_only_excluded_addresses(monkeypatch):
    fake_dns(monkeypatch, ["0.0.0.0", "ff02::1"])
    with pytest.raises(ValueError, match="cannot be checked"):
        asyncio.run(T.resolve("evil"))


def test_resolve_takes_literals_without_dns(monkeypatch):
    fake_dns(monkeypatch, error=AssertionError("no lookup"))
    assert asyncio.run(T.resolve("198.51.100.1")) == ["198.51.100.1"]
    with pytest.raises(ValueError):
        asyncio.run(T.resolve("0.0.0.0"))


def test_resolve_failures_pass_through(monkeypatch):
    fake_dns(monkeypatch, error=socket.gaierror(-2, "Name or service not known"))
    with pytest.raises(OSError):
        asyncio.run(T.resolve("nope"))
    monkeypatch.setattr(T, "RESOLVE_WAIT", 0.01)
    fake_dns(monkeypatch, ["192.0.2.1"], delay=1)
    with pytest.raises(TimeoutError):
        asyncio.run(T.resolve("slow"))


# --- ping() ---

class Sock:
    def __init__(self, answer):
        self.answer, self.queue, self.closed, self.sent = answer, None, False, []

    def __enter__(self):
        self.queue = asyncio.Queue()
        return self

    def __exit__(self, *_):
        self.closed = True


def echo(data, source="192.0.2.9", kind=0):
    return bytes([kind, 0]) + data[2:], (source, 0)


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(netping, "GAP", 0.01)
    monkeypatch.setattr(netping, "WAIT", 0.1)

    def use(answer):
        sock = Sock(answer)
        monkeypatch.setattr(netping, "_socket", lambda ip: sock)

        async def sendto(self, s, data, address):
            s.sent.append((data, address))
            for delay, item in answer(data):
                asyncio.get_running_loop().call_later(delay, s.queue.put_nowait, item)

        async def recvfrom(self, s, n):
            assert n == netping.PACKET
            item = await s.queue.get()
            if isinstance(item, Exception):
                raise item
            return item

        monkeypatch.setattr(asyncio.SelectorEventLoop, "sock_sendto", sendto)
        monkeypatch.setattr(asyncio.SelectorEventLoop, "sock_recvfrom", recvfrom)
        return sock

    return use


def test_ping_counts_every_matching_reply(fast):
    sock = fast(lambda data: [(0.005, echo(data))])
    result = asyncio.run(netping.ping("192.0.2.9"))
    assert result.sent == 4 and len(result.ms) == 4 and not result.error and sock.closed
    data, address = sock.sent[0]
    assert address == ("192.0.2.9", 0) and data[:2] == b"\x08\x00" and len(data) == 26
    assert len({d[8:24] for d, _ in sock.sent}) == 1 and [d[6:8] for d, _ in sock.sent] == [
        b"\x00\x00", b"\x00\x01", b"\x00\x02", b"\x00\x03"]


def test_ping_ipv6_uses_echo_types_128_and_129(fast):
    sock = fast(lambda data: [(0, echo(data, "2001:db8::9", 129))])
    assert len(asyncio.run(netping.ping("2001:db8::9")).ms) == 4 and sock.sent[0][0][0] == 128


@pytest.mark.parametrize("bad", [
    lambda d: echo(d, kind=3), lambda d: (bytes([0, 1]) + d[2:], ("192.0.2.9", 0)), lambda d: echo(d, "192.0.2.8"),
    lambda d: echo(d[:8] + b"x" * 16 + d[24:]), lambda d: echo(d[:25]), lambda d: echo(d + b"x"),
    lambda d: echo(d[:24] + b"\x00\x09"), lambda d: echo(d[:6] + b"\x00\x09" + d[8:24] + b"\x00\x09"),
])
def test_ping_ignores_foreign_spoofed_and_truncated_replies(fast, bad):
    fast(lambda data: [(0, bad(data))])
    result = asyncio.run(netping.ping("192.0.2.9"))
    assert result.sent == 4 and result.ms == []


def test_ping_counts_duplicates_once_and_drops_late_replies(fast, monkeypatch):
    monkeypatch.setattr(netping, "GAP", 0.05)  # host deadline 0.25 s; seq 0 answers at 0.15 s, past its 0.1 s

    def answer(data):
        return [(0.15, echo(data))] if data[6:8] == b"\x00\x00" else [(0, echo(data)), (0, echo(data))]

    fast(answer)
    result = asyncio.run(netping.ping("192.0.2.9"))
    assert result.sent == 4 and len(result.ms) == 3


def test_reply_arriving_before_the_send_returns_still_counts(fast, monkeypatch):
    sock = fast(lambda data: [])

    async def sendto(self, s, data, address):
        s.queue.put_nowait(echo(data))
        await asyncio.sleep(0.005)

    monkeypatch.setattr(asyncio.SelectorEventLoop, "sock_sendto", sendto)
    assert len(asyncio.run(netping.ping("192.0.2.9")).ms) == 4 and sock.closed


def test_read_cap_during_a_suspended_send_never_reports_more_replies_than_sent(fast, monkeypatch):
    sock = fast(lambda data: [])
    monkeypatch.setattr(netping, "READS", 1)

    async def stuck(self, s, data, address):
        s.queue.put_nowait(echo(data))
        await asyncio.sleep(10)

    monkeypatch.setattr(asyncio.SelectorEventLoop, "sock_sendto", stuck)
    result = asyncio.run(netping.ping("192.0.2.9"))
    assert result.sent == 1 and len(result.ms) == 1 and sock.closed


def test_ping_bounds_how_many_packets_it_reads(fast):
    fast(lambda data: [(0, (b"junk", ("192.0.2.9", 0)))] * 100)
    result = asyncio.run(netping.ping("192.0.2.9"))
    assert result.ms == []


def test_ping_skips_receive_errors(fast):
    fast(lambda data: [(0, OSError(113, "No route to host")), (0, echo(data))])
    assert len(asyncio.run(netping.ping("192.0.2.9")).ms) == 4


def test_send_error_is_the_hosts_result(fast, monkeypatch):
    sock = fast(lambda data: [])

    async def refuse(self, s, data, address):
        raise OSError(101, "Network is unreachable")

    monkeypatch.setattr(asyncio.SelectorEventLoop, "sock_sendto", refuse)
    result = asyncio.run(asyncio.wait_for(netping.ping("192.0.2.9"), 1))
    assert result.sent == 0 and result.error == "network is unreachable" and sock.closed


def test_cancel_closes_the_socket(fast):
    sock = fast(lambda data: [])

    async def go():
        task = asyncio.create_task(netping.ping("192.0.2.9"))
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert sock.closed


@pytest.mark.parametrize("code", [1, 13, 97, 93])
def test_refused_socket_is_unavailable(monkeypatch, code):
    def refuse(*_):
        raise OSError(code, "refused")

    monkeypatch.setattr(netping.socket, "socket", refuse)
    with pytest.raises(netping.Unavailable, match="IPv4, E"):
        netping._socket(ipaddress.ip_address("192.0.2.1"))


def test_other_socket_errors_pass_through(monkeypatch):
    def broken(*_):
        raise OSError(12, "Cannot allocate memory")

    monkeypatch.setattr(netping.socket, "socket", broken)
    with pytest.raises(OSError) as raised:
        netping._socket(ipaddress.ip_address("192.0.2.1"))
    assert not isinstance(raised.value, netping.Unavailable)


def test_socket_is_an_unprivileged_nonblocking_datagram(monkeypatch):
    made = []

    class Fake:
        def __init__(self, *args):
            made.append(args)

        def setblocking(self, flag):
            made.append(flag)

    monkeypatch.setattr(netping.socket, "socket", Fake)
    netping._socket(ipaddress.ip_address("192.0.2.1"))
    netping._socket(ipaddress.ip_address("2001:db8::1"))
    assert made == [(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_ICMP), False,
                    (socket.AF_INET6, socket.SOCK_DGRAM, socket.IPPROTO_ICMPV6), False]
