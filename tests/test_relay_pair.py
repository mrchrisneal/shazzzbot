import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from shazzzbot import config, logscrub, previewcfg, previewlog, schemaview
from tools import setup_config as wizard

KEY = "k" * 32
FP = "a" * 64
PAIR = f"https://relay.example:8443,{KEY},{FP}"


@pytest.fixture(autouse=True)
def isolated_relay_environment(monkeypatch):
    for name in list(os.environ):
        if name == "RELAY" or name.startswith(("RELAY_", "SHAZZZBOT_RELAY")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("RELAY", "")


@pytest.mark.parametrize("url", ["https://relay.example:8443", "https://localhost:1", "https://relay.example.:65535",
                                  "https://192.0.2.5:8443", "https://[2001:db8::1]:8443",
                                  "https://[::ffff:192.0.2.5]:8443"])
def test_pair_is_pure_and_preserves_url_only_identity(url, monkeypatch):
    import socket

    monkeypatch.setattr(socket, "getaddrinfo", lambda *args: pytest.fail("parsing must not contact the relay"))
    parsed = config.relay_pair(f"{url},{KEY},{FP.upper()}")
    assert parsed == (url, KEY, FP)


@pytest.mark.parametrize("url", [
    "http://relay.example:8443", "https://relay.example", "https://relay.example:",
    "https://relay.example:0", "https://relay.example:65536", "https://relay.example:999999",
    "https://relay.example:+8443", "https://relay.example:private", "https://:8443",
    "https://relay.example:8443/", "https://relay.example:8443/path", "https://relay.example:8443?",
    "https://relay.example:8443?key=value", "https://relay.example:8443#", "https://relay.example:8443#fragment",
    "https://user:private@relay.example:8443", "https://user@relay.example:8443",
    "https://relay.example;command:8443", "https://relay.example%2c:8443", "https://relay.example$:8443",
    "https://relay_example:8443", "https://-relay.example:8443", "https://relay-.example:8443",
    "https://relay..example:8443", "https://999.0.2.5:8443", "https://[invalid]:8443",
    "https://[::1:8443", "https://" + "a" * 64 + ".example:8443",
    "https://" + ".".join(["a" * 63] * 4) + ":8443",
])
def test_bad_urls_fail_without_showing_the_pairing_value(url):
    with pytest.raises(SystemExit, match="RELAY URL must be HTTPS") as error:
        config.relay_pair(f"{url},{KEY},{FP}")
    assert KEY not in str(error.value) and "private" not in str(error.value)


@pytest.mark.parametrize("value,reason", [
    ("", "three nonempty"), ("https://relay.example:8443", "three nonempty"),
    (f"https://relay.example:8443,,{FP}", "three nonempty"), (PAIR + ",extra", "three nonempty"),
    (PAIR + "\n", "control"), (PAIR.replace(KEY, KEY + "\r\nextra"), "control"),
    (PAIR.replace(KEY, KEY + "\t"), "control"), (PAIR.replace(KEY, KEY + chr(0x85)), "ASCII"),
    (PAIR.replace(KEY, "k" * 31), "key needs"), (PAIR.replace(KEY, KEY + "$(command)"), "key needs"),
    (PAIR.replace(KEY, KEY + "`command`"), "key needs"), (PAIR.replace(KEY, KEY + "#"), "key needs"),
    (PAIR.replace(KEY, KEY + '"'), "key needs"), (PAIR.replace(KEY, KEY + "'"), "key needs"),
    (PAIR.replace(FP, "a" * 63), "64 hex"), (PAIR.replace(FP, "z" * 64), "64 hex"),
    (PAIR.replace(FP, ":".join(["aa"] * 32)), "64 hex"),
])
def test_pair_errors_are_fixed_and_never_echo_credentials(value, reason):
    with pytest.raises(SystemExit, match=reason) as error:
        config.relay_pair(value)
    assert KEY not in str(error.value)


@pytest.mark.parametrize("name", ["RELAY_0", "RELAY_1", "RELAY_01", "RELAY_02", "RELAY_bad", "RELAY_URLX"])
def test_noncanonical_pair_names_fail_even_when_empty(monkeypatch, name):
    monkeypatch.setenv(name, "")
    with pytest.raises(SystemExit, match="Use RELAY or RELAY_N"):
        config._relays()


@pytest.mark.parametrize("field", ["URL", "KEY", "FINGERPRINT"])
@pytest.mark.parametrize("suffix", ["", "_2"])
def test_a_lone_1_0_connection_name_beside_a_new_pair_is_refused_without_echo(monkeypatch, field, suffix):
    monkeypatch.setenv("RELAY", PAIR)
    monkeypatch.setenv("RELAY_" + field + suffix, "private-fixture")
    with pytest.raises(SystemExit, match="go together") as error:
        config._relays()
    assert "private-fixture" not in str(error.value) and KEY not in str(error.value)


@pytest.mark.parametrize("name", ["RELAY_URL_invalid", "RELAY_KEY_x", "RELAY_FINGERPRINT_"])
def test_a_malformed_1_0_connection_name_is_refused_even_when_empty(monkeypatch, name):
    monkeypatch.setenv("RELAY", PAIR)
    monkeypatch.setenv(name, "")
    with pytest.raises(SystemExit, match="Use RELAY or RELAY_N"):
        config._relays()


@pytest.mark.parametrize("name", ["SHAZZZBOT_RELAY_URL", "SHAZZZBOT_RELAY_KEY_2"])
def test_prefixed_connection_names_are_not_relay_settings(monkeypatch, name):
    monkeypatch.setenv("RELAY", PAIR)
    monkeypatch.setenv(name, "private-fixture")
    assert [relay.key for relay in config._relays()] == [KEY]


def test_numeric_order_blank_optional_values_and_server_settings(monkeypatch):
    for suffix in ("_10", "_2", ""):
        url_host = "relay" + suffix.replace("_", "") + ".example"
        monkeypatch.setenv("RELAY" + suffix, PAIR.replace("relay.example", url_host))
    monkeypatch.setenv("RELAY_3", "")
    for name in ("RELAY_ALLOW", "RELAY_BIND", "RELAY_DIR", "RELAY_KEYS", "SHAZZZBOT_RELAY_KEYS"):
        monkeypatch.setenv(name, "unrelated")
    assert [item.url for item in config._relays()] == ["https://relay.example:8443", "https://relay2.example:8443",
                                                      "https://relay10.example:8443"]


@pytest.mark.parametrize("prefix", ["", "RELAY="])
def test_unattended_wizard_accepts_pair_or_assignment_without_echo(monkeypatch, capsys, prefix):
    monkeypatch.setenv("SHAZZZBOT_RELAY", prefix + PAIR)
    lines = ["# RELAY="]
    wizard.relay(wizard.Wizard(False), lines)
    assert lines == ["RELAY=" + PAIR] and os.environ["RELAY"] == PAIR
    assert KEY not in str(capsys.readouterr())


def test_tty_wizard_uses_hidden_input_without_a_secret_default(monkeypatch, capsys):
    monkeypatch.setattr(wizard.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    getpass = Mock(return_value="RELAY=" + PAIR)
    monkeypatch.setattr(wizard.getpass, "getpass", getpass)
    lines = ["# RELAY="]
    wizard.relay(wizard.Wizard(True), lines)
    assert lines == ["RELAY=" + PAIR]
    assert getpass.call_count == 1 and KEY not in getpass.call_args.args[0]
    assert KEY not in str(capsys.readouterr())


def test_unattended_bad_pair_and_old_inputs_never_write_or_echo(monkeypatch, capsys):
    lines = ["# RELAY="]
    monkeypatch.setenv("SHAZZZBOT_RELAY", PAIR.replace("https://", "http://"))
    with pytest.raises(SystemExit, match="SHAZZZBOT_RELAY") as error:
        wizard.relay(wizard.Wizard(False), lines)
    assert KEY not in str(error.value) and KEY not in str(capsys.readouterr())
    assert lines == ["# RELAY="]


@pytest.mark.parametrize("name", ["RELAY", "RELAY_2", "RELAY_10"])
def test_pairing_values_are_secret_in_metadata_preview_and_standalone_logs(monkeypatch, name):
    monkeypatch.setenv(name, PAIR)
    assert "RELAY" in schemaview.sensitive()
    assert PAIR in previewlog.secrets_of(SimpleNamespace(relays=[]))
    for line in (f"{name}={PAIR}", f"{name}: {PAIR}", f'{name}="{PAIR}"', "{'" + name + "': '" + PAIR + "'}"):
        for scrub in (logscrub.credentials, previewlog.Buffer(set()).scrub):
            rendered = scrub(line)
            assert KEY not in rendered and "[redacted]" in rendered
    old = {"children": {name: PAIR}, "visible": "label"}
    shown = previewcfg.mask(old)
    assert KEY not in repr(shown) and previewcfg.unmask(shown, old) == old


def test_the_unattended_pairing_variable_is_also_a_secret(monkeypatch):
    monkeypatch.setenv("SHAZZZBOT_RELAY", PAIR)
    assert PAIR in previewlog.secrets_of(SimpleNamespace(relays=[]))
    for line in (f"SHAZZZBOT_RELAY={PAIR}", f"SHAZZZBOT_RELAY: {PAIR}", f'SHAZZZBOT_RELAY="{PAIR}"'):
        for scrub in (logscrub.credentials, previewlog.Buffer(set()).scrub):
            assert KEY not in scrub(line)

