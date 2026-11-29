import asyncio
import errno
import json
import logging
import re
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord

from shazzzbot import bot as B
from shazzzbot import charts
from shazzzbot import commands as C
from shazzzbot.docker import Container
from tests.botkit import (
    AUDIT,
    GUILD,
    OPER,
    STRANGER,
    VIEW_ROLE,
    VIEWER,
    WEB,
    channel,
    cmd_bot,
    commands,
    ctx,
    make_bot,
    named,
    release_reply,
    wire,
)
from tests.command_context import completion


def test_default_mentions_do_not_ping(tmp_path):
    mentions = make_bot(tmp_path).allowed_mentions
    assert mentions.to_dict() == {"parse": []}


def test_audit_posts_without_pings(tmp_path, caplog):
    b = make_bot(tmp_path)
    ch = MagicMock(spec=discord.TextChannel)
    ch.send = AsyncMock()
    wire(b, audit_ch=ch)
    with caplog.at_level(logging.INFO, "shazzzbot"):
        asyncio.run(b.audit(SimpleNamespace(id=7), "did a thing"))
    (args, kw), = [(c.args, c.kwargs) for c in ch.send.await_args_list]
    assert args == ("<@7> did a thing",) and kw["allowed_mentions"].to_dict()["parse"] == []
    assert "did a thing" in caplog.text


def test_audit_refuses_a_channel_in_another_guild_and_warns_once(tmp_path, caplog):
    b = make_bot(tmp_path)
    ch = channel()
    ch.guild.id = GUILD + 1
    wire(b, audit_ch=ch)

    assert b.audit_channel() is None
    assert asyncio.run(b.audit(SimpleNamespace(id=7), "x")) is False
    ch.send.assert_not_awaited()
    assert caplog.messages.count("audit channel is outside the configured guild") == 1
    ch.guild.id = GUILD
    assert b.audit_channel() is ch


def test_audit_reports_whether_it_landed(tmp_path, caplog):
    b = make_bot(tmp_path)
    ch = channel()
    wire(b, audit_ch=MagicMock())
    assert asyncio.run(b.audit(SimpleNamespace(id=7), "x")) is False
    b.cfg.audit_channel_id = None
    b.get_channel = MagicMock()  # type: ignore[method-assign]
    assert asyncio.run(b.audit(SimpleNamespace(id=7), "x")) is False
    b.get_channel.assert_not_called()
    ch.send.assert_not_awaited()
    b.cfg.audit_channel_id = AUDIT
    ch.send.side_effect = discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "no perms")
    wire(b, audit_ch=ch)
    with caplog.at_level(logging.ERROR, "shazzzbot"):
        assert asyncio.run(b.audit(SimpleNamespace(id=7), "x")) is False
    assert "audit post failed" in caplog.text


def test_a_skipped_audit_post_says_why(tmp_path, caplog, monkeypatch):
    b = make_bot(tmp_path)
    caplog.clear()
    wire(b)
    assert asyncio.run(b.audit(SimpleNamespace(id=7), "x")) is False
    wire(b, audit_ch=channel())
    monkeypatch.setattr(b.rate_budget.auth, "blocked", lambda _channel: True)
    assert asyncio.run(b.audit(SimpleNamespace(id=7), "x")) is False
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
        "audit post skipped: no audit channel", "audit post skipped: channel blocked"]


def test_failure_names_the_class_and_code_but_never_the_message():
    response = aiohttp.ClientResponseError(MagicMock(real_url="http://u:pw@host/x"), (), status=502, message="x")
    assert B.failure(response) == "ClientResponseError 502"
    refused = ConnectionRefusedError(errno.ECONNREFUSED, "192.0.2.5 refused")
    assert B.failure(refused) == "ConnectionRefusedError ECONNREFUSED"
    assert B.failure(OSError(99999, "host")) == "OSError 99999"
    assert B.failure(TimeoutError()) == "TimeoutError"
    assert B.failure(aiohttp.ClientError("http://192.0.2.5")) == "ClientError"


def test_command_completion_is_logged_with_its_time(tmp_path, caplog):
    caplog.set_level(logging.INFO, "shazzzbot")
    b = make_bot(tmp_path)
    caplog.clear()
    c = named(OPER, "panel refresh")
    c.interaction.created_at = discord.utils.utcnow() - timedelta(milliseconds=250)
    asyncio.run(b.on_application_command_completion(c))
    (record,) = caplog.records
    assert re.fullmatch(r"command panel refresh returned in \d+ ms", record.getMessage())
    assert 250 <= float(record.getMessage().split()[-2]) < 10_000


def test_can(tmp_path):
    from tests.command_context import bind

    b, cmds = cmd_bot(tmp_path)
    def caller(user, key, roles=(), guild=GUILD):
        return bind(ctx(user, roles, guild), cmds[key])
    assert C.can(b, caller(OPER, "panel refresh")) and C.can(b, caller(OPER, "status"))
    assert C.can(b, caller(VIEWER, "status", [VIEW_ROLE]))
    assert not C.can(b, caller(VIEWER, "panel refresh", [VIEW_ROLE]))
    assert not C.can(b, caller(STRANGER, "status"))
    assert not C.can(b, caller(OPER, "status", guild=666))
    user = ctx(OPER)
    user.author = SimpleNamespace(id=OPER)  # a User outside a guild has no roles
    assert C.can(b, bind(user, cmds["panel refresh"]))


def test_every_command_denies_by_default(tmp_path):
    b, cmds = cmd_bot(tmp_path)
    assert set(cmds) == {"panel refresh", "status", "about", "update", "charts window", "docker restart", "blowup",
                         "docker restart-stack", "docker restart-group", "docker start", "docker stop", "docker stats",
                         "ratelimits", "chartgen",
                         "ping", "botstats", "schedule", "services", "speedtest run",
                         "maintenance on", "maintenance off",
                         "net hosts", "net add", "net remove", "net ping", "net ping-all",
                         "net port", "net dns", "net trace", "parity start", "parity pause", "parity resume",
                         "parity cancel", "vm start", "vm shutdown", "vm restart", "vm pause", "vm resume",
                         "vm force-stop", "perms group create", "perms group edit", "perms group delete",
                         "perms add", "perms remove", "perms grant", "perms revoke", "perms show",
                         "config show", "config set", "config reset", "doctor"}
    calls = {"panel refresh": (), "status": (), "update": (), "charts window": ("6h",),
             "docker restart": ("web",), "blowup": (), "docker restart-stack": ("apps",),
             "docker restart-group": ("apps",), "ratelimits": (), "chartgen": ("cpu",), "ping": (),
             "botstats": (), "schedule": (), "services": (), "speedtest run": (),
             "parity start": (), "parity pause": (),
             "parity resume": (), "parity cancel": (), "vm start": ("guest",), "vm shutdown": ("guest",),
             "vm restart": ("guest",), "vm pause": ("guest",), "vm resume": ("guest",), "vm force-stop": ("guest",),
             "perms group create": ("team",), "perms group edit": ("team", "view"),
             "perms group delete": ("team",), "perms add": ("team", MagicMock(id=5)),
             "perms remove": ("team", MagicMock(id=5)), "perms grant": ("team", "status"),
             "perms revoke": ("team", "status"), "perms show": (),
             "config show": (), "config set": ("system.title", '"Title"'), "config reset": ("system.title",),
             "doctor": ()}
    for name, args in calls.items():
        view_tier = {"status", "ratelimits", "chartgen", "ping", "botstats", "schedule", "services"}
        viewer = () if name in view_tier else (ctx(VIEWER, [VIEW_ROLE]),)
        for who in (ctx(STRANGER), ctx(OPER, guild=666)) + viewer:
            asyncio.run(cmds[name].callback(who, *args))
            who.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)
    b.refresh.assert_not_awaited()
    b.build.assert_not_awaited()
    b.docker.restart.assert_not_awaited()
    b.audit.assert_not_awaited()
    assert b.window == charts.DEFAULT_WINDOW


def test_panel_refresh(tmp_path):
    b, cmds = cmd_bot(tmp_path)
    c = ctx(OPER)
    asyncio.run(cmds["panel refresh"].callback(c))
    c.defer.assert_awaited_once_with(ephemeral=True)
    assert b.refresh.await_args.kwargs["force_images"] is True
    c.respond.assert_awaited_once_with("Refresh requested.", ephemeral=True)
    b.main.image_wanted = True
    c = ctx(OPER)
    asyncio.run(cmds["panel refresh"].callback(c))
    assert c.respond.await_args.args[0] == "Refresh requested."


def test_panel_refresh_gate_refuses_a_member_demoted_while_it_waits(tmp_path):
    b, cmds = cmd_bot(tmp_path)
    c = ctx(OPER)
    seen = []

    async def refresh(**kwargs):
        c.guild.fetch_member.side_effect = OSError()
        seen.append(await kwargs["gate"]())

    b.refresh.side_effect = refresh
    asyncio.run(cmds["panel refresh"].callback(c))
    assert seen == [False]
    c.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)


def test_about_answers_anyone_with_the_version_license_and_source(tmp_path):
    _, cmds = cmd_bot(tmp_path)
    c = ctx(STRANGER)
    asyncio.run(cmds["about"].callback(c))
    text = c.respond.await_args.args[0]
    assert B.__version__ in text and "AGPL-3.0-or-later" in text and f"<{C.SOURCE_URL}>" in text
    assert c.respond.await_args.kwargs == {"ephemeral": True}


def test_update_requires_configured_admin_and_the_configured_guild(tmp_path, monkeypatch):
    b, cmds = cmd_bot(tmp_path)
    check = AsyncMock()
    monkeypatch.setattr(b, "_check_release", check)
    for caller in (ctx(OPER), ctx(VIEWER, [VIEW_ROLE]), ctx(STRANGER)):
        caller.author.guild_permissions = SimpleNamespace(administrator=True)
        asyncio.run(cmds["update"].callback(caller))
        caller.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)
        caller.defer.assert_not_awaited()
    b.cfg.perms = {**b.cfg.perms, "admin": {"users": [OPER]}}
    caller = ctx(OPER, guild=666)
    asyncio.run(cmds["update"].callback(caller))
    caller.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)
    check.assert_not_awaited()
    b.audit.assert_not_awaited()


def test_update_does_not_deliver_reports_after_its_exact_grant_is_revoked(tmp_path, monkeypatch):
    bot, cmds = cmd_bot(tmp_path)
    caller = ctx(STRANGER)
    bot.perm_groups = {"reports": {"users": [STRANGER], "roles": [], "tier": None,
                                   "grants": [{"command": "update"}]}}

    async def check(_repo):
        bot.perm_groups.clear()

    monkeypatch.setattr(bot, "_check_release", AsyncMock(side_effect=check))
    asyncio.run(cmds["update"].callback(caller))
    bot._check_release.assert_awaited_once()
    caller.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)


def test_update_defers_audits_and_reports_current_and_latest_versions(tmp_path):
    b, cmds = cmd_bot(tmp_path)
    b.cfg.perms = {**b.cfg.perms, "admin": {"users": [OPER], "roles": [101]}}
    events = []
    async def audit(user, text):
        assert user is caller.author and text == "requested bot update check"
        assert events == ["defer"]
        events.append("audit")
        return True
    b.audit.side_effect = audit
    def get(url, headers=None):
        assert url == f"https://api.github.com/repos/{C.SOURCE_URL.removeprefix('https://github.com/')}/releases/latest"
        assert events == ["defer", "audit"]
        events.append("release")
        return release_reply(200, {"tag_name": tag})
    b.http_session = MagicMock(get=MagicMock(side_effect=get))
    for tag, caller, expected in (("v99.0.0", ctx(OPER), "Update available."),
                                   (f"v{B.__version__}", ctx(VIEWER, [101]), "No update available.")):
        events.clear()
        caller.defer.side_effect = lambda **kwargs: events.append("defer")
        b._release_at = -B.RELEASE_EVERY
        asyncio.run(cmds["update"].callback(caller))
        assert events == ["defer", "audit", "release"]
        caller.defer.assert_awaited_once_with(ephemeral=True)
        caller.respond.assert_awaited_once()
        text = caller.respond.await_args.args[0]
        stamp = datetime.fromtimestamp(b._release_checked, b.tz).strftime("%Y-%m-%d %I:%M %p %Z")
        assert text.startswith(f"**NODE:** bot on `unknown`\nCurrent version: v{B.__version__}\n"
                               f"Latest public release: {discord.utils.escape_markdown(tag)}\n{expected}"
                               f"\nRelease check: {stamp} - ok."
                               "\nUpdate command not configured (node_updates).\n\n**NODE:** helper on ")
        options = caller.respond.await_args.kwargs
        assert options["ephemeral"] and not any(options["allowed_mentions"].to_dict()["parse"])
    events.clear()
    b.http_session.get.reset_mock()
    caller = ctx(OPER)
    caller.defer.side_effect = lambda **kwargs: events.append("defer")
    asyncio.run(cmds["update"].callback(caller))
    assert events == ["defer", "audit"]
    b.http_session.get.assert_not_called()
    latest = "Latest public release: " + discord.utils.escape_markdown(f"v{B.__version__}")
    assert latest in caller.respond.await_args_list[0].args[0]


def test_update_fails_closed_when_audit_is_unavailable(tmp_path, monkeypatch):
    b, cmds = cmd_bot(tmp_path)
    b.cfg.perms = {**b.cfg.perms, "admin": {"users": [OPER]}}
    check = AsyncMock()
    monkeypatch.setattr(b, "_check_release", check)
    b.audit.return_value = False
    caller = ctx(OPER)
    asyncio.run(cmds["update"].callback(caller))
    caller.defer.assert_awaited_once_with(ephemeral=True)
    caller.respond.assert_awaited_once_with(C.NO_AUDIT, ephemeral=True)
    b.audit.assert_awaited_once_with(caller.author, "requested bot update check")
    monkeypatch.setattr(b, "audit", B.Bot.audit.__get__(b, B.Bot))
    wire(b)
    caller = ctx(OPER)
    asyncio.run(cmds["update"].callback(caller))
    caller.respond.assert_awaited_once_with(C.NO_AUDIT, ephemeral=True)
    check.assert_not_awaited()


def test_update_reports_unknown_release_without_claiming_it_is_current(tmp_path):
    b, cmds = cmd_bot(tmp_path)
    b.cfg.perms = {**b.cfg.perms, "admin": {"users": [OPER]}}
    for http in (None, MagicMock(get=MagicMock(side_effect=aiohttp.ClientError("unreachable")))):
        b.http_session = http
        caller = ctx(OPER)
        asyncio.run(cmds["update"].callback(caller))
        text = caller.respond.await_args.args[0]
        prefix = (
            f"**NODE:** bot on `unknown`\nCurrent version: v{B.__version__}\nLatest public release: unavailable."
        )
        bot_block = text.split("\n\n**NODE:** helper on ")[0]
        assert bot_block.startswith(prefix) and bot_block.endswith("\nUpdate command not configured (node_updates).")
        assert ("network error" in text) == (http is not None)
        assert caller.respond.await_args.kwargs["ephemeral"]


def test_update_escapes_and_bounds_release_tags_without_mentions(tmp_path, monkeypatch):
    b, cmds = cmd_bot(tmp_path)
    b.cfg.perms = {**b.cfg.perms, "admin": {"users": [OPER]}}
    monkeypatch.setattr(b, "_check_release", AsyncMock())
    b.latest_release = "v99.0.0_** @everyone <@123> " + "x" * 1000
    b.update_available = True
    caller = ctx(OPER)
    asyncio.run(cmds["update"].callback(caller))
    (call,) = caller.respond.await_args_list
    bot_block = call.args[0].split("\n\n**NODE:** helper on ")[0]
    assert discord.utils.escape_markdown(b.latest_release[:64]) in bot_block and len(bot_block) < 1000
    mentions = caller.respond.await_args.kwargs["allowed_mentions"]
    assert mentions.everyone is False and mentions.users is False and mentions.roles is False


def admin_update_bot(tmp_path, monkeypatch):
    b, cmds = cmd_bot(tmp_path)
    b.cfg.perms = {**b.cfg.perms, "admin": {"users": [OPER]}}
    monkeypatch.setattr(b, "_check_release", AsyncMock())
    return b, cmds


def test_update_denies_after_defer_without_audit_or_refresh(tmp_path, monkeypatch):
    b, cmds = admin_update_bot(tmp_path, monkeypatch)
    b.http_session = MagicMock()
    monkeypatch.setattr(b, "_check_nodes", AsyncMock())
    caller = ctx(OPER)

    async def defer(**_options):
        b.cfg.perms["admin"]["users"].clear()

    caller.defer.side_effect = defer
    asyncio.run(cmds["update"].callback(caller))
    caller.defer.assert_awaited_once_with(ephemeral=True)
    caller.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)
    caller.edit.assert_not_awaited()
    b.audit.assert_not_awaited()
    b._check_release.assert_not_awaited()
    b._check_nodes.assert_not_awaited()


def test_update_denies_after_successful_audit_without_refresh(tmp_path, monkeypatch):
    b, cmds = admin_update_bot(tmp_path, monkeypatch)
    b.http_session = MagicMock()
    monkeypatch.setattr(b, "_check_nodes", AsyncMock())
    caller = ctx(OPER)

    async def audit(_author, _message):
        b.cfg.perms["admin"]["users"].clear()
        return True

    b.audit.side_effect = audit
    asyncio.run(cmds["update"].callback(caller))
    b.audit.assert_awaited_once_with(caller.author, "requested bot update check")
    caller.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)
    caller.edit.assert_not_awaited()
    b._check_release.assert_not_awaited()
    b._check_nodes.assert_not_awaited()


def test_update_sends_one_private_attachment_for_many_nodes(tmp_path, monkeypatch):
    from shazzzbot import releases

    b, cmds = admin_update_bot(tmp_path, monkeypatch)
    nodes = [B.Node(f"https://relay{i}.example:8443", f"relay{i}.example", "1.0.0") for i in range(40)]
    monkeypatch.setattr(b, "node_inventory", lambda: nodes)
    b.cfg.node_updates = {n.key: {"command": f"bash upgrade-{i}.sh"} for i, n in enumerate(nodes)}
    sent = []
    rendered = []
    report = b.update_report
    monkeypatch.setattr(b, "update_report", lambda node: rendered.append(node) or report(node))

    async def respond(text, **options):
        sent.append((text, options["file"].fp.getvalue().decode(), options))

    for limit, omitted in ((releases.SUMMARY_LIMIT, 0), (4000, None)):
        monkeypatch.setattr(releases, "SUMMARY_LIMIT", limit)
        sent.clear()
        rendered.clear()
        caller = ctx(OPER)
        caller.respond.side_effect = respond
        asyncio.run(cmds["update"].callback(caller))
        (text, body, options), = sent
        assert text == "Node update details are in the attached file." and options["ephemeral"]
        assert not any(options["allowed_mentions"].to_dict()["parse"])
        assert options["file"].filename == "node-updates.txt" and len(body.encode()) <= limit
        blocks = body.split("\n\n")
        if omitted is None:
            omitted = 40 - (len(blocks) - 1)
            assert 0 < omitted < 40 and blocks.pop() == f"{omitted} more node reports omitted (size limit)."
        hosts = [re.search(r"relay(\d+)\.example", block)[1] for block in blocks]
        assert hosts == [str(i) for i in range(40 - omitted)]
        assert len(rendered) == min(40, 40 - omitted + 1)
        assert all(block.endswith(f"bash upgrade-{i}.sh\n```") for i, block in enumerate(blocks))


def test_update_reports_one_omitted_node_in_the_singular(tmp_path, monkeypatch):
    from shazzzbot import releases

    b, cmds = admin_update_bot(tmp_path, monkeypatch)
    nodes = [B.Node("bot", "bot", "1.0.0"), B.Node("https://relay.example:8443", "relay.example", "1.0.0")]
    monkeypatch.setattr(b, "node_inventory", lambda: nodes)
    monkeypatch.setattr(b, "update_report", lambda node: f"{node.key} report")
    monkeypatch.setattr(releases, "SUMMARY_LIMIT", 64 + len("bot report") + 2)
    caller = ctx(OPER)

    asyncio.run(cmds["update"].callback(caller))

    (reply,) = caller.respond.await_args_list
    assert reply.args == ("bot report\n\n1 more node report omitted (size limit).",)
    assert reply.kwargs["ephemeral"] is True
    assert reply.kwargs["allowed_mentions"].to_dict() == {"parse": []}


def test_update_refresh_timeout_sends_one_private_notice(tmp_path, monkeypatch):
    b, cmds = admin_update_bot(tmp_path, monkeypatch)
    monkeypatch.setattr(C, "UPDATE_REFRESH", 0.01)
    cancelled = []

    async def slow(_repo):
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    b._check_release.side_effect = slow
    caller = ctx(OPER)
    asyncio.run(cmds["update"].callback(caller))
    assert cancelled == [True]
    caller.respond.assert_awaited_once_with("Update check timed out.", ephemeral=True)


def test_update_denies_a_revoked_caller_without_a_refresh_timeout_notice(tmp_path, monkeypatch):
    b, cmds = admin_update_bot(tmp_path, monkeypatch)
    b.http_session = MagicMock()
    monkeypatch.setattr(b, "_check_nodes", AsyncMock())
    monkeypatch.setattr(b, "node_inventory", MagicMock())
    caller = ctx(OPER)

    async def refresh(_repo):
        b.cfg.perms["admin"]["users"].clear()
        raise TimeoutError

    b._check_release.side_effect = refresh
    asyncio.run(cmds["update"].callback(caller))
    b.audit.assert_awaited_once_with(caller.author, "requested bot update check")
    b._check_release.assert_awaited_once()
    b._check_nodes.assert_not_awaited()
    b.node_inventory.assert_not_called()
    caller.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)
    caller.edit.assert_not_awaited()


def test_update_reply_timeout_does_not_retry(tmp_path, monkeypatch):
    _, cmds = admin_update_bot(tmp_path, monkeypatch)
    monkeypatch.setattr(C, "UPDATE_DEADLINE", 0.05)
    cancelled = []

    async def hang(*_args, **_options):
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    caller = ctx(OPER)
    caller.respond.side_effect = hang
    asyncio.run(cmds["update"].callback(caller))
    assert cancelled == [True] and caller.respond.await_count == 1


def test_status_for_viewer_role(tmp_path):
    _, cmds = cmd_bot(tmp_path)
    c = ctx(VIEWER, [VIEW_ROLE])
    asyncio.run(cmds["status"].callback(c))
    c.defer.assert_awaited_once_with(ephemeral=True)
    c.respond.assert_awaited_once_with(embeds=["E"], files=["F"], ephemeral=True)


def test_charts_window(tmp_path):
    b, cmds = cmd_bot(tmp_path)
    bad = ctx(OPER)
    asyncio.run(cmds["charts window"].callback(bad, "8d"))
    assert "Use a span" in bad.respond.await_args.args[0]
    assert b.window == charts.DEFAULT_WINDOW and not (tmp_path / "data" / "state.json").exists()
    c = ctx(OPER)
    asyncio.run(cmds["charts window"].callback(c, "45m"))
    c.defer.assert_awaited_once_with(ephemeral=True)
    assert b.window == 2700 and json.loads((tmp_path / "data" / "state.json").read_text())["window"] == "45m"
    b.refresh.assert_awaited_once_with(force_images=True)
    c.respond.assert_awaited_once_with("Charts now cover the last 45m.", ephemeral=True)
    assert [call.args[1] for call in b.audit.await_args_list] == ["requested chart window 45m",
                                                         "set chart window to 45m"]
    wire(b)
    c = ctx(OPER)
    asyncio.run(cmds["charts window"].callback(c, "6h"))
    c.respond.assert_awaited_once_with(C.NO_AUDIT, ephemeral=True)
    assert b.window == 2700


def test_charts_window_audit_failure_keeps_previous_window(tmp_path):
    b, cmds = cmd_bot(tmp_path)
    b.audit.return_value = False
    c = ctx(OPER)
    asyncio.run(cmds["charts window"].callback(c, "45m"))
    assert c.respond.await_args.args[0] == C.NO_AUDIT
    assert b.window == charts.DEFAULT_WINDOW
    b.refresh.assert_not_awaited()


def test_chart_windows_are_capped_by_retention_on_restore_and_command(tmp_path):
    b = make_bot(tmp_path, history_days=1)
    b.window = 7 * charts.DAY
    b._save_state()
    b = make_bot(tmp_path, history_days=1)
    assert b.window == b.history.keep == charts.DAY
    C.register(b)
    b.refresh = AsyncMock()
    b.audit = AsyncMock()
    wire(b, channel(), channel())
    c = ctx(OPER)
    asyncio.run(commands(b)["charts window"].callback(c, "7d"))
    assert b.window == charts.DAY
    assert json.loads((tmp_path / "data" / "state.json").read_text())["window"] == "24h"
    c.respond.assert_awaited_once_with("Charts now cover the last 24h.", ephemeral=True)
    b.refresh.assert_awaited_once_with(force_images=True)
    assert [call.args[1] for call in b.audit.await_args_list] == ["requested chart window 24h",
                                                         "set chart window to 24h"]
    command = commands(b)["charts window"]
    spans = command.options[0].autocomplete
    assert asyncio.run(spans(completion(command, ctx(OPER)))) == list(charts.SPANS[:-2])
    assert asyncio.run(spans(completion(command, ctx(OPER), "7d"))) == ["24h"]
    assert asyncio.run(spans(completion(command, ctx(OPER), "invalid"))) == ["30m"]


def test_autocomplete(tmp_path):
    b, cmds = cmd_bot(tmp_path)
    b.containers = [Container(str(i), f"app{i}", "running", "") for i in range(30)] + [WEB]
    restart, window = cmds["docker restart"], cmds["charts window"]
    names = restart.options[0].autocomplete
    assert asyncio.run(names(completion(restart, ctx(OPER), None))) == ["web"]
    b.cfg.restart_allow = ["*"]
    spans = window.options[0].autocomplete
    assert asyncio.run(names(completion(restart, ctx(OPER), "WE"))) == ["web"]
    assert len(asyncio.run(names(completion(restart, ctx(OPER), None)))) == 25
    assert asyncio.run(spans(completion(window, ctx(OPER), "1"))) == ["15m", "1h", "12h"]
    assert asyncio.run(spans(completion(window, ctx(OPER), " 45m "))) == ["45m"]


def test_restart_unknown_or_no_docker(tmp_path, monkeypatch):
    b, cmds = cmd_bot(tmp_path)
    monkeypatch.setattr(C, "confirm", AsyncMock(return_value=True))
    def say(name):
        c = ctx(OPER)
        asyncio.run(cmds["docker restart"].callback(c, name))
        return c.respond.await_args.args[0]
    assert say("wolf") == "No container named `wolf`."
    assert say("db") == "`db` is not in restarts.allow."
    wire(b)
    assert say("web") == C.NO_AUDIT
    restart, b.docker = b.docker.restart, None
    assert say("web") == "Docker is not configured."
    C.confirm.assert_not_awaited()
    restart.assert_not_awaited()
    b.audit.assert_not_awaited()


def test_restart_fails_closed_when_the_fresh_list_disagrees(tmp_path, monkeypatch):
    b, cmds = cmd_bot(tmp_path)
    monkeypatch.setattr(C, "confirm", AsyncMock(return_value=True))
    b.containers = []  # nothing cached yet, so the fresh list decides
    for fresh in (aiohttp.ClientError("down"), [Container("c1", "db", "running", "")]):
        b.docker.list = AsyncMock(side_effect=fresh) if isinstance(fresh, Exception) else AsyncMock(return_value=fresh)
        c = ctx(OPER)
        asyncio.run(cmds["docker restart"].callback(c, "web"))
        c.edit.assert_awaited_once_with(content="`web` could not be confirmed. Nothing changed.")
    b.docker.restart.assert_not_awaited()
    b.audit.assert_not_awaited()


def test_restart_needs_confirm(tmp_path, monkeypatch):
    b, cmds = cmd_bot(tmp_path)
    monkeypatch.setattr(C, "confirm", AsyncMock(return_value=False))
    c = ctx(OPER)
    asyncio.run(cmds["docker restart"].callback(c, "web"))
    C.confirm.assert_awaited_once_with(c, "Restart `web`?")
    b.docker.restart.assert_not_awaited()
    b.audit.assert_not_awaited()


def test_restart_success_and_failure_are_audited(tmp_path, monkeypatch):
    b, cmds = cmd_bot(tmp_path)
    monkeypatch.setattr(C, "confirm", AsyncMock(return_value=True))
    c = ctx(OPER)
    asyncio.run(cmds["docker restart"].callback(c, "web"))
    b.docker.restart.assert_awaited_once_with("c1")
    c.edit.assert_awaited_once_with(content="Restarted `web`.")
    assert [a.args for a in b.audit.await_args_list] == [(c.author, "is restarting `web`"),
                                                         (c.author, "restarted `web`")]
    for err, text in ((aiohttp.ClientError("http://u:pw@proxy refused"), "ClientError"),
                      (TimeoutError(), "TimeoutError")):
        b.docker.restart.side_effect = err
        c = ctx(OPER)
        asyncio.run(cmds["docker restart"].callback(c, "web"))
        c.edit.assert_awaited_once_with(content=C.FAILED)
        b.audit.assert_awaited_with(c.author, f"restart of `web` FAILED: {text}")


def test_restart_refuses_when_the_audit_post_fails(tmp_path, monkeypatch):
    b, cmds = cmd_bot(tmp_path)
    monkeypatch.setattr(C, "confirm", AsyncMock(return_value=True))
    b.audit.return_value = False
    c = ctx(OPER)
    asyncio.run(cmds["docker restart"].callback(c, "web"))
    c.edit.assert_awaited_once_with(content=C.NO_AUDIT)
    b.docker.restart.assert_not_awaited()


def test_fresh_member_lookup_denies_unavailable_guilds_and_unexpected_members(tmp_path):
    bot = make_bot(tmp_path)
    matching = ctx(OPER)
    assert asyncio.run(C.fetch_member(bot, matching)) is matching.author
    matching.guild.fetch_member.assert_awaited_once_with(OPER)
    for problem in ("no-guild", "wrong-guild", "wrong-context", "wrong-member", "missing-member"):
        caller = ctx(OPER)
        lookup = caller.guild.fetch_member
        if problem == "no-guild":
            caller.guild = None
        elif problem == "wrong-guild":
            caller.guild.id = GUILD + 1
        elif problem == "wrong-context":
            caller.guild_id = GUILD + 1
        else:
            lookup.side_effect = None
            lookup.return_value = SimpleNamespace(id=OPER + 1) if problem == "wrong-member" else None
        assert asyncio.run(C.fetch_member(bot, caller)) is None
        if problem in {"wrong-member", "missing-member"}:
            lookup.assert_awaited_once_with(OPER)
        else:
            lookup.assert_not_awaited()
