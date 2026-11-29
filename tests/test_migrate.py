import os

import pytest

from shazzzbot import config, migrate

KEY = "k" * 32
FP = "ab" * 32
COLONS = ":".join(["AB"] * 32)
V1_CONFIG = "config_format = 1\nguild_id = 1\noutputs = [{channel = 2}]\n"
V1_RELAY = {"RELAY_URL": "https://r.example.com", "RELAY_KEY": KEY, "RELAY_FINGERPRINT": FP}
URL_FIX = ("RELAY_URL must use an HTTPS host and valid port with no path, query, fragment or credentials. "
           "Expose the relay at an HTTPS origin, then update the pairing and its node_updates key if configured.")
KEY_FIX = ("RELAY_KEY needs at least 32 letters, digits, underscores or hyphens. "
           "Configure a replacement key on the relay first, then update the bot pairing.")


def relays(monkeypatch, env):
    for name in [name for name in os.environ if name.startswith("RELAY")]:
        monkeypatch.delenv(name)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("DISCORD_TOKEN", "test-placeholder")
    return [(r.url, r.key, r.fingerprint) for r in config.loads(V1_CONFIG).relays]


def test_a_1_0_relay_trio_reads_as_the_new_pairing(monkeypatch, caplog):
    old = relays(monkeypatch, {"RELAY_URL": " https://relay.example.com ", "RELAY_KEY": KEY,
                               "RELAY_FINGERPRINT": COLONS, "RELAY_URL_02": "https://[2001:db8::1]:8443",
                               "RELAY_KEY_02": KEY, "RELAY_FINGERPRINT_02": FP})
    assert old == [("https://relay.example.com:443", KEY, FP), ("https://[2001:db8::1]:8443", KEY, FP)]
    assert "read as RELAY_2" in caplog.text and KEY not in caplog.text and FP not in caplog.text
    assert "relay.example.com" not in caplog.text
    new = relays(monkeypatch, {"RELAY": f"https://relay.example.com:443,{KEY},{FP}"})
    assert new == old[:1]


def test_blank_1_0_relay_values_are_ignored(monkeypatch):
    assert relays(monkeypatch, {"RELAY_URL": " ", "RELAY_KEY": "", "RELAY_FINGERPRINT": ""}) == []


@pytest.mark.parametrize("env, message", [
    ({"RELAY_URL": "https://r.example.com", "RELAY_KEY": KEY},
     "RELAY_URL, RELAY_KEY and RELAY_FINGERPRINT go together"),
    ({**V1_RELAY, "RELAY": f"https://r.example.com:443,{KEY},{FP}"}, "set RELAY or RELAY_URL, not both"),
    ({**V1_RELAY, **{f"{name}_1": value for name, value in V1_RELAY.items()}},
     ("Relay suffixes bare and _1 map to the same number. Remove the duplicate trio, or renumber one complete "
      "trio to an unused number of 2 or greater.")),
    ({f"{name}_0": value for name, value in V1_RELAY.items()},
     "Relay suffix _0 is invalid. Rename all three variables to the bare names or an unused suffix of 2 or greater."),
    ({**V1_RELAY, "RELAY_URL": "https://r.example.com/prefix"}, URL_FIX),
    ({**V1_RELAY, "RELAY_URL": "http://r.example.com"}, URL_FIX),
    ({**V1_RELAY, "RELAY_URL": "https://r.example.com:SECRETPORT"}, URL_FIX),
    ({**V1_RELAY, "RELAY_KEY": "short-secret"}, KEY_FIX),
    ({**V1_RELAY, "RELAY_KEY": "comma,secret"}, KEY_FIX),
    ({**V1_RELAY, "RELAY_KEY": "space secret"}, KEY_FIX),
    ({**V1_RELAY, "RELAY_FINGERPRINT": "private-value"},
     "RELAY_FINGERPRINT is invalid. Copy the SHA-256 fingerprint from the relay setup output."),
])
def test_1_0_relay_problems_name_variables_never_values(monkeypatch, caplog, env, message):
    with pytest.raises(SystemExit) as error:
        relays(monkeypatch, env)
    assert str(error.value) == message
    for value in env.values():
        assert value not in str(error.value) and value not in caplog.text


@pytest.mark.parametrize("url, expected", [
    ("https://r.example.com:8443/", "https://r.example.com:8443"), ("https://r.example.com/", "https://r.example.com:443"),
    ("https://r.example.com:443", "https://r.example.com:443"), ("https://r.example.com:SECRETPORT", None),
    ("https://r.example.com?", None), ("https://r.example.com#", None), ("https://r.example.com\t/", None),
    ("https://user:SECRET@r.example.com", None), ("https://r.example.com/prefix", None)])
def test_relay_url_normalizes_only_origins_and_never_raises(url, expected):
    assert migrate.relay_url(url) == (expected or url)


@pytest.mark.parametrize("show, expected", [
    (["ci", "runners", "vitals"], ["ci", "vitals"]), (["runners", "ci"], ["vitals", "ci"]),
    (["runners", "ci", "ci"], ["vitals", "ci", "ci"]), (["runners", {"x": 1}], ["vitals", {"x": 1}])])
def test_only_the_runners_alias_is_rewritten(show, expected):
    raw, _ = migrate.config({"config_format": 1, "forges": [{"show": show}]})
    assert raw["forges"][0]["show"] == expected


def test_node_update_keys_follow_the_canonical_relay_url(monkeypatch, caplog):
    entry = {"hostname": "relay", "command": "upgrade"}
    assert migrate.update_keys({"bot": entry, "https://r.example.com": entry}) == {
        "bot": entry, "https://r.example.com:443": entry}
    monkeypatch.setenv("DISCORD_TOKEN", "test-placeholder")
    for name, value in V1_RELAY.items():
        monkeypatch.setenv(name, "https://r.example.com/" if name == "RELAY_URL" else value)
        monkeypatch.setenv(f"{name}_2", "https://r.example.com:443" if name == "RELAY_URL" else value)
    text = V1_CONFIG + ('[node_updates."https://r.example.com/"]\nhostname = "relay"\ncommand = "update-one"\n'
                        '[node_updates."https://r.example.com:443"]\nhostname = "relay"\ncommand = "update-two"\n')
    with pytest.raises(SystemExit) as error:
        config.loads(text)
    assert str(error.value) == "Two node_updates entries resolve to the same relay. Keep one entry for that relay."
    assert "r.example.com" not in caplog.text and "update-one" not in caplog.text and "update-two" not in caplog.text


def test_node_update_migration_leaves_a_non_table_for_schema_validation():
    legacy = ["unexpected"]
    assert migrate.update_keys(legacy) is legacy
