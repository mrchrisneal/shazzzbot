import asyncio
import copy
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from shazzzbot import commands as C
from shazzzbot import configcmd as P
from shazzzbot import configstate, maintenance, paging, stateio
from shazzzbot.bot import Bot
from tests.botkit import GUILD, OPER, STRANGER, VIEW_ROLE, VIEWER, commands, ctx
from tests.command_context import bind, completion

ROOT, ADMIN = 710, 711
CONFIRM = C.confirm


@pytest.fixture
def ready(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "test")
    source = tmp_path / "config.toml"
    source.write_text(f'config_format = 1\nguild_id = {GUILD}\nstate_file = "{tmp_path}/state.json"\n'
                      f'[perms.admin]\nusers = [{ROOT}]\n'
                      '[system]\ntitle = "File title"\n'
                      '[[outputs]]\nchannel = 20\nsections = ["system", "disks"]\n'
                      '[outputs.render]\ndisks = "text"\n')
    cfg, settings = configstate.State.load(str(source))
    bot = Bot(cfg, settings)
    bot.perm_groups = {"admins": {"tier": "admin", "users": [ADMIN], "roles": [], "grants": []}}
    bot.audit = AsyncMock(return_value=True)
    bot.audit_channel = lambda: SimpleNamespace(id=30)
    C._refusal_logged.clear()
    C.register(bot)
    monkeypatch.setattr(C, "confirm", AsyncMock(return_value=True))
    yield bot, commands(bot), source


def call(ready, key, *args, who=ROOT, roles=(), guild=GUILD):
    _, cmds, _ = ready
    context = ctx(who, roles, guild)
    context.command = cmds[key]
    asyncio.run(cmds[key].callback(context, *args))
    return context


def refused(context, text):
    assert paging.escape(text) in "".join(item.args[0] for item in context.respond.await_args_list)


def test_three_admin_floor_commands_are_registered_and_every_key_autocompletes(ready):
    bot, cmds, _ = ready
    assert {key for key in cmds if key.startswith("config ")} == {"config show", "config set", "config reset"}
    assert all(bot.floors[key] == "admin" and isinstance(cmds[key], discord.SlashCommand)
               for key in ("config show", "config set", "config reset"))
    command = cmds["config set"]
    choices = command.options[0].autocomplete

    async def go():
        def context(user, guild=GUILD, value=""):
            return completion(command, SimpleNamespace(author=user, guild_id=guild), value)

        assert await choices(context(None)) == []
        assert await choices(context(SimpleNamespace(id=ROOT, roles=[]), 999)) == []
        assert await choices(context(SimpleNamespace(id=STRANGER, roles=[]))) == []
        admin = SimpleNamespace(id=ADMIN, roles=[])
        assert len(await choices(context(admin))) == 25
        allowed = configstate.keys()
        for name in allowed:
            assert name in await choices(context(admin, value=name.upper()))
    asyncio.run(go())


@pytest.mark.parametrize("who,roles,guild", [(OPER, [], GUILD), (VIEWER, [VIEW_ROLE], GUILD),
                                           (STRANGER, [], GUILD), (ROOT, [], 999)])
@pytest.mark.parametrize("command,args", [("config show", ()), ("config set", ("system.title", '"New"')),
                                         ("config reset", ("system.title",))])
def test_nonadmins_and_other_guilds_never_see_values_confirm_or_audit(ready, who, roles, guild, command, args):
    bot, _, _ = ready
    context = call(ready, command, *args, who=who, roles=roles, guild=guild)
    context.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)
    C.confirm.assert_not_awaited()
    bot.audit.assert_not_awaited()
    assert not bot.settings.values


@pytest.mark.parametrize("key,value,message", [
    ("guild_id", "3", P.UNKNOWN), ("services.ignore", "[]", P.UNKNOWN),
    ("tasks.rename.some_name", '"New"', P.UNKNOWN), ("timezone", "1", "expected string"),
    ("timezone", '"Nowhere/Zone"', "timezone"), ("tasks.shown", "0", "at least 1"),
    ("render.disks", '"other"', "choose from"), ("system.title", '"x"\nextra = 1', "exactly one"),
    ("thresholds.temp", "nan", "finite"), ("system.title", "2000-01-01", "finite"),
    ("system.title", '"unterminated', "Unterminated string"),
])
def test_bad_keys_and_values_report_validation_without_a_write(ready, key, value, message):
    bot, _, source = ready
    before = source.read_bytes()
    context = call(ready, "config set", key, value)
    refused(context, message)
    C.confirm.assert_not_awaited()
    bot.audit.assert_not_awaited()
    assert not Path(bot.settings.path).exists() and source.read_bytes() == before


def test_set_reset_and_restart_keep_file_only_values_and_do_not_write_the_source(ready):
    bot, _, source = ready
    before = source.read_bytes()
    context = call(ready, "config set", "system.title", '"Override title"', who=ADMIN)
    assert bot.cfg.title == "Override title" and bot.cfg.guild_id == GUILD
    assert bot.settings.values == {"system.title": "Override title"} and bot.settings.revision == 1
    prompt = C.confirm.await_args.args[1]
    assert "Before:" in prompt and "File title" in prompt and "After:" in prompt and "Override title" in prompt
    assert context.edit.await_args.kwargs["content"] == paging.escape("Display-setting change saved.")
    assert [item.args[1] for item in bot.audit.await_args_list] == [
        'config: requested set system.title: "File title" -> "Override title"',
        'config: saved set system.title: "File title" -> "Override title"']
    assert all(message.image_wanted and message.edit_slot is None for message in bot.main.messages)
    restarted, state = configstate.State.load(str(source))
    assert restarted.title == "Override title" and state.values == bot.settings.values
    call(ready, "config reset", "system.title")
    assert bot.cfg.title == "File title" and not bot.settings.values and bot.settings.revision == 2
    assert configstate.State.load(str(source))[0].title == "File title"
    assert source.read_bytes() == before
    refused(call(ready, "config reset", "system.title"), "has no override")


def test_reset_an_absent_file_leaf_uses_its_schema_default(ready):
    bot, _, _ = ready
    call(ready, "config set", "tasks.shown", "4")
    assert bot.cfg.tasks_shown == 4
    call(ready, "config reset", "tasks.shown")
    assert bot.cfg.tasks_shown == 20


def test_one_map_value_and_thresholds_use_input_forms_in_the_store(ready):
    bot, _, _ = ready
    call(ready, "config set", "tasks.rename", '{"task.name" = "Nightly", other = "Second"}')
    call(ready, "config set", "thresholds.temp", "50")
    assert bot.cfg.tasks_rename == {"task.name": "Nightly", "other": "Second"}
    assert json.loads(Path(bot.settings.path).read_text())["values"]["thresholds.temp"] == 50
    assert P.display(bot.settings.values["tasks.rename"]) == '{"task.name" = "Nightly", "other" = "Second"}'


@pytest.mark.parametrize("unreadable", [True, False])
def test_bad_state_or_missing_audit_refuses_changes_but_not_show(ready, unreadable):
    bot, _, _ = ready
    if unreadable:
        bot.settings.error = configstate.UNREADABLE
    else:
        bot.audit_channel = lambda: None
    refused(call(ready, "config set", "system.title", '"New"'), configstate.UNREADABLE if unreadable else C.NO_AUDIT)
    C.confirm.assert_not_awaited()
    context = call(ready, "config show", "system.title")
    assert "File title" in "".join(item.args[0] for item in context.respond.await_args_list)


def test_cancelled_confirmation_does_not_change_anything(ready, monkeypatch):
    bot, _, _ = ready
    monkeypatch.setattr(C, "confirm", AsyncMock(return_value=False))
    call(ready, "config set", "system.title", '"New"')
    bot.audit.assert_not_awaited()
    assert not bot.settings.values and bot.cfg.title == "File title"


@pytest.mark.parametrize("phase", ["confirm", "audit"])
@pytest.mark.parametrize("mutation", ["revision", "values", "base", "authority", "unreadable", "audit"])
def test_revision_base_override_and_authority_are_checked_after_each_wait(ready, monkeypatch, phase, mutation):
    bot, _, _ = ready

    async def mutate(*args):
        if mutation == "revision":
            bot.settings.revision += 1
        elif mutation == "values":
            bot.settings.values["green_ok"] = False
        elif mutation == "base":
            bot.settings.base += "\n# File changed\n"
        elif mutation == "authority":
            bot.cfg.perms = {}
        elif mutation == "unreadable":
            bot.settings.error = configstate.UNREADABLE
        else:
            bot.audit_channel = lambda: None
        return True

    if phase == "confirm":
        monkeypatch.setattr(C, "confirm", AsyncMock(side_effect=mutate))
    else:
        bot.audit = AsyncMock(side_effect=mutate)
    context = call(ready, "config set", "system.title", '"New"')
    assert "system.title" not in bot.settings.values and bot.cfg.title == "File title"
    assert context.edit.await_args and not bot.settings.lock.locked()


def test_failed_requested_audit_or_save_never_publishes_the_change(ready, monkeypatch, caplog):
    bot, _, _ = ready
    bot.audit.return_value = False
    context = call(ready, "config set", "system.title", '"New"')
    assert context.edit.await_args.kwargs["content"] == paging.escape(C.NO_AUDIT)
    bot.audit.return_value = True
    monkeypatch.setattr(configstate, "save", MagicMock(side_effect=OSError("private contents")))
    context = call(ready, "config set", "system.title", '"New"')
    assert context.edit.await_args.kwargs["content"] == paging.escape(C.FAILED)
    assert bot.cfg.title == "File title" and not bot.settings.values
    assert "private" not in caplog.text and "save failed: OSError" in caplog.text
    assert bot.audit.await_args.args[1] == 'config: not saved set system.title: "File title" -> "New"'


def test_uncertain_save_keeps_the_previous_settings_and_blocks_until_restart(ready, monkeypatch):
    bot, _, _ = ready
    monkeypatch.setattr(configstate, "save", MagicMock(side_effect=stateio.UncertainSave()))
    context = call(ready, "config set", "system.title", '"New"')
    assert context.edit.await_args.kwargs["content"] == paging.escape(configstate.UNCERTAIN)
    assert bot.cfg.title == "File title" and not bot.settings.values and bot.settings.revision == 1
    refused(call(ready, "config reset", "system.title"), configstate.UNCERTAIN)
    assert configstate.UNCERTAIN in "".join(P.pages(bot, "system.title")).replace("\\.", ".")


def test_failed_outcome_audit_does_not_claim_the_save_failed(ready, caplog):
    bot, _, _ = ready
    bot.audit.side_effect = [True, False]
    context = call(ready, "config set", "system.title", '"New"')
    assert bot.cfg.title == "New" and "saved" in context.edit.await_args.kwargs["content"]
    assert "outcome audit failed" in caplog.text


@pytest.mark.parametrize("phase", ["confirm", "audit"])
def test_cancellation_releases_the_lock_and_never_saves(ready, monkeypatch, phase):
    bot, cmds, _ = ready
    before = copy.deepcopy(bot.settings.values)

    async def go():
        entered = asyncio.Event()

        async def wait(*args):
            entered.set()
            await asyncio.Event().wait()

        if phase == "confirm":
            monkeypatch.setattr(C, "confirm", wait)
        else:
            bot.audit = wait
        context = bind(ctx(ROOT), cmds["config set"], "system.title", '"New"')
        task = asyncio.create_task(P.transact(bot, context, P.Change("set", "system.title", '"New"')))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(go())
    assert bot.settings.values == before and not bot.settings.lock.locked()


def test_two_confirmed_changes_cannot_publish_at_the_same_revision(ready, monkeypatch):
    bot, cmds, _ = ready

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
        contexts = [ctx(ROOT), ctx(ROOT)]
        await asyncio.gather(*(cmds["config set"].callback(context, "system.title", json.dumps(title))
                               for context, title in zip(contexts, ("One", "Two"), strict=True)))
        contents = [context.edit.await_args.kwargs["content"] for context in contexts]
        assert contents.count(paging.escape("Display-setting change saved.")) == 1
        assert paging.escape(P.CHANGED) in contents
    asyncio.run(go())
    assert bot.settings.revision == 1


def test_show_reports_each_effective_value_source_and_state_without_an_audit(ready):
    bot, _, _ = ready
    call(ready, "config set", "system.title", '"Override"')
    bot.audit.reset_mock()
    bot.audit_channel = lambda: None
    bot.settings.ignored = 3
    bot.settings.error = configstate.UNCERTAIN
    context = call(ready, "config show")
    text = "".join(item.args[0] for item in context.respond.await_args_list)
    allowed = configstate.keys()
    for name in allowed:
        assert paging.escape(name) in text
    assert paging.escape('system.title (override) = "Override"') in text
    assert paging.escape("tasks.shown (file) = 20") in text
    assert paging.escape(configstate.UNCERTAIN) in text and "Ignored 3" in text
    context.defer.assert_awaited_once_with(ephemeral=True)
    assert all(item.kwargs["ephemeral"] and item.kwargs["allowed_mentions"].to_dict()["parse"] == []
               for item in context.respond.await_args_list)
    bot.audit.assert_not_awaited()
    refused(call(ready, "config show", "perms.admin"),
            "No display setting named perms.admin. Use /config show with no key to list them.")


def test_worst_case_show_and_confirmation_keep_all_values_and_each_message_fits(ready):
    hostile = "@everyone `x` **bold** [link](https://example.invalid)  " + chr(0x10000) * 3000
    context = call(ready, "config set", "system.title", json.dumps(hostile, ensure_ascii=False))
    prompt = C.confirm.await_args.args[1]
    detail = "".join(item.args[0] for item in context.respond.await_args_list) + prompt
    assert paging.escape(P.display(hostile)) in detail.replace("Apply this display-setting change? system.title\n", "")
    assert "@everyone" not in detail and "[link]" not in detail
    assert all(paging.units(item.args[0]) <= 2000 for item in context.respond.await_args_list)
    assert paging.units(prompt) <= 2000
    context = call(ready, "config show", "system.title")
    pages = [item.args[0] for item in context.respond.await_args_list]
    assert len(pages) > 3 and all(paging.units(page) <= 2000 for page in pages)
    payload = "".join(page.removeprefix("Display settings:\n") for page in pages)
    assert payload == paging.escape(f"system.title (override) = {P.display(hostile)}")


def test_show_stops_sending_if_authority_is_revoked_after_deferral(ready):
    bot, _, _ = ready

    async def revoke(*args, **kwargs):
        bot.cfg.perms = {}

    context = ctx(ROOT)
    context.defer = AsyncMock(side_effect=revoke)
    _, cmds, _ = ready
    asyncio.run(cmds["config show"].callback(context))
    context.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)


def test_audits_carry_before_and_after_but_never_untrusted_keys(ready, caplog):
    bot, _, _ = ready
    with caplog.at_level(logging.INFO, logger="shazzzbot.configcmd"):
        call(ready, "config set", "system.title", '"new content @everyone"')
        call(ready, "config set", "untrusted-key\n@everyone", '"untrusted value"')
    assert "config set key=system.title outcome=saved" in caplog.text
    assert "config set key=- outcome=refused" in caplog.text
    audits = "\n".join(item.args[1] for item in bot.audit.await_args_list)
    assert "new content @\u200beveryone" in audits and "@everyone" not in audits
    assert "untrusted" not in caplog.text and "untrusted" not in audits


def test_successful_save_clears_the_obsolete_key_count(ready):
    bot, _, _ = ready
    bot.settings.ignored = 2
    call(ready, "config set", "system.title", '"New"')
    assert bot.settings.ignored == 0


def test_a_specific_command_grant_is_rechecked_and_maintenance_still_blocks_it(ready):
    bot, _, _ = ready
    bot.perm_groups["specific"] = {"tier": None, "users": [OPER], "roles": [],
                                   "grants": [{"command": "config set", "option": "key", "value": "system.title"}]}
    call(ready, "config set", "system.title", '"Allowed"', who=OPER)
    assert bot.cfg.title == "Allowed"
    denied = call(ready, "config set", "system.subtitle", '"Denied"', who=OPER)
    denied.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)
    bot.maintenance = maintenance.Mode("work", None, ROOT)
    denied = call(ready, "config set", "system.title", '"Denied"', who=OPER)
    denied.respond.assert_awaited_once_with(maintenance.LOCKED, ephemeral=True)
    assert bot.cfg.title == "Allowed"


def test_long_confirmation_edits_the_original_prompt_and_leaves_detail_messages_intact(ready, monkeypatch):
    class View:
        ok = True

        def __init__(self, *args):
            pass

        async def wait(self):
            return False

        def settled(self, *args):
            pass

    monkeypatch.setattr(C, "Confirm", View)
    monkeypatch.setattr(C, "confirm", CONFIRM)
    context = call(ready, "config set", "system.title", json.dumps("x" * 5000))
    assert context.respond.await_args_list[0].args[0] == "Review the values below before you confirm."
    assert all("view" not in item.kwargs for item in context.respond.await_args_list)
    shown, saved = context.edit.await_args_list
    assert isinstance(shown.kwargs["view"], View) and "Apply this" in shown.kwargs["content"]
    assert saved.kwargs["view"] is None and "saved" in saved.kwargs["content"]
    assert all(paging.units(item.kwargs["content"]) <= 2000 for item in context.edit.await_args_list)


def test_revocation_while_sending_confirmation_details_stops_before_the_button(ready):
    bot, cmds, _ = ready
    context = ctx(ROOT)

    async def revoke(*args, **kwargs):
        bot.cfg.perms = {}

    context.respond = AsyncMock(side_effect=revoke)
    asyncio.run(cmds["config set"].callback(context, "system.title", json.dumps("x" * 5000)))
    C.confirm.assert_not_awaited()
    bot.audit.assert_not_awaited()
    assert not bot.settings.values


def test_authority_returns_a_validation_error_for_a_malformed_change(ready):
    bot, commands, _ = ready
    context = ctx(ROOT)
    context.command = commands["config set"]
    proposal = P.propose(bot, P.Change("set", "system.title", '"new"'))
    error = P.authority(bot, context, P.Change("set", "system.title", '"unterminated'), proposal)
    assert "Unterminated" in error


def test_revocation_after_the_last_detail_page_never_shows_a_confirm_button(ready):
    bot, commands, _ = ready
    context = ctx(ROOT)

    async def revoke_after_details(text, **kwargs):
        if not text.startswith("Review the values"):
            bot.cfg.perms = {}

    context.respond.side_effect = revoke_after_details
    asyncio.run(commands["config set"].callback(context, "system.title", json.dumps("x" * 2200)))
    C.confirm.assert_not_awaited()
    assert not bot.settings.values


def test_show_stops_between_pages_when_permission_is_lost(ready):
    bot, cmds, _ = ready
    call(ready, "config set", "system.title", json.dumps("x" * 5000))
    context = ctx(ROOT)

    async def revoke(*args, **kwargs):
        bot.cfg.perms = {}

    context.respond = AsyncMock(side_effect=revoke)
    asyncio.run(cmds["config show"].callback(context, "system.title"))
    first, denied = context.respond.await_args_list
    assert first.args[0].startswith("Display settings:\n")
    assert denied.args[0] == "Not allowed."


def test_an_invalid_action_is_refused_and_never_logged_verbatim(ready, caplog):
    bot, cmds, _ = ready
    change = P.Change("private action\n@everyone", "system.title")
    context = bind(ctx(ROOT), cmds["config reset"], "system.title")
    with caplog.at_level(logging.INFO, logger="shazzzbot.configcmd"):
        asyncio.run(P.transact(bot, context, change))
    refused(context, "Unknown display-setting change.")
    assert "config - key=system.title outcome=refused" in caplog.text and "private" not in caplog.text
    assert not bot.settings.values


def test_audit_brief_carries_escaped_values_and_cuts_long_ones():
    assert P.brief(["a_b", "@here"]) == '\\["a\\_b", "@\u200bhere"\\]'
    long = P.brief("x" * 5000)
    assert long.endswith("(cut; /config show has the full value)") and paging.units(long) < 900
