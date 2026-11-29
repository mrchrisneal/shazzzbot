import asyncio
import json
import math
from collections import deque
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from shazzzbot import delivery, previewcfg, previewdata, tasktimes
from shazzzbot.boards import Message
from shazzzbot.host import Snapshot

ROOT = Path(__file__).resolve().parent.parent


def test_frame_can_be_requested_without_capturing_a_schedule(tmp_path):
    from shazzzbot import panel
    from tests.botkit import make_bot

    bot = make_bot(tmp_path)
    section = panel.Section("services", "Services", [panel.Part([(panel.FINE, ("Service up",))])])
    rendered = asyncio.run(previewdata.frame(bot, [section], images=False))
    assert set(rendered) == {name for name, _ in previewdata.MODES}
    assert "Service up" in json.dumps(rendered["text"])


def test_urls_lose_credentials_queries_and_fragments():
    assert previewdata._url("") == ""
    url = "https://" + "username" + ":" + "password" + "@example.com:8443/a/b?token=x#f"
    assert previewdata._url(url) == "https://example.com:8443"
    assert previewdata._url("http://[fd00::1]/x") == "http://[fd00::1]"
    assert previewdata._url("https://example.com:bad/a") == "[redacted]"


def test_plain_turns_containers_into_json_lists():
    assert previewdata._plain({"a": {3, 1}, "b": (1, deque([frozenset({2})]))}) == {"a": [1, 3], "b": [1, [[2]]]}


def test_dump_exports_parsed_watchtower_jobs_without_commands_or_identifiers(tmp_path, monkeypatch):
    from shazzzbot.docker import Container
    from shazzzbot.services import Result, Service
    from tests.botkit import make_bot

    async def go():
        monkeypatch.setattr(previewdata.unraid, "read", lambda _path: None)
        bot = make_bot(tmp_path)
        secret = "fixture" + "-snapshot-secret"
        bot.cfg.jellyfin_key = secret
        bot.docker = object()
        bot.containers = [Container("private-container-id", "watchtower", "running", "Up", "core", ("stack",),
                                    image="containrrr/watchtower", command=("--schedule '0 0 4 * * *' "
                                    "--notification-url https://example.com/notification-path?private=command-value"))]
        bot.cfg.services = [Service("Check", container="watchtower", expect="private-expect")]
        bot.svc_results = [Result(1, "ok", "1ms", "-", "-", f"local {secret} https://example.com/private-path?x=y")]
        bot._snap = Snapshot(apps_cpu={secret: 3.0})
        data = await previewdata.dump(bot)
        text = json.dumps(data)
        assert data["container_jobs"] == [{"name": "watchtower", "cron": "0 4 * * *"}]
        assert data["containers"] == [{"name": "watchtower", "state": "running", "status": "Up", "project": "core",
                                       "networks": ["stack"]}]
        assert data["services"] == [{"name": "Check", "container": "watchtower"}]
        assert data["results"][0][-1] == "local [redacted] https://example.com"
        assert set(data["snap"]["apps_cpu"]) == {"[redacted]"}
        assert not any(token in text for token in (secret, "notification-path", "command-value", "private-path",
                                                    "private-container-id", "private-expect", "--schedule"))
        _, cfg = previewcfg.check("", previewcfg.BASE)
        with previewdata.at(previewdata.Clock(data["now"]), data["cores"]):
            replay = previewdata.load(data, cfg, str(tmp_path / "replay"))
            try:
                assert replay.containers[0].command == replay.containers[0].id == ""
                sections = await replay.collect()
                tasks = next(section for section in sections if section.key == "tasks")
                assert any("Watchtower" in cells for part in tasks.parts for _, cells in part.rows)
            finally:
                replay.history.close()
                replay.app_history.close()

    asyncio.run(go())


def test_render_returns_only_diagnostics_without_a_snapshot_or_valid_settings():
    out = asyncio.run(previewdata.render("", '[system]\ntitle = "a"\n'))
    assert out == {"diagnostics": [], "frame": None}
    out = asyncio.run(previewdata.render('{"format": 1}', "guild_id = 3\n"))
    assert out["frame"] is None and out["diagnostics"][0]["severity"] == "error"


def test_load_refuses_other_snapshot_versions(tmp_path):
    _, cfg = previewcfg.check("", previewcfg.BASE)
    with pytest.raises(ValueError, match="format"):
        previewdata.load({"format": 0}, cfg, str(tmp_path))
    assert previewdata._array(None) is None


def test_delivery_metadata_contains_only_safe_main_output_facts():
    record = {"last_success": 42, "last_failed": True, "reason": "HTTPException", "token": "private value"}
    assert previewdata._delivery(None) == {}
    cleaned = previewdata._delivery({"system:image": record, "private.example:image": record,
                                     7: record, "tasks:text": [],
                                     "services:embed": {"last_success": True, "last_failed": 1, "reason": 7}})
    assert cleaned == {"system:image": {"last_success": 42.0, "last_failed": True, "reason": "HTTPException"},
                       "services:embed": {"last_success": None, "last_failed": False, "reason": ""}}
    assert "private" not in repr(cleaned) and "token" not in repr(cleaned)
    for stamp in (-1, float("nan"), float("inf"), 10**1000, "42"):
        assert previewdata._delivery({"tasks:text": {"last_success": stamp, "reason": "not a class"}}) == {
            "tasks:text": {"last_success": None, "last_failed": False, "reason": ""}}



def _bot(**kw):
    return SimpleNamespace(image_keys=lambda m: tuple(k for k, v in m.modes.items() if v == "image"), **kw)

@pytest.mark.parametrize("dates,expected", [([], None), ([100], None), ([100, 100], None),
                                          ([200, 100], None), ([float("inf"), 200], None),
                                          ([100, 250], 150)])
def test_image_cycle_comes_from_the_real_two_slot_plan_not_the_countdown(monkeypatch, dates, expected):
    message = Message(2, modes={"system": "image"}, image_every=60, edit_every=20)
    monkeypatch.setattr(delivery, "message_schedule", lambda *_args: {delivery.identity(message): dates})
    timing = previewdata._timing(_bot(), message, "system", "system.png", 50, None, {}, 100)
    assert timing == {"last_success": None, "last_failed": False, "reason": "", "nominal": 60,
                      "planned_gap": expected, "sent": True, "kind": "image", "next": 100}


def test_current_planned_gap_uses_confirmed_success_and_virtual_views_are_not_sent(monkeypatch):
    message = Message(2, modes={"tasks": "text"}, edit_every=60)
    seen = {"tasks:text": {"last_success": 25, "last_failed": True, "reason": "TimeoutError"}}
    real = previewdata._timing(_bot(), message, "tasks", None, 50, None, seen, 100)
    assert real == {"last_success": 25, "last_failed": True, "reason": "TimeoutError", "nominal": 60,
                    "planned_gap": 75, "sent": True, "kind": "text", "next": 100}
    never = previewdata._timing(_bot(), message, "tasks", None, 50, None, {}, 100)
    assert never["last_success"] is None and never["planned_gap"] is None
    virtual = previewdata._timing(_bot(), message, "tasks", None, 50, "text", seen, 100)
    assert virtual["last_success"] is None and not virtual["last_failed"] and not virtual["sent"]
    blocked = previewdata._timing(_bot(), message, "tasks", None, 50, None, seen, float("inf"))
    assert blocked["planned_gap"] is None
    after_clock_change = previewdata._timing(_bot(), message, "tasks", None, 50, None, seen, 20)
    assert after_clock_change["planned_gap"] == 0


def test_main_schedule_is_sanitized_without_output_identifiers():
    assert previewdata._scheduled(None) is None
    assert previewdata._scheduled([]) == {}
    assert previewdata._scheduled({7: {}, "bad:kind": {}, "tasks:text": [],
                                   "services:embed": {"nominal": 0}}) == {}
    assert previewdata._scheduled({"tasks:text": {"next": 160, "nominal": 60, "image_gap": float("inf"),
                                                   "channel_id": 123}}) == {
        "tasks:text": {"next": 160.0, "nominal": 60.0, "image_gap": None}}


@pytest.mark.parametrize("dates", [[], [180], [180, 300]])
def test_dump_schedule_uses_actual_main_message_plan(monkeypatch, dates):
    message = Message(2, modes={"system": "image", "tasks": "text"}, image_every=120, edit_every=60,
                      embed_keys=["system", "tasks"])
    bot = SimpleNamespace(main=SimpleNamespace(messages=[message]))
    monkeypatch.setattr(delivery, "edit_boundary", lambda *_args: 160)
    calls = []

    def actual_schedule(source, now):
        calls.append((source, now))
        return {delivery.identity(message): dates}

    monkeypatch.setattr(delivery, "message_schedule", actual_schedule)
    assert previewdata._schedule(bot, 100) == {
        "system:image": {"next": 180.0 if dates else None, "nominal": 120.0,
                         "image_gap": 120.0 if len(dates) == 2 else None},
        "tasks:text": {"next": 160.0, "nominal": 60.0, "image_gap": None}}
    assert calls == [(bot, 100)]


def test_actual_output_timing_uses_captured_schedule_instead_of_virtual_footer():
    message = Message(2, modes={"tasks": "text"}, edit_every=30)
    bot = _bot(_preview_schedule={"tasks:text": {"next": 160, "nominal": 60, "image_gap": None}})
    seen = {"tasks:text": {"last_success": 25}}
    actual = previewdata._timing(bot, message, "tasks", None, 50, None, seen, 100)
    assert actual["next"] == 160 and actual["nominal"] == 60 and actual["planned_gap"] == 135
    virtual = previewdata._timing(bot, message, "tasks", None, 50, "text", seen, 100)
    assert virtual["next"] == 100 and virtual["nominal"] == 30 and virtual["planned_gap"] is None
    bot._preview_schedule = {}
    unknown = previewdata._timing(bot, message, "tasks", None, 50, None, seen, 100)
    assert unknown["next"] is None and unknown["planned_gap"] is None


def test_history_gaps_round_trip_through_strict_preview_json(tmp_path, monkeypatch):
    snap = json.loads((ROOT / "docs/demo/snapshots.json").read_text())["sets"]["helper"][0]
    toml = (ROOT / "docs/demo/demo.toml").read_text()
    _, cfg = previewcfg.check(toml, previewcfg.BASE)
    assert cfg is not None
    monkeypatch.setattr(previewdata.unraid, "read", lambda _path: previewdata._array(snap["array"]))
    with previewdata.at(previewdata.Clock(snap["now"]), snap["cores"]):
        bot = previewdata.load(snap, cfg, str(tmp_path))
        try:
            bot.history.add(Snapshot(cpu_pct=5, disk_io_unmeasured=["sda"]), t=snap["now"])
            raw = json.dumps(asyncio.run(previewdata.dump(bot)), allow_nan=False)
        finally:
            bot.history.close()
            bot.app_history.close()
        data = json.loads(raw)
        assert data["history"][-1] == [snap["now"], 5, 0, None, None, 0, 0]
        restored = previewdata.load(data, cfg, str(tmp_path))
        try:
            assert all(math.isnan(v) for v in restored.history.samples[-1][3:5])
        finally:
            restored.history.close()
            restored.app_history.close()
    output = asyncio.run(previewdata.render(raw, toml, images=False))
    assert output["frame"] is not None


def test_a_snapshot_with_unavailable_host_fields_replays_and_stays_null(tmp_path):
    raw = json.loads((ROOT / "docs/demo/snapshots.json").read_text())["sets"]["helper"][0]
    toml = (ROOT / "docs/demo/demo.toml").read_text()
    _, cfg = previewcfg.check(toml, previewcfg.BASE)
    assert cfg is not None
    sample = Snapshot.unavailable()
    sample.cpu_pct = 0
    raw["snap"] = asdict(sample)
    assert previewdata._snapshot(raw["snap"]) == sample
    with previewdata.at(previewdata.Clock(raw["now"]), raw["cores"]):
        bot = previewdata.load(raw, cfg, str(tmp_path))
        try:
            assert bot._snap == sample
            capture = json.loads(json.dumps(asyncio.run(previewdata.dump(bot)), allow_nan=False))
            assert capture["snap"] == raw["snap"]
        finally:
            bot.history.close()
            bot.app_history.close()
    assert asyncio.run(previewdata.render(json.dumps(raw), toml, images=False))["frame"] is not None


def test_observed_delivery_survives_snapshot_dump_load_and_reaches_only_the_actual_view(tmp_path, monkeypatch):
    snap = json.loads((ROOT / "docs" / "demo" / "snapshots.json").read_text())["sets"]["helper"][0]
    toml = (ROOT / "docs" / "demo" / "demo.toml").read_text()
    snap["delivery"] = {
        "tasks:embed": {"last_success": snap["now"] - 60, "last_failed": True, "reason": "HTTPException"},
        "system:image": {"last_success": snap["now"] - 75, "last_failed": False, "reason": ""},
    }
    snap["schedule"] = {"tasks:embed": {"next": snap["now"] + 180, "nominal": 120, "image_gap": None},
                        "system:image": {"next": snap["now"] + 300, "nominal": 600, "image_gap": 600}}
    _, cfg = previewcfg.check(toml, previewcfg.BASE)
    monkeypatch.setattr(previewdata.unraid, "read", lambda _path: previewdata._array(snap["array"]))
    with previewdata.at(previewdata.Clock(snap["now"]), snap["cores"]):
        bot = previewdata.load(snap, cfg, str(tmp_path))
        try:
            dumped = asyncio.run(previewdata.dump(bot))
        finally:
            bot.history.close()
            bot.app_history.close()
    assert dumped["delivery"] == snap["delivery"]
    output = asyncio.run(previewdata.render(json.dumps(snap), toml, images=False))
    actual = {item["key"]: item["timing"] for message in output["frame"]["default"] for item in message}
    assert actual["tasks"]["last_success"] == snap["now"] - 60 and actual["tasks"]["last_failed"]
    assert actual["tasks"]["next"] == snap["now"] + 180 and actual["tasks"]["planned_gap"] == 240
    assert actual["tasks"]["nominal"] == 120
    assert actual["system"]["last_success"] == snap["now"] - 75 and actual["system"]["kind"] == "image"
    assert actual["system"]["next"] == snap["now"] + 300 and actual["system"]["planned_gap"] == 375
    assert all(timing["sent"] for timing in actual.values())
    edited = toml.replace('tasks = "embed"', 'tasks = "text"')
    output = asyncio.run(previewdata.render(json.dumps(snap), edited, images=False))
    redone = {item["key"]: item["timing"] for message in output["frame"]["default"] for item in message}
    assert redone["tasks"]["kind"] == "text" and redone["tasks"]["next"] != snap["now"] + 180
    assert redone["system"]["next"] != snap["now"] + 300, "a render edit drops the captured live schedule"
    output = asyncio.run(previewdata.render(json.dumps(snap), toml, images=False))
    for mode in ("text", "rich", "image"):
        assert all(item["timing"]["last_success"] is None and not item["timing"]["sent"]
                   for message in output["frame"][mode] for item in message)


def test_each_embed_carries_its_footer_time_and_the_plan_uses_the_real_scheduler():
    from shazzzbot import view
    snap = json.loads((ROOT / "docs" / "demo" / "snapshots.json").read_text())["sets"]["helper"][0]
    toml = (ROOT / "docs" / "demo" / "demo.toml").read_text()
    out = asyncio.run(previewdata.render(json.dumps(snap), toml, images=False))
    tz = ZoneInfo(previewcfg.check(toml, previewcfg.BASE)[1].timezone)
    items = [item for mode in out["frame"].values() for msg in mode for item in msg if "footer" in item["embed"]]
    assert items and all("at" in item for item in items)
    for item in items:
        assert view.footer(item["at"], tz).split(" (")[1] in item["embed"]["footer"]["text"]
    assert set(out["timing"]["messages"]) == set(out["frame"]) and out["timing"]["learned"] is False
    first = out["timing"]["messages"]["default"][0]
    assert (first["edit_at"] is None) == any(e["kind"] == "image" for e in first["embeds"]) and first["embeds"]
    assert first["edit_at"] is not None or first["images"][0] > snap["now"]
    assert all(set(e) == {"key", "kind", "title"} and e["title"] for e in first["embeds"])


def test_the_cadence_follows_the_render_mode_and_learned_limits_hide_channel_ids():
    snap = json.loads((ROOT / "docs" / "demo" / "snapshots.json").read_text())["sets"]["helper"][0]
    toml = (ROOT / "docs" / "demo" / "demo.toml").read_text()

    def messages(render, edited=toml):
        data = {**snap, "render": render}
        return asyncio.run(previewdata.render(json.dumps(data), edited, images=False))["timing"]["messages"]
    plans = messages({})
    assert all(not m["images"] for m in plans["text"]) and any(m["images"] for m in plans["image"])
    kinds = {mode: {e["kind"] for m in plans[mode] for e in m["embeds"]} for mode in plans}
    assert kinds["text"] == {"text"} and kinds["rich"] == {"embed"} and kinds["image"] == {"image"}
    assert kinds["default"] == {"image", "embed"}
    edited = toml.replace('tasks = "embed"', 'tasks = "text"')
    assert "embed" not in {e["kind"] for m in messages({}, edited)["default"] for e in m["embeds"]}
    assert "embed" in {e["kind"] for m in messages({"tasks": "embed"}, edited)["default"] for e in m["embeds"]}


def test_the_budget_dump_replaces_every_channel_id():
    edit = "PATCH /channels/{id}/messages/{id}/channels/"
    raw = {"format": 2, "events": [], "routes": {edit + "123456789012345678": "b1",
                                    "POST /channels/{id}/messages/channels/987654321098765432": "b2"},
           "buckets": {"b1": {}}, "evidence": {edit + "123456789012345678|media|user": {}}}
    bot = SimpleNamespace(rate_budget=SimpleNamespace(dump=lambda: raw),
                          main=SimpleNamespace(channel_id=123456789012345678))
    out = previewdata._budget(bot)
    assert "123456789012345678" not in json.dumps(out) and "987654321098765432" not in json.dumps(out)
    assert set(out["routes"]) == {edit + "2", "POST /channels/{id}/messages/channels/3"}
    assert previewdata._budget(SimpleNamespace(rate_budget=SimpleNamespace(dump=lambda: None))) is None


def test_an_edit_before_the_first_upload_shows_outgoing_placeholder_and_the_plan_names_the_upload():
    from shazzzbot import view
    snap = json.loads((ROOT / "docs" / "demo" / "snapshots.json").read_text())["sets"]["helper"][0]
    toml = (ROOT / "docs" / "demo" / "demo.toml").read_text()
    out = asyncio.run(previewdata.render(json.dumps(snap), toml, images=False))
    tz = ZoneInfo(previewcfg.check(toml, previewcfg.BASE)[1].timezone)
    shown = out["frame"]["default"]
    for msg, planned in zip(shown, out["timing"]["messages"]["default"], strict=True):
        named = [item for item in msg if "name" in item]
        for item in named:
            assert item["held"]["description"].startswith("Image pending.") and "image" not in item["held"]
            assert item["held"]["footer"]["text"] == view.footer(item["at"], tz)
        if named and planned["images"]:
            assert min(item["at"] for item in named) == planned["images"][0]
    assert any("name" in item for msg in shown for item in msg)


def test_history_is_its_own_image_and_every_image_embed_gets_its_png(monkeypatch):
    monkeypatch.setattr(previewdata.B, "EMBED_LIMIT", 600)
    snap = json.loads((ROOT / "docs" / "demo" / "snapshots.json").read_text())["sets"]["helper"][0]
    toml = (ROOT / "docs" / "demo" / "demo.toml").read_text().replace('history = "image"', 'history = "text"')
    toml = toml.replace('"history", "disks", "services", "docker", "apps", "vms", "tasks", "forges", "events"]',
                        '"disks", "services", "docker", "apps", "vms", "tasks", "forges", "events", "history"]')
    out = asyncio.run(previewdata.render(json.dumps(snap), toml))["frame"]

    def png(mode, name):
        return next(item.get("png") for msg in out[mode] for item in msg if item.get("name") == name)
    assert png("default", "system.png") == png("image", "system.png")
    assert png("image", "history.png")
    assert any(item.get("name") == "history.png" for msg in out["image"][1:] for item in msg)
    assert all("png" in item for msg in out["image"] for item in msg if item.get("name"))


def test_a_packet_footer_follows_its_own_message_clock(monkeypatch):
    from shazzzbot import view
    snap = json.loads((ROOT / "docs" / "demo" / "snapshots.json").read_text())["sets"]["helper"][0]
    toml = (ROOT / "docs" / "demo" / "demo.toml").read_text()
    for key in ("disks", "services", "docker", "apps", "forges"):
        toml = toml.replace(f'{key} = "image"', f'{key} = "embed"')
    monkeypatch.setattr(previewdata.B, "EMBED_LIMIT", 600)
    out = asyncio.run(previewdata.render(json.dumps(snap), toml, images=False))
    tz = ZoneInfo(previewcfg.check(toml, previewcfg.BASE)[1].timezone)
    mixed = out["frame"]["default"]
    kinds = [{item["timing"]["kind"] == "image" for item in msg} for msg in mixed]
    assert {True} in kinds and {False} in kinds
    for msg in mixed:
        for item in msg:
            assert item["embed"]["footer"]["text"] == view.footer(item["at"], tz)


def test_anonymous_budget_keeps_events_but_removes_all_bucket_and_resource_identifiers():
    from shazzzbot import discordlog, rateevents
    budget = discordlog.Budget()
    channel = 123456789012345678
    path = f"/channels/{channel}/messages/987654321098765432"
    response = SimpleNamespace(status=429, headers={"X-RateLimit-Limit": "5", "X-RateLimit-Remaining": "4",
        "X-RateLimit-Reset-After": "10", "X-RateLimit-Bucket": "a" * 32, "Retry-After": "1"})
    with rateevents.scope(budget.events, "panel-edit", "o1"):
        budget.observe(response, "PATCH", path)
    out = previewdata._budget(SimpleNamespace(rate_budget=budget, main=SimpleNamespace(channel_id=channel)))
    assert len(out["events"]) == 1 and out["events"][0]["activity"]["kind"] == "panel-edit"
    assert str(channel) not in json.dumps(out) and "987654321098765432" not in json.dumps(out)
    assert "a" * 32 not in json.dumps(out)
    restored = discordlog.Budget()
    restored.restore(out)
    assert len(restored.events.items) == 1 and not restored.events.unavailable


def test_replay_respects_disabled_collectors_even_with_captured_results(tmp_path, monkeypatch):
    from shazzzbot import schema

    snapshot = json.loads((ROOT / "docs/demo/snapshots.json").read_text())["sets"]["helper"][0]
    _, cfg = previewcfg.check((ROOT / "docs/demo/demo.toml").read_text(), previewcfg.BASE)
    cfg.collectors_disabled = list(schema.COLLECTORS)
    snapshot["docker"] = True
    snapshot["results"] = [[2, "stopped", "-", "-", "-", "private unreachable"]] * len(snapshot["services"])
    snapshot["exposed"] = [["private", 1234]]
    monkeypatch.setattr(previewdata.unraid, "read", lambda _path: previewdata._array(snapshot["array"]))
    with previewdata.at(previewdata.Clock(snapshot["now"]), snapshot["cores"]):
        bot = previewdata.load(snapshot, cfg, str(tmp_path))
        try:
            assert bot._ups is None and bot.docker is None and not bot.containers and not bot.forges
            sections = asyncio.run(bot.collect())
            assert not {"docker", "services", "forges"} & {section.key for section in sections}
            assert not {"UPS", "Jellyfin", "Speedtest"} & {row.label for row in bot._system}
            assert all("private unreachable" not in text for section in sections for _, text in section.issues)
        finally:
            bot.history.close()
            bot.app_history.close()


def test_captured_events_replay_without_reading_a_notification_directory(tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    snapshot = json.loads((ROOT / "docs/demo/snapshots.json").read_text())["sets"]["helper"][0]
    snapshot["events"] = {"enabled": True, "shown": 20, "archive_available": None,
                          "items": [{"at": snapshot["now"], "level": 2, "text": "Captured notification"}]}
    original = (ROOT / "docs/demo/demo.toml").read_text()
    _, cfg = previewcfg.check(original, previewcfg.BASE)
    assert cfg is not None
    monkeypatch.setattr(previewdata.unraid, "read", lambda _path: previewdata._array(snapshot["array"]))
    with previewdata.at(previewdata.Clock(snapshot["now"]), snapshot["cores"]):
        bot = previewdata.load(snapshot, cfg, str(tmp_path))
        bot.events.poll = MagicMock(side_effect=AssertionError("must not read local notifications"))
        try:
            assert bot.events.dump() == snapshot["events"]["items"] and bot.cfg.events_notifications == ""
            assert bot.cfg.events_enabled and bot.cfg.events_shown == 20
            sections = asyncio.run(bot.collect())
            section = next(s for s in sections if s.key == "events")
            assert section.parts[0].rows[0][1][1] == "Captured notification"
            assert not section.issues
            dumped = asyncio.run(previewdata.dump(bot))
            assert dumped["events"] == snapshot["events"] and dumped["format"] == previewdata.FORMAT == 8
            bot.events.poll.assert_not_called()
        finally:
            bot.history.close()
            bot.app_history.close()

    frame = asyncio.run(previewdata.render(json.dumps(snapshot), original, images=False))["frame"]
    assert all(any(item["key"] == "events" for packet in frame[mode] for item in packet)
               for mode in ("text", "rich", "default"))


@pytest.mark.parametrize("settings", [None, {}, {"enabled": 1, "shown": 10, "items": []},
    {"enabled": True, "shown": True, "items": []}, {"enabled": True, "shown": 21, "items": []}])
def test_capture_rejects_invalid_event_settings_before_creating_a_bot(tmp_path, settings):
    snapshot = {"format": previewdata.FORMAT, "host_source": "files", "events": settings}
    _, cfg = previewcfg.check("", previewcfg.BASE)
    with pytest.raises(ValueError, match="captured event settings"):
        previewdata.load(snapshot, cfg, str(tmp_path))


@pytest.mark.parametrize(("source", "enabled", "available", "message"), [
    ("unknown", True, False, "host source"), ("api", True, None, "archive status"),
    ("api", False, True, "archive status"), ("api", True, 1, "archive status"),
    ("files", True, False, "archive status"),
])
def test_capture_rejects_invalid_source_and_archive_metadata(tmp_path, source, enabled, available, message):
    data = {"format": previewdata.FORMAT, "host_source": source,
            "events": {"enabled": enabled, "shown": 20, "items": [], "archive_available": available}}
    _, cfg = previewcfg.check("", previewcfg.BASE)
    with pytest.raises(ValueError, match=f"invalid captured {message}"):
        previewdata.load(data, cfg, str(tmp_path))


def test_offline_capture_replay_uses_the_captured_array_even_with_an_api_base(tmp_path, monkeypatch):
    snapshot = json.loads((ROOT / "docs/demo/snapshots.json").read_text())["sets"]["helper"][0]
    _, cfg = previewcfg.check("", previewcfg.BASE)
    cfg.host_source = "api"
    cfg.unraid_api_url = "https://unraid.example"
    arr = previewdata._array(snapshot["array"])
    monkeypatch.setattr(previewdata.unraid, "read", lambda _: arr)
    with previewdata.at(previewdata.Clock(snapshot["now"]), snapshot["cores"]):
        bot = previewdata.load(snapshot, cfg, str(tmp_path))
        try:
            assert bot.api_source is None
            asyncio.run(bot.collect())
            assert bot.array is arr
        finally:
            bot.history.close()
            bot.app_history.close()


def test_captured_vm_inventory_and_filters_replay_without_a_helper_read(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    snapshot = json.loads((ROOT / "docs/demo/snapshots.json").read_text())["sets"]["helper"][0]
    snapshot["vms"] = {"inventory": {"running": ["Guest"], "paused": ["Paused"], "stopped": ["Stopped"]},
                       "allow": ["Guest", "Paused"], "states": ["paused"]}
    _, cfg = previewcfg.check((ROOT / "docs/demo/demo.toml").read_text(), previewcfg.BASE)
    monkeypatch.setattr(previewdata.unraid, "read", lambda _path: previewdata._array(snapshot["array"]))
    request = AsyncMock(side_effect=AssertionError("must not query the local helper"))
    monkeypatch.setattr(previewdata.helperclient, "request", request)
    with previewdata.at(previewdata.Clock(snapshot["now"]), snapshot["cores"]):
        bot = previewdata.load(snapshot, cfg, str(tmp_path))
        try:
            assert bot.vms == snapshot["vms"]["inventory"]
            assert bot.cfg.vms_allow == ["Guest", "Paused"] and bot.cfg.vms_states == ["paused"]
            sections = asyncio.run(bot.collect())
            section = next(s for s in sections if s.key == "vms")
            assert [cells[0] for _, cells in section.parts[0].rows[1:]] == ["Paused"]
            dumped = asyncio.run(previewdata.dump(bot))
            assert dumped["vms"] == snapshot["vms"]
            request.assert_not_called()
        finally:
            bot.history.close()
            bot.app_history.close()


@pytest.mark.parametrize("settings", [None, {}, {"inventory": {}, "allow": [], "states": []},
    {"inventory": None, "allow": ["-invalid"], "states": []},
    {"inventory": None, "allow": [], "states": ["unknown"]}])
def test_capture_rejects_invalid_vm_settings_before_creating_a_bot(tmp_path, settings):
    snapshot = {"format": previewdata.FORMAT, "host_source": "files",
                "events": {"enabled": False, "shown": 10, "items": [], "archive_available": None},
                "vms": settings}
    _, cfg = previewcfg.check("", previewcfg.BASE)
    with pytest.raises(ValueError, match="captured VM settings"):
        previewdata.load(snapshot, cfg, str(tmp_path))


@pytest.mark.parametrize("progress", ["missing", None, {}, {"complete": 1, "disks": []},
    {"complete": True, "disks": [{"disk": "disk1", "state": "running", "percent": True, "eta": None}]}])
def test_capture_requires_valid_integrity_progress_before_creating_a_bot(tmp_path, progress):
    snapshot = json.loads((ROOT / "docs/demo/snapshots.json").read_text())["sets"]["helper"][0]
    if progress == "missing":
        del snapshot["tasks"]["integrity"]
    else:
        snapshot["tasks"]["integrity"] = progress
    _, cfg = previewcfg.check("", previewcfg.BASE)
    with pytest.raises(ValueError, match="captured integrity"):
        previewdata.load(snapshot, cfg, str(tmp_path))
    assert not list(tmp_path.iterdir())


def test_integrity_capture_replays_the_same_progress_without_local_helper_access(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from shazzzbot import view

    snapshot = json.loads((ROOT / "docs/demo/snapshots.json").read_text())["sets"]["helper"][0]
    snapshot["snap"]["procs"] = []
    progress = {"complete": True, "disks": [
        {"disk": "disk1", "state": "running", "percent": 20, "eta": 3723},
        {"disk": "disk2", "state": "done", "percent": 100, "eta": None}]}
    snapshot["tasks"]["integrity"] = progress
    _, cfg = previewcfg.check((ROOT / "docs/demo/demo.toml").read_text(), previewcfg.BASE)
    monkeypatch.setattr(previewdata.unraid, "read", lambda _path: previewdata._array(snapshot["array"]))
    request = AsyncMock(side_effect=AssertionError("must not read a local helper"))
    monkeypatch.setattr(previewdata.helperclient, "request", request)
    with previewdata.at(previewdata.Clock(snapshot["now"]), snapshot["cores"]):
        bot = previewdata.load(snapshot, cfg, str(tmp_path))
        try:
            section = next(s for s in asyncio.run(bot.collect()) if s.key == "tasks")
            assert "60.0%" in view.text(section).description and "disk2 done" in str(view.rich(section).to_dict())
            captured = asyncio.run(previewdata.dump(bot))
            assert captured["format"] == previewdata.FORMAT == 8 and captured["tasks"]["integrity"] == progress
            request.assert_not_called()
        finally:
            bot.history.close()
            bot.app_history.close()


def test_array_snapshot_keeps_passive_smart_and_pool_identity_without_a_helper():
    import dataclasses

    from shazzzbot import unraid

    array = unraid.build({}, {"cache": {"type": "Cache", "fsSize": "1000", "fsFree": "500"},
                             "cache2": {"type": "Cache", "fsSize": "1000", "fsFree": "500",
                                        "fsMountpoint": "/mnt/cache"}})
    array.disks[0].smart = {"kind": 1, "critical": 0, "spare": 100, "used": 8, "media": 9}
    captured = json.loads(json.dumps(dataclasses.asdict(array)))
    loaded = previewdata._array(captured)
    assert loaded.capacities == [("Array", None), ("cache", (500, 1000))]
    assert loaded.disks[0].smart == array.disks[0].smart
    assert loaded.disks[1].smart is None


@pytest.mark.parametrize(("url", "shown"), [
    ("", ""), ("http:///status", "[redacted]"), ("http://service.example:0/", "[redacted]"),
    ("http://[::1/", "[redacted]"), ("https://user:password@service:8443/p?q=1#f", "https://service:8443")])
def test_preview_urls_keep_only_scheme_host_and_port(url, shown):
    assert previewdata._url(url) == shown


def mover_snapshot(elapsed=300, times=None, running=True):
    snap = json.loads((ROOT / "docs/demo/snapshots.json").read_text())["sets"]["helper"][0]
    _, cfg = previewcfg.check((ROOT / "docs/demo/demo.toml").read_text(), previewcfg.BASE)
    assert cfg is not None
    snap["array"]["mover"] = running
    record = {"at": snap["now"] - 3600, "seconds": 900.0}
    snap["mover"] = {"elapsed": elapsed, "times": {"native/Mover": record} if times is None else times}
    return snap, cfg


def test_a_running_mover_and_its_native_last_run_survive_dump_load_and_render(tmp_path, monkeypatch):
    snap, cfg = mover_snapshot()
    monkeypatch.setattr(previewdata.unraid, "read", lambda _path: previewdata._array(snap["array"]))
    clock = previewdata.Clock(snap["now"])
    with previewdata.at(clock, snap["cores"]):
        bot = previewdata.load(snap, cfg, str(tmp_path))
        try:
            dumped = json.loads(json.dumps(asyncio.run(previewdata.dump(bot)), allow_nan=False))
            live = previewdata.panelwork._MOVERS[bot] = tasktimes.MoverRun()
            live.observe(False, clock.mono)
            live.observe(True, clock.mono)
            clock.mono += 200
            live.observe(True, clock.mono)
            clock.mono += 120
            captured = asyncio.run(previewdata.dump(bot))["mover"]
        finally:
            bot.history.close()
            bot.app_history.close()
    assert dumped["mover"] == snap["mover"] and captured["elapsed"] == 200
    toml = (ROOT / "docs/demo/demo.toml").read_text()
    shown = json.dumps(asyncio.run(previewdata.render(json.dumps(snap), toml, images=False))["frame"])
    assert "Last took 15m, ETA ~10m" in shown
    edge, _ = mover_snapshot(elapsed=59.99999999999999)
    shown = json.dumps(asyncio.run(previewdata.render(json.dumps(edge), toml, images=False))["frame"]["rich"])
    assert "**Mover**\\u00a0 0m" in shown


@pytest.mark.parametrize(("change", "value"), [
    ("elapsed", -1), ("elapsed", "300"), ("elapsed", True), ("elapsed", 10 ** 13), ("elapsed", math.nan),
    ("running", False), ("times", {"Backup": {"at": 1.0, "seconds": 2.0}}),
    ("times", {"native/Mover": {"at": 1.0, "seconds": 2.0, "extra": 1}}),
    ("times", {"native/Mover": {"at": "1", "seconds": 2.0}}),
    ("times", {"native/Mover": {"at": 10 ** 13, "seconds": 2.0}}),
    ("times", []), ("shape", {"elapsed": None}), ("shape", None),
])
def test_preview_load_refuses_a_malformed_or_inconsistent_mover_state(tmp_path, change, value):
    snap, cfg = mover_snapshot(**{change: value} if change != "shape" else {})
    if change == "shape" and value is None:
        del snap["mover"]
    elif change == "shape":
        snap["mover"] = value
    with pytest.raises(ValueError, match="invalid captured mover state"):
        previewdata.load(snap, cfg, str(tmp_path))


def test_offline_docker_counts_as_configured_but_refuses_every_proxy_call():
    import aiohttp

    docker = previewdata.OfflineDocker()
    assert docker
    for call in (docker.list(), docker.info(), docker.restart("a" * 64), docker.stats("a" * 64)):
        with pytest.raises(aiohttp.ClientConnectionError, match="preview has no Docker proxy"):
            asyncio.run(call)
