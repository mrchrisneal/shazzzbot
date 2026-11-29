import asyncio
import errno
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from shazzzbot import commands as C
from shazzzbot import netcmd as N
from shazzzbot import netping
from tests.botkit import GUILD, OPER, PERMS, VIEWER, cmd_bot, ctx, make_bot
from tests.command_context import completion

ADMIN = 7
GOOD = netping.Result(4, [1.0, 2.0, 3.0, 2.0])


@pytest.fixture
def net(tmp_path, monkeypatch):
    b, cmds = cmd_bot(tmp_path)
    b.cfg.perms = {**PERMS, "admin": {"users": [ADMIN]}}
    b.audit = AsyncMock(return_value=True)
    monkeypatch.setattr(N, "resolve", AsyncMock(return_value=["192.0.2.9"]))
    monkeypatch.setattr(N.netping, "ping", AsyncMock(return_value=GOOD))
    monkeypatch.setattr(N, "_said_unavailable", set())
    return b, cmds


def call(cmds, name, *args, who=ADMIN):
    c = ctx(who)
    asyncio.run(cmds[name].callback(c, *args))
    return c


def said(c) -> str:
    return c.respond.await_args.args[0]


def test_add_and_ping_require_a_bounded_host_option(net):
    _, commands = net
    for name in ("net add", "net ping"):
        [host] = commands[name].options
        assert host.name == "host" and host.required
        assert host.description == "Host name or IP address"
        assert host.input_type.name == "string" and host.max_length == N.NAME + 1


# --- restore and lines ---

def test_restore_keeps_valid_unique_entries_and_logs_only_indexes(caplog):
    with caplog.at_level(logging.WARNING, logger="shazzzbot.netcmd"):
        hosts = N.restore(["NAS", "nas", "-x secret-token", 5, "192.0.2.1", *[f"h{i}" for i in range(30)]])
    assert hosts[:2] == ["nas", "192.0.2.1"] and len(hosts) == N.HOSTS
    assert "secret-token" not in caplog.text and "entry 1 dropped" in caplog.text and "entry 2 dropped" in caplog.text
    assert N.restore(None) == []
    with caplog.at_level(logging.WARNING, logger="shazzzbot.netcmd"):
        assert N.restore({"a": 1}) == [] and "not a list" in caplog.text


@pytest.mark.parametrize("result, want", [
    (GOOD, "`ok` nas (192.0.2.9) -- 4/4 replies, 0% loss, 1.0/2.0/3.0 ms min/avg/max"),
    (netping.Result(4, [5.0]), "`warn` nas (192.0.2.9) -- 1/4 replies, 75% loss, 5.0/5.0/5.0 ms min/avg/max"),
    (netping.Result(4, []), "`down` nas (192.0.2.9) -- 0/4 replies, 100% loss"),
    (netping.Result(0, [], "network is unreachable"), "`down` nas (192.0.2.9) -- network is unreachable"),
    (netping.Result(3, [1.0, 1.0, 1.0], "network is unreachable"),
     "`warn` nas (192.0.2.9) -- 3/3 replies, 0% loss, 1.0/1.0/1.0 ms min/avg/max, then network is unreachable"),
])
def test_line_reports_loss_and_latency(result, want):
    assert N.line("nas", "192.0.2.9", result) == want
    assert N.line("192.0.2.9", "192.0.2.9", GOOD).startswith("`ok` 192.0.2.9 --")


def test_check_reports_resolve_failures(monkeypatch):
    monkeypatch.setattr(N, "resolve", AsyncMock(side_effect=OSError))
    assert asyncio.run(N.check("nas")) == "`down` nas -- could not resolve"
    bad = ValueError("It resolves only to addresses that cannot be checked.")
    monkeypatch.setattr(N, "resolve", AsyncMock(side_effect=bad))
    assert asyncio.run(N.check("nas")).endswith("cannot be checked.")


def test_run_bounds_concurrency_and_keeps_order(net, monkeypatch):
    live, peak = [0], [0]

    async def slow(address):
        live[0] += 1
        peak[0] = max(peak[0], live[0])
        await asyncio.sleep(0.01)
        live[0] -= 1
        return GOOD

    monkeypatch.setattr(N.netping, "ping", slow)
    names = [f"h{i}" for i in range(12)]
    lines = asyncio.run(N.run(names))
    assert peak[0] == N.AT_ONCE and [text.split()[1] for text in lines] == names


def test_run_time_limit_keeps_finished_lines(net, monkeypatch):
    monkeypatch.setattr(N, "RUN_WAIT", 0.05)

    async def ping(address):
        ping.calls += 1
        await asyncio.sleep(0 if ping.calls == 1 else 1)
        return GOOD

    ping.calls = 0
    monkeypatch.setattr(N.netping, "ping", ping)
    lines = asyncio.run(N.run(["a", "b"]))
    assert lines[0].startswith("`ok` a") and lines[1] == "`down` b -- not checked (time limit)"


def test_an_unavailable_family_fails_only_its_hosts_and_logs_once(net, monkeypatch, caplog):
    async def ping(address):
        if ":" in address:
            raise netping.Unavailable("IPv6, EAFNOSUPPORT")
        return GOOD

    monkeypatch.setattr(N, "resolve", AsyncMock(side_effect=lambda name: [name]))
    monkeypatch.setattr(N.netping, "ping", ping)
    with caplog.at_level(logging.ERROR, logger="shazzzbot.netcmd"):
        lines = asyncio.run(N.run(["192.0.2.1", "2001:db8::1", "2001:db8::2"]))
    assert lines[0].startswith("`ok` 192.0.2.1")
    assert lines[1] == "`down` 2001:db8::1 -- ICMP is not available in this container (IPv6, EAFNOSUPPORT)"
    assert caplog.text.count("refused (IPv6, EAFNOSUPPORT)") == 1


# --- list commands ---

def test_list_is_operate_and_edits_are_admin(net):
    b, cmds = net
    assert said(call(cmds, "net hosts", who=VIEWER)) != said(call(cmds, "net hosts", who=OPER))
    assert "empty" in said(call(cmds, "net hosts", who=OPER))
    for name, args in (("net add", ("nas",)), ("net remove", ("nas",))):
        call(cmds, name, *args, who=OPER)
    assert b.net_hosts == [] and not b.audit.await_count


def test_add_remove_round_trip_is_audited_and_saved(net):
    b, cmds = net
    assert said(call(cmds, "net add", "NAS.")) == "Added nas."
    assert said(call(cmds, "net add", "192.0.2.1")) == "Added 192.0.2.1."
    assert json.loads(Path(b.cfg.state_file).read_text())["net_hosts"] == ["nas", "192.0.2.1"]
    listed = said(call(cmds, "net hosts", who=OPER))
    assert listed == "Hosts (2 of 25):\n1\\. nas\n2\\. 192.0.2.1"
    assert said(call(cmds, "net remove", "nas")) == "Removed nas."
    assert b.net_hosts == ["192.0.2.1"]
    assert [call_.args[1] for call_ in b.audit.await_args_list] == [
        "requested: added `nas` to the host list", "requested: added `192.0.2.1` to the host list",
        "requested: removed `nas` from the host list"]
    assert make_bot(Path(b.cfg.state_file).parent.parent).net_hosts == ["192.0.2.1"]


@pytest.mark.parametrize("host", ["-c 5 x", "a;b", "0.0.0.0", "fe80::1%eth0"])
def test_add_rejects_bad_input_before_anything_else(net, host):
    b, cmds = net
    c = call(cmds, "net add", host)
    assert b.net_hosts == [] and not c.defer.await_count and not N.resolve.await_count


def test_add_refuses_duplicates_and_a_full_list(net):
    b, cmds = net
    b.net_hosts = [f"h{i}" for i in range(N.HOSTS)]
    assert "full" in said(call(cmds, "net add", "nas"))
    assert "already" in said(call(cmds, "net add", "h3"))
    assert len(b.net_hosts) == N.HOSTS and not b.audit.await_count


@pytest.mark.parametrize("error, warning", [(OSError, "it does not resolve right now."),
                                            (ValueError("It resolves only to bad."), "It resolves only to bad.")])
def test_add_warns_but_keeps_unresolvable_hosts(net, monkeypatch, error, warning):
    b, cmds = net
    monkeypatch.setattr(N, "resolve", AsyncMock(side_effect=error))
    assert said(call(cmds, "net add", "nas")) == f"Added nas.\nWarning: {warning}"
    assert b.net_hosts == ["nas"]


def test_add_changes_nothing_without_audit_or_save(net, monkeypatch):
    b, cmds = net
    b.audit = AsyncMock(return_value=False)
    assert said(call(cmds, "net add", "nas")) == C.NO_AUDIT and b.net_hosts == []
    b.audit = AsyncMock(return_value=True)
    monkeypatch.setattr(b, "_save_state", lambda: (_ for _ in ()).throw(OSError("disk full")))
    assert said(call(cmds, "net add", "nas")) == C.FAILED and b.net_hosts == []


def test_concurrent_adds_both_land(net, monkeypatch):
    b, cmds = net

    async def slow_resolve(name):
        await asyncio.sleep(0.01)
        return ["192.0.2.9"]

    monkeypatch.setattr(N, "resolve", slow_resolve)

    async def both():
        await asyncio.gather(cmds["net add"].callback(ctx(ADMIN), "a"), cmds["net add"].callback(ctx(ADMIN), "b"))

    asyncio.run(both())
    assert sorted(b.net_hosts) == ["a", "b"]


def test_remove_unknown_and_autocomplete(net):
    b, cmds = net
    b.net_hosts = ["nas", "router", "192.0.2.1"]
    assert said(call(cmds, "net remove", "printer")) == "That host is not in the list."
    command = cmds["net remove"]
    complete = command.options[0].autocomplete

    def actx(who, guild=GUILD):
        return completion(command, ctx(who, guild=guild), "R")

    assert asyncio.run(complete(actx(ADMIN))) == ["router"]
    assert asyncio.run(complete(actx(OPER))) == [] and asyncio.run(complete(actx(ADMIN, 999))) == []


# --- ping commands ---

@pytest.mark.parametrize(("command", "args"), [("net ping", ("nas",)), ("net port", ("nas", 443))])
def test_no_probe_starts_after_its_exact_grant_is_revoked(net, command, args):
    bot, cmds = net
    caller = ctx(VIEWER)
    bot.perm_groups = {"probes": {"users": [VIEWER], "roles": [], "tier": None,
                                  "grants": [{"command": command, "option": "host", "value": "nas"}]}}

    async def defer(*, ephemeral):
        assert ephemeral
        bot.perm_groups.clear()

    caller.defer.side_effect = defer
    asyncio.run(cmds[command].callback(caller, *args))
    caller.defer.assert_awaited_once()
    caller.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)
    N.resolve.assert_not_awaited()


def test_ping_one_host(net):
    _, cmds = net
    c = call(cmds, "net ping", "NAS", who=OPER)
    assert said(c) == "Ping: 1 hosts, 0 down\n`ok` nas (192.0.2.9) -- 4/4 replies, 0% loss, 1.0/2.0/3.0 ms min/avg/max"
    assert c.defer.await_count == 1
    assert said(call(cmds, "net ping", "a b", who=OPER)).startswith("Give a host name")
    assert said(call(cmds, "net ping", "nas", who=VIEWER)) != said(c)
    assert N.netping.ping.await_count == 1


def test_ping_all_needs_a_list_then_pings_it_then_cools_down(net):
    b, cmds = net
    assert "empty" in said(call(cmds, "net ping-all", who=OPER))
    b.net_hosts = ["a", "b"]
    assert said(call(cmds, "net ping-all", who=OPER)).startswith("Ping: 2 hosts, 0 down\n`ok` a")
    assert said(call(cmds, "net ping-all", who=OPER)).startswith("Try again in")


def test_one_probe_at_a_time_then_a_cooldown(net, monkeypatch):
    _, cmds = net
    gate = asyncio.Event()

    async def held(address):
        await gate.wait()
        return GOOD

    monkeypatch.setattr(N.netping, "ping", held)

    async def race():
        first, second = ctx(OPER), ctx(OPER)
        task = asyncio.create_task(cmds["net ping"].callback(first, "a"))
        await asyncio.sleep(0)
        await cmds["net ping"].callback(second, "b")
        gate.set()
        await task
        third = ctx(OPER)
        await cmds["net ping"].callback(third, "c")
        return second, third

    second, third = asyncio.run(race())
    assert said(second) == "A network check is already running."
    assert said(third).startswith("Try again in")


def test_cooldown_rounds_partial_second_up(net, monkeypatch):
    _, cmds = net
    monkeypatch.setattr(N, "COOLDOWN", 0.1)
    monkeypatch.setattr(N.time, "monotonic", lambda: 100.0)
    call(cmds, "net ping", "a", who=OPER)
    assert said(call(cmds, "net ping", "a", who=OPER)) == "Try again in 1 s."


def test_probe_slot_is_released_after_an_error(net, monkeypatch):
    _, cmds = net
    monkeypatch.setattr(N, "COOLDOWN", 0)
    monkeypatch.setattr(N, "run", AsyncMock(side_effect=RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        call(cmds, "net ping", "a", who=OPER)
    monkeypatch.setattr(N, "run", AsyncMock(return_value=["`ok` a"]))
    assert said(call(cmds, "net ping", "a", who=OPER)) == "Ping: 1 hosts, 0 down\n`ok` a"


def test_port_operate_gate_and_input_validation(net, monkeypatch):
    _, cmds = net
    connect = AsyncMock()
    monkeypatch.setattr(N.asyncio, "open_connection", connect)
    call(cmds, "net port", "nas", 443, who=VIEWER)
    for name, port in (("-p 1 x", 443), ("a;b", 443), ("nas", 0), ("nas", 65536)):
        assert not call(cmds, "net port", name, port, who=OPER).defer.await_count
    assert not connect.await_count and not N.resolve.await_count
    option = next(option for option in cmds["net port"].options if option.name == "port")
    assert option.min_value == 1 and option.max_value == 65535


def test_port_open_closes_writer_and_logs_no_target(net, monkeypatch, caplog):
    _, cmds = net
    writer = SimpleNamespace(close=lambda: None, wait_closed=AsyncMock())
    closed = []
    writer.close = lambda: closed.append(True)
    connect = AsyncMock(return_value=(None, writer))
    monkeypatch.setattr(N.asyncio, "open_connection", connect)
    with caplog.at_level(logging.INFO, logger="shazzzbot.netcmd"):
        c = call(cmds, "net port", "NAS", 443, who=OPER)
    assert said(c).startswith("`ok` nas (192.0.2.9) port 443 -- open, ") and said(c).endswith(" ms")
    assert c.defer.await_count == 1 and c.respond.await_args.kwargs["ephemeral"]
    assert not c.respond.await_args.kwargs["allowed_mentions"].everyone
    connect.assert_awaited_once_with("192.0.2.9", 443)
    assert closed == [True] and writer.wait_closed.await_count == 1
    assert "net port:" in caplog.text and "nas" not in caplog.text and "192.0.2.9" not in caplog.text


@pytest.mark.parametrize("error,text", [(ConnectionRefusedError(), "refused"), (TimeoutError(), "timed out"),
                                       (OSError(errno.ENETUNREACH, "secret"), "network is unreachable")])
def test_port_clean_connect_failures(net, monkeypatch, error, text):
    monkeypatch.setattr(N.asyncio, "open_connection", AsyncMock(side_effect=error))
    assert asyncio.run(N.port_check("nas", 443)) == [f"`down` nas (192.0.2.9) port 443 -- {text}"]


@pytest.mark.parametrize("error,text", [(ValueError("Excluded."), "Excluded."), (TimeoutError(), "could not resolve")])
def test_port_resolution_failure(net, monkeypatch, error, text):
    monkeypatch.setattr(N, "resolve", AsyncMock(side_effect=error))
    assert asyncio.run(N.port_check("nas", 443)) == [f"`down` nas -- {text}"]


def test_port_close_is_bounded_and_shared_slot_released_on_error(net, monkeypatch):
    _, cmds = net
    closed = []

    async def held():
        await asyncio.sleep(10)

    writer = SimpleNamespace(close=lambda: closed.append(True), wait_closed=held)
    monkeypatch.setattr(N, "CLOSE_WAIT", 0.001)
    monkeypatch.setattr(N.asyncio, "open_connection", AsyncMock(return_value=(None, writer)))
    assert asyncio.run(N.port_check("192.0.2.9", 443))[0].startswith("`ok`") and closed == [True]
    monkeypatch.setattr(N, "COOLDOWN", 0)
    monkeypatch.setattr(N, "port_check", AsyncMock(side_effect=RuntimeError))
    with pytest.raises(RuntimeError):
        call(cmds, "net port", "nas", 443, who=OPER)
    assert said(call(cmds, "net ping", "nas", who=OPER)).startswith("Ping:")


@pytest.mark.parametrize("name,kind,server", [("192.0.2.1", "both", ""), ("a;b", "A", ""),
                                            ("nas", "TXT", ""), ("nas", "A", "resolver.example"),
                                            ("nas", "A", "0.0.0.0"), ("nas", "A", "224.0.0.1"),
                                            ("nas", "A", "fe80::1")])
def test_dns_input_validation_before_probe(net, monkeypatch, name, kind, server):
    _, cmds = net
    query = AsyncMock()
    monkeypatch.setattr(N.netdns, "query", query)
    c = call(cmds, "net dns", name, kind, server, who=OPER)
    assert not c.defer.await_count and not query.await_count
    if name == "192.0.2.1":
        assert said(c) == "Give a host name, not an address."


def test_dns_system_deduplicates_and_respects_type(net, monkeypatch):
    _, cmds = net

    async def exercise(kind):
        lookup = AsyncMock(return_value=[(None, None, None, None, (ip, 0))
                                         for ip in ["192.0.2.10", "2001:db8::10", "192.0.2.10"]])
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
        c = ctx(OPER)
        await cmds["net dns"].callback(c, "nas", kind, "")
        return said(c), lookup

    text, lookup = asyncio.run(exercise("both"))
    assert text == "DNS: nas (A+AAAA) via the system resolver\nA 192.0.2.10\nAAAA 2001:db8::10"
    assert lookup.await_args.kwargs["family"] == N.socket.AF_UNSPEC
    monkeypatch.setattr(N, "COOLDOWN", 0)


@pytest.mark.parametrize("kind,family", [("A", N.socket.AF_INET), ("AAAA", N.socket.AF_INET6)])
def test_dns_system_single_family(kind, family, monkeypatch):
    async def exercise():
        lookup = AsyncMock(return_value=[])
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
        assert (await N.dns_check("nas", kind, ""))[-1] == "No records."
        assert lookup.await_args.kwargs["family"] == family

    asyncio.run(exercise())


@pytest.mark.parametrize("error,text", [(TimeoutError(), "timed out"), (OSError(), "could not resolve")])
def test_dns_system_failures(monkeypatch, error, text):
    async def exercise():
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(side_effect=error))
        assert (await N.dns_check("nas", "both", ""))[-1] == text

    asyncio.run(exercise())


def test_dns_selected_server_types_deduplication_cap_fit_and_shared_cooldown(net, monkeypatch, caplog):
    _, cmds = net
    cname = ("CNAME", "other.example")
    rows = [("A", f"192.0.2.{i}") for i in range(1, 21)]
    query = AsyncMock(side_effect=[N.netdns.Answer([cname, *rows]), N.netdns.Answer([cname, ("AAAA", "2001:db8::1")])])
    monkeypatch.setattr(N.netdns, "query", query)
    with caplog.at_level(logging.INFO, logger="shazzzbot.netcmd"):
        c = call(cmds, "net dns", "NAS", "both", "192.0.2.53", who=OPER)
    text = said(c)
    assert text.startswith("DNS: nas (A+AAAA) via 192.0.2.53\nCNAME other.example\nA 192.0.2.1\n")
    assert len(text.splitlines()) == 21 and len(text) <= 2000 and "A 192.0.2.20" not in text
    assert [args.args for args in query.await_args_list] == [("192.0.2.53", "nas", "A"),
                                                          ("192.0.2.53", "nas", "AAAA")]
    assert "nas" not in caplog.text and "192.0.2.53" not in caplog.text
    assert said(call(cmds, "net port", "nas", 443, who=OPER)).startswith("Try again in")
    assert not c.respond.await_args.kwargs["allowed_mentions"].everyone


def test_dns_permission_errors_and_empty_results(net, monkeypatch):
    _, cmds = net
    query = AsyncMock(return_value=N.netdns.Answer(error="no such name"))
    monkeypatch.setattr(N.netdns, "query", query)
    call(cmds, "net dns", "nas", "A", "192.0.2.53", who=VIEWER)
    assert not query.await_count
    assert said(call(cmds, "net dns", "nas", "A", "192.0.2.53", who=OPER)).endswith("A: no such name")


def test_dns_and_port_share_the_inflight_slot(net, monkeypatch):
    _, cmds = net
    gate = asyncio.Event()

    async def held(*_args):
        await gate.wait()
        return N.netdns.Answer()

    monkeypatch.setattr(N.netdns, "query", held)

    async def exercise():
        first, second = ctx(OPER), ctx(OPER)
        task = asyncio.create_task(cmds["net dns"].callback(first, "nas", "A", "192.0.2.53"))
        await asyncio.sleep(0)
        await cmds["net port"].callback(second, "nas", 443)
        assert said(second) == "A network check is already running."
        gate.set()
        await task

    asyncio.run(exercise())


def test_port_real_deadline_and_failed_close(net, monkeypatch):
    async def held(*_args):
        await asyncio.sleep(10)

    monkeypatch.setattr(N, "PORT_WAIT", 0.001)
    monkeypatch.setattr(N.asyncio, "open_connection", held)
    assert asyncio.run(N.port_check("nas", 443))[0].endswith("timed out")
    closed = []
    writer = SimpleNamespace(close=lambda: closed.append(True), wait_closed=AsyncMock(side_effect=OSError))
    monkeypatch.setattr(N.asyncio, "open_connection", AsyncMock(return_value=(None, writer)))
    assert asyncio.run(N.port_check("nas", 443))[0].startswith("`ok`") and closed == [True]


def test_trace_reply_and_private_logs(net, monkeypatch, caplog):
    _, cmds = net
    result = N.nettrace.Trace([N.nettrace.Hop(1, "192.0.2.1", 0.8), N.nettrace.Hop(2),
                              N.nettrace.Hop(3, "192.0.2.9", 3.1, True)])
    trace = AsyncMock(return_value=result)
    monkeypatch.setattr(N.nettrace, "trace", trace)
    with caplog.at_level(logging.INFO, logger="shazzzbot.netcmd"):
        c = call(cmds, "net trace", "NAS", who=OPER)
    assert said(c) == ("Trace: nas (192.0.2.9), 3 hops\n1  192.0.2.1  0.8 ms\n2  *\n"
                       "3  192.0.2.9  3.1 ms (reached)")
    assert trace.await_args.args[0] == "192.0.2.9" and 0 < trace.await_args.args[1] <= N.nettrace.TOTAL
    c.defer.assert_awaited_once_with(ephemeral=True)
    assert c.respond.await_args.kwargs["ephemeral"]
    assert c.respond.await_args.kwargs["allowed_mentions"].to_dict()["parse"] == []
    assert "3 hops, reached yes" in caplog.text and "nas" not in caplog.text and "192.0.2" not in caplog.text


@pytest.mark.parametrize("host", ["-p 1 x", "a;b", "0.0.0.0", "fe80::1%eth0"])
def test_trace_validates_before_any_socket_or_resolution(net, monkeypatch, host):
    _, cmds = net
    trace = AsyncMock()
    monkeypatch.setattr(N.nettrace, "trace", trace)
    assert not call(cmds, "net trace", host, who=OPER).defer.await_count
    trace.assert_not_awaited()
    N.resolve.assert_not_awaited()


def test_trace_permission_slot_and_cooldown_are_shared(net, monkeypatch):
    _, cmds = net
    entered, release = asyncio.Event(), asyncio.Event()

    async def held(*_args):
        entered.set()
        await release.wait()
        return N.nettrace.Trace()

    monkeypatch.setattr(N.nettrace, "trace", held)
    assert said(call(cmds, "net trace", "nas", who=VIEWER)) == "Not allowed."

    async def exercise():
        first, second = ctx(OPER), ctx(OPER)
        task = asyncio.create_task(cmds["net trace"].callback(first, "nas"))
        await entered.wait()
        await cmds["net port"].callback(second, "nas", 443)
        assert said(second) == "A network check is already running."
        release.set()
        await task
        third = ctx(OPER)
        await cmds["net ping"].callback(third, "nas")
        assert said(third).startswith("Try again in")

    asyncio.run(exercise())


@pytest.mark.parametrize("exc,text", [(ValueError("It resolves only to addresses that cannot be checked."),
                                      "It resolves only to addresses that cannot be checked."),
                                     (OSError("private"), "could not resolve"), (TimeoutError(), "could not resolve")])
def test_trace_resolve_failures(net, monkeypatch, exc, text):
    monkeypatch.setattr(N, "resolve", AsyncMock(side_effect=exc))
    assert asyncio.run(N.trace_check("nas")) == [f"`down` nas -- {text}"]


def test_trace_unreachable_time_limit_and_worst_case_fit(net, monkeypatch):
    _, cmds = net
    result = N.nettrace.Trace([N.nettrace.Hop(1, "192.0.2.1", 1.2, error="unreachable (code 1)")])
    monkeypatch.setattr(N.nettrace, "trace", AsyncMock(return_value=result))
    assert asyncio.run(N.trace_check("192.0.2.9"))[-1] == "1  192.0.2.1  1.2 ms unreachable (code 1)"
    result = N.nettrace.Trace([N.nettrace.Hop(i, "2001:db8:ffff:ffff:ffff:ffff:ffff:ffff", 999.9)
                              for i in range(1, 21)], "time limit")
    monkeypatch.setattr(N.nettrace, "trace", AsyncMock(return_value=result))
    name = ".".join(["a" * 63] * 3 + ["b" * 61])
    reply = said(call(cmds, "net trace", name, who=OPER))
    assert len(reply) <= 2000 and reply.endswith("time limit")


def test_trace_releases_slot_after_error(net, monkeypatch):
    _, cmds = net
    monkeypatch.setattr(N, "COOLDOWN", 0)
    monkeypatch.setattr(N.nettrace, "trace", AsyncMock(side_effect=RuntimeError))
    with pytest.raises(RuntimeError):
        call(cmds, "net trace", "nas", who=OPER)
    assert said(call(cmds, "net ping", "nas", who=OPER)).startswith("Ping:")


@pytest.mark.parametrize("name, args", [("net port", ("nas", 443)), ("net dns", ("nas",)), ("net trace", ("nas",))])
def test_inspections_wait_for_the_probe_slot(net, name, args):
    _, cmds = net
    call(cmds, "net ping", "nas", who=OPER)
    assert said(call(cmds, name, *args, who=OPER)).startswith("Try again in")


# --- logging ---

def test_check_maps_other_socket_errors_to_a_down_line(net, monkeypatch, caplog):
    monkeypatch.setattr(N.netping, "ping", AsyncMock(side_effect=OSError(errno.EMFILE, "x")))
    with caplog.at_level(logging.WARNING, logger="shazzzbot.netcmd"):
        assert asyncio.run(N.check("nas")) == "`down` nas (192.0.2.9) -- too many open files"
    assert "socket error EMFILE" in caplog.text and "192.0.2" not in caplog.text
    monkeypatch.setattr(N.netping, "ping", AsyncMock(side_effect=ConnectionError()))
    assert asyncio.run(N.check("nas")) == "`down` nas (192.0.2.9) -- socket error"


def test_run_time_limit_is_logged(net, monkeypatch, caplog):
    monkeypatch.setattr(N, "RUN_WAIT", 0.01)

    async def slow(address):
        await asyncio.sleep(1)

    monkeypatch.setattr(N.netping, "ping", slow)
    with caplog.at_level(logging.WARNING, logger="shazzzbot.netcmd"):
        asyncio.run(N.run(["a", "b"]))
    assert "net ping: time limit, 0 of 2 hosts checked" in caplog.text


@pytest.mark.parametrize("result, end", [
    (N.nettrace.Trace(error="time limit"), "time limit"),
    (N.nettrace.Trace(error="network is unreachable"), "socket error"),
    (N.nettrace.Trace([N.nettrace.Hop(1, "192.0.2.9", 1.0, True)]), "reached"),
    (N.nettrace.Trace([N.nettrace.Hop(1, "192.0.2.1", 1.0, error="unreachable (code 1)")]), "unreachable"),
    (N.nettrace.Trace([N.nettrace.Hop(1)]), "hop limit"),
    (N.nettrace.Trace(), "hop limit"),
])
def test_trace_logs_its_terminal_reason(net, monkeypatch, caplog, result, end):
    monkeypatch.setattr(N.nettrace, "trace", AsyncMock(return_value=result))
    with caplog.at_level(logging.INFO, logger="shazzzbot.netcmd"):
        asyncio.run(N.trace_check("nas"))
    assert f"end {end}," in caplog.text and "192.0.2" not in caplog.text


@pytest.mark.parametrize("answers, outcome", [
    ([N.netdns.Answer([("A", "192.0.2.1")])], "answered, 1 records"),
    ([N.netdns.Answer(error="no such name")], "failed, 0 records"),
    ([N.netdns.Answer()], "no records, 0 records"),
])
def test_dns_outcome_never_says_answered_on_failure(net, monkeypatch, caplog, answers, outcome):
    _, cmds = net
    monkeypatch.setattr(N.netdns, "query", AsyncMock(side_effect=answers))
    with caplog.at_level(logging.INFO, logger="shazzzbot.netcmd"):
        call(cmds, "net dns", "nas", "A", "192.0.2.53", who=OPER)
    assert f"net dns: {outcome}" in caplog.text


def test_dns_partial_outcome(net, monkeypatch, caplog):
    _, cmds = net
    query = AsyncMock(side_effect=[N.netdns.Answer([("A", "192.0.2.1")]), N.netdns.Answer(error="timed out")])
    monkeypatch.setattr(N.netdns, "query", query)
    with caplog.at_level(logging.INFO, logger="shazzzbot.netcmd"):
        call(cmds, "net dns", "nas", "both", "192.0.2.53", who=OPER)
    assert "net dns: partial, 1 records" in caplog.text


def test_port_down_outcome(net, monkeypatch, caplog):
    _, cmds = net
    monkeypatch.setattr(N, "port_check", AsyncMock(return_value=["`down` nas port 443 -- refused"]))
    with caplog.at_level(logging.INFO, logger="shazzzbot.netcmd"):
        call(cmds, "net port", "nas", 443, who=OPER)
    assert "net port: down, 0 records" in caplog.text


@pytest.mark.parametrize("name, args, reason", [
    ("net port", ("a;b", 443), "port refused: invalid input"),
    ("net dns", ("192.0.2.1",), "dns refused: invalid input"),
    ("net dns", ("nas", "A", "0.0.0.0"), "dns refused: invalid server"),
    ("net trace", ("a;b",), "trace refused: invalid host"),
    ("net add", ("a;b",), "add refused: invalid host"),
    ("net ping", ("a;b",), "ping refused: invalid host"),
])
def test_input_refusals_log_a_fixed_reason(net, caplog, name, args, reason):
    _, cmds = net
    with caplog.at_level(logging.INFO, logger="shazzzbot.netcmd"):
        call(cmds, name, *args, who=OPER if name != "net add" else ADMIN)
    assert f"net {reason}" in caplog.text and "a;b" not in caplog.text and "0.0.0.0" not in caplog.text


def test_busy_and_cooldown_refusals_are_logged(net, monkeypatch, caplog):
    _, cmds = net
    gate = asyncio.Event()

    async def held(address):
        await gate.wait()
        return GOOD

    monkeypatch.setattr(N.netping, "ping", held)

    async def race():
        task = asyncio.create_task(cmds["net ping"].callback(ctx(OPER), "a"))
        await asyncio.sleep(0)
        await cmds["net port"].callback(ctx(OPER), "b", 443)
        gate.set()
        await task
        await cmds["net ping-all"].callback(ctx(OPER))

    b, _ = net
    b.net_hosts = ["a"]
    with caplog.at_level(logging.INFO, logger="shazzzbot.netcmd"):
        asyncio.run(race())
    assert "net port refused: busy" in caplog.text and "net ping-all refused: cooldown" in caplog.text


def test_ping_all_is_operate(net):
    b, cmds = net
    b.net_hosts = ["a"]
    assert said(call(cmds, "net ping-all", who=VIEWER)) == "Not allowed."


def test_repeated_input_refusals_keep_replying_but_log_once(net, caplog):
    _, cmds = net
    with caplog.at_level(logging.INFO, logger="shazzzbot.netcmd"):
        first = call(cmds, "net ping", "a;b", who=OPER)
        second = call(cmds, "net ping", "a;b", who=OPER)
    assert said(first) == said(second)
    assert caplog.text.count("net ping refused: invalid host") == 1


def test_add_rechecks_the_member_before_it_resolves_the_host(net):
    b, cmds = net
    caller = ctx(ADMIN)

    async def defer(**_kwargs):
        caller.guild.fetch_member.side_effect = OSError()

    caller.defer.side_effect = defer
    asyncio.run(cmds["net add"].callback(caller, "nas"))
    N.resolve.assert_not_awaited()
    assert "nas" not in b.net_hosts
    assert said(caller) == "Not allowed."
