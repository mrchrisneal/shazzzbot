import asyncio

import pytest

from shazzzbot import panel, servicecmd
from shazzzbot.services import Result, Service
from tests.botkit import STRANGER, VIEW_ROLE, VIEWER, cmd_bot, ctx

UP = Result(panel.FINE, "ok", "12ms", "NA", "40ms")


@pytest.mark.parametrize("url,link", [
    ("https://cloud.example.com/login?token=abc#x", "https://cloud.example.com"),
    ("http://192.0.2.5:8080/health", "http://192.0.2.5:8080"),
    ("https://[fd00::1]:8443/", "https://[fd00::1]:8443"),
    ("https://user:pw@cloud.example.com/", ""), ("https://user@cloud.example.com/", ""),
    ("ftp://cloud.example.com/", ""), ("https:///nohost", ""), ("https://h:99999/", ""), ("http://h:0/x", ""),
    ("https://a>b.example/", ""), ("https://" + "a" * 120 + ".example", ""), ("", ""),
])
def test_origin_keeps_only_scheme_host_and_port(url, link):
    assert servicecmd.origin(url) == link


def test_reply_lists_every_service_with_state_reason_and_links():
    svcs = [Service("Nextcloud", public_url="https://cloud.example.com/x", vpn_url="https://u:p@vpn.example"),
            Service("Jelly", container="jellyfin", vpn_url="http://100.1.2.3:8096"),
            Service("Paused", container="p"), Service("Slow", public_url="https://slow.example"),
            Service("@everyone **x**"), Service("New")]
    results = [UP, Result(panel.CRITICAL, "ok", "timeout", "NA", "NA", "local timeout"),
               Result(panel.CRITICAL, "paused", "NA", "NA", "NA", "container paused"),
               Result(panel.WARNING, "", "NA", "NA", "relay unavailable", "public relay unavailable"),
               UP]
    assert servicecmd.reply(svcs, results).split("\n") == [
        "Services:",
        "`up` Nextcloud -- <https://cloud.example.com> (public)",
        "`down` Jelly -- local timeout -- <http://100.1.2.3:8096> (VPN)",
        "`down` Paused -- paused, container paused",
        "`warning` Slow -- public relay unavailable -- <https://slow.example> (public)",
        "`up` @\u200beveryone \\*\\*x\\*\\*",
        "`not checked yet` New"]
    assert servicecmd.reply([], []) == "No services are configured."


def test_reply_caps_under_discords_limit_and_counts_the_rest():
    svcs = [Service("s" * 60 + str(i), public_url=f"https://{'h' * 60}.example", vpn_url="https://v.example")
            for i in range(40)]
    text = servicecmd.reply(svcs, [UP] * 40)
    shown = len(text.split("\n")) - 2
    assert len(text) <= 2000 and 0 < shown < 40 and text.endswith(f"...and {40 - shown} more.")


def test_services_command(tmp_path):
    b, cmds = cmd_bot(tmp_path)
    b.cfg.services, b.svc_results = [Service("Web", public_url="https://web.example")], [UP]
    c = ctx(VIEWER, [VIEW_ROLE])
    asyncio.run(cmds["services"].callback(c))
    assert c.respond.await_args.args[0] == "Services:\n`up` Web -- <https://web.example> (public)"
    assert c.respond.await_args.kwargs["ephemeral"] is True
    assert c.respond.await_args.kwargs["allowed_mentions"].everyone is False
    c = ctx(STRANGER)
    asyncio.run(cmds["services"].callback(c))
    c.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)
