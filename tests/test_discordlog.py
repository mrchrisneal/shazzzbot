import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import discord
import pytest
from yarl import URL

from shazzzbot import discordauth, discordlog, rateevents


def response(status=429, **headers):
    return SimpleNamespace(status=status, reason="limited", headers=headers)


@pytest.mark.parametrize("scope", ["user", "shared", "global"])
def test_rate_limit_line_has_scope_bucket_delay_and_secret_free_route(caplog, scope):
    reply = response(**{"X-RateLimit-Scope": scope, "X-RateLimit-Bucket": "bucket42", "Retry-After": "47.5",
                        "Authorization": "do-not-log-this"})
    route = "https://name:password@discord.com/api/v10/webhooks/42/private-token/messages/1?token=other-secret"
    discordlog.report(reply, "PATCH", route)
    discordlog.report(reply, "PATCH", route)
    records = [record.getMessage() for record in caplog.records]
    assert len(records) == 1
    assert records[0] == (f"Discord 429 scope='{scope}' bucket='bucket42' retry_after_header='47.5' "
                          "retry_after_body='unknown' "
                          "route=PATCH '/api/v10/webhooks/42/[redacted]/messages/1'")
    assert all(secret not in records[0] for secret in ("password", "private-token", "other-secret", "do-not-log-this"))


def test_missing_headers_are_explicit_and_header_newlines_do_not_forge_logs(caplog):
    discordlog.report(response(), "POST", "/interactions/42/private-token/callback")
    assert "scope='unknown' bucket='unknown' retry_after_header='unknown' retry_after_body='unknown'" in caplog.text
    assert "private-token" not in caplog.text
    discordlog.report(response(**{"X-RateLimit-Bucket": "bucket\nforged"}), "GET", "/gateway/bot")
    assert "bucket\\nforged" in caplog.records[-1].getMessage()
    assert "\n" not in caplog.records[-1].getMessage()


def test_invalid_persisted_event_status_does_not_discard_the_rest_of_the_budget():
    budget = discordlog.Budget()
    budget.events.unavailable = True
    raw = budget.dump()
    raw["events_unavailable"] = "invalid"
    restored = discordlog.Budget()
    restored.restore(raw)
    assert restored.events.unavailable and not restored.events.items


def test_trace_callbacks_ignore_requests_owned_by_another_bot():
    async def go():
        async with aiohttp.ClientSession() as session:
            http = SimpleNamespace(request=AsyncMock(), _HTTPClient__session=session)
            budget = discordlog.install(http)
            await http.request(discord.http.Route("GET", "/gateway"))
            other = discordlog.Budget()
            url = URL("https://discord.com/api/v10/channels/1/messages/2")
            params = SimpleNamespace(method="PATCH", url=url, response=response())
            with rateevents.scope(other.events, "panel-edit", "o1"), \
                    rateevents.request(other.events, "PATCH", str(url)):
                await session.trace_configs[0].on_request_start.send(session, SimpleNamespace(), params)
                await session.trace_configs[0].on_request_end.send(session, SimpleNamespace(), params)
            assert not budget.global_sends and not budget.evidence and not budget.events.items

    asyncio.run(go())


def test_webhook_exception_without_a_trace_records_and_persists_the_new_429():
    async def go():
        async with aiohttp.ClientSession() as session:
            saved = []
            budget = discordlog.install(SimpleNamespace(request=AsyncMock(), _HTTPClient__session=session),
                                        on_change=lambda: saved.append(True))
            error = discord.HTTPException(response(**{"Retry-After": "0"}), "limited")
            call = AsyncMock(side_effect=error)
            route = discord.http.Route("POST", "/webhooks/{webhook_id}/{webhook_token}",
                                       webhook_id=1, webhook_token="placeholder")
            with rateevents.scope(budget.events, "command", "commands", command="ratelimits"), \
                    pytest.raises(discord.HTTPException) as caught:
                await budget.events.transport(call, route, session, False)
            assert caught.value is error and saved
            assert len(budget.events.items) == 1 and budget.events.items[0].result == "http-failure"

    asyncio.run(go())


def test_webhook_wrapper_preserves_requests_outside_an_observation_scope(monkeypatch):
    from discord.webhook.async_ import AsyncWebhookAdapter

    original = AsyncMock(return_value="sent")
    monkeypatch.setattr(AsyncWebhookAdapter, "request", original)
    discordlog._install_adapter()
    route = discord.http.Route("POST", "/webhooks/{webhook_id}/{webhook_token}",
                               webhook_id=1, webhook_token="placeholder")
    session = object()
    assert asyncio.run(AsyncWebhookAdapter().request(route, session, payload={"content": "fixture"})) == "sent"
    assert original.await_args.args[1:] == (route, session)


def test_sdk_trace_records_each_retry_before_it_is_hidden_and_installs_once(caplog):
    route = discord.http.Route("PATCH", "/channels/{channel_id}/messages/{message_id}", channel_id=1, message_id=2)
    replies = [response(**{"X-RateLimit-Scope": "user", "X-RateLimit-Bucket": "b", "Retry-After": str(i)})
               for i in (16, 47)]
    success = response(200)

    async def go():
        async with aiohttp.ClientSession() as session:
            async def original(_route, *, fail=False):
                for reply in [*replies, success]:
                    params = SimpleNamespace(method="PATCH", url=URL("https://discord.com/api/v10/channels/1/messages/2"),
                                             response=reply)
                    for trace in session.trace_configs:
                        await trace.on_request_end.send(session, SimpleNamespace(), params)
                if fail:
                    raise discord.HTTPException(replies[-1], {"message": "limited", "code": 400009})
                return "sent"
            http = SimpleNamespace(request=original, _HTTPClient__session=session)
            discordlog.install(http)
            with pytest.raises(discord.HTTPException):
                await http.request(route, fail=True)
            assert len(session.trace_configs) == 1
            assert await http.request(route) == "sent"
            assert len(session.trace_configs) == 1
    asyncio.run(go())
    records = [record.getMessage() for record in caplog.records]
    assert len(records) == 2
    assert "retry_after_header='16'" in records[0] and "retry_after_header='47'" in records[1]
    assert all("route=PATCH '/api/v10/channels/1/messages/2'" in line for line in records)


@pytest.mark.parametrize("status", [429, 403])
def test_exception_without_session_trace_still_reports_429_and_propagates(caplog, status):
    error = discord.HTTPException(response(status), {"message": "no", "code": 0})
    http = SimpleNamespace(request=AsyncMock(side_effect=error))
    discordlog.install(http)
    with pytest.raises(discord.HTTPException) as caught:
        asyncio.run(http.request(discord.http.Route("GET", "/users/@me")))
    assert caught.value is error
    assert ("Discord 429" in caplog.text) == (status == 429)


def test_bot_auth_cooldown_is_keyed_by_method_route_and_major_resource():
    error = discord.HTTPException(response(403), "denied")
    original = AsyncMock(side_effect=error)
    http = SimpleNamespace(request=original)
    notice = AsyncMock()
    discordlog.install(http, on_auth=notice)
    path = "/guilds/{guild_id}/members/{member_id}"
    denied = discord.http.Route("GET", path, guild_id=10, member_id=20)
    same_key = discord.http.Route("GET", path, guild_id=10, member_id=21)
    other_routes = (discord.http.Route("PATCH", path, guild_id=10, member_id=20),
                    discord.http.Route("GET", path, guild_id=11, member_id=20),
                    discord.http.Route("GET", "/guilds/{guild_id}/roles", guild_id=10))

    async def run():
        for _ in range(3):
            with pytest.raises(discord.HTTPException):
                await http.request(denied)
        with pytest.raises(discordauth.Blocked):
            await http.request(same_key)
        original.side_effect = None
        for other in other_routes:
            await http.request(other)
        with pytest.raises(discordauth.Blocked):
            await http.request(denied)

    asyncio.run(run())
    assert [call.args[0] for call in original.await_args_list] == [denied, denied, denied, *other_routes]
    notice.assert_not_awaited()


@pytest.mark.parametrize("status", [401, 403])
def test_interaction_and_webhook_token_failures_bypass_bot_auth(status):
    original = AsyncMock(side_effect=discord.HTTPException(response(status), "denied"))
    http = SimpleNamespace(request=original)
    notice = AsyncMock()
    discordlog.install(http, on_auth=notice)
    routes = (discord.http.Route("POST", "/interactions/{interaction_id}/{interaction_token}/callback",
                                 interaction_id=42, interaction_token="placeholder"),
              discord.http.Route("POST", "/webhooks/{webhook_id}/{webhook_token}",
                                 webhook_id=43, webhook_token="placeholder"))

    async def run():
        for route in routes:
            for _ in range(4):
                with pytest.raises(discord.HTTPException):
                    await http.request(route)
        original.side_effect = None
        await http.request(discord.http.Route("GET", "/users/@me"))

    asyncio.run(run())
    assert original.await_count == 9
    notice.assert_not_awaited()


def test_observer_attaches_to_a_recreated_sdk_session():
    http = SimpleNamespace(request=AsyncMock(return_value="ok"))
    discordlog.install(http)
    async def go():
        for _ in range(2):
            async with aiohttp.ClientSession() as session:
                http._HTTPClient__session = session
                assert await http.request(discord.http.Route("GET", "/users/@me")) == "ok"
                assert len(session.trace_configs) == 1
    asyncio.run(go())


@pytest.mark.parametrize("session", [None, {}, "private-session-value", object()])
def test_unsupported_trace_session_warns_once_without_exposing_values_or_changing_requests(caplog, session):
    route = discord.http.Route("POST", "/webhooks/{webhook_id}/{webhook_token}",
                               webhook_id=42, webhook_token="private-route-value")
    result = object()
    original = AsyncMock(return_value=result)
    http = SimpleNamespace(request=original)
    if session is not None:
        http._HTTPClient__session = session
    discordlog.install(http)
    caplog.set_level(logging.INFO, "shazzzbot")
    payload = {"secret": "private-body-value"}
    async def go():
        assert await http.request(route, payload, reason="private-reason-value") is result
        assert await http.request(route, payload, reason="private-reason-value") is result
    asyncio.run(go())
    assert original.await_count == 2
    original.assert_awaited_with(route, payload, reason="private-reason-value")
    records = [record for record in caplog.records if record.name == "shazzzbot"]
    assert len(records) == 1 and records[0].levelno == logging.WARNING
    assert "tracing unavailable" in records[0].getMessage()
    assert "pinned py-cord/aiohttp versions" in records[0].getMessage()
    assert "budgets remain conservative" in records[0].getMessage()
    assert "private-" not in records[0].getMessage()


def test_lazy_sdk_session_is_attached_after_the_first_completed_request_without_warning(caplog):
    route = discord.http.Route("GET", "/users/@me")
    async def go():
        async with aiohttp.ClientSession() as session:
            async def original(_route):
                http._HTTPClient__session = session
                assert not session.trace_configs
                return "sent"
            http = SimpleNamespace(request=original)
            discordlog.install(http)
            assert await http.request(route) == "sent"
            assert len(session.trace_configs) == 1
    asyncio.run(go())
    assert not caplog.records


def test_session_replaced_inside_a_request_is_attached_afterwards(caplog):
    route = discord.http.Route("GET", "/users/@me")
    async def go():
        async with aiohttp.ClientSession() as old, aiohttp.ClientSession() as new:
            async def original(_route):
                assert len(old.trace_configs) == 1 and not new.trace_configs
                http._HTTPClient__session = new
                return "sent"
            http = SimpleNamespace(request=original, _HTTPClient__session=old)
            discordlog.install(http)
            assert await http.request(route) == "sent"
            assert len(new.trace_configs) == 1
            assert old.trace_configs[0] is new.trace_configs[0]
    asyncio.run(go())
    assert not caplog.records


def test_trace_attachment_retries_later_and_logs_recovery_once(caplog):
    route = discord.http.Route("GET", "/users/@me")
    http = SimpleNamespace(request=AsyncMock(return_value="sent"))
    discordlog.install(http)
    caplog.set_level(logging.INFO, "shazzzbot")
    async def go():
        assert await http.request(route) == "sent"
        assert await http.request(route) == "sent"
        async with aiohttp.ClientSession() as session:
            http._HTTPClient__session = session
            assert await http.request(route) == "sent"
            assert await http.request(route) == "sent"
            assert len(session.trace_configs) == 1
    asyncio.run(go())
    assert [record.getMessage() for record in caplog.records] == [
        ("Discord response tracing unavailable; verify the pinned py-cord/aiohttp versions and restart. "
         "Rate budgets remain conservative."), "Discord response tracing recovered"]


@pytest.mark.parametrize("kind", ["immutable", "append-error"])
def test_unsupported_trace_list_preserves_delegation_and_can_recover(caplog, kind):
    class Unavailable(list):
        def append(self, _value):
            raise RuntimeError("private-adapter-value")
    route = discord.http.Route("GET", "/users/@me")
    caplog.set_level(logging.INFO, "shazzzbot")
    async def go():
        async with aiohttp.ClientSession() as session:
            session._trace_configs = () if kind == "immutable" else Unavailable()
            http = SimpleNamespace(request=AsyncMock(return_value="sent"), _HTTPClient__session=session)
            discordlog.install(http)
            assert await http.request(route) == "sent"
            session._trace_configs = []
            assert await http.request(route) == "sent"
            assert len(session.trace_configs) == 1
    asyncio.run(go())
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 2
    assert "tracing unavailable" in messages[0] and messages[1] == "Discord response tracing recovered"
    assert "private-adapter-value" not in " ".join(messages)


@pytest.mark.parametrize("failure", [OSError("private-error-value"), RuntimeError("private-error-value")])
def test_an_uncompleted_request_does_not_claim_unsupported_tracing_or_replace_its_error(caplog, failure):
    route = discord.http.Route("GET", "/users/@me")
    http = SimpleNamespace(request=AsyncMock(side_effect=failure))
    discordlog.install(http)
    with pytest.raises(type(failure)) as caught:
        asyncio.run(http.request(route))
    assert caught.value is failure
    assert not caplog.records


@pytest.mark.parametrize("result", ["success", "http-failure", "cancelled", "timeout", "unknown"])
def test_correlated_transport_outcomes_rethrow_the_same_exception_and_deduplicate_fallback(result):
    async def go():
        async with aiohttp.ClientSession() as session:
            reply = response(**{"Retry-After": "1", "X-RateLimit-Scope": "shared"})
            errors = {"http-failure": discord.HTTPException(reply, "private"),
                      "cancelled": asyncio.CancelledError(), "timeout": TimeoutError(), "unknown": OSError("private")}
            async def original(route):
                params = SimpleNamespace(method=route.method, url=URL(route.url), response=reply)
                await session.trace_configs[0].on_request_end.send(session, SimpleNamespace(), params)
                if result != "success":
                    raise errors[result]
                return "sent"
            http = SimpleNamespace(request=original, _HTTPClient__session=session)
            budget = discordlog.install(http)
            route = discord.http.Route("PATCH", "/channels/{channel_id}/messages/{message_id}",
                                       channel_id=1234, message_id=5678)
            with rateevents.scope(budget.events, "panel-edit", "o1"):
                if result == "success":
                    assert await http.request(route) == "sent"
                else:
                    with pytest.raises(type(errors[result])) as caught:
                        await http.request(route)
                    assert caught.value is errors[result]
            assert len(budget.events.items) == 1
            event = budget.events.items[0]
            assert event.result == result and event.activity.kind == "panel-edit"
            assert event.header == 1 and event.body is None
            dumped = str({k: v for k, v in event.dump().items() if k != "at"})
            assert "1234" not in dumped and "5678" not in dumped
    asyncio.run(go())


def test_webhook_adapter_uses_real_interaction_and_followup_routes_and_isolates_two_bots(monkeypatch):
    import json

    from discord.webhook.async_ import AsyncWebhookAdapter

    async def go():
        async with aiohttp.ClientSession() as first, aiohttp.ClientSession() as second:
            budgets = []
            for session in (first, second):
                http = SimpleNamespace(request=AsyncMock(), _HTTPClient__session=session)
                budgets.append(discordlog.install(http))
            for session in (first, second):
                replies = [429, 200, 429, 200]
                class Reply:
                    async def __aenter__(self, replies=replies, session=session):
                        status = replies.pop(0)
                        self.response = SimpleNamespace(status=status, reason="fixture", headers={
                            "Content-Type": "application/json", "Via": "fixture", "Retry-After": "0",
                            "X-RateLimit-Scope": "shared"},
                            json=AsyncMock(return_value={"retry_after": 0.001}),
                            text=AsyncMock(return_value=json.dumps({"retry_after": 0.001})))
                        params = SimpleNamespace(method=self.method, url=URL(self.url), response=self.response)
                        for trace in session.trace_configs:
                            await trace.on_request_end.send(session, SimpleNamespace(), params)
                        return self.response
                    async def __aexit__(self, *args):
                        return None
                def request(method, url, reply_type=Reply, **kwargs):
                    reply = reply_type()
                    reply.method, reply.url = method, url
                    return reply
                monkeypatch.setattr(session, "request", request)
                adapter = AsyncWebhookAdapter()
                index = 0 if session is first else 1
                with rateevents.scope(budgets[index].events, "command", "commands", command="config show"):
                    await adapter.create_interaction_response(1234, "private-token", session=session, type=4,
                                                              data={"content": "private-content"})
                    await adapter.execute_webhook(1234, "private-token", session=session,
                                                  payload={"content": "private"})
                events = list(budgets[index].events.items)
                assert len(events) == 2 and all(event.result == "success" for event in events)
                assert {event.route for event in events} == {"POST interaction", "POST webhook"}
                assert all(event.body == 0.001 and event.activity.command == "config show" for event in events)
                assert "private" not in json.dumps(budgets[index].events.dump())
                assert len(budgets[1 - index].events.items) == (0 if index == 0 else 2)
            assert len(first.trace_configs) == len(second.trace_configs) == 1
    asyncio.run(go())


def test_unrelated_webhook_adapter_calls_pass_through_unchanged(monkeypatch):
    from discord.webhook.async_ import AsyncWebhookAdapter
    async def go():
        async with aiohttp.ClientSession() as owned, aiohttp.ClientSession() as unrelated:
            budget = discordlog.install(SimpleNamespace(request=AsyncMock(), _HTTPClient__session=owned))
            call = AsyncMock(return_value="original")
            route = discord.http.Route("POST", "/webhooks/{webhook_id}/{webhook_token}",
                                       webhook_id=1, webhook_token="private")
            # The ownership check is the same one used by the installed adapter wrapper.
            with rateevents.scope(budget.events, "command", "commands", command="ratelimits"):
                assert await budget.events.transport(call, route, unrelated, False) == "original"
            assert not unrelated.trace_configs and not budget.events.items
            assert AsyncWebhookAdapter.request.__dict__["_shazzzbot_events"]
    asyncio.run(go())


# Written by Budget.dump() at tag v1.0.0 with time.time() fixed at 1_800_000_000.
V1_BUDGET = (
    "{\"buckets\": {\"abc /channels/1\": {\"limit\": 5, \"remaining\": 0, \"reset\": 1800000002.0, \"window\": 2.0}},"
    " \"evidence\": {\"PATCH /channels/{id}/messages/{id}/channels/1|text\": {\"before\": 0, \"body_retry\": 0.0,"
    " \"count\": 1, \"divergent\": false, \"failures\": [[1800000000.0, 0, 3.0, 0.0, 0.0]], \"header_retry\": "
    "3.0, \"kind\": \"text\", \"last_429\": 1800000000.0, \"limit\": 5, \"prior_target\": null, \"probe_at\": "
    "1800000000.0, \"retry\": 3.0, \"sample_window\": 0.0, \"scope\": \"user\", \"sends\": [], \"target\": 1.0, "
    "\"until\": 1800000003.0, \"weight\": 1.0, \"window\": 2.0}, \"PATCH "
    "/channels/{id}/messages/{id}/channels/1|text|user\": {\"before\": 0, \"body_retry\": 0.0, \"count\": 1, "
    "\"divergent\": false, \"failures\": [[1800000000.0, 0, 3.0, 0.0, 0.0]], \"header_retry\": 3.0, \"kind\": "
    "\"text\", \"last_429\": 1800000000.0, \"limit\": 5, \"prior_target\": null, \"probe_at\": 1800000000.0, "
    "\"retry\": 3.0, \"sample_window\": 0.0, \"scope\": \"user\", \"sends\": [], \"target\": null, \"until\": "
    "1800000003.0, \"weight\": 1.0, \"window\": 2.0}, \"PATCH /channels/{id}/messages/{id}|media\": {\"before\": "
    "0, \"body_retry\": 0.0, \"count\": 0, \"divergent\": false, \"failures\": [], \"header_retry\": 0.0, \"kind\": "
    "\"media\", \"last_429\": 0.0, \"limit\": 0, \"prior_target\": null, \"probe_at\": 1800000000.0, \"retry\": 0.0, "
    "\"sample_window\": 0.0, \"scope\": \"unknown\", \"sends\": [1800000000.0], \"target\": null, \"until\": 0.0, "
    "\"weight\": 0.0, \"window\": 0.0}}, \"format\": 1, \"global_sends\": [1800000000.0], \"global_until\": "
    "1800000005.0, \"last_media\": 1800000000.0, \"routes\": {\"PATCH "
    "/channels/{id}/messages/{id}/channels/1\": \"abc /channels/1\"}, \"saved_at\": 1800000000.0}"
)


@pytest.mark.transition("rate-budget", 1, 2, "forward")
def test_a_v1_rate_budget_restores_on_the_current_version(monkeypatch):
    import copy
    import json

    from shazzzbot.helper import formats

    monkeypatch.setattr(discordlog.time, "time", lambda: 1_800_000_000.0)
    raw = json.loads(V1_BUDGET)
    original = copy.deepcopy(raw)
    budget = discordlog.Budget()
    transport = budget.events.transport = object()
    budget.restore(raw)
    assert raw == original
    assert budget.buckets["abc /channels/1"].reset == 1_800_000_002.0
    learned = budget.evidence["PATCH /channels/{id}/messages/{id}/channels/1|text"]
    assert learned.target == 1.0 and learned.until == 1_800_000_003.0
    assert budget.global_until == 1_800_000_005.0 and budget.last_media == raw["last_media"]
    assert not budget.events.items and not budget.events.unavailable and budget.events.transport is transport
    saved = budget.dump()
    assert saved["format"] == discordlog.VERSION == 2
    again = discordlog.Budget()
    again.restore(saved)
    assert again.evidence["PATCH /channels/{id}/messages/{id}/channels/1|text"].target == 1.0
    assert again.global_until == 1_800_000_005.0
    with pytest.raises(formats.FormatError):
        discordlog.Budget().restore({**raw, "format": 3})
