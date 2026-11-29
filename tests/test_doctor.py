import asyncio
import copy
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest

from shazzzbot import discordauth, doctor, hostsource, paging

GUILD, APP, BOARD, AUDIT, ROLE, USER = 10, 900, 20, 30, 50, 710
FILE_SOURCE = doctor.Finding("info", "Host source", "Files", "host-source")


def role(rid, **flags):
    return SimpleNamespace(id=rid, permissions=discord.Permissions(**flags))


def rule(rid, kind, allowed):
    return {"id": str(rid), "type": kind, "permission": allowed}


def entry(cid=APP, rules=None):
    return {"id": str(cid), "application_id": str(APP), "guild_id": str(GUILD),
            "permissions": rules if rules is not None else [rule(GUILD - 1, 3, False), rule(BOARD, 3, True)]}


def channel(guild, cid):
    ch = MagicMock(spec=discord.TextChannel)
    ch.id, ch.guild = cid, guild
    ch.send = AsyncMock()
    ch.bot_permissions = discord.Permissions.all()
    ch.role_permissions = {}
    ch.permissions_for.side_effect = lambda obj: (ch.bot_permissions if obj is guild.me else
        ch.role_permissions.get(obj.id, discord.Permissions(view_channel=True, use_application_commands=True)))
    return ch


@pytest.fixture
def ready():
    guild = SimpleNamespace(id=GUILD, unavailable=False, me=SimpleNamespace(id=7),
                            roles=[role(GUILD, view_channel=True, use_application_commands=True)],
                            fetch_member=AsyncMock())
    guild.get_role = lambda rid: next((r for r in guild.roles if r.id == rid), None)
    channels = {cid: channel(guild, cid) for cid in (BOARD, AUDIT)}
    synced = asyncio.Event()
    synced.set()
    parents = [SimpleNamespace(name=name, id=str(cid), default_member_permissions=None)
               for name, cid in (("about", 101), ("status", 102), ("docker", 103), ("doctor", 104))]
    bot = SimpleNamespace(cfg=SimpleNamespace(guild_id=GUILD, audit_channel_id=AUDIT, cleanup_hours=24,
                                              host_source="files",
                                              perms={"admin": {"users": [USER]}}, commands_channel_id=None),
                          perm_groups={}, floors={"about": None, "status": "view", "docker stop": "admin",
                                                  "doctor": "admin"},
                          permission_options={"about": {}, "status": {}, "docker stop": {"container": 3},
                                              "doctor": {}},
                          boards=[SimpleNamespace(channel_id=BOARD)], application_id=APP, commands_synced=synced,
                          pending_application_commands=parents, application_commands=[],
                          http=SimpleNamespace(get_guild_application_command_permissions=AsyncMock(return_value=[entry()])),
                          get_guild=lambda gid: guild if gid == GUILD else None,
                          get_channel=lambda cid: channels.get(cid), command_channels=lambda: {BOARD},
                          audit_channel=lambda: channels.get(AUDIT))
    return bot, guild, channels


def run(ready, *, members=False):
    return asyncio.run(doctor.run(ready[0], members=members))


def text(findings):
    return "\n".join(f.where + " " + f.fix for f in findings)


def failure(kind=discord.HTTPException, status=500):
    return kind(SimpleNamespace(status=status, reason="private response"), "private response content")


def test_snapshot_keeps_the_synced_command_and_reports_an_unconfigured_audit_channel(ready):
    bot, _guild, _channels = ready
    bot.cfg.audit_channel_id = None
    bot.pending_application_commands.append(SimpleNamespace(name="doctor", id=None, default_member_permissions=None))
    snapshot = doctor.Snapshot.take(bot)
    assert next(command for command in snapshot.roots if command.name == "doctor").id == 104
    findings = doctor._configuration(snapshot)
    assert any(item.where == "Audit channel" and "Set audit_channel_id" in item.fix for item in findings)


def test_clean_run_is_report_only_and_fetches_command_rules_once(ready):
    bot, guild, channels = ready
    before = copy.deepcopy(bot.cfg.perms)
    assert run(ready) == [FILE_SOURCE]
    assert "Host source - Files" in "\n".join(doctor.pages([FILE_SOURCE]))
    bot.http.get_guild_application_command_permissions.assert_awaited_once_with(APP, GUILD)
    guild.fetch_member.assert_not_awaited()
    assert bot.cfg.perms == before
    assert all(not ch.send.await_count for ch in channels.values())
    assert doctor.pages([]) == ["No problems found."]


def test_missing_api_probe_is_unchecked_even_without_the_discord_guild(ready):
    bot, _, _ = ready
    bot.cfg.host_source = "api"
    bot.api_source = None
    bot.get_guild = lambda _gid: None
    found = run(ready)
    assert any(f.check == "unraid-info" and f.severity == "unchecked" for f in found)
    assert "Host source - Unraid API" in "\n".join(doctor.pages(found))
    bot.http.get_guild_application_command_permissions.assert_not_awaited()


@pytest.mark.parametrize(("admitted", "checks", "expected"), [
    (False, (("Info", "tls"), ("Metrics", "unchecked"), ("Archive", "disabled")), "TLS verification failed"),
    (False, (("Info", "unsupported version"),), "Use Unraid 7.2.8"),
    (True, (("Info", "ok"), ("Network", "missing"), ("Array", "stale"), ("Vms", "refused")), "missing data"),
    (True, (("Info", "ok"), ("Array", "unsupported"), ("ParityStatus", "malformed")), "does not support"),
    (True, (("Info", "ok"), ("Network", "timeout"), ("Archive", "graphql")), "read timed out"),
])
def test_doctor_names_api_failure_categories_and_safe_fixes(ready, admitted, checks, expected):
    bot, _, _ = ready
    bot.cfg.host_source = "api"
    bot.api_source = SimpleNamespace(report=lambda: hostsource.Report("7.3.3", "4.37.5-2", admitted, False, checks))
    found = run(ready)
    rendered = "\n".join(doctor.pages(found))
    assert expected in rendered and "Unraid 7.3.3, API 4.37.5-2" in rendered
    assert "Host metrics - API only." in rendered
    assert ("Available reads" in rendered) is admitted
    assert "No problems found." not in rendered and all(paging.units(page) <= 2000 for page in doctor.pages(found))
    if ("Archive", "disabled") in checks:
        assert "Event archive" not in rendered


def test_startup_audits_api_problems_and_leaves_a_healthy_source_quiet(ready, caplog):
    bot, _, channels = ready
    bot.cfg.host_source = "api"
    report = MagicMock(return_value=hostsource.Report("7.3.3", "4.37.5", True, True,
                                                     (("Info", "ok"), ("Telemetry", "ok"))))
    bot.api_source = SimpleNamespace(report=report)
    assert "No problems found." in "\n".join(doctor.pages(run(ready)))
    asyncio.run(doctor.startup(bot))
    channels[AUDIT].send.assert_not_awaited()
    report.return_value = hostsource.Report(None, None, False, False, (("Info", "refused"), ("Archive", "unchecked")))
    with caplog.at_level(logging.INFO, logger="shazzzbot.doctor"):
        asyncio.run(doctor.startup(bot))
    sent = channels[AUDIT].send.await_args
    assert "API identity - Access denied." in sent.args[0] and "Unchecked:" in sent.args[0]
    assert sent.kwargs["allowed_mentions"].to_dict()["parse"] == []
    assert "doctor check=unraid-info outcome=problem" in caplog.text
    assert "doctor check=unraid-archive outcome=unchecked" in caplog.text


@pytest.mark.parametrize("flag,label", doctor.CHANNEL_FLAGS.items())
def test_missing_board_permissions_have_an_exact_fix(ready, flag, label):
    _, _, channels = ready
    setattr(channels[BOARD].bot_permissions, flag, False)
    found = run(ready)
    assert any(f.severity == "problem" and f.check == "channels" and label in f.fix for f in found)
    assert f"Channel settings for <#{BOARD}> > Permissions > Shazzzbot: allow" in text(found)


def test_audit_does_not_need_embed_links_or_cleanup_and_commands_channel_does_need_cleanup(ready):
    bot, _, channels = ready
    channels[AUDIT].bot_permissions = discord.Permissions(view_channel=True, send_messages=True)
    bot.boards = [SimpleNamespace(channel_id=AUDIT)]
    channels[BOARD].bot_permissions.manage_messages = False
    bot.command_channels = lambda: {BOARD}
    found = run(ready)
    assert any(f"<#{BOARD}>" in f.where and "Manage Messages" in f.fix for f in found)
    assert not any("Manage Messages" in f.fix and f"<#{AUDIT}>" in f.where for f in found)
    bot.boards = [SimpleNamespace(channel_id=BOARD)]
    bot.cfg.cleanup_hours = 0
    assert run(ready) == [FILE_SOURCE]


@pytest.mark.parametrize("kind", ["missing", "wrong-type", "foreign"])
def test_bad_channel_ids_are_problems_without_accessing_other_guilds(ready, kind):
    _, _, channels = ready
    if kind == "missing":
        del channels[BOARD]
    elif kind == "wrong-type":
        channels[BOARD] = SimpleNamespace(id=BOARD)
    else:
        channels[BOARD].guild = SimpleNamespace(id=999)
    assert any(f.severity == "problem" and f.where == f"Channel <#{BOARD}>" for f in run(ready))


@pytest.mark.parametrize("missing", ["guild", "unavailable", "self", "app"])
def test_incomplete_cache_is_unchecked_not_a_clean_report(ready, missing):
    bot, guild, _ = ready
    if missing == "guild":
        bot.get_guild = lambda gid: None
    elif missing == "unavailable":
        guild.unavailable = True
    elif missing == "self":
        guild.me = None
    else:
        bot.application_id = None
    found = run(ready)
    assert any(f.severity == "unchecked" for f in found)
    assert "No problems found." not in doctor.pages(found)


def test_configured_role_ids_are_checked_at_startup_and_groups_remain_fail_closed(ready):
    bot, _, _ = ready
    bot.cfg.perms["view"] = {"roles": [ROLE]}
    found = run(ready)
    assert any(f.check == "roles" and f"<@&{ROLE}>" in f.where and f.severity == "problem" for f in found)
    bot.perm_groups = None
    assert any(f.check == "groups" and f.severity == "problem" for f in run(ready))


@pytest.mark.parametrize("flag", ["view_channel", "use_application_commands"])
def test_role_level_access_is_only_a_may_block_warning(ready, flag):
    bot, guild, channels = ready
    guild.roles.append(role(ROLE))
    bot.cfg.perms["view"] = {"roles": [ROLE]}
    permissions = discord.Permissions(view_channel=True, use_application_commands=True)
    setattr(permissions, flag, False)
    channels[BOARD].role_permissions[ROLE] = permissions
    found = [f for f in run(ready) if f.check == "role-access"]
    assert len(found) == 1 and found[0].severity == "warning"
    assert f"may block <@&{ROLE}> in <#{BOARD}>" in found[0].where
    guild.fetch_member.assert_not_awaited()


def test_everyone_is_checked_for_public_commands_and_unauthorized_empty_groups_are_not_claimed_authorized(ready):
    bot, _, channels = ready
    channels[BOARD].role_permissions[GUILD] = discord.Permissions.none()
    assert any(f.check == "role-access" for f in run(ready))
    bot.floors.pop("about")
    assert not any(f.check == "role-access" for f in run(ready))
    assert not doctor.Snapshot.take(bot).authorized(doctor.Snapshot.take(bot).roots[0], ROLE)


@pytest.mark.parametrize("error", [failure(), discordauth.Blocked(), TimeoutError(),
                                   aiohttp.ClientConnectionError("private URL"), OSError("private path")])
def test_one_failed_cache_check_does_not_stop_other_checks(ready, error):
    bot, _, channels = ready
    channels[BOARD].permissions_for.side_effect = error
    bot.perm_groups["ops"] = {"tier": "admin", "users": [], "roles": [], "grants": []}
    found = run(ready)
    assert any(f.check == "channels" and f.severity == "unchecked" for f in found)
    assert any(f.check == "admin-reach" for f in found)
    assert "private" not in text(found)


@pytest.mark.parametrize("error", [failure(), failure(discord.NotFound, 404), discordauth.Blocked(),
                                   TimeoutError(), aiohttp.ClientConnectionError("private URL"), OSError("private")])
def test_http_failure_is_unchecked_and_members_and_admin_checks_continue(ready, error):
    bot, guild, _ = ready
    bot.http.get_guild_application_command_permissions.side_effect = error
    bot.perm_groups["ops"] = {"tier": "admin", "users": [], "roles": [], "grants": []}
    found = run(ready, members=True)
    assert any(f.check == "integrations" and f.severity == "unchecked" for f in found)
    assert any(f.check == "admin-reach" for f in found)
    guild.fetch_member.assert_awaited_once_with(USER)
    assert "private" not in text(found)


@pytest.mark.parametrize("data", [None, {}, [None], [{"id": "900"}], [entry(rules=[None])],
    [entry(rules=[rule(ROLE, True, False)])], [entry(rules=[rule(ROLE, 4, False)])],
    [entry(rules=[rule(ROLE, 1, 0)])], [entry(rules=[rule(ROLE, 1, False), rule(ROLE, 1, True)])],
    [entry(), entry()], [entry(rules=[rule("bad", 1, False)])], [entry(rules=[rule(True, 1, False)])],
    [entry(rules=[rule(ROLE, 1, False)] * 101)], [entry() | {"application_id": "999"}],
    [entry() | {"guild_id": "999"}], [entry() | {"permissions": {}}]])
def test_malformed_permission_data_never_produces_a_clean_or_partial_result(ready, data):
    ready[0].http.get_guild_application_command_permissions.return_value = data
    source, finding = run(ready)
    assert source == FILE_SOURCE and finding.check == "integrations" and finding.severity == "unchecked"


def test_missing_and_external_command_ids_are_unchecked(ready):
    bot, _, _ = ready
    bot.pending_application_commands[0].id = None
    bot.http.get_guild_application_command_permissions.return_value = [entry(), entry(999, [])]
    found = run(ready)
    assert any("999" in f.where and f.severity == "unchecked" for f in found)
    assert any("Registered id for /about" in f.where and f.severity == "unchecked" for f in found)
    bot.floors = {}
    assert any(f.where == "Command registry" for f in run(ready))


def test_known_synced_commands_are_used_even_when_the_pending_copy_has_no_id(ready):
    bot, _, _ = ready
    original = bot.pending_application_commands[0]
    bot.pending_application_commands[0] = SimpleNamespace(name="about", id=None, default_member_permissions=None)
    bot.application_commands = [original]
    assert run(ready) == [FILE_SOURCE]


def test_channel_rules_cover_missing_configured_channels_and_specific_outside_exposure(ready):
    bot, _, _ = ready
    bot.command_channels = lambda: {BOARD, AUDIT}
    found = run(ready)
    assert any(f"denied in <#{AUDIT}>" in f.where for f in found)
    bot.command_channels = lambda: {BOARD}
    bot.http.get_guild_application_command_permissions.return_value = [entry(), entry(103, [rule(40, 3, True)])]
    found = run(ready)
    assert any("/docker is exposed in <#40>" == f.where for f in found)
    assert not any("denied in" in f.where for f in found)


def test_all_channels_is_not_clean_and_a_command_can_override_app_channel_denies(ready):
    bot, _, _ = ready
    bot.http.get_guild_application_command_permissions.return_value = []
    assert any("deny All Channels" in f.fix for f in run(ready))
    bot.http.get_guild_application_command_permissions.return_value = [entry(rules=[rule(GUILD - 1, 3, False)]),
                                                                     entry(103, [rule(BOARD, 3, True)])]
    found = run(ready)
    assert any("App is denied" in f.where for f in found)
    assert not any("/docker is denied" in f.where for f in found)


def test_app_and_command_rules_merge_per_principal_not_by_replacing_the_whole_app(ready):
    bot, guild, _ = ready
    guild.roles += [role(ROLE), role(ROLE + 1)]
    bot.cfg.perms["admin"]["roles"] = [ROLE, ROLE + 1]
    bot.http.get_guild_application_command_permissions.return_value = [
        entry(rules=[rule(GUILD - 1, 3, False), rule(BOARD, 3, True), rule(GUILD, 1, False), rule(ROLE, 1, True)]),
        entry(103, [rule(ROLE + 1, 1, True)])]
    found = run(ready)
    docker = [f for f in found if "/docker" in f.where]
    assert not any(f"<@&{ROLE}>" in f.where or f"<@&{ROLE + 1}>" in f.where for f in docker)
    assert any(f"<@&{GUILD}>" in f.where and f.severity == "warning" for f in found)
    bot.http.get_guild_application_command_permissions.return_value.append(entry(102, [rule(ROLE, 1, False)]))
    assert any(f"may block <@&{ROLE}> from /status" in f.where for f in run(ready))


def test_administrator_bypasses_command_denies_and_default_requirements(ready):
    bot, guild, _ = ready
    guild.roles.append(role(ROLE, administrator=True))
    bot.cfg.perms["view"] = {"roles": [ROLE]}
    bot.pending_application_commands[1].default_member_permissions = discord.Permissions.none()
    bot.http.get_guild_application_command_permissions.return_value = [entry(), entry(102, [rule(ROLE, 1, False)])]
    found = run(ready)
    assert not any(f"<@&{ROLE}>" in f.where and f.check == "command-access" for f in found)


def test_default_permissions_and_explicit_command_allow_are_distinct_from_app_allows(ready):
    bot, guild, _ = ready
    guild.roles.append(role(ROLE))
    bot.cfg.perms["view"] = {"roles": [ROLE]}
    bot.pending_application_commands[1].default_member_permissions = discord.Permissions(manage_channels=True)
    bot.http.get_guild_application_command_permissions.return_value = [
        entry(rules=[rule(GUILD - 1, 3, False), rule(BOARD, 3, True), rule(ROLE, 1, True)])]
    assert any(f"may block <@&{ROLE}> from /status" in f.where for f in run(ready))
    bot.http.get_guild_application_command_permissions.return_value.append(entry(102, [rule(ROLE, 1, True)]))
    assert not any(f"may block <@&{ROLE}> from /status" in f.where for f in run(ready))


def test_direct_and_option_specific_grants_authorize_the_top_level_command(ready):
    bot, guild, _ = ready
    guild.roles.append(role(ROLE))
    bot.perm_groups["team"] = {"tier": None, "users": [], "roles": [ROLE],
                               "grants": [{"command": "docker stop", "option": "container", "value": "web"}]}
    bot.http.get_guild_application_command_permissions.return_value = [entry(), entry(103, [rule(ROLE, 1, False)])]
    assert any(f"may block <@&{ROLE}> from /docker" in f.where for f in run(ready))
    bot.perm_groups["team"]["grants"][0]["option"] = "invalid"
    assert not any(f"may block <@&{ROLE}> from /docker" in f.where for f in run(ready))
    bot.perm_groups["team"]["grants"] = [{"command": "docker stop"}]
    assert any(f"may block <@&{ROLE}> from /docker" in f.where for f in run(ready))


def test_unknown_role_or_command_defaults_and_member_denies_are_unchecked(ready):
    bot, _, _ = ready
    bot.pending_application_commands[0].default_member_permissions = "invalid"
    bot.http.get_guild_application_command_permissions.return_value = [entry(), entry(101, [rule(ROLE, 1, False)]),
                                                                     entry(104, [rule(USER, 2, False)])]
    found = run(ready)
    assert any(f"<@&{ROLE}>" in f.where and f.severity == "unchecked" for f in found)
    assert any(f"<@{USER}>" in f.where and f.severity == "unchecked" for f in found)
    assert not any(f"<@{USER}>" in f.where and f.severity == "problem" for f in found)


def test_user_checks_are_unique_sequential_capped_and_manual_only(ready):
    bot, guild, _ = ready
    bot.cfg.perms = {"view": {"users": list(range(1000, 1020))}, "admin": {"users": list(range(1000, 1030))}}
    bot.perm_groups["duplicates"] = {"tier": None, "users": [1000, 1001], "roles": [], "grants": []}
    busy = False

    async def fetch(uid):
        nonlocal busy
        assert not busy
        busy = True
        await asyncio.sleep(0)
        busy = False
    guild.fetch_member.side_effect = fetch
    found = run(ready, members=True)
    assert [c.args[0] for c in guild.fetch_member.await_args_list] == list(range(1000, 1025))
    assert any("5 more user ids" in f.fix and f.severity == "unchecked" for f in found)


def test_user_404_is_absent_and_403_or_transport_failure_is_not_absent(ready):
    bot, guild, _ = ready
    bot.cfg.perms["admin"]["users"] = [USER, USER + 1, USER + 2]
    guild.fetch_member.side_effect = [failure(discord.NotFound, 404), failure(discord.Forbidden, 403),
                                     aiohttp.ClientConnectionError("private")]
    found = [f for f in run(ready, members=True) if f.check == "members"]
    assert [f.severity for f in found] == ["problem", "unchecked", "unchecked"]
    assert "absent" in found[0].fix and "private" not in text(found)


def test_async_wait_does_not_change_the_diagnostic_snapshot(ready):
    bot, guild, _ = ready
    guild.roles.append(role(ROLE))
    bot.cfg.perms["view"] = {"roles": [ROLE]}

    async def fetch(*args):
        bot.cfg.perms = {}
        bot.perm_groups = {}
        bot.floors = {}
        guild.roles[-1].permissions.administrator = True
        return [entry(), entry(102, [rule(ROLE, 1, False)])]
    bot.http.get_guild_application_command_permissions.side_effect = fetch
    assert any(f"may block <@&{ROLE}> from /status" in f.where for f in run(ready))


def test_admin_reach_includes_tiers_exact_and_stale_grants_and_escapes_names(ready):
    bot, _, _ = ready
    bot.perm_groups = {
        "ops_one": {"tier": "admin", "users": [], "roles": [], "grants": []},
        "ops_two": {"tier": None, "users": [], "roles": [], "grants": [{"command": "doctor"}]},
        "old": {"tier": None, "users": [], "roles": [], "grants": [{"command": "gone"}]}}
    found = [f for f in run(ready) if f.check == "admin-reach"]
    assert len(found) == 3 and all(f.severity == "warning" for f in found)
    assert "ops\\_one" in text(found)


def test_real_timeouts_are_bounded_and_do_not_stop_the_remaining_checks(ready, monkeypatch):
    bot, guild, _ = ready

    async def slow(*args):
        await asyncio.Event().wait()
    bot.http.get_guild_application_command_permissions.side_effect = slow
    guild.fetch_member.side_effect = slow
    monkeypatch.setattr(doctor, "TIMEOUT", 0.001)
    found = [finding for finding in run(ready, members=True) if finding.severity != "info"]
    assert {f.check for f in found} == {"integrations", "members"}
    assert all(f.severity == "unchecked" and "TimeoutError" in f.fix for f in found)


def test_clean_startup_is_silent_but_failures_are_grouped_in_one_audit_post(ready, caplog):
    bot, guild, channels = ready
    asyncio.run(doctor.startup(bot))
    channels[AUDIT].send.assert_not_awaited()
    guild.fetch_member.assert_not_awaited()
    channels[BOARD].bot_permissions.attach_files = False
    bot.perm_groups["ops_one"] = {"tier": "admin", "users": [], "roles": [], "grants": []}
    with caplog.at_level(logging.INFO, logger="shazzzbot.doctor"):
        asyncio.run(doctor.startup(bot))
    channels[AUDIT].send.assert_awaited_once()
    sent = channels[AUDIT].send.await_args
    assert sent.kwargs["allowed_mentions"].to_dict()["parse"] == []
    assert "Problems:" in sent.args[0] and "Warnings:" in sent.args[0]
    assert f"<#{BOARD}>" in sent.args[0]
    assert "ops_one" not in caplog.text and str(BOARD) not in caplog.text and "<@" not in caplog.text
    assert "doctor check=channels outcome=problem" in caplog.text


@pytest.mark.parametrize("kind", ["absent", "blocked", "http", "timeout", "transport"])
def test_startup_post_failure_is_bounded_and_logged_without_private_details(ready, monkeypatch, caplog, kind):
    bot, _, channels = ready
    channels[BOARD].bot_permissions.attach_files = False
    if kind == "absent":
        bot.audit_channel = lambda: None
    elif kind == "timeout":
        async def slow(*args, **kwargs):
            await asyncio.Event().wait()
        channels[AUDIT].send.side_effect = slow
        monkeypatch.setattr(doctor, "TIMEOUT", 0.001)
    else:
        channels[AUDIT].send.side_effect = {"blocked": discordauth.Blocked(), "http": failure(),
                                          "transport": OSError("private path")}[kind]
    asyncio.run(doctor.startup(bot))
    assert "doctor startup report" in caplog.text and "private" not in caplog.text


def test_unchecked_only_startup_logs_without_saying_clean_or_posting(ready, caplog):
    bot, _, channels = ready
    bot.http.get_guild_application_command_permissions.side_effect = TimeoutError()
    with caplog.at_level(logging.INFO, logger="shazzzbot.doctor"):
        asyncio.run(doctor.startup(bot))
    assert "outcome=unchecked" in caplog.text and "outcome=clean" not in caplog.text
    channels[AUDIT].send.assert_not_awaited()


def test_large_reports_keep_numeric_mentions_and_fit_every_page():
    found = [doctor.Finding("warning", f"Role <@&{n}>", f"Review <#{n}>; " + "x" * 200, "role-access")
             for n in range(1000, 1100)]
    found += [doctor.Finding("problem", "First problem", "Fix it."),
              doctor.Finding("unchecked", "Unreadable", "Retry.")]
    pages = doctor.pages(found)
    assert len(pages) > 10 and all(paging.units(p) <= 2000 for p in pages)
    joined = "\n".join(pages)
    assert joined.index("Problems:") < joined.index("Warnings:") < joined.index("Unchecked:")
    assert all(joined.count(f"<@&{n}>") == 1 and joined.count(f"<#{n}>") == 1 for n in range(1000, 1100))


@pytest.mark.parametrize("collision", ["another-command", "application"])
def test_ambiguous_cached_command_ids_are_unchecked(ready, collision):
    bot, _, _ = ready
    bot.pending_application_commands[1].id = 101 if collision == "another-command" else APP
    assert any(f.severity == "unchecked" and "Registered id for /status" in f.where for f in run(ready))


def test_a_foreign_audit_channel_is_never_posted_to(ready, caplog):
    bot, _, channels = ready
    channels[AUDIT].guild = SimpleNamespace(id=999)
    asyncio.run(doctor.startup(bot))
    channels[AUDIT].send.assert_not_awaited()
    assert "no valid audit channel" in caplog.text


def test_real_pycord_role_resolution_is_not_a_member_access_verdict(ready):
    bot, guild, channels = ready
    guild.owner_id = 999

    def actual_role(rid):
        return discord.Role(guild=guild, state=SimpleNamespace(),
                            data={"id": str(rid), "name": "test", "permissions": str(discord.Permissions(
                                view_channel=True, use_application_commands=True).value), "position": 0,
                                "color": 0, "colors": {"primary_color": 0, "secondary_color": None,
                                                         "tertiary_color": None},
                                "hoist": False, "managed": False, "mentionable": False})

    guild.roles = [actual_role(GUILD), actual_role(ROLE), actual_role(ROLE + 1)]
    guild.default_role = guild.roles[0]
    use = discord.Permissions.use_application_commands.flag
    real = discord.TextChannel(guild=guild, state=SimpleNamespace(), data={
        "id": str(BOARD), "name": "test", "type": 0, "position": 0, "parent_id": None,
        "permission_overwrites": [{"id": str(GUILD), "type": 0, "allow": "0", "deny": str(use)},
                                  {"id": str(ROLE + 1), "type": 0, "allow": str(use), "deny": "0"}]})
    member = SimpleNamespace(id=USER, _roles=discord.utils.SnowflakeList([ROLE, ROLE + 1]))
    assert not real.permissions_for(guild.roles[1]).use_application_commands
    assert real.permissions_for(member).use_application_commands
    bot.cfg.perms["view"] = {"roles": [ROLE]}
    channels[BOARD].permissions_for.side_effect = lambda obj: (
        discord.Permissions.all() if obj is guild.me else real.permissions_for(obj))
    found = [f for f in run(ready) if f.check == "role-access"]
    assert all(f.severity == "warning" and "may block" in f.where for f in found)
    assert any(f"<@&{ROLE}>" in f.where for f in found)


def test_role_lookup_failure_is_unchecked_and_other_checks_continue(ready):
    _, guild, _ = ready
    guild.get_role = lambda rid: None
    found = run(ready)
    assert any(f.check == "role-access" and f.severity == "unchecked" for f in found)


def test_missing_default_role_cache_does_not_claim_the_bot_needs_more_permissions(ready):
    _, guild, _ = ready
    guild.roles = []
    found = run(ready)
    assert any(f.check == "guild" and f.severity == "unchecked" for f in found)
    assert not any(f.check in {"channels", "roles"} and f.severity == "problem" for f in found)


def test_a_startup_report_splits_only_when_necessary_and_each_send_has_a_deadline(ready, monkeypatch):
    bot, _, channels = ready
    findings = [doctor.Finding("problem", f"Channel <#{i}>", "Fix access. " * 20) for i in range(100, 130)]
    monkeypatch.setattr(doctor, "run", AsyncMock(return_value=findings))
    asyncio.run(doctor.startup(bot))
    assert [c.args[0] for c in channels[AUDIT].send.await_args_list] == doctor.pages(findings)
    assert channels[AUDIT].send.await_count > 1
    assert all(paging.units(c.args[0]) <= 2000 for c in channels[AUDIT].send.await_args_list)


def test_string_command_ids_from_discord_resolve_without_unchecked_findings(ready):
    bot = ready[0]
    bot.http.get_guild_application_command_permissions.return_value = [entry(), entry(102, [])]
    found = asyncio.run(doctor.run(bot, members=False))
    assert not [f for f in found if f.check == "command-access" and f.severity == "unchecked"]


def test_startup_waits_for_command_sync_and_logs_when_it_never_finishes(ready, monkeypatch, caplog):
    bot = ready[0]
    bot.commands_synced = asyncio.Event()
    monkeypatch.setattr(doctor, "SYNC_WAIT", 0.01)
    with caplog.at_level(logging.WARNING, logger="shazzzbot.doctor"):
        asyncio.run(doctor.startup(bot))
    assert "command sync did not finish" in caplog.text


def test_exact_grant_inner_authorization_refusal_fails_closed(ready, monkeypatch):
    bot, _, _ = ready
    bot.perm_groups["team"] = {"tier": None, "users": [USER], "roles": [],
                               "grants": [{"command": "docker stop", "option": "container", "value": "web"}]}
    calls = []

    def refuse(*args):
        calls.append(args[4])
        return False

    monkeypatch.setattr(doctor.perms, "allowed", refuse)
    snapshot = doctor.Snapshot.take(bot)
    command = next(root for root in snapshot.roots if root.name == "docker")
    assert not snapshot.authorized(command, user=USER)
    assert calls == [{}, {"container": "web"}]
