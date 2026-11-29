import asyncio
import hashlib
import importlib.util
import json
import sqlite3
import sys
from dataclasses import replace
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace

import pytest

from shazzzbot import config, migrate, preview, previewcfg, previewdata, previewvary, schema
from shazzzbot.helper import formats
from tests.setup_shkit import env, seed_app
from tests.test_setup_parking import _containers, _upgrade
from tools import setup_config, setup_schema

__all__ = ["env"]

RELEASED_DATA = Path(__file__).parent / "fixtures/released/v1.0.0/app-data"
FIXTURE_CLOCK = 1700000060.0
RELEASED_READERS = {
    "charts": "f1445b0eb7b055b50a42266f7001716305e7500b1216fe23acb5046f56875ba4",
    "discordlog": "10dd006493f2b14956aeeaa6aeed0977963f737f42914f3ad8941b39be943b72",
    "formats": "7b18cf7e0da090333e6658fab430f150735b2980be4975255271d32c43de0a95",
}


def released_data_reader(name, monkeypatch):
    path = RELEASED_DATA / (name + ".py.txt")
    assert hashlib.sha256(path.read_bytes()).hexdigest() == RELEASED_READERS[name]
    fullname = "shazzzbot._released_" + name
    loader = SourceFileLoader(fullname, str(path))
    spec = importlib.util.spec_from_loader(fullname, loader)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, fullname, module)
    loader.exec_module(module)
    return module


@pytest.mark.transition("rate-budget", 1, 2, "rollback")
@pytest.mark.transition("data-admission", "absent", "data-generation-v1", "rollback")
def test_failed_trial_restores_bytes_readable_by_both_released_data_readers(env, monkeypatch):
    from shazzzbot import charts

    root, original = seed_app(env, monkeypatch, ref="v1.0.0")
    app = Path(env["SHAZZZBOT_APP_DIR"])
    legacy = app / "data"
    saved = {"state.json": "state.json", "history.db": "history-sqlite.bin", "history.db-wal": "history-wal.bin"}
    expected = {target: (RELEASED_DATA / source).read_bytes() for target, source in saved.items()}
    for name, raw in expected.items():
        (legacy / name).write_bytes(raw)
    cwd = Path(__file__).resolve().parents[1]
    evidence = root / "candidate-evidence"
    evidence.mkdir()
    script = root / "write_candidate.py"
    script.write_text(f"""
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, {str(cwd)!r})
from shazzzbot import charts, discordlog

source = Path(sys.argv[1])
assert source.parent.name.startswith("data.")
target = Path({str(evidence)!r})
clock = {FIXTURE_CLOCK!r}
discordlog.time = SimpleNamespace(time=lambda: clock)
charts.time = SimpleNamespace(time=lambda: clock)
state = json.loads((source / "state.json").read_bytes())
budget = discordlog.Budget()
budget.restore(state["rate_budget"])
state["rate_budget"] = budget.dump()
(source / "state.json").write_text(json.dumps(state))
history = charts.History(str(source / "history.db"), 600)
point = SimpleNamespace(cpu_pct=5, ram_pct=7, disk_io_unmeasured=True, disk_read_mbs=None,
                        disk_write_mbs=None, net_rx_mbps=9, net_tx_mbps=10, cpu_cores=())
history.store(history.add(point, clock + 1))
history.close()
for name in ("state.json", "history.db"):
    shutil.copyfile(source / name, target / name)
raise SystemExit(1)
""")
    env["STUB_DATA_TRIAL_SCRIPT"] = str(script)
    failure = _upgrade(env)
    assert failure.returncode != 0 and "recovery health verified" in failure.stderr, failure.stderr
    assert _containers(root) == original
    assert json.loads((app / ".setup-state").read_bytes())["ref"] == "v1.0.0"
    assert not (app / ".setup-data").exists() and not list(app.glob("data.*"))
    assert {name: (legacy / name).read_bytes() for name in saved} == expected

    old_formats = released_data_reader("formats", monkeypatch)
    old_budget = released_data_reader("discordlog", monkeypatch)
    old_charts = released_data_reader("charts", monkeypatch)
    old_budget.formats = old_charts.formats = old_formats
    old_budget.time = old_charts.time = SimpleNamespace(time=lambda: FIXTURE_CLOCK)
    old_charts.FONT_DIR = charts.FONT_DIR
    upgraded = json.loads((evidence / "state.json").read_bytes())["rate_budget"]
    assert upgraded["format"] == 2
    with pytest.raises(old_formats.FormatError, match="newer Shazzzbot"):
        old_budget.Budget().restore(upgraded)
    upgraded_history = old_charts.History(str(evidence / "history.db"), 600)
    try:
        assert upgraded_history.samples[-1][0] == FIXTURE_CLOCK + 1
        with pytest.raises(ValueError, match="NaN"):
            old_charts.section(list(upgraded_history.samples), 600, FIXTURE_CLOCK + 1)
    finally:
        upgraded_history.close()

    restored = old_budget.Budget()
    restored.restore(json.loads((legacy / "state.json").read_bytes())["rate_budget"])
    assert restored.global_until == FIXTURE_CLOCK + 5
    assert restored.buckets["fixture-bucket"].reset == FIXTURE_CLOCK + 10
    assert len(restored.evidence) == 1 and next(iter(restored.evidence.values())).target == 1.0
    readonly = root / "restored-reader"
    readonly.mkdir()
    for name in ("history.db", "history.db-wal"):
        (readonly / name).write_bytes((legacy / name).read_bytes())
    with sqlite3.connect((readonly / "history.db").as_uri() + "?immutable=1", uri=True) as base:
        assert base.execute("SELECT t FROM samples").fetchall() == [(FIXTURE_CLOCK - 60,)]
    history = old_charts.History(str(readonly / "history.db"), 600)
    try:
        assert [row[3] for row in history.samples] == [12, 24]
        assert old_charts.section(list(history.samples), 600, FIXTURE_CLOCK).key == "history"
        chart = old_charts.render(list(history.samples), 600, FIXTURE_CLOCK)
        assert chart.startswith(b"\x89PNG\r\n\x1a\n")
    finally:
        history.close()


@pytest.mark.parametrize("header", ["", "config_format = true\n", 'config_format = "1"\n',
                                   "config_format = 0\n", "config_format = -1\n", "config_format = 3\n"])
def test_runtime_and_schema_refuse_unknown_config_formats_without_rewriting(tmp_path, monkeypatch, header):
    original = (header + "guild_id = 1\noutputs = [{channel = 2}]\n").encode()
    path = tmp_path / "config.toml"
    path.write_bytes(original)
    path.chmod(0o600)
    monkeypatch.setenv("DISCORD_TOKEN", "test-placeholder")
    with pytest.raises(formats.FormatError):
        config.load(str(path))
    with pytest.raises(formats.FormatError):
        setup_schema.audit(original)
    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]


def test_current_config_format_is_required_and_the_schema_is_its_only_default(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(previewcfg.BASE)
    monkeypatch.setenv("DISCORD_TOKEN", "test-placeholder")
    cfg = config.load(str(path))
    assert cfg.config_format == schema.default("config", "config_format") == 2
    assert schema.SCHEMAS["config"]["config_format"].required
    assert not schema.SCHEMAS["config"]["config_format"].editable


@pytest.mark.parametrize("raw", [{"user": "operator", "hash": "private-placeholder"},
                                  {"format": 2, "user": "operator", "hash": "private-placeholder"},
                                  {"format": True, "user": "operator", "hash": "private-placeholder"}])
def test_unsupported_login_header_never_rotates_credentials(tmp_path, raw):
    path = tmp_path / "preview-login.json"
    original = json.dumps(raw).encode()
    path.write_bytes(original)
    cfg = SimpleNamespace(preview=None, state_file=str(tmp_path / "state.json"))
    with pytest.raises(formats.FormatError):
        preview.login(cfg)
    assert path.read_bytes() == original and list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("raw", [
    {}, {"format": 0}, {"format": True}, {"format": 1}, {"format": 2}, {"format": 3}, {"format": 4},
    {"format": 6}, {"format": 7},
])
@pytest.mark.transition("preview-capture", 1, 8, "refusal")
def test_preview_snapshot_entrypoints_refuse_unsupported_headers_before_using_values(tmp_path, raw):
    diagnostics, cfg = previewcfg.check("", previewcfg.BASE)
    assert not diagnostics and cfg is not None
    with pytest.raises(formats.FormatError):
        previewdata.load(raw, cfg, str(tmp_path))
    text = json.dumps(raw)
    for step in (0, 1):
        with pytest.raises(formats.FormatError):
            previewvary.vary(text, step)
    with pytest.raises(formats.FormatError):
        asyncio.run(previewdata.render(text, ""))
    assert not list(tmp_path.iterdir())


def test_editor_exposes_an_invalid_base_format_as_a_diagnostic():
    base = previewcfg.BASE.replace("config_format = 2", "config_format = 3")
    diagnostics, cfg = previewcfg.check('[system]\ntitle = "unchanged"\n', base)
    assert cfg is None and "newer Shazzzbot" in diagnostics[0]["message"]


def test_config_audit_and_dry_migration_do_not_stamp_unversioned_input(tmp_path):
    path = tmp_path / "config.toml"
    original = b"guild_id=1\noutputs=[{channel=2}]\n"
    path.write_bytes(original)
    path.chmod(0o600)
    for action in ("--audit-config", "--migrate-config"):
        assert setup_config.schema_command([action, str(path), "--dry-run"]) == 1
    assert path.read_bytes() == original and list(tmp_path.iterdir()) == [path]


V1_CONFIG = (b'config_format = 1\r\n# Keep this comment.\r\nguild_id=1\r\noutputs=[{channel=2}]\r\n'
             b'[[forges]]\r\ntype = "forgejo"\r\nurl = "https://forge.example.com"\r\nrepos = ["o/r"]\r\n'
             b'token_env = "FORGEJO_TOKEN"\r\nshow = ["ci", "runners", "vitals"]\r\n'
             b'[node_updates.bot]\r\nhostname = "server.example.com"\r\nrun_on = "admin.example.com"\r\n'
             b'command = ' + json.dumps(migrate.V1_UPDATE_COMMAND).encode() + b'\r\n')


def test_every_released_config_format_has_a_step_to_the_current_one():
    assert set(migrate.CONFIG_STEPS) == set(range(1, schema.default("config", "config_format")))


@pytest.mark.transition("config", 1, 2, "forward")
def test_a_1_0_config_loads_in_memory_and_stays_byte_identical(tmp_path, monkeypatch, caplog):
    path = tmp_path / "config.toml"
    path.write_bytes(V1_CONFIG)
    monkeypatch.setenv("DISCORD_TOKEN", "test-placeholder")
    monkeypatch.setenv("FORGEJO_TOKEN", "test-placeholder")
    cfg = config.load(str(path))
    assert cfg.config_format == 2 and list(cfg.forges[0].show) == ["ci", "vitals"]
    update = cfg.node_updates["bot"]
    assert update["run_on"] == "admin.example.com" and update["command"] == schema.update_command()
    assert '"runners" is now "vitals"' in caplog.text and "uses shazzzbot.sh to verify and install" in caplog.text
    assert path.read_bytes() == V1_CONFIG and list(tmp_path.iterdir()) == [path]


V1_HTTP_BASE = b"config_format = 1\r\n# Keep this comment.\r\nguild_id = 1\r\noutputs = [{channel = 2}]\r\n"
V1_HTTP_ENV = b'DISCORD_TOKEN="test-placeholder"\nJELLYFIN_KEY="jellyfin-fixture"\nFORGEJO_TOKEN="forge-fixture"\n'


@pytest.mark.parametrize(("body", "message"), [
    (b'[jellyfin]\r\nurl = "http://media.example.com"\r\n',
     ("jellyfin.url uses HTTP. Set it to an HTTPS URL, or set allow_http = true under [jellyfin] "
      "to send the key over HTTP.")),
    ((b'[[forges]]\r\ntype = "forgejo"\r\nurl = "http://forge.example.com"\r\n'
      b'token_env = "FORGEJO_TOKEN"\r\nrepos = ["owner/repository"]\r\n'),
     ("forges entry 1: url uses HTTP. Set it to an HTTPS URL, or set allow_http = true in this "
      "[[forges]] entry to send the token over HTTP.")),
])
@pytest.mark.transition("config", 1, 2, "refusal")
def test_old_http_config_needs_current_consent_in_runtime_and_setup(tmp_path, caplog, body, message):
    path, env = tmp_path / "config.toml", tmp_path / ".env"
    env.write_bytes(V1_HTTP_ENV)
    for suffix, refusal in ((body, message), (body.replace(b"http://", b"https://"), ""),
                            (body + b"allow_http = true\r\n", "")):
        original = V1_HTTP_BASE + suffix
        path.write_bytes(original)

        def check_runtime():
            with setup_config.candidate_environment(setup_config.dotenv(env.read_text())):
                return config.load(str(path))

        for read in (check_runtime, lambda: setup_config.validate_config_bytes(path.read_bytes(), env.read_bytes())):
            if refusal:
                with pytest.raises(SystemExit) as error:
                    read()
                assert str(error.value).splitlines()[-1].strip() == refusal
                assert "fixture" not in str(error.value) and "example.com" not in str(error.value)
            else:
                cfg = read()
                allowed = cfg.forges[0].allow_http if cfg.forges else cfg.jellyfin_allow_http
                assert allowed is (b"allow_http" in suffix)
        assert path.read_bytes() == original and env.read_bytes() == V1_HTTP_ENV
    assert "fixture" not in caplog.text and "example.com" not in caplog.text


def test_a_custom_1_0_update_command_is_kept():
    raw, notes = migrate.config({"config_format": 1, "node_updates": {"bot": {"command": "my-upgrade"}}})
    assert raw["node_updates"]["bot"]["command"] == "my-upgrade" and not notes


def test_setup_audit_reads_a_1_0_config_and_only_appends_the_catalogue():
    report = setup_schema.audit(V1_CONFIG)
    assert not report.errors and report.candidate.startswith(V1_CONFIG)
    assert report.summary().splitlines()[0].startswith('~ forges[0].show: "runners" is now "vitals"')
    assert setup_schema.audit(report.candidate).candidate == report.candidate


def test_a_newer_config_format_without_a_step_is_refused(tmp_path, monkeypatch):
    spec = schema.SCHEMAS["config"]["config_format"]
    monkeypatch.setitem(schema.SCHEMAS["config"], "config_format", replace(spec, default=3, minimum=3, maximum=3))
    path = tmp_path / "config.toml"
    path.write_text(previewcfg.BASE)
    monkeypatch.setenv("DISCORD_TOKEN", "test-placeholder")
    with pytest.raises(formats.FormatError, match="no upgrade step"):
        config.load(str(path))


def test_a_full_config_with_unkeyed_and_keyed_service_checks_loads(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(previewcfg.BASE + """
[[services.checks]]
name = "Plain"
url = "http://127.0.0.1/health"

[[services.checks]]
name = "Keyed"
vpn_url = "http://127.0.0.1:8781/status"
token_env = "CHECK_PZOPS_KEY"
allow_http = true
""")
    path.chmod(0o600)
    monkeypatch.setenv("DISCORD_TOKEN", "test-placeholder")
    cfg = config.load(str(path))
    assert [(s.name, s.token_env) for s in cfg.services] == [("Plain", ""), ("Keyed", "CHECK_PZOPS_KEY")]
