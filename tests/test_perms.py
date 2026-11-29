import copy
import json
import os
import stat
from types import SimpleNamespace

import discord
import pytest

from shazzzbot import commands as C
from shazzzbot import perms, stateio

GUILD = 101
FILE = {"operate": {"roles": [5]}, "admin": {"users": [9]}}
FLOORS = {"about": None, "status": "view", "docker restart": "operate", "vm start": "admin",
          "perms show": "admin", "perms grant": "admin", "net port": "operate", "parity start": "admin"}
OPTIONS = {key: {} for key in FLOORS} | {"docker restart": {"container": 3}, "vm start": {"name": 3},
          "net port": {"host": 3, "port": 4}, "parity start": {"correct": 5}}


def group(tier=None, users=(7,), roles=(), grants=()):
    return {"tier": tier, "users": list(users), "roles": list(roles), "grants": copy.deepcopy(list(grants))}


def granted(groups, key="docker restart", args=None, user=7, roles=()):
    return perms.allowed(FILE, groups, FLOORS, key, args or {}, user, set(roles), OPTIONS)


def write(path, data):
    path.write_text(json.dumps(data))
    path.chmod(0o600)


def stored(groups):
    return {"format": 1, "groups": groups}


def fake_os(monkeypatch, **overrides):
    monkeypatch.setattr(stateio, "os", SimpleNamespace(**{**vars(os), **overrides}))


def test_tiers():
    assert perms.tier_allowed(FILE, {}, "view", 1, {5}) and perms.tier_allowed(FILE, {}, "operate", 1, {5})
    assert not perms.tier_allowed(FILE, {}, "admin", 1, {5}) and perms.tier_allowed(FILE, {}, "admin", 9, set())
    assert not perms.tier_allowed({}, {}, "view", 1, set())
    assert not perms.tier_allowed(FILE, {}, "invalid", 9, set())


@pytest.mark.parametrize("tier", perms.TIERS)
def test_group_tiers_include_lower_levels_without_becoming_root(tier):
    groups = {"team": group(tier, roles=(8,))}
    for wanted in perms.TIERS:
        expected = perms.TIERS.index(tier) >= perms.TIERS.index(wanted)
        assert perms.tier_allowed({}, groups, wanted, 7, set()) == expected
    assert perms.tier_allowed({}, groups, tier, 1, {8})
    assert not perms.tier_allowed({}, groups, tier, 1, set())
    assert not perms.root({}, 7, {8})
    assert perms.root(FILE, 9, set()) and perms.root({"admin": {"roles": [8]}}, 1, {8})


def test_every_known_command_denies_strangers_except_the_open_command():
    for key, tier in FLOORS.items():
        assert granted({}, key, user=1) == (tier is None)
        assert granted({"empty": group(users=())}, key, user=1) == (tier is None)
        assert granted(None, key, user=1) == (tier is None)
    assert not granted({}, "unknown", user=9)
    assert not perms.allowed(FILE, {}, {"bad": "invalid"}, "bad", {}, 9, set(), {})
    assert granted(None, "vm start", user=9)


def test_exact_rows_never_grant_another_command_a_tier_or_root():
    groups = {"team": group(grants=({"command": "vm start", "option": "name", "value": "Guest"},))}
    assert granted(groups, "vm start", {"name": "Guest"})
    assert not granted(groups, "vm start", {"name": "guest"})
    assert not granted(groups, "vm start") and not granted(groups, "status")
    assert not granted(groups, "vm start", {"name": "Guest"}, user=6)
    assert not perms.tier_allowed(FILE, groups, "admin", 7, set()) and not perms.root(FILE, 7, set())
    assert perms.admin_level(groups["team"], FLOORS)
    assert granted({"all": group(grants=({"command": "docker restart"},))}, args={"container": "anything"})
    assert not granted({"stale": group(grants=({"command": "vm start", "option": "old", "value": "Guest"},))},
                       "vm start", {"old": "Guest"})
    for key in ("perms show", "perms grant"):
        assert not granted({"bad": group(grants=({"command": key},))}, key)


@pytest.mark.parametrize("key,name,value", [("net port", "port", "443"), ("parity start", "correct", "true")])
def test_primitive_option_rows_match_only_the_canonical_invocation_value(key, name, value):
    groups = {"team": group(grants=({"command": key, "option": name, "value": value},))}
    assert granted(groups, key, {name: value})
    assert not granted(groups, key, {name: "other"})
    assert not granted(groups, key, {})


@pytest.mark.parametrize("row,admin", [({}, False), ({"tier": "admin"}, True),
    ({"grants": [{"command": "vm start"}]}, True), ({"grants": [{"command": "gone"}]}, True),
    ({"grants": [{"command": "docker restart"}, {"command": "about"}]}, False)])
def test_admin_level_includes_stale_keys(row, admin):
    assert perms.admin_level(row, FLOORS) is admin


@pytest.mark.parametrize("row,valid", [
    ({"command": "docker restart"}, True),
    ({"command": "docker restart", "option": "container", "value": ""}, True),
    ({"command": "net port", "option": "port", "value": "443"}, True),
    ({"command": "net port", "option": "port", "value": "0"}, True),
    ({"command": "net port", "option": "port", "value": "-1"}, True),
    ({"command": "parity start", "option": "correct", "value": "false"}, True),
    ({"command": "gone"}, False), ({"command": []}, False), ({}, False),
    ({"command": "about"}, False), ({"command": "perms grant"}, False),
    ({"command": "docker restart", "option": "container"}, False),
    ({"command": "docker restart", "value": "web"}, False),
    ({"command": "docker restart", "extra": 1}, False),
    ({"command": "docker restart", "option": "old", "value": "web"}, False),
    ({"command": "docker restart", "option": [], "value": "web"}, False),
    ({"command": "docker restart", "option": "container", "value": 1}, False),
    ({"command": "docker restart", "option": "container", "value": "x" * 129}, False),
    ({"command": "net port", "option": "port", "value": "01"}, False),
    ({"command": "parity start", "option": "correct", "value": "True"}, False),
])
def test_grant_rows_are_checked_against_live_options(row, valid):
    assert (perms.check_row(FLOORS, OPTIONS, row) == "") is valid


def test_unhandled_option_types_cannot_be_granted():
    assert perms.check_row({"x": "view"}, {"x": {"who": 6}}, {"command": "x", "option": "who", "value": "1"})


def payload(name, *rows):
    return {"name": name, "options": list(rows)}


def option(name, kind, value):
    return {"name": name, "type": kind, "value": value}


def test_invocation_reads_full_and_sdk_leaf_payloads_with_exact_primitive_values():
    leaf = payload("port", option("host", 3, "Host"), option("port", 4, 443))
    full = payload("net", {**leaf, "type": 1})
    assert perms.invocation(leaf, "net port", OPTIONS) == {"host": "Host", "port": "443"}
    assert perms.invocation(full, "net port", OPTIONS) == {"host": "Host", "port": "443"}
    leaf = payload("start", option("correct", 5, False))
    assert perms.invocation(leaf, "parity start", OPTIONS) == {"correct": "false"}
    assert perms.invocation(payload("start", option("correct", 5, True)), "parity start", OPTIONS) == {
        "correct": "true"}
    opts = {"net hosts add": {"host": 3}}
    leaf = payload("add", option("host", 3, "Host"))
    nested = payload("net", {**payload("hosts", {**leaf, "type": 1}), "type": 2})
    assert perms.invocation(nested, "net hosts add", opts) == {"host": "Host"}
    assert perms.invocation(leaf, "net hosts add", opts) == {"host": "Host"}
    assert perms.invocation(payload("status"), "status", OPTIONS) == {}


@pytest.mark.parametrize("data", [None, [], {}, payload("other"), {"name": "port", "options": {}},
    payload("net"), payload("net", {"type": 1, "name": "port"}, {"type": 1, "name": "port"}),
    payload("net", 1), payload("net", {"type": True, "name": "port"}),
    payload("net", {"type": 2, "name": "port"}), payload("port", 1), payload("port", {"name": 1}),
    payload("port", option("old", 3, "x")), payload("port", option("port", 4, 1), option("port", 4, 2)),
    payload("port", option("port", True, 1)), payload("port", option("port", 3, "1")),
    payload("port", option("port", 4, True)), payload("port", option("host", 3, 1)),
])
def test_malformed_invocations_return_no_arguments(data):
    assert perms.invocation(data, "net port", OPTIONS) == {}
    assert perms.invocation(data, "missing", OPTIONS) == {}


def test_boolean_options_do_not_accept_integers():
    assert perms.invocation(payload("start", option("correct", 5, 1)), "parity start", OPTIONS) == {}


@pytest.mark.transition("permission-groups", "absent", 1, "forward")
def test_storage_round_trip_and_private_mode(tmp_path):
    path = tmp_path / "perms.json"
    groups = {"team": group(grants=({"command": "docker restart", "option": "container", "value": "Web"},))}
    assert perms.load(str(path), GUILD) == {}
    perms.save(str(path), groups, GUILD)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert perms.load(str(path), GUILD) == groups
    assert json.loads(path.read_text()) == stored(groups)
    assert not list(tmp_path.glob(".perms-*"))
    groups["team"]["users"].append(8)
    assert perms.load(str(path), GUILD)["team"]["users"] == [7]


@pytest.mark.parametrize("data", [[], {}, {"format": 0, "groups": {}},
    pytest.param({"format": 2, "groups": {}},
                 marks=pytest.mark.transition("permission-groups", "absent", 1, "refusal")),
    {"format": True, "groups": {}}, {"format": 1, "groups": {}, "extra": 1}, stored([]),
    stored({"bad name": group()}), stored({"Team": group()}), stored({"a" * 33: group()}),
    stored({"team": {}}), stored({"team": {**group(), "extra": 1}}), stored({"team": group("owner")}),
    stored({"team": group(users=(True,))}), stored({"team": group(users=(0,))}),
    stored({"team": group(users=(7, 7))}), stored({"team": group(roles=(GUILD,))}),
    stored({"team": group(roles=(8, 8))}), stored({"team": group(users=range(26))}),
    stored({"team": group(roles=range(200, 226))}), stored({str(i): group() for i in range(21)}),
    stored({"team": group(grants=({"command": "status"},) * 2)}),
    stored({"team": group(grants=({"command": "status", "value": "x"},))}),
    stored({"team": group(grants=({"command": "status", "option": "name"},))}),
    stored({"team": group(grants=({"command": "status", "option": "name", "value": "x" * 129},))}),
    stored({"team": group(grants=({"command": "status", "unexpected": 1},))}),
    stored({"team": group(grants=({"command": str(i)} for i in range(51)))}),
])
def test_invalid_group_state_fails_closed_without_rewriting(tmp_path, caplog, data):
    path = tmp_path / "private-perms.json"
    write(path, data)
    before = path.read_bytes()
    assert perms.load(str(path), GUILD) is None
    assert path.read_bytes() == before
    assert "private" not in caplog.text and "permission group state unreadable" in caplog.text


@pytest.mark.parametrize("body", [b"not JSON private", b"\xff", b'{"format":1,"groups":{},"groups":{}}',
                                   b'{"format":1,"groups":{"team":{"tier":null,"tier":"admin"}}}'])
def test_bad_json_and_duplicate_keys_fail_closed(tmp_path, body):
    path = tmp_path / "perms.json"
    path.write_bytes(body)
    path.chmod(0o600)
    assert perms.load(str(path), GUILD) is None


@pytest.mark.parametrize("kind", ["directory", "symlink", "fifo"])
def test_nonregular_state_is_refused_without_blocking(tmp_path, monkeypatch, kind):
    path = tmp_path / "perms.json"
    if kind == "directory":
        path.mkdir()
    elif kind == "symlink":
        target = tmp_path / "target"
        write(target, stored({}))
        path.symlink_to(target)
    else:
        os.mkfifo(path, 0o600)
    original = os.open

    def checked(name, flags, **kwargs):
        if "dir_fd" in kwargs:
            assert flags & os.O_NOFOLLOW and flags & os.O_NONBLOCK
        return original(name, flags, **kwargs)

    fake_os(monkeypatch, open=checked)
    assert perms.load(str(path), GUILD) is None


def test_unreadable_parent_and_state_are_not_treated_as_missing(tmp_path, monkeypatch, caplog):
    assert perms.load(str(tmp_path / "missing" / "perms.json"), GUILD) is None
    (tmp_path / "link").symlink_to(tmp_path, target_is_directory=True)
    assert perms.load(str(tmp_path / "link" / "perms.json"), GUILD) is None
    path = tmp_path / "perms.json"
    write(path, stored({}))

    def fail(*args, **kwargs):
        raise PermissionError("private contents")

    fake_os(monkeypatch, open=fail)
    assert perms.load(str(path), GUILD) is None and "private" not in caplog.text


def test_file_mode_owner_and_size_are_checked(tmp_path, monkeypatch):
    path = tmp_path / "perms.json"
    write(path, stored({}))
    path.chmod(0o644)
    assert perms.load(str(path), GUILD) is None
    path.chmod(0o600)
    fake_os(monkeypatch, getuid=lambda: os.getuid() + 1)
    assert perms.load(str(path), GUILD) is None
    monkeypatch.setattr(stateio, "os", os)
    monkeypatch.setattr(perms, "MAX_BYTES", 4)
    assert perms.load(str(path), GUILD) is None


def test_growing_files_are_capped_during_read(tmp_path, monkeypatch):
    path = tmp_path / "perms.json"
    write(path, stored({}))
    monkeypatch.setattr(perms, "MAX_BYTES", 4)
    fake_os(monkeypatch, fstat=lambda fd: SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=os.getuid(), st_size=0))
    assert perms.load(str(path), GUILD) is None


def test_worst_allowed_group_store_fits_the_byte_cap(tmp_path):
    rows = [{"command": "c" * 32 + " " + "d" * 32 + " " + "e" * 32,
             "option": "v" * 32, "value": chr(0x10000) * 126 + f"{i:02}"} for i in range(50)]
    groups = {f"g{i}": group("admin", users=range(10**19, 10**19 + 25), roles=range(200, 225), grants=rows)
              for i in range(20)}
    path = tmp_path / "perms.json"
    perms.save(str(path), groups, GUILD)
    assert path.stat().st_size < perms.MAX_BYTES
    assert perms.load(str(path), GUILD) == groups


@pytest.mark.parametrize("operation", ["open", "fdopen", "fsync", "replace"])
def test_failed_save_preserves_old_state_and_cleans_its_temporary_file(tmp_path, monkeypatch, operation):
    path = tmp_path / "perms.json"
    perms.save(str(path), {"old": group()}, GUILD)
    before = path.read_bytes()
    original = getattr(os, operation)

    def fail(*args, **kwargs):
        if operation != "open" or kwargs.get("dir_fd") is not None:
            raise OSError("private failure")
        return original(*args, **kwargs)

    fake_os(monkeypatch, **{operation: fail})
    with pytest.raises(OSError):
        perms.save(str(path), {"new": group()}, GUILD)
    assert path.read_bytes() == before and not list(tmp_path.glob(".perms-*"))


def test_post_replace_failure_is_explicitly_uncertain(tmp_path, monkeypatch):
    path = tmp_path / "perms.json"
    perms.save(str(path), {"old": group()}, GUILD)
    original = os.fsync
    calls = []

    def fail_directory(fd):
        calls.append(fd)
        if len(calls) == 2:
            raise OSError("private failure")
        return original(fd)

    fake_os(monkeypatch, fsync=fail_directory)
    with pytest.raises(perms.UncertainSave, match="durability unknown"):
        perms.save(str(path), {"new": group()}, GUILD)
    assert perms.load(str(path), GUILD) == {"new": group()}
    assert not list(tmp_path.glob(".perms-*"))


def test_invalid_save_never_changes_a_file(tmp_path):
    path = tmp_path / "perms.json"
    perms.save(str(path), {}, GUILD)
    with pytest.raises(ValueError):
        perms.save(str(path), {"bad name": group()}, GUILD)
    assert perms.load(str(path), GUILD) == {}


def test_group_names_must_be_text_before_json_encoding(tmp_path):
    path = tmp_path / "perms.json"
    with pytest.raises(ValueError, match="invalid group name"):
        perms.save(str(path), {1: group()}, GUILD)
    assert not path.exists()


def test_oversized_save_never_replaces_state(tmp_path, monkeypatch):
    path = tmp_path / "perms.json"
    perms.save(str(path), {}, GUILD)
    before = path.read_bytes()
    monkeypatch.setattr(perms, "MAX_BYTES", 1)
    with pytest.raises(ValueError, match="oversized"):
        perms.save(str(path), {}, GUILD)
    assert path.read_bytes() == before


def test_read_stream_failure_closes_both_descriptors(tmp_path, monkeypatch):
    path = tmp_path / "perms.json"
    write(path, stored({}))
    closed = []

    def close(fd):
        closed.append(fd)
        os.close(fd)

    def fail(*args):
        raise OSError("private")

    fake_os(monkeypatch, fdopen=fail, close=close)
    assert perms.load(str(path), GUILD) is None
    assert len(set(closed)) == 2


@pytest.mark.parametrize("after_replace", [False, True])
def test_save_directory_close_failure_matches_the_commit_point(tmp_path, monkeypatch, after_replace):
    path = tmp_path / "perms.json"
    perms.save(str(path), {}, GUILD)

    def close(fd):
        os.close(fd)
        raise OSError("private close failure")

    def fail(*args, **kwargs):
        raise OSError("private replace failure")

    overrides = {} if after_replace else {"replace": fail}
    fake_os(monkeypatch, close=close, **overrides)
    with pytest.raises(perms.UncertainSave if after_replace else OSError):
        perms.save(str(path), {"new": group()}, GUILD)
    monkeypatch.setattr(stateio, "os", os)
    assert perms.load(str(path), GUILD) == ({"new": group()} if after_replace else {})
    assert not list(tmp_path.glob(".perms-*"))


def test_failed_temporary_cleanup_still_closes_the_directory(tmp_path, monkeypatch):
    path = tmp_path / "perms.json"
    perms.save(str(path), {}, GUILD)
    closed = []

    def close(fd):
        closed.append(fd)
        os.close(fd)

    def fail(*args, **kwargs):
        raise OSError("private cleanup failure")

    fake_os(monkeypatch, replace=fail, unlink=fail, close=close)
    with pytest.raises(OSError):
        perms.save(str(path), {"new": group()}, GUILD)
    assert len(closed) == 1
    assert json.loads(path.read_text()) == stored({})


def test_registry_walks_pending_subgroups_before_login_and_keeps_callback_metadata():
    bot = discord.Bot()
    parent = bot.create_group("net", "test")
    subgroup = parent.create_subgroup("hosts", "test")

    @subgroup.command()
    @discord.option("name", str)
    @C.floor("admin")
    async def add(ctx, name: str):
        pass

    @bot.slash_command()
    @C.floor(None)
    async def about(ctx):
        pass

    assert list(bot.walk_application_commands()) == []
    floors, options = C.registry(bot)
    assert floors == {"net hosts add": "admin", "about": None}
    assert options == {"net hosts add": {"name": 3}, "about": {}}
    assert add.callback.__dict__["floor"] == "admin"


def test_registry_ignores_groups_and_non_slash_commands():
    bot = discord.Bot()
    bot.create_group("empty", "test")

    @bot.user_command()
    async def inspect(ctx, user):
        pass

    @bot.slash_command()
    @C.floor(None)
    async def about(ctx):
        pass

    assert C.registry(bot) == ({"about": None}, {"about": {}})


def test_registry_refuses_missing_invalid_duplicate_and_empty_metadata():
    bot = discord.Bot()
    with pytest.raises(SystemExit, match="empty"):
        C.registry(bot)

    @bot.slash_command()
    async def missing(ctx):
        pass

    with pytest.raises(SystemExit, match="missing"):
        C.registry(bot)
    missing.callback.__dict__["floor"] = "owner"
    with pytest.raises(SystemExit, match="valid permission floor"):
        C.registry(bot)
    missing.callback.__dict__["floor"] = "view"
    fake = SimpleNamespace(pending_application_commands=[missing, missing])
    with pytest.raises(SystemExit, match="duplicate"):
        C.registry(fake)
    with pytest.raises(SystemExit, match="invalid permission floor"):
        C.floor("owner")


@pytest.mark.parametrize("invalid", [None, "same"])
def test_registry_refuses_missing_and_duplicate_option_names(invalid):
    bot = discord.Bot()

    @bot.slash_command()
    @C.floor("view")
    async def test(ctx, first: str, second: str):
        pass

    test.options[0].name = "same"
    test.options[1].name = invalid
    with pytest.raises(SystemExit, match="invalid permission options"):
        C.registry(bot)


def test_all_registered_runtime_commands_have_current_tiers_and_groups_reload(tmp_path):
    from tests.botkit import cmd_bot, make_bot

    b, commands = cmd_bot(tmp_path)
    assert set(b.floors) == set(commands) and len(b.floors) == 51
    assert b.floors["about"] is None
    view = {"status", "ratelimits", "chartgen", "ping", "botstats", "schedule", "services"}
    admin = {"update", "maintenance on", "maintenance off", "net add", "net remove", "doctor"}
    assert all(b.floors[k] == (None if k == "about" else "view" if k in view else "admin"
               if k in admin or k.startswith(("vm ", "parity ", "perms ", "config ")) else "operate") for k in commands)
    groups = {"team": group("view")}
    perms.save(b.perms_path, groups, b.cfg.guild_id)
    other = make_bot(tmp_path)
    assert other.perm_groups == groups
    assert set(other.permission_options) == set(other.floors) == set()
