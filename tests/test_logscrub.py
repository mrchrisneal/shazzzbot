import base64
import io
import json
import runpy
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from shazzzbot import logscrub

SNOW = str(10**17 + 123)
OTHER = str(10**18 + 456)
SCRIPT = Path(logscrub.__file__)


@pytest.mark.parametrize("prefix", ["UNRAID_API_KEY=", "x-api-key: "])
def test_unraid_api_key_assignment_and_header_are_redacted(prefix):
    value = "fixture-" + "unraid-credential"
    assert logscrub.credentials(prefix + value) == prefix + "[redacted]"


def test_scrub_export_removes_unraid_api_keys_from_headers_and_assignments():
    value = "fixture-" + "unraid-credential"
    line = '{"X-Api-Key": "' + value + '"} UNRAID_API_KEY=' + value
    assert logscrub.Scrubber().scrub(line) == '{"X-Api-Key": "[redacted]"} UNRAID_API_KEY=[redacted]'


def discord_token(identity=SNOW):
    first = base64.urlsafe_b64encode(identity.encode()).decode().rstrip("=")
    return first + "." + "a" * 6 + "." + "b" * 27


def main_io(monkeypatch, args, raw=b"", *, program="logscrub.py"):
    buffers = [io.BytesIO(raw), io.BytesIO(), io.BytesIO()]
    streams = [io.TextIOWrapper(buf, encoding="utf-8", errors="surrogateescape") for buf in buffers]
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdin", streams[0])
        patch.setattr(sys, "stdout", streams[1])
        patch.setattr(sys, "stderr", streams[2])
        patch.setattr(sys, "argv", [program])
        code = logscrub.main(args)
        streams[1].flush()
        streams[2].flush()
        output, error = buffers[1].getvalue(), buffers[2].getvalue().decode()
    return code, output, error


@pytest.mark.parametrize("prefix", ["ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_"])
def test_github_tokens_are_redacted_with_boundaries(prefix):
    token = prefix + "a" * (22 if prefix == "github_pat_" else 36)
    scrubber = logscrub.Scrubber()
    assert scrubber.scrub("before " + token + " after") == "before [token] after"
    assert scrubber.counts["token"] == 1
    near = "x" + token + " " + prefix + "a" * 5
    assert scrubber.scrub(near) == near


def test_discord_token_requires_a_numeric_decoded_first_segment():
    scrubber = logscrub.Scrubber()
    token = discord_token()
    assert scrubber.scrub(token + " " + token) == "[token] [token]"
    assert scrubber.counts["token"] == 2
    for first in ("not-a-numeric-identity", "a" * 24, "a" * 25, "_" * 24):
        near = first + "." + "a" * 6 + "." + "b" * 27
        assert scrubber.scrub(near) == near
    assert scrubber.scrub("x" + token) == "x" + token


@pytest.mark.parametrize("scheme", ["Bot", "Bearer", "Basic", "token", "CustomScheme"])
@pytest.mark.parametrize("quoted", [False, True])
def test_authorization_scrubs_credentials_after_the_scheme(scheme, quoted):
    credential = "credential-body"
    value = scheme + " " + credential
    line = "{'Authorization': '" + value + "'}" if quoted else "Authorization: " + value
    result = logscrub.credentials(line)
    assert credential not in result and "[redacted]" in result
    assert "Authorization" in result


@pytest.mark.parametrize("line", [
    'Authorization: MediaBrowser Token="credential-body"',
    "{'Authorization': 'MediaBrowser Token=\"credential-body\"'}",
    r'{"Authorization": "MediaBrowser Token=\"credential-body\""}',
])
def test_jellyfin_and_json_escaped_authorization_do_not_leak(line):
    result = logscrub.credentials(line)
    assert "credential-body" not in result and "[redacted]" in result


@pytest.mark.parametrize("header", ["Proxy-Authorization", "X-Authorization", "x-custom-authorization"])
@pytest.mark.parametrize("quoted", [False, True])
def test_every_authorization_header_suffix_masks_the_credential(header, quoted):
    text = (json.dumps({header: "Bearer credential-body"}) if quoted
            else header + ": Bearer credential-body")
    result = logscrub.credentials(text)
    assert "credential-body" not in result and "[redacted]" in result
    assert header in result


@pytest.mark.parametrize("header", ["Cookie", "Set-Cookie", "cookie", "SET-cookie"])
@pytest.mark.parametrize("quoted", [False, True])
def test_cookie_headers_are_masked_in_full(header, quoted):
    value = "session=credential-body; other=second-body; Path=/; HttpOnly"
    text = json.dumps({header: value}) if quoted else header + ": " + value
    scrubber = logscrub.Scrubber()
    result = scrubber.scrub(text + "\nNext: safe\n")
    assert "credential-body" not in result and "second-body" not in result
    assert "Path=/" not in result and "HttpOnly" not in result
    assert "[redacted]" in result and "\nNext: safe\n" in result
    assert scrubber.counts["auth"] == 1


@pytest.mark.parametrize("value", ['Token ="credential-body"', 'Token= "credential-body"',
                                  'Token = "credential-body"', "credential-body"])
def test_mediabrowser_parameter_whitespace_cannot_leave_the_credential_behind(value):
    result = logscrub.credentials("Authorization: MediaBrowser " + value)
    assert "credential-body" not in result and "[redacted]" in result


def test_url_credentials_queries_and_webhooks_are_scrubbed_before_ids():
    scrubber = logscrub.Scrubber()
    webhook = "https://discord.com/api/webhooks/" + SNOW + "/" + "a" * 50
    text = "https://user:credential-body@example.com/path?api_key=query-body&n=1 " + webhook
    result = scrubber.scrub(text)
    assert "https://[redacted]@example.com/path?api_key=[redacted]&n=1" in result
    assert "credential-body" not in result and "query-body" not in result
    assert SNOW not in result and "a" * 50 not in result
    assert "[token]" in result and "<id-1>" in result
    assert scrubber.counts["userinfo"] == 1 and scrubber.counts["query"] == 1
    assert scrubber.counts["token"] == 1 and scrubber.counts["id"] == 1


@pytest.mark.parametrize("prefix", ["https://discord.com/api/v10", "/api/v10", ""])
def test_interaction_callback_routes_hide_the_id_and_token(prefix):
    text = prefix + "/interactions/" + SNOW + "/fake-interaction-body/callback"
    scrubber = logscrub.Scrubber()
    result = scrubber.scrub(text)
    assert result == prefix + "/interactions/<id-1>/[token]/callback"
    assert scrubber.counts["token"] == 1 and scrubber.counts["id"] == 1


@pytest.mark.parametrize("punctuation", [".", "...", ",", ";", ")", "]", ">", "!"])
def test_discord_token_is_scrubbed_before_sentence_punctuation(punctuation):
    assert logscrub.Scrubber().scrub(discord_token() + punctuation) == "[token]" + punctuation


@pytest.mark.parametrize("key", ["TOKEN", "KEY", "SECRET", "PASSWORD", "PASSWD", "PASS",
                                 "RELAY", "SHAZZZBOT_HELPER_KEY", "api_token", "db_password"])
@pytest.mark.parametrize("value", ["credential-body", "'credential-body with spaces'",
                                   '"credential-body with spaces"', r'"credential-body\"tail"'])
def test_assignment_names_and_quoted_values(key, value):
    for separator in ("=", ": "):
        result = logscrub.credentials(key + separator + value)
        assert "credential-body" not in result and "[redacted]" in result
        assert key in result


@pytest.mark.parametrize("key", ["ApiKey", "X-ApiKey", "X-API-KEY", "x_api_key", "http_apikey_header"])
@pytest.mark.parametrize("separator", ["=", ": "])
def test_api_key_names_are_secret_in_headers_and_assignments(key, separator):
    result = logscrub.credentials(key + separator + "credential-body")
    assert result == key + separator + "[redacted]"


@pytest.mark.parametrize("value", ["credential-body,tail", "credential-body'tail", "credential-body)tail",
                                   "credential-body]tail", "credential-body}tail", "credential-body>tail",
                                   "credential-body;tail", ")"])
def test_bare_equals_values_end_only_at_whitespace(value):
    assert logscrub.credentials("TOKEN=" + value + " next=safe") == "TOKEN=[redacted] next=safe"


def test_colon_values_keep_their_original_punctuation_boundary():
    assert logscrub.credentials("TOKEN: credential-body, tail") == "TOKEN: [redacted], tail"


def test_quoted_assignment_keys_empty_values_and_nonsecret_suffixes():
    text = "MONKEY=value keyring=value token_count=12 TOKEN= PASSWORD='' KEY=\"\""
    assert logscrub.credentials(text) == text
    for text in ('{"api_key": "credential-body"}', "{'password': 'credential-body'}"):
        assert "credential-body" not in logscrub.credentials(text)


def test_empty_credentials_preserve_newlines_and_end_of_input():
    text = "TOKEN=\nAuthorization:\nKEY="
    scrubber = logscrub.Scrubber()
    assert scrubber.scrub(text) == text
    assert not sum(scrubber.counts.values())


@pytest.mark.parametrize(("text", "expected"), [
    (r'KEY=\"credential-body\"', r'KEY=\"[redacted]\"'),
    (r'KEY=\"credential-body', r'KEY=\"[redacted]'),
    (r"KEY=\'credential-body\'", r"KEY=\'[redacted]\'"),
    (r"KEY=\'credential-body", r"KEY=\'[redacted]"),
])
def test_escaped_outer_quotes_are_scrubbed_even_without_a_closing_quote(text, expected):
    assert logscrub.credentials(text) == expected


def test_escaped_interior_quote_does_not_end_an_escaped_outer_value():
    result = logscrub.credentials(r'KEY=\"secret\\\"still-secret\"')
    assert "secret" not in result and "[redacted]" in result


def test_existing_placeholder_inside_a_credential_does_not_expose_its_suffix():
    scrubber = logscrub.Scrubber()
    assert scrubber.scrub('PASSWORD="safe [redacted] VALUE"') == 'PASSWORD="[redacted]"'
    assert scrubber.counts["assignment"] == 1


@pytest.mark.parametrize("text", ["PASSWORD=[redacted]", "https://[redacted]@example.com/?api_key=[redacted]"])
def test_a_whole_value_placeholder_is_opaque_and_not_counted(text):
    scrubber = logscrub.Scrubber()
    assert scrubber.scrub(text) == text
    assert sum(scrubber.counts.values()) == 0


def test_placeholder_with_a_suffix_is_still_a_credential_value():
    scrubber = logscrub.Scrubber()
    assert scrubber.scrub("PASSWORD=[redacted]-suffix") == "PASSWORD=[redacted]"
    assert scrubber.counts["assignment"] == 1


@pytest.mark.parametrize("depth", [0, 1, 2])
@pytest.mark.parametrize(("key", "value"), [
    ("Authorization", "Bot credential-body"),
    ("KEY", 'credential-body "still-secret" \\ tail'),
    ("KEY", "credential-body 'still-secret' \\ tail"),
])
def test_json_encoded_credential_layers_are_scrubbed_without_breaking_quotes(depth, key, value):
    text = json.dumps({key: value})
    for _ in range(depth):
        text = json.dumps(text)
    result = logscrub.credentials(text)
    assert "credential-body" not in result and "still-secret" not in result
    for _ in range(depth):
        result = json.loads(result)
    assert json.loads(result) == {key: "[redacted]"}


@pytest.mark.parametrize("prefix", ["Authorization: ", "TOKEN="])
def test_opaque_padding_is_a_value_not_another_assignment(prefix):
    result = logscrub.credentials(prefix + "opaque-padding=")
    assert "opaque-padding" not in result and "[redacted]" in result


def test_nested_assignment_is_consumed_once_with_its_quoted_parent():
    scrubber = logscrub.Scrubber()
    assert scrubber.scrub('TOKEN="credential-body PASSWORD=inner"') == 'TOKEN="[redacted]"'
    assert scrubber.counts["assignment"] == 1


def test_authorization_accepts_an_opaque_credential_without_a_scheme():
    assert logscrub.credentials("Authorization: eHl6Lw==") == "Authorization: [redacted]"


@pytest.mark.parametrize("text", ["1://placeholder@example.com/path", "https://"])
def test_non_scheme_or_empty_authority_is_not_userinfo(text):
    assert logscrub.credentials(text) == text


def test_query_email_is_not_mistaken_for_url_userinfo():
    email = "person" + "@" + "example.net"
    text = "https://example.com?email=" + email
    assert logscrub.credentials(text) == text
    scrubber = logscrub.Scrubber()
    assert scrubber.scrub(text) == "https://example.com?email=<email-1>"
    assert scrubber.counts["userinfo"] == 0 and scrubber.counts["email"] == 1


@pytest.mark.parametrize("prefix", ["channel=", "message=", "guild=", "user=", "actor=", "author=",
                                    "role=", "webhook=", "application=", "id=", "audit_channel_id=",
                                    '{"channel_id": ', '{"message_id": "'])
def test_snowflakes_are_replaced_only_in_id_contexts(prefix):
    scrubber = logscrub.Scrubber()
    result = scrubber.scrub(prefix + SNOW)
    assert result == prefix + "<id-1>"
    assert scrubber.counts["id"] == 1


@pytest.mark.parametrize("word", ["channel", "guild", "message"])
def test_plain_word_id_contexts_in_application_logs(word):
    assert logscrub.Scrubber().scrub(word + " " + SNOW) == word + " <id-1>"


def test_audit_actor_parentheses_identify_the_user_id():
    assert logscrub.Scrubber().scrub("audit: demo-user (" + SNOW + ") restart group") == (
        "audit: demo-user (<id-1>) restart group")


def test_context_id_values_stop_at_log_punctuation():
    text = "channel=" + SNOW + "; message=" + OTHER + "."
    assert logscrub.Scrubber().scrub(text) == "channel=<id-1>; message=<id-2>."


def test_discord_repr_ids_are_masked_before_closing_angle_brackets():
    text = "<Member id=" + SNOW + " name=person guild=<Guild id=" + OTHER + ">>"
    assert logscrub.Scrubber().scrub(text) == "<Member id=<id-1> name=person guild=<Guild id=<id-2>>>"


def test_id_query_values_stop_before_the_next_parameter():
    text = "https://example.com/?guild_id=" + SNOW + "&channel_id=" + OTHER
    assert logscrub.Scrubber().scrub(text) == "https://example.com/?guild_id=<id-1>&channel_id=<id-2>"


def test_oauth_client_id_is_scrubbed_without_changing_permission_counts():
    text = "https://discord.com/oauth2/authorize?client_id=" + SNOW + "&permissions=125952&scope=bot"
    expected = "https://discord.com/oauth2/authorize?client_id=<id-1>&permissions=125952&scope=bot"
    assert logscrub.Scrubber().scrub(text) == expected


@pytest.mark.parametrize("host", ["discord.com", "canary.discord.com", "ptb.discord.com", "discordapp.com"])
@pytest.mark.parametrize("direct", [False, True])
def test_discord_message_links_mask_every_numeric_segment(host, direct):
    last = str(10**17 + 789)
    parts = ["@me", SNOW, OTHER] if direct else [SNOW, OTHER, last]
    expected = ["@me", "<id-1>", "<id-2>"] if direct else ["<id-1>", "<id-2>", "<id-3>"]
    prefix = "https://" + host + "/channels/"
    assert logscrub.Scrubber().scrub(prefix + "/".join(parts)) == prefix + "/".join(expected)


@pytest.mark.parametrize("collection", ["channels", "guilds", "webhooks", "users", "applications",
                                        "roles", "messages"])
def test_discord_route_ids_are_scrubbed(collection):
    assert logscrub.Scrubber().scrub("/" + collection + "/" + SNOW) == "/" + collection + "/<id-1>"


@pytest.mark.parametrize("mention", ["<@{}>", "<@!{}>", "<@&{}>", "<#{}>"])
def test_discord_mentions_are_scrubbed(mention):
    assert logscrub.Scrubber().scrub(mention.format(SNOW)) == mention.format("<id-1>")


def test_identity_placeholders_stay_stable_across_calls():
    scrubber = logscrub.Scrubber()
    assert scrubber.scrub("channel=" + SNOW + " message=" + OTHER) == "channel=<id-1> message=<id-2>"
    assert scrubber.scrub("guild=" + OTHER + " channel=" + SNOW) == "guild=<id-2> channel=<id-1>"
    assert scrubber.counts["id"] == 4
    assert scrubber.scrub("192.0.2.1 192.0.2.2") == "<ip-1> <ip-2>"
    assert scrubber.scrub("192.0.2.1") == "<ip-1>"
    assert scrubber.counts["ip"] == 3


def test_small_id_values_are_not_snowflakes():
    assert logscrub.Scrubber().scrub("id=12 channel_id=42") == "id=12 channel_id=42"


@pytest.mark.parametrize(("text", "expected"), [
    ("192.0.2.1:8443", "<ip-1>:8443"),
    ("192.0.2.1:8443:", "<ip-1>:8443:"),
    ("192.0.2.1:", "<ip-1>:"),
    ("[2001:db8::1]:8443", "[<ip-1>]:8443"),
    ("[fe80::1%eth0]:8443", "[<ip-1>]:8443"),
    ("::ffff:192.0.2.1", "<ip-1>"),
    ("127.0.0.1 127.255.1.2 0.0.0.0 ::1", "127.0.0.1 127.255.1.2 0.0.0.0 ::1"),
    ("::ffff:127.0.0.1 ::ffff:0.0.0.0", "::ffff:127.0.0.1 ::ffff:0.0.0.0"),
    ("999.0.2.1 192.0.2.999 1.2.3.4.5", "999.0.2.1 192.0.2.999 1.2.3.4.5"),
    ("192.0.2.1:port", "192.0.2.1:port"),
    ("198.51.100.7.", "<ip-1>."),
    ("198.51.100.7:8443.", "<ip-1>:8443."),
    ("2001:db8::1.", "<ip-1>."),
    ("ip:198.51.100.7.", "ip:<ip-1>."),
    ("address:2001:db8::1.", "address:<ip-1>."),
    ("::1.", "::1."),
])
def test_ip_candidates_are_validated_and_ports_preserved(text, expected):
    assert logscrub.Scrubber().scrub(text) == expected


def test_mac_addresses_do_not_match_inside_ipv6_or_fingerprints():
    scrubber = logscrub.Scrubber()
    assert scrubber.scrub("aa:bb:cc:dd:ee:ff aa-bb-cc-dd-ee-ff AA:BB:CC:DD:EE:FF") == "<mac-1> <mac-1> <mac-1>"
    fingerprint = ":".join(["aa"] * 32)
    assert scrubber.scrub(fingerprint) == fingerprint
    assert scrubber.scrub("aa:bb:cc:dd:ee:ff:11") == "aa:bb:cc:dd:ee:ff:11"
    assert scrubber.scrub("aa:bb:cc:dd:ee:ff:11:22") == "<ip-1>"
    assert scrubber.counts["mac"] == 3


def test_email_and_extra_terms_keep_their_own_placeholder_spaces():
    scrubber = logscrub.Scrubber(["node", "node-long"])
    email = "person" + "@" + "example.com"
    assert scrubber.scrub(email + " " + email) == "<email-1> <email-1>"
    assert scrubber.scrub("node-long node node-long") == "<term-1> <term-2> <term-1>"
    assert scrubber.counts["email"] == 2 and scrubber.counts["term"] == 3
    with pytest.raises(ValueError):
        logscrub.Scrubber([""])


@pytest.mark.parametrize("punctuation", [".", "...", ",", ";", ")", "]", ">", "!"])
def test_email_addresses_are_scrubbed_before_sentence_punctuation(punctuation):
    address = "person" + "@" + "example.com"
    assert logscrub.Scrubber().scrub(address + punctuation) == "<email-1>" + punctuation


@pytest.mark.parametrize("sgr", ["31", "1;31", "38;2;255;0;0", ""])
@pytest.mark.parametrize("kind", ["id", "ip", "token"])
def test_ansi_sgr_is_removed_before_scrubbing_identifiers(sgr, kind):
    prefix, raw, expected = {
        "id": ("channel=", SNOW, "channel=<id-1>"),
        "ip": ("remote=", "198.51.100.7", "remote=<ip-1>"),
        "token": ("", discord_token(), "[token]"),
    }[kind]
    split = len(raw) // 2
    text = prefix + raw[:split] + "\x1b[" + sgr + "m" + raw[split:] + "\x1b[0m"
    result = logscrub.Scrubber().scrub(text)
    assert result == expected and "\x1b" not in result


def test_placeholders_are_not_scrubbed_again_even_when_terms_match_them():
    text = "[redacted] [token] <id-1> <ip-1> <mac-1> <email-1> <term-1>"
    scrubber = logscrub.Scrubber(["redacted", "token", "id", "ip", "mac", "email", "term"])
    assert scrubber.scrub(text) == text
    assert sum(scrubber.counts.values()) == 0


def test_realistic_diagnostic_values_survive_without_false_positives():
    digest = "a1" * 32
    text = ("2026-11-15 12:34:56,789 INFO shazzzbot: Shazzzbot v1.2.3\n"
            "image system exceeds render budget (" + SNOW + " bytes; limit 134217728)\n"
            "cycle: gather 0.12s, compose 1.34s, 12 sections; duration 1h05m\n"
            "image delivery restored: upload_age=20s spacing=90s retry=30s buckets=2 slowest=0/5\n"
            "scope='shared' retry_after_header='1' retry_after_body=37.6 sha256=" + digest + "\n"
            "epoch=" + OTHER + " count=" + SNOW + "\n")
    assert logscrub.Scrubber().scrub(text) == text


def test_cli_stdin_terms_counts_and_surrogateescape(monkeypatch):
    raw = b"node \xff channel=" + SNOW.encode() + b"\nnode\n"
    code, output, error = main_io(monkeypatch, ["--term", "node"], raw)
    assert code == 0 and output == b"<term-1> \xff channel=<id-1>\n<term-1>\n"
    assert "term" in error and "2" in error and "id" in error and "1" in error
    assert "Read the result before you share it." in error
    assert "hostnames" in error and "usernames" in error and "paths" in error
    assert "node" not in error and SNOW not in error


def test_cli_multiple_files_share_mapping_and_do_not_modify_inputs(tmp_path, monkeypatch):
    first, second = tmp_path / "one.log", tmp_path / "two.log"
    first.write_bytes(b"channel=" + SNOW.encode() + b"\n")
    second.write_bytes(b"message=" + SNOW.encode() + b"\n")
    code, output, error = main_io(monkeypatch, [str(first), str(second)], program="-")
    assert code == 0 and output == b"channel=<id-1>\nmessage=<id-1>\n"
    assert first.read_bytes() == b"channel=" + SNOW.encode() + b"\n"
    assert second.read_bytes() == b"message=" + SNOW.encode() + b"\n"
    assert "Read the result" in error


def test_cli_unreadable_file_returns_two_without_traceback(tmp_path, monkeypatch):
    missing = tmp_path / "missing.log"
    code, output, error = main_io(monkeypatch, [str(missing)])
    assert code == 2 and output == b""
    assert missing.name in error and "Traceback" not in error


def test_cli_download_mode_requires_filenames(monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(sys, "argv", ["-"])
        with pytest.raises(SystemExit) as caught:
            logscrub.main([])
    assert caught.value.code == 2


def test_cli_rejects_an_empty_term(capsys):
    with pytest.raises(SystemExit) as caught:
        logscrub.main(["--term", ""])
    assert caught.value.code == 2 and "--term must not be empty" in capsys.readouterr().err


def test_cli_read_error_on_stdin_returns_two_without_exception_details(monkeypatch, capsys):
    class FailedInput:
        def __iter__(self):
            raise OSError("credential-body")
    monkeypatch.setattr(sys, "argv", ["logscrub.py"])
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=FailedInput()))
    assert logscrub.main([]) == 2
    captured = capsys.readouterr()
    assert not captured.out and "stdin" in captured.err
    assert "credential-body" not in captured.err


def test_standalone_download_uses_argv_and_needs_no_package(tmp_path):
    file = tmp_path / "input.log"
    file.write_bytes(b"channel=" + SNOW.encode() + b"\n")
    completed = subprocess.run([sys.executable, "-I", "-B", "-", str(file)], input=SCRIPT.read_bytes(),
                               capture_output=True, cwd=tmp_path, timeout=15, check=False)
    assert completed.returncode == 0 and completed.stdout == b"channel=<id-1>\n"
    assert b"Read the result before you share it." in completed.stderr


def test_main_entry_executes_the_cli(tmp_path, monkeypatch):
    file = tmp_path / "plain.log"
    file.write_text("plain log\n")
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), str(file)])
    with pytest.raises(SystemExit) as caught:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    assert caught.value.code == 0


@pytest.mark.parametrize("character", ["a", ":", "1", "/", "?", ":G", "a=", "?n=1", "id="])
def test_one_mebibyte_lines_complete_without_regex_backtracking(character):
    size = 1024 * 1024
    unit = character.encode()
    raw = (b":" * size + b"G\n" if character == ":G"
           else (unit * ((size + len(unit) - 1) // len(unit)))[:size] + b"\n")
    completed = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT)], input=raw,
                               capture_output=True, timeout=20, check=False)
    assert completed.returncode == 0 and completed.stdout == raw


@pytest.mark.parametrize(("line", "secrets"), [
    ('Authorization: Digest username = "sample-user", nonce="sample-nonce", response="sample-resp"\n',
     ["sample-user", "sample-nonce", "sample-resp"]),
    ('{"Authorization":["Bearer alpha]omega","Bearer sample-second"]}', ["alpha", "omega", "sample-second"]),
    ('{"Cookie": [ "sid=sample-cookie" ]}', ["sample-cookie"]),
    (r'{"Authorization":["Bearer alpha\"]omega","Bearer sample-second"]}', ["alpha", "omega", "sample-second"]),
    ("curl --user sample-user:sample-pass https://x", ["sample-pass"]),
    ('curl --user "sample-user:sample pass" https://x', ["sample-user", "pass"]),
    ("curl -usample-user:sample-pass https://x", ["sample-pass"]),
    ("curl --proxy-user=sample-user:sample-pass https://x", ["sample-pass"]),
    (r"curl --user sample-user:sample\ pass https://x", ["sample", "pass"]),
    ('curl -u"sample-user:sample pass" https://x', ["sample", "pass"]),
    ("curl --user sample-user:p?token=sample-pass https://x", ["sample-pass", "sample-user"]),
    ('curl "-usample-user:part1 part2" https://x', ["sample-user", "part1", "part2"]),
    ("curl -u 'sample-user:part1 part2' https://x", ["sample-user", "part1", "part2"]),
    ("curl -vu sample-user:sample-pass https://x", ["sample-pass"]),
    (r'"url":"https:\/\/discord.com\/api\/webhooks\/' + SNOW + r'\/sample-hook"', ["sample-hook", SNOW]),
    ("GET /x?%74%6f%6b%65%6e=sample-query", ["sample-query"]),
])
def test_uncommon_credential_forms_are_redacted(line, secrets):
    scrubbed = logscrub.Scrubber().scrub(line)
    assert not any(secret in scrubbed for secret in secrets), scrubbed
    if line.startswith("{"):
        json.loads(scrubbed)


@pytest.mark.parametrize("line", ["docker run --user 10001:10001 image",
                                  "docker run --name curl --user 10001:10001 image",
                                  "INFO curl version 8; docker run --user 10001:10001 image",
                                  'curl "unclosed\ndocker run --user 10001:10001 image',
                                  'curl --url "x"; docker run --user 10001:10001 image'])
def test_user_flags_outside_curl_are_not_credentials(line):
    assert logscrub.Scrubber().scrub(line) == line


@pytest.mark.parametrize("line", ["curl -u sample-user https://x", "curl --user [redacted] https://x"])
def test_curl_users_without_a_password_or_already_redacted_stay_as_written(line):
    assert logscrub.Scrubber().scrub(line) == line


def test_unclosed_header_arrays_are_redacted_to_the_line_end_in_linear_time():
    line = "Authorization: [" * 20000 + "sample-secret\nnext"
    scrubbed = logscrub.Scrubber().scrub(line)
    assert "sample-secret" not in scrubbed and scrubbed.endswith("\nnext")


def test_overlapping_terms_never_leave_part_of_either_visible():
    scrubber = logscrub.Scrubber(["bcSAMPLE", "ab"])
    assert scrubber.scrub("xabcSAMPLEy ab") == "x<term-1>y <term-2>"


def test_a_term_overlapping_itself_is_covered_in_full():
    assert logscrub.Scrubber(["aba"]).scrub("xababay") == "x<term-1>y"


def test_quoted_curl_credentials_keep_a_following_separator_and_command():
    line = 'curl --user "sample-user:sample-pass"; docker run --user 10001:10001 image'
    assert logscrub.Scrubber().scrub(line) == 'curl --user "[redacted]"; docker run --user 10001:10001 image'


def test_many_curl_words_on_one_line_scan_in_linear_time():
    started = time.monotonic()
    logscrub.Scrubber().scrub("curl x " * 5000 + "curl x; " * 5000 + "curl\x0c\xa0x\n" + "curl x\n" * 50000)
    assert time.monotonic() - started < 10
