import asyncio
import errno
import ipaddress
import socket
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from shazzzbot import nettrace as T


def error(address, kind, code=0, number=errno.EHOSTUNREACH, *, origin=None, family=None):
    ip = ipaddress.ip_address(address)
    v6 = ip.version == 6
    header = struct.pack("=IBBBBII", number, (3 if v6 else 2) if origin is None else origin, kind, code, 0, 0, 0)
    af = family if family is not None else socket.AF_INET6 if v6 else socket.AF_INET
    offender = struct.pack("=H", af) + bytes(6 if v6 else 2) + ip.packed + bytes(4 if v6 else 8)
    return (socket.IPPROTO_IPV6 if v6 else socket.IPPROTO_IP,
            T.IPV6_RECVERR if v6 else T.IP_RECVERR, header + offender)


def packet(control, address="192.0.2.9", hop=1, data=T.PAYLOAD, flags=0):
    return data, control, flags, (address, T.PORT + hop)


@pytest.fixture
def sockets(monkeypatch):
    plans = []
    made = []

    class Sock:
        def __init__(self, events):
            self.events = list(events)
            self.options = []
            self.closed = False

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.closed = True

        def setblocking(self, flag):
            assert flag is False

        def setsockopt(self, *args):
            self.options.append(args)

        def recvmsg(self, size, control_size, flags):
            assert (size, control_size) == (64, 256)
            assert flags == socket.MSG_ERRQUEUE | socket.MSG_DONTWAIT
            if not self.events:
                raise BlockingIOError
            event = self.events.pop(0)
            if isinstance(event, Exception):
                raise event
            return event

    def factory(*args):
        sock = Sock(plans.pop(0))
        sock.args = args
        made.append(sock)
        return sock

    values = {key: getattr(socket, key) for key in ("AF_INET", "AF_INET6", "SOCK_DGRAM", "IPPROTO_UDP",
                                                   "IPPROTO_IP", "IPPROTO_IPV6", "IP_TTL", "IPV6_UNICAST_HOPS",
                                                   "MSG_ERRQUEUE", "MSG_DONTWAIT", "MSG_CTRUNC", "MSG_TRUNC")}
    monkeypatch.setattr(T, "socket", SimpleNamespace(socket=factory, **values))
    monkeypatch.setattr(T, "WAIT", 0.01)
    monkeypatch.setattr(T, "POLL", 0.001)

    async def run(address="192.0.2.9", budget=None, send_error=None):
        send = AsyncMock(side_effect=send_error)
        monkeypatch.setattr(asyncio.get_running_loop(), "sock_sendto", send)
        result = await T.trace(address, budget)
        return result, send

    return plans, made, run


def test_ipv4_ttl_hop_timeout_then_destination(sockets):
    plans, made, run = sockets
    plans.extend([[packet([error("192.0.2.1", 11)])], [],
                  [packet([error("192.0.2.9", 3, 3, errno.ECONNREFUSED)], hop=3)]])
    result, send = asyncio.run(run())
    assert len(result.hops) == 3 and result.reached and not result.error
    assert result.hops[0].address == "192.0.2.1" and result.hops[0].ms >= 0
    assert result.hops[1] == T.Hop(2)
    assert result.hops[2].address == "192.0.2.9" and result.hops[2].reached
    assert all(sock.closed for sock in made)
    for hop, sock in enumerate(made, 1):
        assert sock.args == (socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        assert sock.options == [(socket.IPPROTO_IP, socket.IP_TTL, hop), (socket.IPPROTO_IP, T.IP_RECVERR, 1)]
    assert [call.args for call in send.await_args_list] == [
        (sock, bytes(8), ("192.0.2.9", T.PORT + i)) for i, sock in enumerate(made, 1)]


def test_ipv6_ttl_hop_and_port_unreachable(sockets):
    plans, made, run = sockets
    plans.extend([[packet([error("2001:db8::1", 3)], address="2001:db8::9")],
                  [packet([error("2001:db8::9", 1, 4, errno.ECONNREFUSED)], address="2001:db8::9", hop=2)]])
    result, _ = asyncio.run(run("2001:db8::9"))
    assert [hop.address for hop in result.hops] == ["2001:db8::1", "2001:db8::9"]
    assert result.reached and all(sock.closed for sock in made)
    assert made[0].options == [(socket.IPPROTO_IPV6, socket.IPV6_UNICAST_HOPS, 1),
                               (socket.IPPROTO_IPV6, T.IPV6_RECVERR, 1)]


@pytest.mark.parametrize("address,kind,code", [("192.0.2.1", 3, 1), ("2001:db8::1", 1, 1)])
def test_other_unreachable_stops_without_claiming_destination(sockets, address, kind, code):
    plans, made, run = sockets
    destination = "2001:db8::9" if ":" in address else "192.0.2.9"
    plans.append([packet([error(address, kind, code)], address=destination)])
    result, _ = asyncio.run(run(destination))
    assert len(result.hops) == 1 and not result.reached
    assert result.hops[0].error == f"unreachable (code {code})" and made[0].closed


def test_port_unreachable_from_a_router_is_not_reached(sockets):
    plans, _, run = sockets
    plans.append([packet([error("192.0.2.1", 3, 3, errno.ECONNREFUSED)])])
    result, _ = asyncio.run(run())
    assert not result.reached and result.hops[0].error == "unreachable (code 3)"


@pytest.mark.parametrize("data", [b"", bytes(3)])
def test_a_short_icmp_quote_still_matches_its_destination_and_port(sockets, data):
    plans, _, run = sockets
    plans.append([packet([error("192.0.2.9", 3, 3, errno.ECONNREFUSED)], data=data)])
    result, _ = asyncio.run(run())
    assert result.reached and len(result.hops) == 1


@pytest.mark.parametrize("control", [
    [], [(socket.IPPROTO_IP, T.IP_RECVERR, b"short")], [(socket.IPPROTO_IPV6, T.IPV6_RECVERR, bytes(44))],
    [(socket.IPPROTO_IP, 999, bytes(32))], [error("192.0.2.1", 11, family=socket.AF_INET6)],
    [error("192.0.2.1", 11, origin=1)], [error("192.0.2.1", 11, code=1)],
    [error("192.0.2.1", 5)], [error("0.0.0.0", 11)], [error("224.0.0.1", 11)],
])
def test_malformed_or_unrelated_ancillary_is_ignored(sockets, control):
    plans, made, run = sockets
    plans.append([packet(control), packet([error("192.0.2.9", 3, 3, errno.ECONNREFUSED)])])
    result, _ = asyncio.run(run())
    assert len(result.hops) == 1 and result.reached and made[0].closed


@pytest.mark.parametrize("bad", [
    packet([error("192.0.2.1", 11)], address="192.0.2.8"),
    packet([error("192.0.2.1", 11)], hop=2), packet([error("192.0.2.1", 11)], data=b"other"),
    packet([error("192.0.2.1", 11)], data=bytes(9)),
    packet([error("192.0.2.1", 11)], flags=socket.MSG_CTRUNC),
    packet([error("192.0.2.1", 11)], flags=socket.MSG_TRUNC),
    (T.PAYLOAD, [], 0, ()), (T.PAYLOAD, [], 0, ("bad", T.PORT + 1)),
])
def test_error_queue_must_match_original_probe(sockets, bad):
    plans, _, run = sockets
    plans.append([bad, packet([error("192.0.2.9", 3, 3, errno.ECONNREFUSED)])])
    result, _ = asyncio.run(run())
    assert result.reached and len(result.hops) == 1


def test_reads_and_hop_counts_are_bounded(sockets, monkeypatch):
    plans, made, run = sockets
    monkeypatch.setattr(T, "READS", 2)
    plans.extend([[packet([])] * 3 for _ in range(T.HOPS)])
    result, send = asyncio.run(run())
    assert len(result.hops) == 20 and send.await_count == 20 and not result.reached
    assert all(hop.ms is None for hop in result.hops)
    assert all(sock.closed and len(sock.events) == 1 for sock in made)


def test_total_deadline_preserves_earlier_hops_and_closes_current_socket(sockets, monkeypatch):
    plans, made, run = sockets
    plans.extend([[packet([error("192.0.2.1", 11)])], []])
    monkeypatch.setattr(T, "TOTAL", 0.02)
    monkeypatch.setattr(T, "WAIT", 1)
    result, _ = asyncio.run(run())
    assert len(result.hops) == 1 and result.error == "time limit"
    assert len(made) == 2 and all(sock.closed for sock in made)


def test_an_exhausted_budget_opens_no_socket(sockets):
    _, made, run = sockets
    result, send = asyncio.run(run(budget=0))
    assert result.error == "time limit" and not made and not send.await_count


@pytest.mark.parametrize("exc,why", [(OSError(errno.ENETUNREACH, "private"), "network is unreachable"),
                                    (OSError("private"), "OSError")])
def test_send_errors_are_clean_and_close_socket(sockets, exc, why):
    plans, made, run = sockets
    plans.append([])
    result, _ = asyncio.run(run(send_error=exc))
    assert result.error == why and not result.hops and made[0].closed


def test_cancellation_and_setup_failure_always_close(sockets, monkeypatch):
    plans, made, _ = sockets
    plans.append([])

    async def cancel():
        monkeypatch.setattr(asyncio.get_running_loop(), "sock_sendto", AsyncMock())
        task = asyncio.create_task(T.trace("192.0.2.9"))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel())
    assert made[0].closed
    sock = made[0]
    sock.closed = False
    monkeypatch.setattr(T.socket, "socket", lambda *_args: sock)
    monkeypatch.setattr(sock, "setsockopt", lambda *_args: (_ for _ in ()).throw(OSError(errno.EPERM, "private")))
    assert asyncio.run(T.trace("192.0.2.9")).error == "operation not permitted"
    assert sock.closed
