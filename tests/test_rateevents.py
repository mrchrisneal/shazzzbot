import asyncio
import copy
import json

import pytest

from shazzzbot import rateevents as E

BUCKET = "a" * 32


def add(history, at=100, **kwargs):
    values = {"media": True, "scope": "shared", "bucket": BUCKET, "header": 1.0, "body": 37.5,
              "before": 75.0, "after": 90.0}
    values.update(kwargs)
    return history.add(at, "PATCH", "/channels/123456789012345678/messages/987654321098765432", **values)


def test_ten_events_are_bounded_oldest_first_and_observer_reads_are_pure():
    history = E.History()
    for i in range(11):
        add(history, i)
    assert [event.at for event in history.items] == list(range(1, 11))
    raw = history.dump()
    assert history.dump() == raw and len(json.dumps(raw)) < 15000
    assert "123456789012345678" not in json.dumps(raw) and "987654321098765432" not in json.dumps(raw)


def test_command_nesting_beyond_discord_depth_is_rejected():
    value = {"name": "root", "options": [{"name": "group", "type": 2, "options": [
        {"name": "leaf", "type": 1, "options": [{"name": "extra", "type": 1}]}]}]}
    assert E.command(value, {"root group leaf": "view"}, None) == ""


def test_image_spacing_does_not_relabel_a_text_request():
    history = E.History()
    with E.scope(history, "command", "commands"):
        event = add(history, media=False)
        history.spacing(75, 150)
    assert event.image_before is None and event.image_after is None


@pytest.mark.parametrize("path", ["https://example.invalid/private/token?key=value", "/private/token",
                                 "/channels/1/messages/name", "https://[broken", "/channels/1/messages/2/extra"])
def test_unknown_routes_never_store_url_fragments(path):
    assert E.route("PATCH", path) == "other"
    assert E.route("PRIVATE", "/channels/1/messages/2") == "other"


def test_interaction_and_webhook_tokens_are_replaced_by_closed_route_codes():
    assert E.route("POST", "/api/v10/interactions/1/private-token/callback") == "POST interaction"
    assert E.route("PATCH", "/api/v10/webhooks/2/private-token/messages/@original") == "PATCH webhook-message"
    assert E.route("GET", "/channels/1/messages?limit=20") == "GET messages"


@pytest.mark.parametrize("bucket", ["private-token", "a" * 129, "bucket\nforged", 42, None])
def test_untrusted_bucket_headers_are_not_retained(bucket):
    assert add(E.History(), bucket=bucket).bucket is None


def test_restart_only_changes_pending_results_and_restore_is_atomic():
    history = E.History()
    with E.scope(history, "panel-edit", "o1", packet=2, sections=("system", "history")), \
            E.request(history, "PATCH", "/channels/1/messages/2"):
        add(history)
    restored = E.History()
    restored.restore(history.dump())
    assert restored.items[0].result == "interrupted"
    assert restored.items[0].activity.packet == 2
    before = restored.dump()
    malformed = copy.deepcopy(before)
    malformed[0]["route"] = "https://private.invalid/token"
    with pytest.raises(ValueError):
        restored.restore(malformed)
    assert restored.dump() == before


@pytest.mark.parametrize("field,value", [("route", "/channels/42/messages/7"), ("scope", "private"),
    ("bucket", "private-token"), ("result", "private"), ("media", 1), ("at", None), ("at", float("nan")),
    ("at", 10**12), ("at", 10**1000),
    ("body", float("inf")), ("header", -1), ("after", 86401), ("image_after", True)])
def test_malformed_event_fields_are_rejected(field, value):
    history = E.History()
    add(history)
    raw = history.dump()
    raw[0][field] = value
    with pytest.raises((ValueError, TypeError)):
        E.History().restore(raw)


@pytest.mark.parametrize("raw", [None, {}, [None], [{}], [{}] * 11])
def test_malformed_history_shapes_are_rejected(raw):
    with pytest.raises((ValueError, TypeError, KeyError)):
        E.History().restore(raw)


@pytest.mark.parametrize("field,value", [("kind", "private"), ("channel", "123456789012345678"),
    ("channel", "o1000"), ("command", "http://private.invalid"), ("notice", "private-name"),
    ("packet", True), ("packet", 100), ("sections", ["private-name"]), ("sections", "system")])
def test_activity_restore_is_bounded_and_strict(field, value):
    history = E.History()
    add(history)
    raw = history.dump()
    raw[0]["activity"][field] = value
    with pytest.raises((ValueError, TypeError)):
        E.History().restore(raw)


def test_restore_rejects_unknown_missing_and_unordered_fields():
    history = E.History()
    add(history, 2)
    for modify in (lambda row: row.update(extra="private"), lambda row: row.pop("body"),
                   lambda row: row["activity"].pop("notice")):
        raw = history.dump()
        modify(raw[0])
        with pytest.raises((ValueError, TypeError)):
            E.History().restore(raw)
    with pytest.raises(ValueError, match="unordered"):
        E.History().restore([*history.dump(), {**history.dump()[0], "at": 1}])


def test_concurrent_requests_settle_only_their_own_events_and_contexts_reset():
    history = E.History()

    async def send(channel, result):
        with E.scope(history, "command", channel, command="config show"), \
                E.request(history, "GET", "/users/@me") as req:
            event = add(history)
            await asyncio.sleep(0)
            req.finish(result)
            return event

    async def go():
        first, second = await asyncio.gather(send("o1", "success"), send("o2", "cancelled"))
        assert first.result == "success" and second.result == "cancelled"
        assert first.activity.channel == "o1" and second.activity.channel == "o2"
        assert E.current().history is None and E.current().request is None
    asyncio.run(go())


def test_nested_audits_keep_notice_and_command_origin_but_not_names_or_text():
    history = E.History()
    with E.scope(history, "command", "commands", command="perms group create"):
        with E.scope(history, "audit", "audit"), E.request(history, "POST", "/channels/1/messages"):
            event = add(history)
        assert event.activity.kind == "audit" and event.activity.command == "perms group create"
    with E.scope(None, "notice", "audit", command="", notice="power"):
        with E.scope(history, "audit", "audit"), E.request(history, "POST", "/channels/1/messages"):
            event = add(history)
        assert event.activity.notice == "power" and event.activity.command == ""
    assert E.current().history is None


def test_scopes_reset_on_errors_and_spacing_updates_only_their_operation():
    history = E.History()
    unrelated = add(history)
    with pytest.raises(RuntimeError), E.scope(history, "panel-edit", "o1"):
        with E.request(history, "PATCH", "/channels/1/messages/2") as req:
            event = add(history)
            req.finish("success")
        history.spacing(75, 150)
        history.spacing(150, 120)
        history.refine(44, 99)
        history.outcome("timeout")
        assert (event.image_before, event.image_after, event.body, event.after) == (75, 120, 44, 99)
        raise RuntimeError
    assert unrelated.image_before is None and unrelated.result == "untraced"
    assert E.current().history is None


def test_command_labels_use_registered_nested_names_and_never_read_argument_values():
    data = {"name": "net", "options": [{"name": "hosts", "type": 2, "options": [
        {"name": "add", "type": 1, "options": [{"name": "host", "type": 3, "value": "private.invalid"}]}]}]}
    assert E.command(data, {"net hosts add": "admin"}) == "net hosts add"
    assert E.command(data, {}) == ""
    for bad in (None, {}, {"name": "private", "options": {}}, {"name": "net", "options": [
        {"name": "add", "type": 1}, {"name": "remove", "type": 1}]}):
        assert E.command(bad, {}) == ""


def test_leaf_payloads_require_a_matching_registered_qualified_command():
    data = {"name": "set", "options": [{"name": "value", "type": 3, "value": "private"}]}
    registered = {"config set": "admin"}
    assert E.command(data, registered) == ""
    assert E.command(data, registered, "config set") == "config set"
    assert E.command(data, registered, "private set") == ""
    assert E.command({"name": "reset"}, registered, "config set") == ""
