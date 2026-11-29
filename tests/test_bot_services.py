import asyncio
import json
import logging
import runpy
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from shazzzbot import bot as B
from shazzzbot import commands as C
from shazzzbot import jobs, panel, relay, services
from shazzzbot.config import Output
from shazzzbot.docker import Container
from shazzzbot.services import Result, Service
from tests.botkit import (
    GUILD,
    OPER,
    PANEL,
    STRANGER,
    VIEWER,
    channel,
    cmd_bot,
    commands,
    ctx,
    make_bot,
    release_reply,
    wire,
)
from tests.test_jobs import NOW, Frozen


def test_main(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(f"config_format = 1\nguild_id = {GUILD}\nstate_file = \"{tmp_path}/s.json\"\n"
                    f"[[outputs]]\nchannel = {PANEL}\n")
    monkeypatch.setenv("SHAZZZBOT_CONFIG", str(path))
    monkeypatch.setenv("DISCORD_TOKEN", "secret")
    seen = []
    monkeypatch.setattr(B.Bot, "run", lambda self, token: seen.append((self, token)))
    B.main()
    (b, token), = seen
    assert token == "secret" and b.cfg.guild_id == GUILD and "docker restart" in commands(b)


@pytest.mark.parametrize("header", ["", "config_format = 3\n"])
def test_main_exits_cleanly_on_an_unsupported_config_format(tmp_path, monkeypatch, header):
    path = tmp_path / "config.toml"
    path.write_text(f"{header}guild_id = {GUILD}\n[[outputs]]\nchannel = {PANEL}\n")
    monkeypatch.setenv("SHAZZZBOT_CONFIG", str(path))
    monkeypatch.setenv("DISCORD_TOKEN", "secret")
    with pytest.raises(SystemExit) as e:
        B.main()
    assert str(e.value.code).startswith(f"{path}: ")


def test_dunder_main_calls_main(monkeypatch):
    main = MagicMock()
    monkeypatch.setattr(B, "main", main)
    monkeypatch.delenv("SHAZZZBOT_ROLE", raising=False)
    runpy.run_module("shazzzbot", run_name="__main__")
    main.assert_called_once_with()


def test_dunder_main_runs_the_relay_role(monkeypatch):
    main = MagicMock()
    monkeypatch.setattr(relay, "main", main)
    monkeypatch.setenv("SHAZZZBOT_ROLE", "relay")
    runpy.run_module("shazzzbot", run_name="__main__")
    main.assert_called_once_with()


def test_dunder_main_refuses_an_unknown_role(monkeypatch):
    monkeypatch.setenv("SHAZZZBOT_ROLE", "evil")
    with pytest.raises(SystemExit, match="must be bot or relay"):
        runpy.run_module("shazzzbot", run_name="__main__")


def test_service_checks_use_the_relay_when_configured(tmp_path, monkeypatch):
    b = make_bot(tmp_path, services=[Service("A", public_url="https://a/")],
                 relays=[relay.Relay("https://r", "k", "0" * 64)])
    b.http_session = MagicMock(get=MagicMock(return_value=release_reply(404, {})))
    seen = []

    async def ping(http, r):
        return panel.FINE, 5.0, "", B.__version__
    monkeypatch.setattr(relay, "ping", ping)

    async def probe_via(http, r, url, expect):
        seen.append((http, r, url, expect))
        return True, "1ms", 1.0

    got = []

    async def check_all(svcs, cs, http, remote, **kwargs):
        got.append(await remote("https://a/", ""))
        return []
    monkeypatch.setattr(relay, "probe_via", probe_via)
    monkeypatch.setattr(services, "check_all", check_all)

    async def go():
        await b.build()
        await b._svc_task
    asyncio.run(go())
    assert seen == [(b.http_session, b.cfg.relays[0], "https://a/", "")] and got == [(True, "1ms", 1.0)]


def test_services_and_external_checks_share_one_section_and_both_feed_alerts(tmp_path):
    svcs = [Service("Internal", "web"), Service("Outside", tcp="host:22")]
    b = make_bot(tmp_path, services=svcs, outputs=[Output(PANEL, {"services": "text"})])
    b.svc_results = [Result(panel.CRITICAL, "missing", "N/A", "N/A", "N/A", "container missing"),
                     Result(panel.WARNING, "", "2000ms", "N/A", "N/A", "slow")]
    sections = asyncio.run(b.collect())
    keys = [s.key for s in sections]
    assert "external" not in keys and keys.count("services") == 1
    combined = next(s for s in sections if s.key == "services")
    assert combined.parts[0].rows[1][1][0] == "Internal" and len(combined.parts[0].rows) == 2
    external = next(p for p in combined.parts if p.heading == "External Checks" and p.only == "image")
    assert external.rows[1][1][0] == "Outside" and external.icons == ["", "dot1"]
    alerts = next(r for r in b._system if r.label == "Alerts")
    assert list(alerts.issues) == [(panel.CRITICAL, "Internal container missing"), (panel.WARNING, "Outside slow")]
    embeds = b._fit(b.main, sections)
    services_embed = next(e for e in embeds if e.title == "Services")
    assert "External Checks" in services_embed.description
    assert b.main.modes["services"] == "text" and "external" not in b.main.modes
    b.main.render = {}
    b._fit(b.main, sections)
    assert b.main.modes["services"] == "image"


def test_container_schedules_feed_tasks_and_system_with_ignore_and_rename(tmp_path, monkeypatch):
    b = make_bot(tmp_path, timezone="America/Los_Angeles",
                 tasks_rename={"auto-updater": "Container maintenance"})
    b._read_tasks = AsyncMock(return_value={"generated": NOW.timestamp(), "jobs": [],
                                            "integrity": {"complete": True, "disks": []}})
    b.containers = [Container("w", "auto-updater", "running", "Up", image="watchtower",
                              command="/watchtower --schedule '0 0 22 * * *'")]
    monkeypatch.setattr(B, "datetime", Frozen)
    monkeypatch.setattr(jobs, "datetime", Frozen)
    sections = asyncio.run(b.collect())
    tasks = next(s for s in sections if s.key == "tasks")
    assert "Container maintenance" in str(tasks.parts[-1].rows)
    assert "Container maintenance" in next(r.text for r in b._system if r.label == "Tasks")
    b.cfg.tasks_ignore = ["Container maintenance"]
    sections = asyncio.run(b.collect())
    tasks = next(s for s in sections if s.key == "tasks")
    assert tasks.parts[-1].rows == [(panel.FINE, ("none",))]
    assert next(r.text for r in b._system if r.label == "Tasks") == "idle"


def test_completed_task_durations_persist_and_are_not_rewritten_or_guessed(tmp_path, monkeypatch):
    data = {"generated": NOW.timestamp(), "jobs": [{"name": "backup", "cron": "0 0 * * *"}],
            "durations": {"backup": {"at": NOW.timestamp() - 60, "seconds": 3900},
                          "invalid": {"at": True, "seconds": "bad"}},
            "integrity": {"complete": True, "disks": []}}
    monkeypatch.setattr(B, "datetime", Frozen)
    monkeypatch.setattr(jobs, "datetime", Frozen)
    b = make_bot(tmp_path, tasks_rename={"backup": "Nightly backup"})
    b._read_tasks = AsyncMock(return_value=data)
    b._save_state = MagicMock(wraps=b._save_state)
    sections = asyncio.run(b.collect())
    tasks = next(s for s in sections if s.key == "tasks")
    assert tasks.parts[-1].rows[0][1][1:] == ("Nightly backup", "(last took 1h05m)")
    b._save_state.assert_called_once_with()
    asyncio.run(b.collect())
    b._save_state.assert_called_once_with()
    stored = json.loads((tmp_path / "data" / "state.json").read_text())
    assert stored["task_times"] == {"backup": {"at": NOW.timestamp() - 60, "seconds": 3900.0}}
    restarted = make_bot(tmp_path, tasks_rename={"backup": "Renamed"})
    restarted._read_tasks = AsyncMock(return_value=data)
    data.pop("durations")
    sections = asyncio.run(restarted.collect())
    tasks = next(s for s in sections if s.key == "tasks")
    assert tasks.parts[-1].rows[0][1][1:] == ("Renamed", "(last took 1h05m)")
    restarted._read_tasks.return_value = None
    asyncio.run(restarted.collect())
    assert restarted._task_times == stored["task_times"]
    data["durations"] = {"backup": {"at": NOW.timestamp() - 30, "seconds": None}}
    restarted._read_tasks.return_value = data
    sections = asyncio.run(restarted.collect())
    tasks = next(s for s in sections if s.key == "tasks")
    assert tasks.parts[-1].rows[0][1][1:] == ("Renamed", "")
    assert make_bot(tmp_path)._task_times["backup"]["seconds"] is None


def test_task_duration_save_failure_is_retried_on_the_next_collection(tmp_path):
    import pytest

    b = make_bot(tmp_path)
    b._read_tasks = AsyncMock(return_value={"durations": {"backup": {"at": 1, "seconds": 45}},
                                            "integrity": {"complete": True, "disks": []}})
    save = b._save_state
    b._save_state = MagicMock(side_effect=OSError("disk full"))
    with pytest.raises(OSError, match="disk full"):
        asyncio.run(b.collect())
    assert b._task_times == {}
    b._save_state = save
    asyncio.run(b.collect())
    assert make_bot(tmp_path)._task_times == {"backup": {"at": 1.0, "seconds": 45.0}}


def test_mover_run_duration_save_failure_is_retried_and_lands_under_the_native_key(tmp_path, monkeypatch):
    from shazzzbot import panelwork, tasktimes
    from shazzzbot.unraid import Array, Parity

    b = make_bot(tmp_path)
    b._read_tasks = AsyncMock(return_value=None)
    clock = [100.0]
    monkeypatch.setattr(panelwork.time, "monotonic", lambda: clock[0])
    def mover(active):
        b._read_array = AsyncMock(return_value=Array("t", "7", "STARTED", active,
                                                     Parity("", False, False, 0.0, 0.0, 0, 0, 0, 0)))
    for active, at in ((False, 100.0), (True, 160.0), (False, 760.0)):
        mover(active)
        clock[0] = at
        if at == 760.0:
            save = b._save_state
            b._save_state = MagicMock(side_effect=OSError("disk full"))
            with pytest.raises(OSError, match="disk full"):
                asyncio.run(b.collect())
            assert tasktimes.MOVER not in b._task_times
            b._save_state = save
        asyncio.run(b.collect())
    assert make_bot(tmp_path)._task_times[tasktimes.MOVER]["seconds"] == 600.0


def test_an_unreadable_mover_poll_ends_the_run_even_when_that_cycle_fails_to_save(tmp_path, monkeypatch):
    from shazzzbot import panelwork, tasktimes
    from shazzzbot.unraid import Array, Parity

    b = make_bot(tmp_path)
    clock = [0.0]
    monkeypatch.setattr(panelwork.time, "monotonic", lambda: clock[0])
    save = b._save_state
    for active, at in ((False, 100.0), (True, 160.0), (None, 200.0), (True, 300.0), (False, 900.0)):
        clock[0] = at
        b._read_array = AsyncMock(return_value=None if active is None else Array(
            "t", "7", "STARTED", active, Parity("", False, False, 0.0, 0.0, 0, 0, 0, 0)))
        b._read_tasks = AsyncMock(return_value={"durations": {"backup": {"at": at, "seconds": 5}}}
                                  if active is None else None)
        b._save_state = MagicMock(side_effect=OSError("disk full")) if active is None else save
        if active is None:
            with pytest.raises(OSError, match="disk full"):
                asyncio.run(b.collect())
        else:
            asyncio.run(b.collect())
    assert tasktimes.MOVER not in b._task_times


def test_service_check_cache_belongs_to_each_bot_and_retains_last_results(tmp_path, monkeypatch):
    svcs = [Service("Box", "web"), Service("External", tcp="host:22", every=120)]
    b = make_bot(tmp_path, services=svcs)
    now = [0.0]
    monkeypatch.setattr(services.time, "monotonic", lambda: now[0])
    fine = Result(panel.FINE, "", "1ms", "N/A", "N/A")
    failed = Result(panel.CRITICAL, "", "refused", "N/A", "N/A", "local refused")
    check = AsyncMock(return_value=fine)
    monkeypatch.setattr(services, "check", check)
    async def go():
        await b._check_services(MagicMock())
        assert b.svc_results == [fine, fine] and check.await_count == 2
        check.return_value = failed
        now[0] = B.SERVICES_EVERY
        await b._check_services(MagicMock())
        assert b.svc_results == [failed, fine] and check.await_count == 3
        now[0] = 2 * B.SERVICES_EVERY
        await b._check_services(MagicMock())
        assert b.svc_results == [failed, failed] and check.await_count == 5
        other = make_bot(tmp_path, services=svcs)
        await other._check_services(MagicMock())
        assert other._svc_cache is not b._svc_cache and check.await_count == 7
    asyncio.run(go())


def test_public_tcp_checks_use_any_relay_and_never_fall_back_locally(tmp_path, monkeypatch):
    rs = [relay.Relay("https://a", "k", "0" * 64), relay.Relay("https://b", "k", "0" * 64)]
    b = make_bot(tmp_path, services=[Service("SSH", public_tcp="host:22")], relays=rs)
    monkeypatch.setattr(relay, "ping", AsyncMock(return_value=(panel.FINE, 1.0, "", B.__version__)))
    direct = AsyncMock()
    monkeypatch.setattr(services, "probe_tcp", direct)
    rounds = [[[(False, "timeout", 0.0)], [(True, "2ms", 2.0)]],
              [[(False, "closed", 0.0)], None], [None, None]]
    async def ask(http, r, targets):
        assert targets == [{"tcp": "host:22"}]
        return rounds[0][rs.index(r)]
    monkeypatch.setattr(relay, "ask", ask)
    async def go():
        await b._check_services(MagicMock())
        assert b.svc_results[0].level == panel.FINE and b.svc_results[0].public == "2ms"
        b._svc_cache.clear()
        rounds.pop(0)
        await b._check_services(MagicMock())
        assert b.svc_results[0].level == panel.CRITICAL and b.svc_results[0].why == "public closed"
        b._svc_cache.clear()
        rounds.pop(0)
        await b._check_services(MagicMock())
        assert b.svc_results[0].level == panel.WARNING and b.svc_results[0].why == "no relay"
    asyncio.run(go())
    direct.assert_not_awaited()


def test_published_ports_are_checked_through_the_relay(tmp_path, monkeypatch):
    b = make_bot(tmp_path, public_host="x.example.com", relays=[relay.Relay("https://r", "k", "0" * 64)])
    b.http_session = MagicMock()

    async def ping(http, r):
        return panel.FINE, 5.0, "", B.__version__
    monkeypatch.setattr(relay, "ping", ping)
    b.containers = [Container("1", "web", "running", "Up", ports=(80, 443)), Container("2", "db", "running", "Up")]
    answers = [[443], None]

    async def open_ports(http, r, host, ports):
        assert (host, sorted(ports)) == ("x.example.com", [80, 443])
        return answers.pop(0)
    monkeypatch.setattr(relay, "open_ports", open_ports)

    async def go():
        await b._check_services(b.http_session)
        first = b.exposed
        await b._check_services(b.http_session)
        return first
    assert asyncio.run(go()) == [("web", 443)] and b.exposed is None


def test_nodes_are_the_bot_plus_each_relay_and_changes_are_logged(tmp_path, monkeypatch, caplog):
    rs = [relay.Relay("https://a:8443", "k", "0" * 64), relay.Relay("https://b:8443", "k", "0" * 64)]
    b = make_bot(tmp_path, relays=rs)
    b.http_session = MagicMock(get=MagicMock(return_value=release_reply(404, {})))
    rounds = [{rs[0]: (panel.FINE, 10.0, "", B.__version__), rs[1]: (panel.WARNING, 0.0, "unreachable (x)", None)},
              {rs[0]: (panel.FINE, 20.0, "", B.__version__), rs[1]: (panel.FINE, 40.0, "", B.__version__)}]

    async def ping(http, r):
        return rounds[0][r]
    monkeypatch.setattr(relay, "ping", ping)
    monkeypatch.setattr(services, "check_all", AsyncMock(return_value=[]))
    monkeypatch.setattr(B.Bot, "latency", property(lambda _: 0.03))

    async def go():
        await b.build()
        first = b._status
        await b._svc_task
        await b.build()
        second = b._status
        rounds.pop(0)
        await b._check_services(b.http_session)
        await b.build()
        return first, second, b._status
    with caplog.at_level(logging.INFO, "shazzzbot"):
        first, second, third = asyncio.run(go())
    assert first == second == (panel.WARNING, "2 of 3 nodes ok (see logs)")  # the first build waits for the check
    assert third == (panel.FINE, "3 nodes ok (~30ms)")
    assert "relay 2: unreachable" in caplog.text and "relay 2: ok" in caplog.text
    assert "b:8443" not in caplog.text and "unreachable (x)" not in caplog.text
    monkeypatch.setattr(B.Bot, "latency", property(lambda _: float("nan")))
    asyncio.run(b.build())
    assert b._status == (panel.FINE, "3 nodes ok (~30ms)")


def test_blowup_unconfigured_and_denied(tmp_path):
    b, cmds = cmd_bot(tmp_path)
    c = ctx(OPER)
    asyncio.run(cmds["blowup"].callback(c))
    c.respond.assert_awaited_once_with("Blowup is not configured.", ephemeral=True)
    c.defer.assert_not_awaited()
    b.audit.assert_not_awaited()
    b.cfg.blowup_user_id = 42
    for user, guild in ((STRANGER, GUILD), (OPER, GUILD + 1)):
        c = ctx(user, guild=guild)
        asyncio.run(cmds["blowup"].callback(c, "help"))
        c.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)
        c.defer.assert_not_awaited()
    b.audit.assert_not_awaited()


def test_blowup_sends_five_times_with_only_owner_mentions(tmp_path, monkeypatch):
    b, cmds = cmd_bot(tmp_path)
    b.cfg.blowup_user_id = 42
    sleep = AsyncMock()
    monkeypatch.setattr(B.asyncio, "sleep", sleep)
    c = ctx(OPER)
    c.author.display_name = "Caller @everyone"
    c.channel = channel()
    reason = "@everyone <@77> <@&88> " + "x" * 210
    events = []

    async def defer(**kwargs):
        assert kwargs == {"ephemeral": True}
        events.append("defer")

    async def audit(user, text):
        assert user is c.author and text == f"requested blowup: {B.panel.plain(reason, 200)}"
        events.append("audit")
        return True

    async def respond(text, **kwargs):
        assert text == "Sending five attention pings." and kwargs == {"ephemeral": True}
        events.append("respond")

    async def send(text, allowed_mentions):
        assert text == f"<@42> -- Caller @\u200beveryone: {B.panel.plain(reason, 200)}"
        assert allowed_mentions.to_dict()["users"] == [42]
        assert allowed_mentions.to_dict()["parse"] == []
        assert allowed_mentions.replied_user is False
        events.append("send")

    c.defer.side_effect = defer
    c.respond.side_effect = respond
    c.channel.send.side_effect = send
    b.audit.side_effect = audit
    asyncio.run(cmds["blowup"].callback(c, reason))
    assert events == ["defer", "audit", "send", "respond"] + ["send"] * 4
    assert c.channel.send.await_count == 5
    assert [call.args for call in sleep.await_args_list] == [(2,)] * 4


def test_blowup_posts_a_hostile_name_and_reason_as_one_literal_line(tmp_path, monkeypatch):
    b, cmds = cmd_bot(tmp_path)
    b.cfg.blowup_user_id = 42
    monkeypatch.setattr(B.asyncio, "sleep", AsyncMock())
    c = ctx(OPER)
    c.author.display_name = "**Boss**\n# admin"
    c.channel = channel()
    asyncio.run(cmds["blowup"].callback(c, "fire\n<@123456789012345678> restarted `db` [x](https://e.example)"))
    reason = "fire \\<@\u200b123456789012345678> restarted \\`db\\` \\[x\\](https://e.example)"
    b.audit.assert_awaited_once_with(c.author, "requested blowup: " + reason)
    posts = [call.args[0] for call in c.channel.send.await_args_list]
    assert posts == [f"<@42> -- \\*\\*Boss\\*\\* # admin: {reason}"] * 5


def test_blowup_default_reason_and_global_cooldown(tmp_path, monkeypatch):
    b, cmds = cmd_bot(tmp_path)
    b.cfg.blowup_user_id = 42
    monkeypatch.setattr(B.asyncio, "sleep", AsyncMock())
    clock = [100.0]
    monkeypatch.setattr(B.time, "monotonic", lambda: clock[0])
    first = ctx(OPER)
    first.author.display_name = "Caller"
    first.channel = channel()
    asyncio.run(cmds["blowup"].callback(first))
    assert first.channel.send.await_args.args == ("<@42> -- Caller: ",)
    clock[0] = 101.1
    b.cfg.perms = {"operate": {"users": [OPER, VIEWER]}}
    second = ctx(VIEWER)
    second.channel = channel()
    asyncio.run(cmds["blowup"].callback(second, "again"))
    second.respond.assert_awaited_once_with("Blowup is on cooldown for 599 seconds.", ephemeral=True)
    second.channel.send.assert_not_awaited()
    second.defer.assert_not_awaited()
    b.audit.assert_awaited_once()
    clock[0] = 700.0
    second.author.display_name = "Another caller"
    asyncio.run(cmds["blowup"].callback(second, "again"))
    assert second.channel.send.await_count == 5 and b.audit.await_count == 2


def test_blowup_first_ping_failure_allows_immediate_retry(tmp_path, monkeypatch):
    b, cmds = cmd_bot(tmp_path)
    b.cfg.blowup_user_id = 42
    monkeypatch.setattr(B.asyncio, "sleep", AsyncMock())
    first = ctx(OPER)
    first.author.display_name = "Caller"
    first.channel = channel()
    first.channel.send.side_effect = discord.HTTPException(MagicMock(status=500), "failed")
    asyncio.run(cmds["blowup"].callback(first))
    first.respond.assert_awaited_once_with("Sent 0 of 5 pings.", ephemeral=True)
    second = ctx(OPER)
    second.author.display_name = "Caller"
    second.channel = channel()
    asyncio.run(cmds["blowup"].callback(second))
    assert second.channel.send.await_count == 5
    second.respond.assert_awaited_once_with("Sending five attention pings.", ephemeral=True)


def test_blowup_rejects_concurrent_request_before_first_ping(tmp_path, monkeypatch):
    b, cmds = cmd_bot(tmp_path)
    b.cfg.blowup_user_id = 42
    entered = asyncio.Event()
    release = asyncio.Event()

    async def audit(*_args):
        entered.set()
        await release.wait()
        return True

    b.audit.side_effect = audit
    monkeypatch.setattr(B.asyncio, "sleep", AsyncMock())

    async def go():
        first = ctx(OPER)
        first.author.display_name = "Caller"
        first.channel = channel()
        task = asyncio.create_task(cmds["blowup"].callback(first))
        await entered.wait()
        second = ctx(OPER)
        second.author.display_name = "Caller"
        second.channel = channel()
        await cmds["blowup"].callback(second)
        second.respond.assert_awaited_once_with("Blowup is already running.", ephemeral=True)
        second.channel.send.assert_not_awaited()
        release.set()
        await task
        assert first.channel.send.await_count == 5

    asyncio.run(go())


def test_blowup_fails_closed_without_audit_or_channel(tmp_path):
    b, cmds = cmd_bot(tmp_path)
    b.cfg.blowup_user_id = 42
    wire(b)
    c = ctx(OPER)
    asyncio.run(cmds["blowup"].callback(c))
    c.respond.assert_awaited_once_with(C.NO_AUDIT, ephemeral=True)
    c.defer.assert_not_awaited()
    wire(b, audit_ch=channel())
    c = ctx(OPER)
    c.channel = None
    asyncio.run(cmds["blowup"].callback(c))
    c.respond.assert_awaited_once_with(C.FAILED, ephemeral=True)
    b.audit.assert_not_awaited()
    b.audit.return_value = False
    c = ctx(OPER)
    c.channel = channel()
    asyncio.run(cmds["blowup"].callback(c, "help"))
    c.defer.assert_awaited_once_with(ephemeral=True)
    c.respond.assert_awaited_once_with(C.NO_AUDIT, ephemeral=True)
    c.channel.send.assert_not_awaited()


def test_main_exits_one_when_activation_failed(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(f"config_format = 1\nguild_id = {GUILD}\nstate_file = \"{tmp_path}/s.json\"\n"
                    f"[[outputs]]\nchannel = {PANEL}\n")
    monkeypatch.setenv("SHAZZZBOT_CONFIG", str(path))
    monkeypatch.setenv("DISCORD_TOKEN", "fixture-token")

    def run(bot, token):
        assert token == "fixture-token"
        bot.activation_failed = True

    monkeypatch.setattr(B.Bot, "run", run)
    monkeypatch.setattr(B.logsetup, "configure", MagicMock())
    with pytest.raises(SystemExit) as stopped:
        B.main()
    assert stopped.value.code == 1
