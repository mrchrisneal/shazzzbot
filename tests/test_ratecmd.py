import asyncio
import math
from datetime import UTC
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

from shazzzbot import ratecmd as R
from shazzzbot import rateevents
from tests.botkit import OPER, VIEW_ROLE, VIEWER, cmd_bot, ctx

ROUTE = "PATCH /channels/{id}/messages/{id}/channels/1234"


def row(**kw):
    base = {"class": "media", "target_rate": 0.1, "header_limit": 5, "window": 5.0, "buffer": 1, "remaining": 3,
            "429_count": 2, "last_429": 0.0, "scope": "shared", "divergent": False}
    return {**base, **kw}


def test_rate_formats():
    assert [R.rate(v) for v in (None, 0, -1, math.inf, 0.1, 2.5)] == ["none"] * 4 + ["1 per 10s", "2.50/s"]


def test_where_names_the_major_resource():
    assert R.where(ROUTE) == "PATCH /channels/{id}/messages/{id} in <#1234>"
    assert R.where("POST /guilds/{id}/x/guilds/9") == "POST /guilds/{id}/x in guild"
    assert R.where("GET /gateway") == "GET /gateway"


def test_line_shows_every_field_when_present():
    text = R.line(ROUTE + "|media|shared", row(last_429=3600.0, divergent=True), UTC)
    assert text.startswith("**media** `PATCH /channels/{id}/messages/{id} in <#1234>`\n")
    assert "target 1 per 10s, limit 5 per 5s, buffer 1, 3 left, 2 x 429, last 1:00 AM" in text
    assert text.endswith("scope shared, media and text differ")


def test_line_omits_missing_fields():
    text = R.line("GET /x", {"target_rate": None, "header_limit": 0, "buffer": None, "429_count": 0}, None)
    assert text == "**?** `GET /x`\ntarget none, 0 x 429"


def test_report_empty_and_sorted_by_429s():
    assert R.report({}, None, rateevents.History()).startswith("No rate data yet.")
    text = R.report({"GET /a": row(**{"429_count": 0}), "GET /b": row(**{"429_count": 9})}, None, rateevents.History())
    assert text.index("GET /b") < text.index("GET /a")
    assert text.startswith("Discord rate budget")


def test_report_merges_scopes_without_adding_counts_and_uses_history_wording():
    summary = {"GET /x|media": row(**{"429_count": 2}, last_429=10),
               "GET /x|media|shared": row(**{"429_count": 3}, last_429=20)}
    text = R.report(summary, UTC, rateevents.History())
    assert text.count("**media** `GET /x`") == 1
    assert "3 x 429" in text and "5 x 429" not in text
    assert "No 429 details kept; the counts below are totals since tracking began." in text
    assert "No observed 429s." not in text


def test_merging_scopes_keeps_the_stricter_rate_and_fills_an_unknown_scope():
    summary = {"GET /x|media|user": row(target_rate=0.2, scope=None),
               "GET /x|media|shared": row(target_rate=0.1, scope="shared")}
    text = R.report(summary, UTC, rateevents.History())
    assert text.count("**media** `GET /x`") == 1
    assert "target 1 per 10s" in text and "scope shared" in text


def test_placeholder_limit_and_removed_channel():
    text = R.report({ROUTE: row(window=0.5)}, UTC, rateevents.History(), lambda _id: "other")
    assert "limit 5" not in text
    assert "removed channel" in text and "<#1234>" not in text
    known = R.report({ROUTE: row(window=0.5)}, UTC, rateevents.History(), lambda _id: "other", {1234})
    assert "<#1234>" in known and "removed channel" not in known


def test_report_worst_case_fits_one_message():
    long_route = "PATCH /" + "x" * 300 + "/channels/" + "9" * 20
    summary = {f"{long_route}{i}|media|shared": row(divergent=True, last_429=1.0, target_rate=1e-9,
                                                     header_limit=10**6, window=1e6, remaining=10**6)
               for i in range(40)}
    text = R.report(summary, UTC, rateevents.History())
    assert len(text) <= 2000
    assert text.endswith("more.")


def test_command_allows_viewer_and_hides_mentions(tmp_path):
    b, cmds = cmd_bot(tmp_path)
    b.rate_budget = MagicMock(summary=MagicMock(return_value={}), events=rateevents.History())
    for who in (ctx(VIEWER, [VIEW_ROLE]), ctx(OPER)):
        asyncio.run(cmds["ratelimits"].callback(who))
        args, kwargs = who.respond.await_args
        assert args[0].startswith("No rate data yet.")
        assert kwargs["ephemeral"] is True
        assert kwargs["allowed_mentions"].to_dict()["parse"] == []


def test_command_also_works_without_a_configured_audit_channel(tmp_path):
    bot, commands = cmd_bot(tmp_path)
    bot.cfg.audit_channel_id = 0
    caller = ctx(VIEWER, [VIEW_ROLE])
    asyncio.run(commands["ratelimits"].callback(caller))
    assert caller.respond.await_args.kwargs["ephemeral"] is True


def test_ten_worst_case_events_are_never_trimmed_to_make_room_for_summary():
    history = rateevents.History()
    for i, result in enumerate(sorted(rateevents.RESULTS) + ["success", "pending"]):
        with rateevents.scope(history, "audit", "o999", command="perms group create", packet=99,
                              sections=tuple(rateevents.SECTIONS)):
            event = history.add(1800000000 + i, "PATCH", "/channels/123456789012345678/messages/987654321098765432",
                                True, "shared", f"{i + 1:032x}", 86400, 86400, 0.000000001, 86400)
        event.image_before, event.image_after, event.result = 86400, 0.000000001, result
        assert len(R.event_line(event, UTC, "b10")) <= 145
    assert len(history.items) == 10
    summary = {f"{ROUTE}{i}|media|shared": row(divergent=True, last_429=1, target_rate=1e-9) for i in range(50)}
    report = R.report(summary, ZoneInfo("America/Los_Angeles"), history)
    assert len(report.encode("utf-16-le")) // 2 <= 2000
    assert report.count("/audit") == 0 and report.count("audit:perms group create") == 10
    assert "more." in report and "America/Los_Angeles" in report
    assert "123456789012345678" not in report and "987654321098765432" not in report
    for i in range(10):
        assert f"{i + 1:032x}" not in report
    assert report.index(" b1 ") < report.index(" b10 ")


def test_history_dates_missing_values_unknown_scope_and_unavailable_state():
    history = rateevents.History()
    with rateevents.scope(history, "notice", "audit", notice="maintenance"):
        event = history.add(0, "POST", "/interactions/1/private/callback", False, "unknown", None,
                            None, None, None, None)
    line = R.event_line(event, ZoneInfo("America/Los_Angeles"), "-")
    assert line.startswith("12/31 16:00:00")
    assert "notice:maintenance" in line and "T? reply - H-/B-" in line
    assert " I->- M->-" in line and "private" not in line
    history.unavailable = True
    assert "history unavailable" in R.report({}, UTC, history)
    history.items.clear()
    assert "history unavailable" in R.report({}, UTC, history)


def test_long_command_names_have_a_bounded_marker_and_every_result_has_a_label():
    history = rateevents.History()
    with rateevents.scope(history, "command", "commands", command="a" * 32 + " " + "b" * 32):
        event = history.add(100, "GET", "/private-url", False, "global", None, 1e-300, None, None, None)
    for result in rateevents.RESULTS:
        event.result = result
        line = R.event_line(event, UTC, "-")
        assert len(line) <= 145 and "~" in line and "private" not in line
    assert R.duration(None) == "-" and len(R.duration(1e-300)) <= 8


def test_every_route_and_extreme_measurement_fits_the_event_line_bound():
    history = rateevents.History()
    with rateevents.scope(history, "audit", "o999", command="a" * 32 + " " + "b" * 32, packet=99,
                          sections=tuple(rateevents.SECTIONS)):
        event = history.add(1800000000, "PATCH", "/channels/1/messages/2", True, "shared", "a" * 32,
                            1.1e-300, 1.1e-300, 1.1e-300, 1.1e-300)
    event.image_before = event.image_after = 1.1e-300
    event.result = "interrupted"
    for method in ("GET", "POST", "PATCH", "PUT", "DELETE"):
        for name in rateevents.ROUTES:
            event.route = method + " " + name
            assert len(R.event_line(event, UTC, "b10")) <= 145
    for _ in range(9):
        history.items.append(event)
    text = R.report({ROUTE: row()}, ZoneInfo("America/Los_Angeles"), history)
    assert len(text.encode("utf-16-le")) // 2 <= 2000
    assert text.count("audit:aaaaaaaaaaaaaaaaa~") == 10


def test_rows_that_render_the_same_are_listed_once():
    summary = {"PATCH /channels/{id}/messages/{id}/channels/1|media": row(),
               "PATCH /channels/{id}/messages/{id}/channels/2|media|user": row(),
               "PATCH /channels/{id}/messages/{id}/channels/3|media": row(header_limit=9),
               "PATCH /channels/{id}/messages/{id}/channels/2|text": row(**{"class": "text"})}
    text = R.report(summary, UTC, rateevents.History(), lambda _id: "other")
    assert text.count("**media**") == 2 and text.count("**text**") == 1
    assert text.count("limit 5 per") == 2 and text.count("limit 9 per") == 1
