import asyncio
import copy
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from shazzzbot import commands as C
from shazzzbot import maintenance, perms
from shazzzbot import permscmd as P
from tests.botkit import GUILD, OPER, STRANGER, VIEW_ROLE, VIEWER, cmd_bot, commands, ctx, make_bot
from tests.command_context import bind

ROOT, ADMIN, MEMBER = 710, 711, 712


def group(tier=None, *, users=(), roles=(), grants=()):
    return {"tier": tier, "users": list(users), "roles": list(roles), "grants": list(grants)}


def test_proposals_never_replace_an_unreadable_group_store(tmp_path):
    bot = make_bot(tmp_path)
    bot.perm_groups = None
    with pytest.raises(ValueError, match=P.UNREADABLE):
        P.propose(bot, P.Change("create", "team"))


@pytest.fixture
def ready(tmp_path, monkeypatch):
    bot, commands = cmd_bot(tmp_path)
    bot.cfg.perms = {**bot.cfg.perms, "admin": {"users": [ROOT]}}
    bot.perm_groups = {"admins": group("admin", users=[ADMIN]), "team": group()}
    perms.save(bot.perms_path, bot.perm_groups, bot.cfg.guild_id)
    monkeypatch.setattr(C, "confirm", AsyncMock(return_value=True))
    return bot, commands


def call(ready, command, *args, who=ROOT, roles=(), guild=GUILD):
    _, commands = ready
    context = ctx(who, roles, guild)
    context.command = commands[command]
    asyncio.run(commands[command].callback(context, *args))
    return context


@pytest.mark.parametrize(("outcome", "command", "reply"), [
    ("demoted", "docker restart", "Not allowed."),
    ("unavailable", "docker restart", "Not allowed."),
    ("still admin", "update", P.ROOT_ONLY),
])
def test_a_fresh_lookup_refuses_a_stale_admin_role_after_the_starting_audit(ready, outcome, command, reply):
    bot, commands = ready
    bot.cfg.perms = {**bot.cfg.perms, "admin": {"roles": [VIEW_ROLE]}}
    if outcome == "still admin":
        bot.perm_groups["admins"]["users"].append(ROOT)
    caller = ctx(ROOT, [VIEW_ROLE])

    async def audit(_actor, text):
        if text.startswith("perms: requested"):
            if outcome != "unavailable":
                caller.guild.fetch_member.side_effect = None
                caller.guild.fetch_member.return_value = SimpleNamespace(id=ROOT, roles=[])
            else:
                caller.guild.fetch_member.side_effect = OSError("unavailable")
        return True

    bot.audit.side_effect = audit
    before = Path(bot.perms_path).read_bytes()
    asyncio.run(commands["perms grant"].callback(caller, "team", command))
    assert caller.author.roles[0].id == VIEW_ROLE
    assert caller.guild.fetch_member.await_count == 2
    assert caller.edit.await_args.kwargs["content"] == reply
    assert bot.perm_groups["team"]["grants"] == [] and Path(bot.perms_path).read_bytes() == before
    assert bot.audit.await_args.args[1].startswith("perms: not saved")


def permission_context(bot, change, who=ROOT):
    if change.action in {"create", "edit", "delete"}:
        key = "perms group " + change.action
        args = (change.name,) if change.action == "delete" else (change.name, change.tier)
    elif change.action in {"grant", "revoke"}:
        key = "perms " + change.action
        args = (change.name, change.command, change.option, change.value)
    elif change.action in {"add", "remove"}:
        key = "perms " + change.action
        args = (change.name, SimpleNamespace(id=change.member))
    else:
        key, args = "perms group create", (change.name,)
    return bind(ctx(who), commands(bot)[key], *args)


def transact(bot, change, *, who=ROOT):
    context = permission_context(bot, change, who)
    asyncio.run(P.transact(bot, context, change))
    return context


def assert_refused(context, text):
    assert text in context.respond.await_args.args[0]
    context.edit.assert_not_awaited()


def test_all_eight_leaves_are_registered_before_login_with_admin_floors(ready):
    bot, commands = ready
    names = {key for key in commands if key.startswith("perms ")}
    assert names == {"perms group create", "perms group edit", "perms group delete", "perms add", "perms remove",
                     "perms grant", "perms revoke", "perms show"}
    assert all(bot.floors[key] == "admin" for key in names)
    assert commands["perms add"].options[1].input_type is discord.SlashCommandOptionType.mentionable
    assert commands["perms group create"].callback.__dict__["floor"] == "admin"


@pytest.mark.parametrize("who,roles,guild", [(VIEWER, [VIEW_ROLE], GUILD), (OPER, [], GUILD),
                                           (STRANGER, [], GUILD), (ROOT, [], 999)])
def test_nonadmins_and_wrong_guild_never_confirm_audit_or_write(ready, who, roles, guild):
    bot, _ = ready
    before = copy.deepcopy(bot.perm_groups)
    context = call(ready, "perms group create", "new", who=who, roles=roles, guild=guild)
    assert_refused(context, "Not allowed.")
    C.confirm.assert_not_awaited()
    bot.audit.assert_not_awaited()
    assert bot.perm_groups == before


def test_maintenance_denies_a_non_admin_and_command_only_grants_do_not_allow_perms(ready):
    bot, _ = ready
    bot.maintenance = maintenance.Mode("work", None, ROOT)
    context = call(ready, "perms group create", "new", who=STRANGER)
    assert_refused(context, maintenance.LOCKED)
    bot.maintenance = None
    bot.perm_groups["specific"] = group(users=[MEMBER], grants=[{"command": "perms group create"}])
    assert_refused(call(ready, "perms group create", "new", who=MEMBER), "Not allowed.")


def test_create_edit_delete_and_persistence_are_confirmed_and_audited(ready, tmp_path):
    bot, _ = ready
    context = call(ready, "perms group create", "night", "view", who=ADMIN)
    assert bot.perm_groups["night"] == group("view")
    assert bot.perms_revision == 1
    assert "created: tier view" in C.confirm.await_args.args[1]
    assert context.edit.await_args.kwargs["content"] == "Permission change saved."
    notes = [item.args[1] for item in bot.audit.await_args_list]
    assert notes == ["perms: requested group `night` created: tier view",
                     "perms: saved group `night` created: tier view"]
    call(ready, "perms group edit", "night", "operate", who=ADMIN)
    assert "tier view -> operate" in C.confirm.await_args.args[1]
    assert perms.load(bot.perms_path, GUILD)["night"] == group("operate")
    call(ready, "perms group delete", "night", who=ADMIN)
    assert "night" not in bot.perm_groups and bot.perms_revision == 3
    assert "0 members, 0 grants" in C.confirm.await_args.args[1]
    assert make_bot(tmp_path).perm_groups == bot.perm_groups


def test_adding_and_removing_users_and_roles_uses_the_correct_list(ready):
    bot, _ = ready
    user = MagicMock(spec=discord.Member, id=MEMBER)
    role = MagicMock(spec=discord.Role, id=713)
    call(ready, "perms add", "team", user, who=ADMIN)
    call(ready, "perms add", "team", role, who=ADMIN)
    assert bot.perm_groups["team"] == group(users=[MEMBER], roles=[713])
    assert "1 -> 2 members" in C.confirm.await_args.args[1]
    call(ready, "perms remove", "team", user, who=ADMIN)
    call(ready, "perms remove", "team", role, who=ADMIN)
    assert bot.perm_groups["team"] == group()
    assert "2 -> 1 members" in bot.audit.await_args_list[-3].args[1]


def test_grant_and_revoke_keep_exact_values_and_never_widen_other_commands(ready):
    bot, _ = ready
    call(ready, "perms add", "team", MagicMock(spec=discord.Member, id=MEMBER))
    call(ready, "perms grant", "team", "docker restart", "container", "Web", who=ADMIN)
    row = {"command": "docker restart", "option": "container", "value": "Web"}
    assert bot.perm_groups["team"]["grants"] == [row]
    assert perms.allowed(bot.cfg.perms, bot.perm_groups, bot.floors, "docker restart", {"container": "Web"},
                         MEMBER, set(), bot.permission_options)
    assert not perms.allowed(bot.cfg.perms, bot.perm_groups, bot.floors, "docker restart", {"container": "web"},
                             MEMBER, set(), bot.permission_options)
    call(ready, "perms revoke", "team", "docker restart", "container", "Web", who=ADMIN)
    assert bot.perm_groups["team"]["grants"] == []


def test_root_can_grant_a_single_admin_floor_command_but_not_an_admin_tier(ready):
    bot, _ = ready
    call(ready, "perms grant", "team", "parity start")
    call(ready, "perms add", "team", MagicMock(spec=discord.Member, id=MEMBER))
    assert perms.allowed(bot.cfg.perms, bot.perm_groups, bot.floors, "parity start", {}, MEMBER, set(),
                         bot.permission_options)
    for key in ("parity cancel", "perms show"):
        assert not perms.allowed(bot.cfg.perms, bot.perm_groups, bot.floors, key, {}, MEMBER, set(),
                                 bot.permission_options)
    assert not perms.tier_allowed(bot.cfg.perms, bot.perm_groups, "admin", MEMBER, set())
    assert not C.is_root(bot, ctx(MEMBER))


@pytest.mark.parametrize("change", [P.Change("create", "new", tier="admin"), P.Change("edit", "team", tier="admin"),
                                     P.Change("grant", "team", command="parity start"),
                                     P.Change("add", "admins", member=MEMBER),
                                     P.Change("remove", "admins", member=ADMIN),
                                     P.Change("edit", "admins", tier="none"), P.Change("delete", "admins"),
                                     P.Change("grant", "admins", command="status")])
def test_nonroot_admin_cannot_touch_or_create_an_admin_level_group(ready, change):
    bot, _ = ready
    before = copy.deepcopy(bot.perm_groups)
    assert_refused(transact(bot, change, who=ADMIN), P.ROOT_ONLY)
    C.confirm.assert_not_awaited()
    assert bot.perm_groups == before


def test_stale_grants_stay_admin_level_and_can_be_revoked_only_by_root(ready):
    bot, _ = ready
    bot.perm_groups["team"]["grants"] = [{"command": "gone"}]
    change = P.Change("revoke", "team", command="gone")
    assert_refused(transact(bot, change, who=ADMIN), P.ROOT_ONLY)
    transact(bot, change)
    assert bot.perm_groups["team"]["grants"] == []


@pytest.mark.parametrize("change,message", [
    (P.Change("create", "UPPER"), "group name"), (P.Change("create", "a" * 33), "group name"),
    (P.Change("create", "@everyone"), "group name"), (P.Change("create", "team"), "already exists"),
    (P.Change("create", "new", tier="root"), "Use tier"), (P.Change("edit", "team", tier="root"), "Use tier"),
    (P.Change("edit", "team"), "already has this tier"), (P.Change("delete", "absent"), "does not exist"),
    (P.Change("add", "team", member=GUILD, role=True), "other than @everyone"),
    (P.Change("add", "team", member=True), "other than @everyone"),
    (P.Change("remove", "team", member=MEMBER), "not present"),
    (P.Change("grant", "team", command="missing"), "not a command"),
    (P.Change("grant", "team", command="about"), "cannot be granted"),
    (P.Change("grant", "team", command="perms show"), "cannot be granted"),
    (P.Change("grant", "team", command="status", value="x"), "both option and value"),
    (P.Change("grant", "team", command="status", option="unknown", value="x"), "option does not exist"),
    (P.Change("grant", "team", command="net port", option="port", value="01"), "integer in decimal"),
    (P.Change("grant", "team", command="parity start", option="correct", value="True"), "true or false"),
    (P.Change("grant", "team", command="docker restart", option="container", value="x" * 129), "at most 128"),
    (P.Change("revoke", "team", command="status"), "not present"),
    (P.Change("unknown", "team"), "Unknown permission change"),
])
def test_invalid_proposals_never_confirm_or_save(ready, change, message):
    bot, _ = ready
    before = copy.deepcopy(bot.perm_groups)
    assert_refused(transact(bot, change), message)
    C.confirm.assert_not_awaited()
    bot.audit.assert_not_awaited()
    assert bot.perm_groups == before


def test_caps_duplicates_and_exact_unconditional_grants(ready):
    bot, _ = ready
    bot.perm_groups = {"g" + str(i): group() for i in range(20)}
    assert_refused(transact(bot, P.Change("create", "overflow")), "at most 20")
    bot.perm_groups = {"team": group(users=range(1, 26), roles=range(100, 125))}
    assert_refused(transact(bot, P.Change("add", "team", member=26)), "25 users and 25 roles")
    assert_refused(transact(bot, P.Change("add", "team", member=126, role=True)), "25 users and 25 roles")
    assert_refused(transact(bot, P.Change("add", "team", member=1)), "already present")
    rows = [{"command": "docker restart", "option": "container", "value": str(i)} for i in range(50)]
    bot.perm_groups = {"team": group(grants=rows)}
    assert_refused(transact(bot, P.Change("grant", "team", command="status")), "at most 50")
    assert_refused(transact(bot, P.Change("grant", "team", command="docker restart", option="container", value="0")),
                   "already exists")
    call(ready, "perms revoke", "team", "docker restart", "container", "0")
    call(ready, "perms grant", "team", "status")
    assert {"command": "status"} in bot.perm_groups["team"]["grants"]


@pytest.mark.parametrize("unreadable", [True, False])
def test_unreadable_state_and_missing_audit_refuse_before_confirmation(ready, unreadable):
    bot, _ = ready
    before = Path(bot.perms_path).read_bytes()
    if unreadable:
        bot.perm_groups = None
    else:
        bot.audit_channel = lambda: None
    assert_refused(transact(bot, P.Change("create", "new")), P.UNREADABLE if unreadable else C.NO_AUDIT)
    C.confirm.assert_not_awaited()
    assert Path(bot.perms_path).read_bytes() == before


def test_cancelled_or_timed_out_confirmation_changes_nothing(ready, monkeypatch):
    bot, _ = ready
    monkeypatch.setattr(C, "confirm", AsyncMock(return_value=False))
    before = copy.deepcopy(bot.perm_groups)
    transact(bot, P.Change("create", "new"))
    bot.audit.assert_not_awaited()
    assert bot.perm_groups == before


@pytest.mark.parametrize("phase", ["confirm", "audit"])
@pytest.mark.parametrize("mutation", ["group", "revision", "tier", "root", "unreadable", "audit"])
def test_authority_and_exact_proposal_are_rechecked_after_each_await(ready, monkeypatch, phase, mutation):
    bot, _ = ready
    change = P.Change("create", "new", tier="admin")
    if mutation == "tier":
        change = P.Change("create", "new")
        caller = ADMIN
    else:
        caller = ROOT
    if mutation == "root":
        bot.perm_groups["admins"]["users"].append(ROOT)

    async def mutate(*args):
        if mutation == "group":
            bot.perm_groups["team"]["users"].append(MEMBER)
        elif mutation == "revision":
            bot.perms_revision += 1
        elif mutation == "tier":
            bot.perm_groups["admins"]["tier"] = None
        elif mutation == "root":
            bot.cfg.perms["admin"] = {"users": []}
        elif mutation == "unreadable":
            bot.perm_groups = None
        else:
            bot.audit_channel = lambda: None
        return True

    confirmation = AsyncMock(side_effect=mutate) if phase == "confirm" else AsyncMock(return_value=True)
    monkeypatch.setattr(C, "confirm", confirmation)
    if phase == "audit":
        bot.audit = AsyncMock(side_effect=mutate)
    context = transact(bot, change, who=caller)
    assert bot.perm_groups is None or "new" not in bot.perm_groups
    assert context.respond.await_args or context.edit.await_args
    assert not bot.perms_lock.locked()


def test_audit_failure_and_save_failure_never_publish_groups(ready, monkeypatch, caplog):
    bot, _ = ready
    before = copy.deepcopy(bot.perm_groups)
    bot.audit.return_value = False
    context = transact(bot, P.Change("create", "new"))
    assert context.edit.await_args.kwargs["content"] == C.NO_AUDIT and bot.perm_groups == before
    bot.audit.return_value = True
    monkeypatch.setattr(perms, "save", MagicMock(side_effect=OSError("private")))
    context = transact(bot, P.Change("create", "new"))
    assert context.edit.await_args.kwargs["content"] == C.FAILED and bot.perm_groups == before
    assert "private" not in caplog.text and "save failed: OSError" in caplog.text
    assert bot.audit.await_args.args[1].startswith("perms: not saved")


def test_post_replace_failure_turns_off_all_group_access_and_writes(ready, monkeypatch):
    bot, _ = ready
    monkeypatch.setattr(perms, "save", MagicMock(side_effect=perms.UncertainSave()))
    context = transact(bot, P.Change("create", "new"))
    assert context.edit.await_args.kwargs["content"] == P.UNCERTAIN
    assert bot.perm_groups is None and bot.perms_revision == 1
    assert_refused(transact(bot, P.Change("create", "another")), P.UNREADABLE)
    assert not perms.tier_allowed(bot.cfg.perms, bot.perm_groups, "admin", ADMIN, set())
    assert C.is_root(bot, ctx(ROOT))


def test_cancellation_during_audit_releases_the_lock_and_never_saves(ready, monkeypatch):
    bot, _ = ready
    save = MagicMock()
    monkeypatch.setattr(perms, "save", save)
    before = copy.deepcopy(bot.perm_groups)

    async def go():
        entered = asyncio.Event()

        async def audit(*args):
            entered.set()
            await asyncio.Event().wait()

        bot.audit = AsyncMock(side_effect=audit)
        change = P.Change("create", "new")
        task = asyncio.create_task(P.transact(bot, permission_context(bot, change), change))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert bot.perm_groups == before and not bot.perms_lock.locked()
    save.assert_not_called()


def test_two_confirmed_requests_cannot_publish_under_the_same_revision(ready, monkeypatch):
    bot, _ = ready

    async def go():
        both = asyncio.Event()
        count = 0

        async def confirm(*args):
            nonlocal count
            count += 1
            if count == 2:
                both.set()
            await both.wait()
            return True

        monkeypatch.setattr(C, "confirm", confirm)
        contexts = [permission_context(bot, P.Change("create", name)) for name in ("one", "two")]
        await asyncio.gather(*(P.transact(bot, context, P.Change("create", name))
                               for context, name in zip(contexts, ("one", "two"), strict=True)))
        assert sum(context.edit.await_args.kwargs["content"] == "Permission change saved."
                   for context in contexts) == 1
        assert any(context.edit.await_args.kwargs["content"] == P.CHANGED for context in contexts)

    asyncio.run(go())
    assert bot.perms_revision == 1 and len(bot.perm_groups) == 3


def test_show_is_private_mention_free_and_does_not_need_an_audit_channel(ready):
    bot, _ = ready
    bot.audit_channel = lambda: None
    context = call(ready, "perms show", who=ADMIN)
    text = context.respond.await_args.args[0]
    assert "File tiers:" in text and "`team`" in text and "`admins` | admin | 1u 0r 0g | admin-level" in text
    assert context.respond.await_args.kwargs["ephemeral"] is True
    assert context.respond.await_args.kwargs["allowed_mentions"].to_dict()["parse"] == []
    assert_refused(call(ready, "perms show", who=STRANGER), "Not allowed.")
    bot.perm_groups = None
    assert call(ready, "perms show").respond.await_args.args[0] == P.UNREADABLE


def test_worst_case_show_has_no_truncation_and_each_message_fits(ready):
    bot, _ = ready
    command = "c" * 32
    option = "o" * 32
    values = [str(i).zfill(2) + "`" * 126 for i in range(50)]
    members = list(range(10**19, 10**19 + 25))
    rows = [{"command": command, "option": option, "value": value} for value in values]
    bot.perm_groups = {"g" + "_" * 29 + str(i).zfill(2): group("admin", users=members, roles=members, grants=rows)
                       for i in range(20)}
    summary = P.pages(bot, None)
    assert len(summary) == 1 and len(summary[0]) <= 2000
    assert all("`" + name + "`" in summary[0] for name in bot.perm_groups)
    name = next(iter(bot.perm_groups))
    pages = P.pages(bot, name)
    assert len(pages) > 5 and all(len(page.encode("utf-16-le")) // 2 <= 2000 for page in pages)
    all_text = "\n".join(pages)
    assert all(all_text.count(P.row_text(row) + " (not a command)") == 1 for row in rows)
    assert all(all_text.count(f"<@{member}>") == 1 and all_text.count(f"<@&{member}>") == 1 for member in members)
    assert "...and" not in all_text
    context = call(ready, "perms show", name)
    assert [item.args[0] for item in context.respond.await_args_list] == pages
    assert all(item.kwargs["allowed_mentions"].to_dict()["parse"] == []
               for item in context.respond.await_args_list)


def test_show_preserves_all_data_and_escapes_grant_values(ready):
    bot, _ = ready
    value = "@everyone `x` **b** <https://example.invalid>"
    bot.perm_groups["team"] = group(grants=[{"command": "docker restart", "option": "container", "value": value}])
    context = call(ready, "perms show", "team")
    text = context.respond.await_args.args[0]
    assert "@everyone" not in text and "\\`x\\`" in text and "\\*\\*b\\*\\*" in text
    assert P.pages(bot, "absent") == ["That group does not exist."]
    assert bot.perm_groups["team"]["grants"][0]["value"] == value


def test_show_counts_utf16_and_keeps_astral_values_whole(ready):
    bot, _ = ready
    rows = [{"command": "status", "option": "future", "value": str(i) + chr(0x1F600) * 125} for i in range(50)]
    bot.perm_groups["team"]["grants"] = rows
    pages = P.pages(bot, "team")
    assert all(len(page.encode("utf-16-le")) // 2 <= 2000 for page in pages)
    assert all(P.row_text(row) in "\n".join(pages) for row in rows)


def test_autocomplete_uses_admin_tiers_and_the_configured_guild(ready):
    bot, commands = ready
    option = commands["perms grant"].options
    groups = next(item for item in option if item.name == "group").autocomplete
    keys = next(item for item in option if item.name == "command").autocomplete

    async def go():
        def context(user, guild=GUILD, value=""):
            return SimpleNamespace(interaction=SimpleNamespace(user=user, guild_id=guild), value=value)

        admin = SimpleNamespace(id=ADMIN, roles=[])
        assert await groups(context(admin)) == ["admins", "team"]
        assert await groups(context(admin, value="TEA")) == ["team"]
        assert await groups(context(SimpleNamespace(id=STRANGER, roles=[]))) == []
        assert await keys(context(admin, guild=999)) == []
        assert await keys(context(None)) == []
        result = await keys(context(admin, value="parity"))
        assert set(result) == {"parity start", "parity pause", "parity resume", "parity cancel"}
        assert "about" not in await keys(context(admin))
        assert all(not name.startswith("perms ") for name in await keys(context(admin)))
        bot.perm_groups = None
        assert await groups(context(SimpleNamespace(id=ROOT, roles=[]))) == []

    asyncio.run(go())


def test_logs_keep_ids_and_values_at_debug_and_only_fixed_safe_outcomes_at_info(ready, caplog):
    bot, _ = ready
    value = "private\n@everyone `hidden`"
    change = P.Change("grant", "team", command="docker restart", option="container", value=value)
    with caplog.at_level(logging.INFO, logger="shazzzbot.permscmd"):
        transact(bot, change)
    assert "perms grant group=team outcome=saved ms=" in caplog.text
    assert "private" not in caplog.text and "hidden" not in caplog.text
    assert bot.perm_groups["team"]["grants"][0]["value"] == value
    assert "@everyone" not in C.confirm.await_args.args[1]
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="shazzzbot.permscmd"):
        transact(bot, P.Change("add", "team", member=MEMBER))
    assert str(MEMBER) in caplog.text and "member=" in caplog.text


@pytest.mark.parametrize("kind", ["confirm", "audit"])
def test_waits_are_cancelled_without_a_partial_write(ready, monkeypatch, kind, caplog):
    bot, _ = ready
    before = Path(bot.perms_path).read_bytes()

    async def go():
        entered = asyncio.Event()

        async def wait(*args):
            entered.set()
            await asyncio.Event().wait()

        if kind == "confirm":
            monkeypatch.setattr(C, "confirm", wait)
        else:
            bot.audit = wait
        change = P.Change("create", "new")
        task = asyncio.create_task(P.transact(bot, permission_context(bot, change), change))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with caplog.at_level(logging.INFO, logger="shazzzbot.permscmd"):
        asyncio.run(go())
    assert Path(bot.perms_path).read_bytes() == before and "new" not in bot.perm_groups
    assert "outcome=cancelled" in caplog.text and not bot.perms_lock.locked()


def test_outcome_is_logged_before_the_reply_and_a_failed_outcome_audit_does_not_undo_save(ready, caplog):
    bot, _ = ready
    context = permission_context(bot, P.Change("create", "new"))
    bot.audit.side_effect = [True, False]

    async def edit(**kwargs):
        assert bot.perm_groups["new"] == group()
        assert "outcome=saved" in caplog.text and "outcome audit failed" in caplog.text

    context.edit.side_effect = edit
    with caplog.at_level(logging.INFO, logger="shazzzbot.permscmd"):
        asyncio.run(P.transact(bot, context, P.Change("create", "new")))
    assert perms.load(bot.perms_path, GUILD) == bot.perm_groups


@pytest.mark.parametrize("error", [TimeoutError, OSError])
def test_starting_audit_exception_is_safe_and_class_only(ready, error, caplog):
    bot, _ = ready
    bot.audit.side_effect = error("private")
    context = transact(bot, P.Change("create", "new"))
    assert context.edit.await_args.kwargs["content"] == C.NO_AUDIT
    assert "new" not in bot.perm_groups and not bot.perms_lock.locked()
    assert "private" not in caplog.text and error.__name__ in caplog.text


def test_registry_changes_after_confirm_are_revalidated_before_the_audit(ready, monkeypatch):
    bot, _ = ready

    async def confirm(*args):
        del bot.permission_options["docker restart"]["container"]
        return True

    monkeypatch.setattr(C, "confirm", confirm)
    context = transact(bot, P.Change("grant", "team", command="docker restart", option="container", value="web"))
    assert context.edit.await_args.kwargs["content"] == "That option does not exist."
    assert bot.perm_groups["team"]["grants"] == []
    bot.audit.assert_not_awaited()


def test_root_roles_are_file_only_and_guild_bound(ready):
    bot, _ = ready
    bot.cfg.perms["admin"] = {"roles": [719]}
    assert C.is_root(bot, ctx(MEMBER, [719]))
    assert not C.is_root(bot, ctx(ADMIN))
    assert not C.is_root(bot, ctx(MEMBER, [719], guild=GUILD + 1))


def test_authority_denies_a_proposal_without_an_effective_grant(ready):
    bot, _ = ready
    change = P.Change("grant", "team", command="docker restart")
    proposal = P.propose(bot, change)
    caller = permission_context(bot, change, who=STRANGER)
    saved = Path(bot.perms_path).read_bytes()
    assert P.authority(bot, caller, change, proposal) == "Not allowed."
    assert bot.perm_groups == proposal.before and Path(bot.perms_path).read_bytes() == saved
    bot.audit.assert_not_awaited()
    C.confirm.assert_not_awaited()


def test_show_denies_by_default_when_fresh_lookup_fails_after_defer(ready):
    bot, commands = ready
    caller = ctx(ADMIN)
    caller.guild.fetch_member.side_effect = OSError("lookup unavailable")
    saved = Path(bot.perms_path).read_bytes()
    asyncio.run(commands["perms show"].callback(caller, "team"))
    caller.defer.assert_awaited_once_with(ephemeral=True)
    caller.guild.fetch_member.assert_awaited_once_with(ADMIN)
    caller.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)
    assert Path(bot.perms_path).read_bytes() == saved
    bot.audit.assert_not_awaited()
