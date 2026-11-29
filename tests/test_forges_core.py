import asyncio
import re
from unittest.mock import AsyncMock, patch

import pytest

from shazzzbot import forge, forges, panel, view
from tests.forgeskit import more_rows, rendered, setting
from tests.test_forge import AT, DATE, TOKEN, Response, api


@pytest.mark.parametrize("kind", ["github", "forgejo"])
def test_forge_provider_defaults_come_from_schema_and_keep_custom_semantics(monkeypatch, kind):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    raw = {"type": kind, "token_env": "TEST_FORGE_TOKEN", "repos": ["owner/repo"]}
    if kind == "forgejo":
        raw["url"] = "https://forge.example"
    result = forges.validate([raw])[0]
    assert result.name == forges.schema.default("forges", "name", discriminator=kind)
    assert result.show == tuple(forges.schema.default("forges", "show", discriminator=kind))
    assert result.latest == forges.schema.default("forges", "latest")
    assert result.pushes == "per_repo"
    assert result.pinned == () and result.filter == {} and result.system_row is False
    with pytest.raises(SystemExit) as error:
        forges.validate([{**raw, "token_en": "TEST_FORGE_TOKEN"}])
    assert "token_en" in str(error.value) and "token_env" in str(error.value)


@pytest.mark.parametrize("raw", [None, {}, "forges", 1, [{}, {}, {}, {}]])
def test_forge_collection_rejects_invalid_shapes_and_schema_count_limit(raw):
    with pytest.raises(SystemExit, match="forges"):
        forges.validate(raw)


def test_polls_are_cached_per_forge_and_locks_coalesce_concurrent_cycles(monkeypatch):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    now = [0.0]
    monkeypatch.setattr(forges.time, "monotonic", lambda: now[0])
    monitor = forges.Monitor(setting(show=("ci",)), 0)
    response = Response({"total_count": 1,
                         "workflow_runs": [{"status": "completed", "conclusion": "failure", "updated_at": DATE}]})
    session = api(response).session

    async def go():
        await asyncio.gather(monitor.refresh(session), monitor.refresh(session))
        assert session.get.call_count == 1 and monitor.ready
        now[0] = 59
        await monitor.refresh(session)
        assert session.get.call_count == 1
        now[0] = 60
        session.get.return_value = Response({"total_count": 0, "workflow_runs": []})
        await monitor.refresh(session)
        assert session.get.call_count == 2 and monitor.data["ci"][0].values == ("no runs",)
        await monitor.close()
    asyncio.run(go())


def test_enabled_items_only_and_instances_do_not_share_caches(monkeypatch):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monitor = forges.Monitor(setting("forgejo", ("issues",)), 0)
    session = api(Response({"open_issues_count": 3, "open_pr_counter": 1})).session
    asyncio.run(monitor.refresh(session))
    assert session.get.call_count == 1 and set(monitor.data) == {"issues"}
    assert session.get.call_args.args == ("https://forge.example/api/v1/repos/owner/repo",)
    assert forges.Monitor(setting("forgejo", ("issues",)), 1).data["issues"][0].values == ("checking",)


@pytest.mark.parametrize("response,text", [(Response(status=401), forges.AUTH), (Response(status=403), forges.AUTH),
                                         (Response(error=TimeoutError()), "timeout"),
                                         (Response(body=b"bad"), "invalid data"), (Response([]), "invalid data"),
                                         (Response({"total_count": 1, "workflow_runs": [None]}), "invalid data")])
def test_auth_timeouts_and_malformed_json_are_warning_rows_in_all_views(monkeypatch, response, text):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monitor = forges.Monitor(setting(show=("ci",)), 0)
    session = api(response).session
    asyncio.run(monitor.refresh(session))
    section = monitor.section(AT)
    assert section.issues and section.issues[0][0] == panel.WARNING
    assert text in view.text(section).description and text in str(view.rich(section).to_dict())
    assert view.image(section, now=AT).startswith(b"\x89PNG")
    assert TOKEN not in repr(section)


def test_missing_token_after_startup_is_auth_failed_without_network(monkeypatch):
    monkeypatch.delenv("TEST_FORGE_TOKEN", raising=False)
    monitor = forges.Monitor(setting(), 0)
    session = api().session
    asyncio.run(monitor.refresh(session))
    assert all(rows[0].values == (forges.AUTH,) for rows in monitor.data.values())
    assert forges.AUTH in view.text(monitor.section()).description
    session.get.assert_not_called()


def test_unexpected_provider_errors_are_isolated_without_logging_secrets(monkeypatch, caplog):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monitor = forges.Monitor(setting(show=("ci",)), 0)
    monitor.client.ci = AsyncMock(side_effect=RuntimeError(TOKEN))
    asyncio.run(monitor.refresh(api().session))
    assert "RuntimeError" in caplog.text and TOKEN not in caplog.text
    assert monitor.data["ci"][0].values == ("could not read (invalid data)",)


def test_poll_startup_wait_is_bounded_and_background_work_is_owned(monkeypatch):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    clock = [0.0]
    monkeypatch.setattr(forges.time, "monotonic", lambda: clock[0])
    monitor = forges.Monitor(setting(show=("ci",)), 0)
    session = api(Response({"total_count": 0, "workflow_runs": []})).session

    async def go():
        first = monitor.start(session)
        assert first is not None and monitor.start(session) is None
        await first
        await forges.poll([monitor], session, 0)
        assert session.get.call_count == 1
        clock[0] = 60
        await forges.poll([monitor], session, 0)
        await monitor.task
        assert session.get.call_count == 2
        fresh = forges.Monitor(setting(show=("ci",)), 1)
        await forges.poll([fresh], session, 1)
        assert fresh.ready
        await fresh.close()
        clock[0] = 120
        entered = asyncio.Event()
        async def pending(*_):
            entered.set()
            await asyncio.Future()
        monitor._one = pending
        await forges.poll([monitor], session, 0)
        await entered.wait()
        await monitor.close()
        assert monitor.task.cancelled()
    asyncio.run(go())


def test_all_items_render_with_ages_units_and_issue_footers_in_every_view(monkeypatch):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monitor = forges.Monitor(setting("forgejo", ("ci", "jobs", "vitals", "pushes", "issues")), 2)
    monitor.data = {
        "ci": (forge.Entry("owner/repo", ("fail",), AT, panel.CRITICAL),),
        "jobs": (forge.Entry("owner/repo", ("online", "running"), AT),
                 forge.Entry("owner/repo", ("offline", "queued"), AT, panel.WARNING),
                 forge.Entry("owner/busy", ("busy",))),
        "vitals": (forge.Entry("Forge", ("up", "13.0.2", "12 ms")),),
        "pushes": (forge.Entry("owner/repo abcdef0", ("a commit",), AT),),
        "issues": (forge.Entry("owner/repo", ("3", "2")),),
    }
    section = monitor.section(AT + 2520)
    assert section.key == "forge_2" and section.title == "Forgejo"
    assert {level for level, _ in section.issues} == {panel.WARNING, panel.CRITICAL}
    assert all("Forgejo" in reason and "forge.example" not in reason for _, reason in section.issues)
    text = view.text(section).description
    rich = str(view.rich(section).to_dict())
    for value in ("fail", "online", "offline", "busy", "13.0.2", "12 ms", "abcdef0", "a commit", "42m ago"):
        assert value in text and value in rich
    assert all(len(line) <= panel.WIDTH + 3 for line in text.splitlines() if not line.startswith(("**", "```")))
    assert view.image(section, now=AT).startswith(b"\x89PNG")
    assert monitor.section(AT - 1).parts[0].rows[1][1][-1] == "-"
    assert forges.group("forge_2") == "forges" and forges.group("system") == "system"


def test_per_repo_pushes_keep_all_commits_in_rich_image_and_use_combined_text(monkeypatch):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    cfg = forges.Settings("github", "https://forge.example", "TEST_FORGE_TOKEN",
                          tuple(f"owner/repo{repo}" for repo in range(5)), ("pushes",))
    monitor = forges.Monitor(cfg, 0)
    monitor.data["pushes"] = tuple(forge.Entry(f"owner/repo{repo} {repo}{index}abcde", (f"message-{repo}-{index}",), AT)
                                   for repo in range(5) for index in range(3))
    section = monitor.section(AT + 60)
    assert len(view._live(section, "embed")) == len(view._live(section, "image")) == 5
    text_parts = view._live(section, "text")
    assert len(text_parts) == 1 and text_parts[0].heading == "Pushes"
    assert len(text_parts[0].rows) == 7 and text_parts[0].rows[-1][0] == panel.MORE
    text = view.text(section).description
    image = rendered(section, "image")
    for repo in range(5):
        for index in range(3):
            message = f"message-{repo}-{index}"
            assert (message in text) == (repo * 3 + index < 5)
            assert message in str(view.rich(section).to_dict()) and message in image
    assert view.image(section, now=AT).startswith(b"\x89PNG")


@pytest.mark.parametrize("kind", ["forgejo", "github"])
@pytest.mark.parametrize("status", [409, 500])
@pytest.mark.parametrize("mode", ["text", "rich", "image"])
def test_empty_repository_conflicts_are_normal_but_server_errors_remain_alerts(monkeypatch, kind, status, mode):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monitor = forges.Monitor(setting(kind, ("pushes",)), 0)
    session = api(Response(status=status)).session
    asyncio.run(monitor.refresh(session))
    section = monitor.section(AT)
    level = panel.FINE if status == 409 else panel.WARNING
    assert monitor.data["pushes"][0].level == level
    assert monitor.summary() == (level, "1 repo")
    output = rendered(section, mode)
    if status == 409:
        assert not section.issues and ("no pushes" if mode == "text" else "no commits") in output
        assert "409" not in output and view.ISSUES not in output
    else:
        assert section.issues == [(panel.WARNING,
            f"{monitor.client.label} Pushes: owner/repo could not read (HTTP 500)")]
        assert "500" in output and view.ISSUES in output
    session.get.assert_called_once()


@pytest.mark.parametrize("mode", ["text", "rich", "image"])
@pytest.mark.parametrize("name", ["", "Home Forge", "https://forge.example"])
def test_names_hide_endpoint_addresses_and_push_rows_only_show_sha(monkeypatch, mode, name):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    cfg = forges.Settings("forgejo", "https://forge.example", "TEST_FORGE_TOKEN", ("owner/repo",),
                          ("pushes",), name)
    monitor = forges.Monitor(cfg, 0)
    monitor.data["pushes"] = (forge.Entry("owner/repo abcdef0", ("a commit",), AT),)
    section = monitor.section(AT + 60)
    output = rendered(section, mode)
    assert "forge.example" not in output and "https://" not in output
    assert section.title == ("Forgejo" if not name else "[redacted]" if name.startswith("https://") else name)
    part = view._live(section, "embed" if mode == "rich" else mode)[0]
    if mode == "text":
        assert part.heading == "Pushes" and part.rows[0][1] == ("Repo", "SHA", "Commit", "Age")
        assert part.rows[1][1] == ("repo", "abcdef0", "a commit", "1m ago")
    else:
        assert part.heading == "Pushes - repo"
        assert part.rows[0][1] == ("SHA", "Commit", "Age")
        assert part.rows[1][1] == ("abcdef0", "a commit", "1m ago")
    assert "abcdef0" in output and "a commit" in output


@pytest.mark.parametrize("mode", ["text", "rich", "image"])
@pytest.mark.parametrize("response,state", [(Response(error=TimeoutError()), "could not read (timeout)"),
                                         (Response(length=forge.BODY_LIMIT + 1),
                                          "could not read (response too large)"),
                                         (Response({"total_count": 1, "workflow_runs": [{"status": "failure"}]}),
                                          "fail")])
def test_ci_alerts_have_forge_names_and_states_without_age_placeholders(monkeypatch, mode, response, state):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monitor = forges.Monitor(setting("forgejo", ("ci",)), 0)
    asyncio.run(monitor.refresh(api(response).session))
    section = monitor.section(AT)
    expected = f"Forgejo CI: owner/repo {state}"
    assert section.issues == [(panel.CRITICAL if state == "fail" else panel.WARNING, expected)]
    output = rendered(section, mode)
    assert "CI" in output and "forge.example" not in output
    assert not section.issues[0][1].endswith(" -")


@pytest.mark.parametrize("mode", ["text", "rich", "image"])
def test_long_ages_are_days_in_every_view(monkeypatch, mode):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monitor = forges.Monitor(setting(show=("ci",)), 0)
    monitor.data["ci"] = (forge.Entry("owner/repo", ("pass",), AT),)
    output = rendered(monitor.section(AT + 258 * 3600 + 19 * 60), mode)
    assert "10d 18h ago" in output and "258h" not in output


def test_system_summary_uses_only_cached_data_and_the_worst_enabled_item():
    from shazzzbot.forge import Entry
    from shazzzbot.panel import CRITICAL, FINE, WARNING

    monitor = forges.Monitor(setting(), 0)
    assert monitor.summary() == (FINE, "checking")
    monitor.ready = True
    monitor.data = {"ci": (Entry("one", ("pass",)), Entry("two", ("fail",), level=CRITICAL),
                            Entry("three", ("fail",), level=CRITICAL))}
    assert monitor.summary() == (CRITICAL, "1 repo: 1 passing, 2 failing")
    monitor.data = {"ci": (Entry("one", ("running",)), Entry("two", ("cancelled",)), Entry("three", ("no runs",)))}
    assert monitor.summary() == (FINE, "1 repo: 1 running, 1 cancelled, 1 without runs")
    monitor.data = {"vitals": (Entry("Forge", ("degraded", "13.0.2", "5 ms"), level=WARNING),)}
    assert monitor.summary() == (WARNING, "1 repo")
    monitor.data = {"vitals": (Entry("Forge", ("unreachable", "-", "9 ms"), level=CRITICAL),),
                    "ci": (Entry("one", ("could not read (timeout)",), level=WARNING),)}
    assert monitor.summary() == (CRITICAL, "unreachable")
    monitor.data = {"ci": (Entry("one", ("could not read (unreachable)",), level=WARNING),
                            Entry("two", ("could not read (timeout)",), level=WARNING))}
    assert monitor.summary() == (CRITICAL, "unreachable")
    monitor.data = {}
    assert monitor.summary() == (FINE, "1 repo")


@pytest.mark.parametrize("mode", ["text", "rich"])
def test_repository_cap_with_three_maximum_forges_obeys_discord_limits(maximum_forge_sections, mode):
    from shazzzbot.boards import pack

    embeds = [getattr(view, mode)(section) for section in maximum_forge_sections]
    assert len(embeds) == 3
    for section in maximum_forge_sections:
        parts = view._live(section, "embed" if mode == "rich" else "text")
        pushes = [part for part in parts if part.heading.startswith("Pushes - ")]
        if mode == "text":
            assert pushes == []
            combined = next(part for part in parts if part.heading == "Pushes")
            assert len(combined.rows) == 7 and combined.rows[-1][0] == panel.MORE
            assert sum(level != panel.MORE for level, _ in combined.rows[1:]) == 5
        else:
            assert len(pushes) == 10 and all(len(part.rows) == 4 for part in pushes)
        for heading in ("CI", "Open issues and PRs"):
            rows = next(part for part in parts if part.heading == heading).rows
            assert len(rows) == 11 and all(level != panel.MORE for level, _ in rows)
        runs = next(part.rows for part in parts if part.heading == "Recent runs")
        assert len(runs) == 7 and runs[-1][0] == panel.MORE
        assert sum(level != panel.MORE for level, _ in runs[1:]) == 5
        jobs = next(part.rows for part in parts if part.heading == "Jobs")
        assert len(jobs) == 5 and jobs[-1] == (panel.MORE, ("10 additional jobs not visible", "", "", ""))
    for section, embed in zip(maximum_forge_sections, embeds):
        output = str(embed.to_dict())
        if mode == "text":
            for heading in ("CI", "Open issues and PRs"):
                block = embed.description.partition(f"**{heading}**\n")[2].split("**", 1)[0]
                part = next(p for p in section.parts if p.heading == heading)
                assert all(cells[0] in block for _, cells in part.rows[1:]), (heading, block)
        for repo in (cells[0] for _, cells in next(p for p in section.parts if p.heading == "CI").rows[1:]):
            assert repo in output
        assert len(embed) <= 6000 and len(embed.description or "") <= 4096 and len(embed.fields) <= 25
        assert len(embed.title) == 64 and len(embed.footer.text) <= 2048
        assert "fail" in str(embed.to_dict()) and view.ISSUES in str(embed.to_dict())
        assert all(len(field.name) <= 256 and len(field.value) <= 1024 for field in embed.fields)
        if mode == "text":
            lines = re.sub(r"\x1b\[[0-9;]*m", "", embed.description).splitlines()
            assert all(len(line) <= panel.WIDTH + 3 for line in lines if not line.startswith(("**", "```")))
    packets = pack(embeds)
    assert [embed for packet in packets for embed in packet] == embeds
    assert all(len(packet) <= 10 and sum(map(len, packet)) <= 6000 for packet in packets)


def test_latest_five_image_layout_bounds_each_feature_without_allocating_canvases(maximum_forge_sections, monkeypatch):
    class Measured(Exception):
        pass

    for section in maximum_forge_sections:
        canvases = []

        def measure(mode, size, *_args, canvases=canvases, **_kwargs):
            canvases.append((mode, size))
            raise Measured

        with monkeypatch.context() as context, patch.object(view, "boxes", wraps=view.boxes) as boxes:
            context.setattr(view.Image, "new", measure)
            context.setattr(view, "placeholder", lambda *_args, **_kwargs: pytest.fail("valid forge needs real image"))
            with pytest.raises(Measured):
                view.image(section, now=AT)
        mode, (width, height) = canvases[0]
        assert mode == "RGB" and view.K == 2
        assert width >= view.MIN_W and height > 0
        assert view._image_bytes(width, height) < view.renderbudget.RENDER_BUDGET
        parts = boxes.call_args.args[0]
        pushes = [part for part in parts if part.heading.startswith("Pushes - ")]
        assert len(pushes) == 10 and all(len(part.rows) == 4 for part in pushes)
        for heading in ("CI", "Open issues and PRs"):
            rows = next(part for part in parts if part.heading == heading).rows
            assert len(rows) == 11 and all(level != panel.MORE for level, _ in rows)
        runs = next(part.rows for part in parts if part.heading == "Recent runs")
        assert len(runs) == 7 and runs[-1][0] == panel.MORE
        assert sum(level != panel.MORE for level, _ in runs[1:]) == 5
        jobs = next(part.rows for part in parts if part.heading == "Jobs")
        assert len(jobs) == 5 and jobs[-1] == (panel.MORE, ("10 additional jobs not visible", "", "", ""))
        issue_rows = next(part.rows for part in parts if part.heading == view.ISSUES)
        assert sum(level > panel.FINE for level, _ in issue_rows) == 5
        assert sum(level == panel.MORE for level, _ in issue_rows) == 1


@pytest.mark.parametrize("kind", ["ci", "runs", "pushes", "issues"])
@pytest.mark.parametrize("latest", [1, 3, 5])
def test_repo_tables_keep_config_order_while_runs_use_stable_activity_order(kind, latest, monkeypatch):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    repos = ("o/old", "o/tie1", "o/tie2", "o/new", "o/empty1", "o/empty2")
    settings = forges.Settings("forgejo", "https://forge.example", "TEST_FORGE_TOKEN", repos, (kind,), latest=latest)
    monitor = forges.Monitor(settings, 0)
    times = (AT - 30, AT - 20, AT - 20, AT - 10, None, None)
    entries = []
    for repo, at in zip(repos, times):
        values = ("pass",) if kind == "ci" else ("Tests #1", "pass") if kind == "runs" else ("1", "2")
        if kind == "pushes":
            entries.extend(forge.Entry(f"{repo} {index:07x}", ("commit",), at) for index in range(3))
        else:
            entries.append(forge.Entry(repo, values, at, finished=AT))
    monitor.data[kind] = tuple(entries)
    section = monitor.section(AT)
    expected = ["new", "tie1", "tie2", "old", "empty1"][:latest] if kind == "runs" else [
        "old", "tie1", "tie2", "new", "empty1", "empty2"]
    if kind == "pushes":
        pushes = [part for part in section.parts if part.heading.startswith("Pushes - ")]
        assert [part.heading for part in pushes] == [f"Pushes - {repo}" for repo in expected]
        assert all(len(part.rows) == 4 and part.only == "embed image" for part in pushes)
        text_part = next(part for part in view._live(section, "text") if part.heading == "Pushes")
        assert text_part.rows[0][1] == ("Repo", "SHA", "Commit", "Age")
        assert sum(level != panel.MORE for level, _ in text_part.rows[1:]) == latest
        assert text_part.rows[-1][0] == panel.MORE
    else:
        assert [cells[0] for level, cells in section.parts[0].rows[1:] if level != panel.MORE] == expected
    hidden = len(repos) - latest
    noun = "run" if kind == "runs" else "repo"
    noun += "s" if hidden != 1 else ""
    assert more_rows(section.parts) == ([f"{hidden} additional {noun} not visible"] if kind == "runs" else [])
    assert monitor.data[kind] == tuple(entries)


def test_push_groups_keep_config_order_and_include_empty_repositories(monkeypatch):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    cfg = forges.Settings("github", "https://forge.example", "TEST_FORGE_TOKEN", ("o/one", "o/two", "o/empty"),
                          ("pushes",), latest=2)
    monitor = forges.Monitor(cfg, 0)
    monitor.data["pushes"] = (forge.Entry("o/one 0000000", ("old",), AT - 50),
                              forge.Entry("o/one 0000001", ("new",), AT),
                              forge.Entry("o/two 0000002", ("middle",), AT - 10),
                              forge.Entry("o/empty", ("no commits",)))
    section = monitor.section(AT)
    assert [part.heading for part in view._live(section, "embed")] == [
        "Pushes - one", "Pushes - two", "Pushes - empty"]
    assert more_rows(section.parts) == []


def test_all_repo_failures_feed_issues_while_runs_keep_the_activity_cap(monkeypatch):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    cfg = forges.Settings("forgejo", "https://forge.example", "TEST_FORGE_TOKEN", ("o/old", "o/new"),
                          ("ci", "runs", "pushes"), latest=1)
    monitor = forges.Monitor(cfg, 0)
    monitor.ready = True
    monitor.data = {
        "ci": (forge.Entry("o/old", ("fail",), AT - 100, panel.CRITICAL),
               forge.Entry("o/new", ("pass",), AT)),
        "runs": (forge.Entry("o/new", ("Tests #1", "pass"), AT),
                 forge.Entry("o/old", ("could not read (timeout)",), level=panel.WARNING)),
        "pushes": (forge.Entry("o/old", ("could not read (timeout)",), level=panel.WARNING),
                   forge.Entry("o/new abcdef0", ("commit",), AT)),
    }
    section = monitor.section(AT)
    assert section.issues_limit == 5 and len(section.issues) == 3
    assert section.issues == [(panel.CRITICAL, "Forgejo CI: o/old fail"),
                              (panel.WARNING, "Forgejo Recent runs: o/old could not read (timeout)"),
                              (panel.WARNING, "Forgejo Pushes: o/old could not read (timeout)")]
    assert monitor.summary() == (panel.CRITICAL, "2 repos: 1 passing, 1 failing")
    assert [cells[0] for _, cells in section.parts[0].rows[1:]] == ["old", "new"]
    assert len(section.parts[1].rows) == 3 and section.parts[1].rows[-1][0] == panel.MORE
    assert [part.heading for part in section.parts if part.heading.startswith("Pushes - ")] == [
        "Pushes - old", "Pushes - new"]
    assert more_rows(section.parts) == ["1 additional run not visible"]
