import asyncio
import io
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import aiohttp
import pytest
from PIL import Image, ImageDraw

from shazzzbot import forge, panel, previewlog, speedtest, sysimage, view
from tests.botkit import make_bot
from tests.test_forge import Response

KEY = "fixture-" + "speedtest-token"
URL = "http://tracker.example:8765"
AT = datetime(2026, 11, 16, 12, tzinfo=UTC).timestamp()
LIVE = {"data": {"id": 41, "ping": 11.42, "download": 14_625_000, "upload": 2_625_000, "status": "completed",
                 "healthy": True, "created_at": "2026-11-16 12:00:00"}, "message": "ok"}


def result(status="completed", down=14.625e6, up=2.625e6, ping=11.42, at=AT):
    return speedtest.Result(down, up, ping, status, at)


def cfg(url=URL, key=KEY):
    return SimpleNamespace(speedtest_url=url, speedtest_key=key)


def test_parse_reads_the_live_shape_as_utc():
    assert speedtest.parse(LIVE) == result()
    zoned = {"data": {**LIVE["data"], "created_at": "2026-11-16T04:00:00-08:00"}}
    assert speedtest.parse(zoned).at == AT


@pytest.mark.parametrize("status", sorted(speedtest.RUNNING | {"failed", "skipped"}))
def test_parse_keeps_bad_numbers_as_none_outside_completed(status):
    data = {**LIVE["data"], "status": status.upper(), "download": None, "upload": True, "ping": float("nan")}
    assert speedtest.parse({"data": data}) == result(status, None, None, None)


@pytest.mark.parametrize("payload", [None, [], {}, {"data": []}, {"data": {**LIVE["data"], "status": "odd"}},
                                     {"data": {**LIVE["data"], "status": 1}},
                                     {"data": {**LIVE["data"], "created_at": None}},
                                     {"data": {**LIVE["data"], "created_at": "yesterday"}},
                                     {"data": {**LIVE["data"], "created_at": "2026-11-16 12:00:00" * 3}},
                                     {"data": {**LIVE["data"], "download": -1}},
                                     {"data": {**LIVE["data"], "upload": "21"}},
                                     {"data": {**LIVE["data"], "ping": float("inf")}},
                                     {"data": {**LIVE["data"], "ping": False}}])
def test_parse_rejects_bad_shapes(payload):
    with pytest.raises(ValueError):
        speedtest.parse(payload)


def session(response):
    s = Mock()
    s.get.return_value = response
    s.post.return_value = response
    return s


def test_latest_sends_both_headers_and_follows_no_redirect():
    s = session(Response(LIVE))
    assert asyncio.run(speedtest.latest(s, URL + "/", KEY)) == result()
    s.get.assert_called_once_with(URL + "/api/v1/results/latest", timeout=forge.TIMEOUT, allow_redirects=False,
                                  headers={"Authorization": f"Bearer {KEY}", "Accept": "application/json"})


def test_latest_is_none_before_the_first_result():
    assert asyncio.run(speedtest.latest(session(Response(status=404)), URL, KEY)) is None


@pytest.mark.parametrize("response,message", [
    (Response(status=401), "token rejected"), (Response(status=403), "token rejected"),
    (Response(status=302), "HTTP 302"), (Response(status=500), "HTTP 500"),
    (Response(body=b"not JSON"), "invalid data"), (Response(body=b"[" * 10000), "invalid data"),
    (Response({"data": {}}), "invalid data"),
    (Response({"data": {**LIVE["data"], "download": 10**400}}), "invalid data"),
    (Response(length=speedtest.BODY_LIMIT + 1), "response too large"),
    (Response(body=b"x" * (speedtest.BODY_LIMIT + 1)), "response too large"),
    (Response(error=TimeoutError()), "unreachable"), (Response(error=aiohttp.ClientError(KEY)), "unreachable")])
def test_latest_failures_are_fixed_problems_without_the_key(response, message, caplog):
    caplog.set_level(logging.DEBUG)
    poller = speedtest.Poller()
    state = asyncio.run(poller.read(session(response), cfg()))
    assert state == speedtest.State(None, message)
    row = speedtest.row(state, AT, 12)
    assert row.issues == ((panel.WARNING, f"Speedtest: {message}"),) and row.text == message
    assert caplog.records and all(KEY not in r.getMessage() for r in caplog.records)
    assert KEY not in repr(row)


def test_a_url_aiohttp_refuses_is_a_fixed_problem():
    s = Mock()
    s.get.side_effect = ValueError("Cannot combine AUTHORIZATION header with AUTH argument or credentials")
    with pytest.raises(forge.Problem, match="invalid URL"):
        asyncio.run(speedtest.latest(s, URL, KEY))


def test_a_key_that_cannot_be_a_header_is_rejected_before_any_request():
    s = session(Response(LIVE))
    with pytest.raises(forge.Problem, match="token rejected"):
        asyncio.run(speedtest.latest(s, URL, "bad\nkey"))
    s.get.assert_not_called()


def test_run_posts_with_only_the_separate_key_and_accepts_201():
    s = session(Response(body=b"queued", status=201))
    assert asyncio.run(speedtest.run(s, URL + "/", KEY)) is None
    s.post.assert_called_once_with(URL + "/api/v1/speedtests/run", timeout=forge.TIMEOUT,
                                   allow_redirects=False,
                                   headers={"Authorization": f"Bearer {KEY}", "Accept": "application/json"})
    s.get.assert_not_called()


@pytest.mark.parametrize("status", [200, 202, 204, 301, 302, 401, 403, 404, 406, 422, 429, 500])
def test_run_accepts_no_other_status_and_never_echoes_the_body(status):
    s = session(Response(body=KEY.encode(), status=status))
    with pytest.raises(forge.Problem) as error:
        asyncio.run(speedtest.run(s, URL, KEY))
    assert str(error.value) == ("token rejected" if status in (401, 403) else f"HTTP {status}")
    assert error.value.status == status and KEY not in str(error.value)
    assert s.post.call_count == 1


@pytest.mark.parametrize("response,why,status", [
    (Response(status=201, length=speedtest.BODY_LIMIT + 1), "response too large", 201),
    (Response(status=201, body=b"x" * (speedtest.BODY_LIMIT + 1)), "response too large", 201),
    (Response(error=TimeoutError(KEY)), "unreachable", 0),
    (Response(error=aiohttp.ClientError(KEY)), "unreachable", 0),
])
def test_run_failures_are_bounded_fixed_problems(response, why, status):
    s = session(response)
    with pytest.raises(forge.Problem) as error:
        asyncio.run(speedtest.run(s, URL, KEY))
    assert str(error.value) == why and error.value.status == status
    assert KEY not in str(error.value) and s.post.call_count == 1


@pytest.mark.parametrize("failure", [TimeoutError, aiohttp.ClientError])
def test_run_keeps_the_status_when_the_response_stream_fails(failure):
    response = Response(status=201)

    async def broken(_):
        yield b"partial"
        raise failure(KEY)

    response.iter_chunked = broken
    with pytest.raises(forge.Problem, match="unreachable") as error:
        asyncio.run(speedtest.run(session(response), URL, KEY))
    assert error.value.status == 201 and KEY not in str(error.value)


def test_run_refuses_bad_keys_and_bad_urls_without_echoing_them():
    s = session(Response(status=201))
    with pytest.raises(forge.Problem, match="token rejected"):
        asyncio.run(speedtest.run(s, URL, "bad\n" + KEY))
    s.post.assert_not_called()
    s.post.side_effect = ValueError(KEY)
    with pytest.raises(forge.Problem, match="invalid URL"):
        asyncio.run(speedtest.run(s, URL, KEY))


def test_invalidating_the_poller_fetches_next_cycle_without_changing_the_result(monkeypatch):
    monkeypatch.setattr(speedtest, "time", SimpleNamespace(monotonic=lambda: 1000.0))
    s = session(Response(LIVE))
    poller = speedtest.Poller()
    good = asyncio.run(poller.read(s, cfg()))
    asyncio.run(poller.read(s, cfg()))
    assert s.get.call_count == 1
    poller.invalidate()
    assert poller.state == good
    asyncio.run(poller.read(s, cfg()))
    assert s.get.call_count == 2


def test_invalidation_survives_an_older_read_finishing(monkeypatch):
    monkeypatch.setattr(speedtest, "time", SimpleNamespace(monotonic=lambda: 1000.0))
    poller = speedtest.Poller()

    async def go():
        entered, release = asyncio.Event(), asyncio.Event()

        async def read(*_):
            entered.set()
            await release.wait()
            return result()

        monkeypatch.setattr(speedtest, "latest", read)
        pending = asyncio.create_task(poller.read(Mock(), cfg()))
        await entered.wait()
        poller.invalidate()
        release.set()
        await pending
        assert poller._at == -float("inf")

    asyncio.run(go())


def test_poller_waits_between_fetches_warns_once_and_keeps_the_last_result(monkeypatch, caplog):
    clock = [1000.0]
    monkeypatch.setattr(speedtest.time, "monotonic", lambda: clock[0])
    s = session(Response(LIVE))
    poller = speedtest.Poller()
    good = asyncio.run(poller.read(s, cfg()))
    clock[0] += speedtest.EVERY - 1
    assert asyncio.run(poller.read(s, cfg())) == good and s.get.call_count == 1
    caplog.set_level(logging.INFO)
    for _ in range(2):
        clock[0] += speedtest.EVERY
        s.get.return_value = Response(status=500)
        assert asyncio.run(poller.read(s, cfg())) == speedtest.State(result(), "HTTP 500")
    mine = lambda: [r for r in caplog.records if r.name == "shazzzbot.speedtest"]
    assert [r.levelname for r in mine()] == ["WARNING"]
    clock[0] += speedtest.EVERY
    s.get.return_value = Response(status=404)
    assert asyncio.run(poller.read(s, cfg())) == speedtest.State()
    assert mine()[-1].getMessage() == "speedtest latest result recovered"
    assert speedtest.row(poller.state, AT, 12) == sysimage.Row("Speedtest", "no result yet")


def test_poller_starts_over_when_the_url_or_key_changes():
    s = session(Response(LIVE))
    poller = speedtest.Poller()
    asyncio.run(poller.read(s, cfg()))
    s.get.return_value = Response(status=500)
    assert asyncio.run(poller.read(s, cfg(key="other-" + KEY))) == speedtest.State(None, "HTTP 500")
    assert asyncio.run(poller.read(None, cfg(url=URL + "/x"))) == speedtest.State()


def test_known_result_text_and_mbps_conversion():
    row = speedtest.row(speedtest.State(result(at=AT - 2 * 3600)), AT, 12)
    assert row.cols == (f"{sysimage.DOWN} 117 Mbps", f"{sysimage.UP} \u200721 Mbps", "11 ms, 2h ago")
    assert row.text == "   ".join(row.cols) and row.level == row.dot == panel.FINE and not row.issues
    assert speedtest.row(speedtest.State(result(down=125_000)), AT, 12).cols[0] == f"{sysimage.DOWN} 1.0 Mbps"


@pytest.mark.parametrize("state,text,reason", [
    (speedtest.State(result(at=AT - 13 * 3600)), None, "no new result for 13h"),
    (speedtest.State(result("failed", None, None, None, AT - 3 * 3600)), "last test failed (3h ago)",
     "last test failed (3h ago)"),
    (speedtest.State(result("skipped", None, None, None, AT - 60)), "last test skipped (1m ago)",
     "last test skipped (1m ago)"),
    (speedtest.State(result(), "unreachable"), None, "unreachable"),
    (speedtest.State(None, "token rejected"), "token rejected", "token rejected")])
def test_warning_cases(state, text, reason):
    row = speedtest.row(state, AT, 12)
    assert row.dot == row.level == panel.WARNING and row.issues == ((panel.WARNING, f"Speedtest: {reason}"),)
    assert text is None and row.cols or row.text == text


@pytest.mark.parametrize("status", sorted(speedtest.RUNNING))
def test_a_running_test_is_fine(status):
    assert speedtest.row(speedtest.State(result(status, None, None, None)), AT + 99 * 86400, 12) == \
        sysimage.Row("Speedtest", "test running")


def test_a_future_time_reads_as_now():
    assert speedtest.row(speedtest.State(result(at=AT + 600)), AT, 12).cols[2] == "11 ms, 0s ago"


def worst():
    return speedtest.row(speedtest.State(result(down=1e15, up=1e15, ping=1e9, at=0.0), "response too large"),
                         speedtest.MAX_AGE - 3600, 12)


def test_worst_case_fits_every_view(monkeypatch):
    row = worst()
    value = f"{sysimage.DOWN} 999 Gbps   {sysimage.UP} 999 Gbps   9999 ms, 98d 23h ago"
    assert row.text == value
    card = sysimage.section("System", "", "", [row], None)
    text = view.text(card).description
    assert f"Speedtest  {sysimage.DOWN} 999 Gbps\n" in text and f"  {sysimage.UP} 999 Gbps\n" in text
    assert "  9999 ms, 98d 23h ago\n" in text and "Speedtest: response too large" in text
    assert all(len(line) <= panel.WIDTH + 3 for line in text.splitlines())
    rich = view.rich(card)
    field = next(f for f in rich.fields if f.name == "Speedtest")
    assert "9999 ms, 98d 23h ago" in field.value and len(field.value) <= 1024
    assert "Speedtest: response too large" in str(rich.to_dict())
    _, head, small = (f.font_variant(size=f.size * sysimage.K) for f in sysimage._fonts())
    layout = sysimage.layout([row], head, small)
    with Image.open(io.BytesIO(sysimage.render([row], now=123))) as image:
        assert layout.right_edges[0] <= image.width - 24
    drawn, words = [], []
    original, draw = sysimage._text, ImageDraw.ImageDraw.text
    monkeypatch.setattr(sysimage, "_text", lambda *a: drawn.append(a[4]) or original(*a))
    monkeypatch.setattr(ImageDraw.ImageDraw, "text",
                        lambda d, xy, t, *a, **k: words.append(t) or draw(d, xy, t, *a, **k))
    sysimage.render([row], now=123)
    assert value in drawn and any("Speedtest: response too large" in w for w in words)


def test_the_row_reaches_the_card_and_the_alerts_count(tmp_path):
    b = make_bot(tmp_path, speedtest_url=URL, speedtest_key=KEY)
    b._read_tasks = Mock(side_effect=lambda: asyncio.sleep(0, None))
    b._check_release = Mock(side_effect=lambda _repo: asyncio.sleep(0))
    b.speedtest.restore({"result": None, "error": "unreachable"}, b.cfg)
    sections = asyncio.run(b.collect())
    row = next(r for r in b._system if r.label == "Speedtest")
    assert row.issues == ((panel.WARNING, "Speedtest: unreachable"),)
    alerts = next(r for r in b._system if r.label == "Alerts")
    assert (panel.WARNING, "Speedtest: unreachable") in alerts.issues
    assert "Speedtest: unreachable" in str(view.text(sections[0]).to_dict())


def test_the_key_is_a_known_secret_and_never_in_the_model(tmp_path, monkeypatch):
    from shazzzbot import config
    monkeypatch.delenv("SPEEDTEST_KEY", raising=False)
    b = make_bot(tmp_path, speedtest_url=URL, speedtest_key=KEY)
    assert KEY in previewlog.secrets_of(b.cfg)
    assert KEY not in repr(config.model(b.cfg)) and config.model(b.cfg)["speedtest"]["url"] == URL


def test_the_run_key_is_a_known_secret_even_without_its_environment_variable(tmp_path, monkeypatch):
    from shazzzbot import config

    monkeypatch.delenv("SPEEDTEST_RUN_KEY", raising=False)
    key = "fixture-" + "manual-run-token"
    b = make_bot(tmp_path, speedtest_url=URL, speedtest_run_key=key)
    assert key in previewlog.secrets_of(b.cfg)
    assert key not in repr(config.model(b.cfg))


def test_a_captured_result_replays_in_the_preview(tmp_path, monkeypatch):
    import json

    from shazzzbot import previewcfg, previewdata
    from tests.test_previewdata import ROOT
    snap = json.loads((ROOT / "docs" / "demo" / "snapshots.json").read_text())["sets"]["helper"][0]
    toml = (ROOT / "docs" / "demo" / "demo.toml").read_text()
    result = {"down": 14.625e6, "up": 2.625e6, "ping": 11.4, "status": "completed", "at": snap["now"] - 13 * 3600}
    snap["speedtest"] = {"stale_hours": 12, "result": result, "error": None}
    _, preview = previewcfg.check(toml, previewcfg.BASE)
    monkeypatch.setattr(previewdata.unraid, "read", lambda _path: previewdata._array(snap["array"]))
    with previewdata.at(previewdata.Clock(snap["now"]), snap["cores"]):
        bot = previewdata.load(snap, preview, str(tmp_path))
        try:
            dumped = asyncio.run(previewdata.dump(bot))
        finally:
            bot.history.close()
            bot.app_history.close()
    assert dumped["speedtest"] == snap["speedtest"] and "speedtest.preview" not in json.dumps(dumped)
    output = asyncio.run(previewdata.render(json.dumps(snap), toml, images=False))
    for mode in ("text", "rich"):
        shown = json.dumps(output["frame"][mode])
        assert "117 Mbps" in shown and "Speedtest: no new result for 13h" in shown, mode


def test_collector_records_fetches_but_not_cache_hits_or_result_failure(monkeypatch):
    from unittest.mock import AsyncMock

    from shazzzbot.collectors import Runs

    async def go():
        runs, poller = Runs(), speedtest.Poller()
        fetch = AsyncMock(return_value=result("failed"))
        monkeypatch.setattr(speedtest, "latest", fetch)
        await poller.read(object(), cfg(), runs)
        recorded = runs.latest["speedtest"]
        assert recorded.error is None
        await poller.read(object(), cfg(), runs)
        await poller.read(None, cfg(), runs)
        assert runs.latest["speedtest"] is recorded
        fetch.assert_awaited_once()
        poller.invalidate()
        fetch.side_effect = forge.Problem("unreachable")
        await poller.read(object(), cfg(), runs)
        assert runs.latest["speedtest"].error == "Problem"

    asyncio.run(go())


@pytest.mark.parametrize("observed", [False, True])
def test_unexpected_collector_error_is_recorded_and_reraised(monkeypatch, observed):
    from unittest.mock import AsyncMock

    from shazzzbot.collectors import Runs

    runs, poller = Runs(), speedtest.Poller()
    error = RuntimeError("private")
    monkeypatch.setattr(speedtest, "latest", AsyncMock(side_effect=error))
    with pytest.raises(RuntimeError) as caught:
        asyncio.run(poller.read(object(), cfg(), runs if observed else None))
    assert caught.value is error
    if observed:
        assert runs.latest["speedtest"].error == "RuntimeError"
    assert "private" not in repr(runs.latest)
