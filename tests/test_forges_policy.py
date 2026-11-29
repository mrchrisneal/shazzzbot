import asyncio
import re
from unittest.mock import patch

import pytest

from shazzzbot import forge, forges, panel, view
from tests.forgeskit import more_rows, rendered, setting
from tests.test_forge import AT, DATE, TOKEN, Response, api


@pytest.mark.parametrize("kind", ["ci", "issues", "pushes"])
def test_filters_precede_pins_and_all_remaining_repos_follow_tracked_order(monkeypatch, kind):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    repos = ["o/first", "o/second", "o/new", "o/empty", "o/tie"]
    cfg = forges.validate([{"type": "forgejo", "url": "https://forge.example", "token_env": "TEST_FORGE_TOKEN",
                            "repos": repos, "show": [kind], "latest": 3, "pinned": ["O/SECOND", "O/FIRST"],
                            "filter": {kind: ["O/TIE", "O/EMPTY", "O/NEW", "O/SECOND"]}}])[0]
    monitor = forges.Monitor(cfg, 0)
    dates = {"o/first": AT + 100, "o/second": None, "o/new": AT, "o/empty": None, "o/tie": AT}
    entries = []
    for repo in reversed(repos):
        if kind == "pushes":
            entries.extend(forge.Entry(f"{repo} {index:07x}", ("commit",), dates[repo]) for index in range(3))
        else:
            entries.append(forge.Entry(repo, ("pass",) if kind == "ci" else ("1", "2"), dates[repo]))
    monitor.data[kind] = tuple(entries)
    section = monitor.section(AT + 200)
    expected = ["second", "new", "empty", "tie"]
    if kind == "pushes":
        pushes = [part for part in section.parts if part.heading.startswith("Pushes - ")]
        assert [part.heading for part in pushes] == [f"Pushes - {repo}" for repo in expected]
        assert all(len(part.rows) == 4 for part in pushes)
    else:
        assert [cells[0] for level, cells in section.parts[0].rows[1:] if level != panel.MORE] == expected
    assert more_rows(section.parts) == []
    assert monitor.data[kind] == tuple(entries)


@pytest.mark.parametrize("kind", ["ci", "issues", "pushes", "runs", "jobs"])
def test_no_hidden_entries_means_no_summary_and_default_filter_keeps_everything(monkeypatch, kind):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    repos = ("o/one", "o/two")
    cfg = forges.Settings("forgejo", "https://forge.example", "TEST_FORGE_TOKEN", repos, (kind,))
    monitor = forges.Monitor(cfg, 0)
    values = {"ci": ("pass",), "runs": ("Tests #1", "pass"), "jobs": ("build", "running")}.get(kind, ("1", "2"))
    monitor.data[kind] = tuple(forge.Entry(f"{repo} abcdef0" if kind == "pushes" else repo, values) for repo in repos)
    section = monitor.section(AT)
    assert more_rows(section.parts) == []
    if kind == "pushes":
        assert [part.heading for part in view._live(section, "embed")] == ["Pushes - one", "Pushes - two"]
    else:
        assert [cells[0] for _, cells in section.parts[0].rows[1:]] == ["one", "two"]


def test_filtered_failures_are_excluded_and_monitored_failures_remain_visible(monkeypatch):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    repos = ("o/excluded", "o/hidden", "o/new")
    cfg = forges.Settings("forgejo", "https://forge.example", "TEST_FORGE_TOKEN", repos, ("ci",), latest=1,
                          filter={"ci": ("o/hidden", "o/new")})
    monitor = forges.Monitor(cfg, 0)
    monitor.data["ci"] = (forge.Entry("o/excluded", ("fail",), AT, panel.CRITICAL),
                          forge.Entry("o/hidden", ("fail",), AT - 10, panel.CRITICAL),
                          forge.Entry("o/new", ("pass",), AT))
    section = monitor.section(AT)
    assert section.issues == [(panel.CRITICAL, "Forgejo CI: o/hidden fail")]
    assert [cells[0] for _, cells in section.parts[0].rows[1:]] == ["hidden", "new"]
    assert more_rows(section.parts) == []


def test_per_feature_filters_avoid_unneeded_requests_and_preserve_the_runs_cache(monkeypatch):
    from tests.test_forgeruns import run

    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    raw = {"type": "forgejo", "url": "https://forge.example", "token_env": "TEST_FORGE_TOKEN",
           "repos": ["o/a", "o/b", "o/c", "o/unused"], "show": ["ci", "runs", "pushes", "issues"],
           "pinned": ["o/a"], "latest": 2,
           "filter": {"ci": ["o/b"], "runs": ["o/b"], "pushes": ["o/a"], "issues": ["o/c"]}}
    monitor = forges.Monitor(forges.validate([raw])[0], 0)
    session = api().session
    def response(url, **_kwargs):
        if url.endswith("/repos/o/b/actions/runs"):
            return Response({"total_count": 1, "workflow_runs": [run()]})
        if url.endswith("/repos/o/a/commits"):
            return Response([{"sha": "a" * 40, "commit": {"message": "commit", "committer": {"date": DATE}}}])
        assert url.endswith("/repos/o/c")
        return Response({"open_issues_count": 3, "open_pr_counter": 1, "updated_at": DATE})
    session.get.side_effect = response
    asyncio.run(monitor.refresh(session))
    assert session.get.call_count == 3
    assert {call.args[0] for call in session.get.call_args_list} == {
        "https://forge.example/api/v1/repos/o/b/actions/runs", "https://forge.example/api/v1/repos/o/a/commits",
        "https://forge.example/api/v1/repos/o/c"}
    assert [entry.name for entry in monitor.data["ci"]] == ["o/b"]
    assert [entry.name for entry in monitor.data["runs"]] == ["o/b"]
    assert [entry.name for entry in monitor.data["issues"]] == ["o/c"]
    section = monitor.section(AT + 100)
    assert not section.issues and more_rows(section.parts) == []
    assert [part.heading for part in section.parts if part.heading.startswith("Pushes - ")] == ["Pushes - a"]


def test_real_refresh_keeps_raw_repo_identity_when_display_redaction_collides(monkeypatch):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    pinned, other = TOKEN + "/repo", "forge.example/repo"
    cfg = forges.Settings("forgejo", "https://forge.example", "TEST_FORGE_TOKEN", (pinned, other), ("ci",),
                          latest=1, pinned=(pinned,))
    monitor = forges.Monitor(cfg, 0)
    async def ci(client, repo):
        return [forge.Entry(client.text(repo, 210), ("pass" if repo == pinned else "fail",),
                            AT - 10 if repo == pinned else AT, panel.FINE if repo == pinned else panel.CRITICAL)]
    monitor.client.ci = ci
    asyncio.run(monitor.refresh(api().session))
    assert monitor.data["ci"][0].name == monitor.data["ci"][1].name == "[redacted]/repo"
    section = monitor.section(AT)
    assert section.parts[0].rows[1][1][1] == "pass"
    assert section.issues == [(panel.CRITICAL, "Forgejo CI: [redacted]/repo fail")]
    assert more_rows(section.parts) == []
    assert TOKEN not in repr(section) and "forge.example" not in repr(section)


@pytest.mark.parametrize("state", ["checking", forges.AUTH])
def test_global_startup_and_auth_rows_survive_repo_filters_and_pins(monkeypatch, state):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    cfg = forges.Settings("forgejo", "https://forge.example", "TEST_FORGE_TOKEN", ("o/a", "o/b"),
                          ("ci", "runs", "pushes", "issues"), latest=1, pinned=("o/a",),
                          filter={"ci": ("o/b",), "runs": ("o/b",), "pushes": ("o/b",), "issues": ("o/b",)})
    monitor = forges.Monitor(cfg, 0)
    session = api().session
    if state == forges.AUTH:
        monkeypatch.delenv("TEST_FORGE_TOKEN")
        asyncio.run(monitor.refresh(session))
    section = monitor.section(AT)
    for part in section.parts:
        expected = panel.clip(state, 9) if part.only == "text" and part.heading == "Recent runs" else state
        assert all(expected in " ".join(cells) for level, cells in part.rows[1:] if level != panel.MORE)
    assert len(section.parts) == 6 and all(len(part.rows) == 2 for part in section.parts)
    assert len(view._live(section, "text")) == len(view._live(section, "embed")) == (5 if state == forges.AUTH else 4)
    assert more_rows(section.parts) == []
    assert len(section.issues) == (4 if state == forges.AUTH else 0)
    if state == forges.AUTH:
        assert all(state in reason for _, reason in section.issues)
        assert state in view.text(section).description and state in str(view.rich(section).to_dict())
        assert state in rendered(section, "image")
    session.get.assert_not_called()


@pytest.mark.parametrize("mode", ["text", "rich", "image"])
def test_pins_and_filters_show_every_monitored_repo_in_every_render(monkeypatch, mode):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    cfg = forges.Settings("forgejo", "https://forge.example", "TEST_FORGE_TOKEN", ("o/pin", "o/new", "o/excluded"),
                          ("ci",), latest=1, pinned=("o/pin",), filter={"ci": ("o/pin", "o/new")})
    monitor = forges.Monitor(cfg, 0)
    monitor.data["ci"] = (forge.Entry("o/new", ("pass",), AT), forge.Entry("o/pin", ("pass",), AT - 50),
                          forge.Entry("o/excluded", ("pass",), AT + 10))
    section = monitor.section(AT)
    assert section.parts[0].rows[1][1][0] == "pin"
    assert more_rows(section.parts) == []
    if mode == "image":
        with patch.object(view, "_rows", wraps=view._rows) as draws:
            assert view.image(section, now=AT).startswith(b"\x89PNG")
        output = " ".join(" ".join(cells) for call in draws.call_args_list for _, cells in call.args[1].rows)
    else:
        embed = getattr(view, mode)(section)
        output = (embed.description or "") + " " + " ".join(field.name + " " + field.value for field in embed.fields)
    output = " ".join(re.sub(r"\x1b\[[0-9;]*m", "", output).replace("`", "").split())
    assert "pin" in output and "new" in output and "excluded" not in output
    assert "additional repo" not in output


@pytest.mark.parametrize("kind", ["ci", "issues", "pushes"])
def test_pins_follow_the_pinned_list_order_before_all_other_repos(monkeypatch, kind):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    repos = ("o/first", "o/newest", "o/last")
    cfg = forges.Settings("forgejo", "https://forge.example", "TEST_FORGE_TOKEN", repos, (kind,), latest=2,
                          pinned=("o/last", "o/first"))
    monitor = forges.Monitor(cfg, 0)
    values = ("pass",) if kind == "ci" else ("1", "2")
    monitor.data[kind] = tuple(forge.Entry(repo + " abcdef0" if kind == "pushes" else repo, values, at)
                              for repo, at in (("o/newest", AT), ("o/first", AT - 10), ("o/last", None)))
    section = monitor.section(AT)
    if kind == "pushes":
        assert [part.heading for part in section.parts if part.heading.startswith("Pushes - ")] == [
            "Pushes - last", "Pushes - first", "Pushes - newest"]
    else:
        names = [cells[0] for level, cells in section.parts[0].rows[1:] if level != panel.MORE]
        assert names == ["last", "first", "newest"]
    assert more_rows(section.parts) == []


@pytest.mark.parametrize("kind", ["ci", "pushes"])
def test_manual_sanitized_names_match_their_unambiguous_repo_without_exposing_the_host(monkeypatch, kind):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    repo = "forge.example/private"
    cfg = forges.Settings("forgejo", "https://forge.example", "TEST_FORGE_TOKEN", (repo, "safe/repo"), (kind,),
                          latest=1, pinned=(repo,), filter={kind: (repo,)})
    monitor = forges.Monitor(cfg, 0)
    monitor.data[kind] = (forge.Entry("[redacted]/private abcdef0" if kind == "pushes" else "[redacted]/private",
                                     ("pass",), AT - 10),
                          forge.Entry("safe/repo abcdef0" if kind == "pushes" else "safe/repo", ("pass",), AT))
    section = monitor.section(AT)
    assert "[redacted]/private" in repr(section)
    assert "forge.example" not in repr(section) and "safe/repo" not in repr(section)
    assert more_rows(section.parts) == []


@pytest.mark.parametrize("state", ["pass", "running", "cancelled"])
@pytest.mark.parametrize("latest", [1, 5])
@pytest.mark.parametrize("newest_first", [False, True])
def test_latest_workflow_state_clears_old_alerts_and_summary_without_rewriting_history(
        monkeypatch, state, latest, newest_first):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    cfg = forges.Settings("forgejo", "https://forge.example", "TEST_FORGE_TOKEN", ("o/repo",), ("runs",),
                          latest=latest)
    monitor = forges.Monitor(cfg, 0)
    monitor.ready = True
    old = forge.Entry("o/repo", ("Tests #1", "fail"), AT - 100, panel.CRITICAL, AT - 90)
    new = forge.Entry("o/repo", ("Tests #2", state), AT)
    entries = (new, old) if newest_first else (old, new)
    monitor.data["runs"] = entries
    section = monitor.section(AT + 10)
    assert not section.issues and monitor.summary() == (panel.FINE, "1 repo")
    rows = section.parts[0].rows[1:]
    visible = [(level, cells[1], cells[2]) for level, cells in rows if level != panel.MORE]
    expected = [(panel.FINE, "Tests #2", state), (panel.CRITICAL, "Tests #1", "fail")]
    assert visible == expected[:latest]
    assert more_rows(section.parts) == (["1 additional run not visible"] if latest == 1 else [])
    assert monitor.data["runs"] == entries


@pytest.mark.parametrize("at", [None, AT])
@pytest.mark.parametrize("first_state", ["pass", "fail"])
def test_equal_or_unknown_workflow_times_keep_the_first_run_as_the_current_state(monkeypatch, at, first_state):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monitor = forges.Monitor(setting(show=("runs",)), 0)
    monitor.ready = True
    first_level = panel.CRITICAL if first_state == "fail" else panel.FINE
    second_state, second_level = ("pass", panel.FINE) if first_state == "fail" else ("fail", panel.CRITICAL)
    monitor.data["runs"] = (forge.Entry("owner/repo", ("Tests #11", first_state), at, first_level),
                            forge.Entry("owner/repo", ("Tests #10", second_state), at, second_level))
    section = monitor.section(AT + 10)
    assert monitor.summary() == (first_level, "1 repo")
    assert section.issues == ([(panel.CRITICAL, "GitHub Recent runs: owner/repo Tests #11 fail")]
                              if first_state == "fail" else [])
    assert len(section.parts[0].rows) == 3


def test_workflow_names_are_grouped_before_display_clipping_and_only_the_last_run_number_is_removed(monkeypatch):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monitor = forges.Monitor(setting(show=("runs",)), 0)
    monitor.ready = True
    failed_workflow = "W" * 63 + "A"
    passed_workflow = "W" * 63 + "B"
    monitor.data["runs"] = (
        forge.Entry("owner/repo", (failed_workflow + " #1000000000", "fail"), AT - 20, panel.CRITICAL),
        forge.Entry("owner/repo", (passed_workflow + " #1000000000", "pass"), AT),
        forge.Entry("owner/repo", ("Tests # nightly #1", "fail"), AT - 10, panel.CRITICAL),
        forge.Entry("owner/repo", ("Tests # nightly #2", "pass"), AT))
    section = monitor.section(AT + 10)
    assert section.issues == [(panel.CRITICAL,
        f"GitHub Recent runs: owner/repo {failed_workflow} #1000000000 fail")]
    assert monitor.summary() == (panel.CRITICAL, "1 repo")
    assert len(section.parts[0].rows) == 5


def test_a_current_failed_workflow_hidden_by_the_activity_limit_remains_an_alert(monkeypatch):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    cfg = forges.Settings("forgejo", "https://forge.example", "TEST_FORGE_TOKEN", ("o/repo",), ("runs",), latest=1)
    monitor = forges.Monitor(cfg, 0)
    monitor.ready = True
    monitor.data["runs"] = (forge.Entry("o/repo", ("Tests #1", "pass"), AT - 100),
                            forge.Entry("o/repo", ("Tests #2", "fail"), AT - 50, panel.CRITICAL),
                            forge.Entry("o/repo", ("Deploy #3", "pass"), AT))
    section = monitor.section(AT + 10)
    assert section.issues == [(panel.CRITICAL, "Forgejo Recent runs: o/repo Tests #2 fail")]
    assert monitor.summary() == (panel.CRITICAL, "1 repo")
    assert section.parts[0].rows[1][1][1:3] == ("Deploy #3", "pass")
    assert more_rows(section.parts) == ["2 additional runs not visible"]


def test_raw_repository_identity_keeps_workflow_alerts_separate_when_display_names_collide(monkeypatch):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    failed_repo, passed_repo = TOKEN + "/repo", "forge.example/repo"
    cfg = forges.Settings("forgejo", "https://forge.example", "TEST_FORGE_TOKEN", (failed_repo, passed_repo),
                          ("runs", "pushes"), latest=1)
    monitor = forges.Monitor(cfg, 0)

    async def runs(client, repo):
        label, state, at, level = ("Tests #1", "fail", AT - 20, panel.CRITICAL) if repo == failed_repo else (
            "Tests #2", "pass", AT, panel.FINE)
        return [forge.Entry(client.text(repo, 210), (label, state), at, level)]

    async def pushes(client, repo):
        return [forge.Entry(client.text(repo, 210) + f" {index:07x}", ("commit",),
                            AT - 10 if repo == failed_repo else AT) for index in range(3)]

    monitor.client.runs, monitor.client.pushes = runs, pushes
    asyncio.run(monitor.refresh(api().session))
    assert monitor.data["runs"][0].name == monitor.data["runs"][1].name == "[redacted]/repo"
    section = monitor.section(AT + 10)
    assert section.issues == [(panel.CRITICAL, "Forgejo Recent runs: [redacted]/repo Tests #1 fail")]
    assert monitor.summary() == (panel.CRITICAL, "2 repos")
    assert section.parts[0].rows[1][1][1:3] == ("Tests #2", "pass")
    pushes_parts = [part for part in section.parts if part.heading.startswith("Pushes - ")]
    assert len(pushes_parts) == 2 and all(len(part.rows) == 4 for part in pushes_parts)
    assert more_rows(section.parts) == ["1 additional run not visible"]
    assert TOKEN not in repr(section) and "forge.example" not in repr(section)


@pytest.mark.parametrize("mode", ["text", "rich", "image"])
def test_superseded_failure_stays_in_history_but_not_the_issue_footer_in_every_render(monkeypatch, mode):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monitor = forges.Monitor(setting(show=("runs",)), 0)
    monitor.ready = True
    monitor.data["runs"] = (forge.Entry("owner/repo", ("Tests #1", "fail"), AT - 20, panel.CRITICAL, AT - 10),
                            forge.Entry("owner/repo", ("Tests #2", "pass"), AT - 5, finished=AT))
    section = monitor.section(AT + 10)
    output = rendered(section, mode)
    assert "Tests #1" in output and "Tests #2" in output and "fail" in output and "pass" in output
    assert not section.issues and view.ISSUES not in output
    assert monitor.summary() == (panel.FINE, "1 repo")


@pytest.mark.parametrize("delta", [14 * 86400 - 1, 14 * 86400, 14 * 86400 + 1, 0, -1])
@pytest.mark.parametrize("mode", ["text", "rich", "image"])
def test_token_expiry_is_metadata_visible_in_every_mode_and_drives_summary(monkeypatch, delta, mode):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monkeypatch.setattr(forges.time, "time", lambda: AT)
    monitor = forges.Monitor(setting(show=("ci",)), 0)
    monitor.ready = True
    monitor.data["ci"] = (forge.Entry("owner/repo", ("pass",), AT),)
    monitor.expires = AT + delta
    section = monitor.section(AT)
    warned = delta <= forges.EXPIRY_WARNING
    assert monitor.data["ci"] == (forge.Entry("owner/repo", ("pass",), AT),)
    assert monitor.summary()[0] == (panel.WARNING if warned else panel.FINE)
    assert bool(section.issues) == warned
    assert any(p.heading == "Token" for p in section.parts) == warned
    output = rendered(section, mode)
    if warned:
        state = "expired" if delta <= 0 else "expires"
        part = next(p for p in section.parts if p.heading == "Token")
        assert part.rows[0][0] == panel.WARNING and part.rows[0][1][0].startswith(state + " ")
        assert section.issues == [(panel.WARNING, "GitHub token " + part.rows[0][1][0])]
        assert part.rows[0][1][0] in output and view.ISSUES in output
    else:
        assert "Token" not in output and view.ISSUES not in output


def test_expiry_survives_headerless_failure_but_not_a_changed_credential(monkeypatch):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monkeypatch.setattr(forges.time, "time", lambda: AT)
    monitor = forges.Monitor(setting(show=("ci",)), 0)
    session = api(Response({"total_count": 0, "workflow_runs": []},
                           headers={forge.EXPIRY_HEADER: "2026-11-02 12:00:00 UTC"})).session
    async def go():
        await monitor.refresh(session)
        assert monitor.expires == AT + 86400
        monitor.at = -float("inf")
        session.get.return_value = Response(status=401)
        await monitor.refresh(session)
        assert monitor.expires == AT + 86400
        assert monitor.data["ci"][0].values == (forges.AUTH,)
        assert any(p.heading == "Token" for p in monitor.section(AT).parts)
        monkeypatch.setenv("TEST_FORGE_TOKEN", "replacement-fixture")
        monitor.at = -float("inf")
        await monitor.refresh(session)
        assert monitor.expires is None
        assert all(p.heading != "Token" for p in monitor.section(AT).parts)
    asyncio.run(go())


@pytest.mark.parametrize("state,level", [("fail", panel.CRITICAL), ("could not read (unreachable)", panel.WARNING),
                                        ("could not read (timeout)", panel.WARNING)])
def test_expiry_never_downgrades_existing_critical_or_unreachable_summary(monkeypatch, state, level):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monkeypatch.setattr(forges.time, "time", lambda: AT)
    monitor = forges.Monitor(setting(show=("ci",)), 0)
    monitor.ready, monitor.expires = True, AT - 1
    monitor.data["ci"] = (forge.Entry("owner/repo", (state,), level=level),)
    assert monitor.summary()[0] == panel.CRITICAL
    assert any("token expired" in reason for _, reason in monitor.section(AT).issues)


@pytest.mark.parametrize("mode", ["text", "rich", "image"])
def test_token_metadata_survives_filters_pins_and_a_full_run_cap(monkeypatch, mode):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    cfg = forges.Settings("github", "https://forge.example", "TEST_FORGE_TOKEN", ("o/pin", "o/other"),
                          ("runs",), latest=1, pinned=("o/pin",), filter={"runs": ("o/other",)})
    monitor = forges.Monitor(cfg, 0)
    monitor.expires = AT
    monitor.data["runs"] = (forge.Entry("o/pin", ("Tests #1", "fail"), AT, panel.CRITICAL),
                            forge.Entry("o/other", ("Tests #2", "pass"), AT),
                            forge.Entry("o/other", ("Tests #3", "pass"), AT - 1))
    section = monitor.section(AT)
    assert section.issues == [(panel.WARNING, "GitHub token expired Nov 1, 2026")]
    output = rendered(section, mode)
    assert "expired Nov 1, 2026" in output and "pin" not in output


@pytest.mark.parametrize("mode", ["text", "rich", "image"])
def test_combined_pushes_sort_real_commits_across_filtered_repos_and_keep_error_issues(monkeypatch, mode):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    repos = ("o/old", "o/new", "o/empty", "o/broken", "o/excluded")
    cfg = forges.Settings("github", "https://forge.example", "TEST_FORGE_TOKEN", repos, ("pushes",),
                          latest=2, pinned=("o/old",), filter={"pushes": repos[:-1]}, pushes="combined")
    monitor = forges.Monitor(cfg, 0)
    monitor.data["pushes"] = (forge.Entry("o/old aaaaaaa", ("older",), AT - 30),
                              forge.Entry("o/new bbbbbbb", ("newest",), AT),
                              forge.Entry("o/old ccccccc", ("middle",), AT - 10),
                              forge.Entry("o/empty", ("no commits",)),
                              forge.Entry("o/broken", ("could not read (timeout)",), level=panel.WARNING),
                              forge.Entry("o/excluded ddddddd", ("excluded",), AT + 1))
    section = monitor.section(AT)
    part = next(p for p in view._live(section, "embed") if p.heading == "Pushes")
    assert part.rows[0][1] == ("Repo", "SHA", "Commit", "Age") and part.cut == 2
    assert [cells[:3] for lv, cells in part.rows[1:] if lv != panel.MORE] == [
        ("new", "bbbbbbb", "newest"), ("old", "ccccccc", "middle")]
    assert more_rows(section.parts) == ["1 additional commit not visible"]
    assert section.issues == [(panel.WARNING, "GitHub Pushes: o/broken could not read (timeout)")]
    output = rendered(section, mode)
    assert "bbbbbbb" in output and "ccccccc" in output and "aaaaaaa" not in output and "ddddddd" not in output
    assert "no commits" not in output and "timeout" in output


@pytest.mark.parametrize("state,level", [("checking", panel.FINE), (forges.AUTH, panel.WARNING),
                                        ("no commits", panel.FINE), ("could not read (timeout)", panel.WARNING)])
def test_combined_empty_and_status_rows_are_not_counted_as_commits(monkeypatch, state, level):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monitor = forges.Monitor(forges.Settings("github", "https://forge.example", "TEST_FORGE_TOKEN", ("o/repo",),
                                            ("pushes",), pushes="combined"), 0)
    monitor.data["pushes"] = (forge.Entry("Status" if state in ("checking", forges.AUTH) else "o/repo",
                                        (state,), level=level),)
    section = monitor.section(AT)
    part = next(p for p in view._live(section, "embed") if p.heading == "Pushes")
    expected = state if state in ("checking", forges.AUTH) else "no pushes"
    assert part.rows[1][1] == (expected, "", "", "") and more_rows(section.parts) == []
    assert bool(section.issues) == (level > panel.FINE)


@pytest.mark.parametrize("mode", ["text", "rich", "image"])
def test_combined_pushes_worst_case_columns_fit_all_views(monkeypatch, mode):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    repos = tuple(f"repo{i:02d}" + "W" * 94 + "/" + "W" * 100 for i in range(10))
    monitor = forges.Monitor(forges.Settings("github", "https://forge.example", "TEST_FORGE_TOKEN", repos,
                                            ("pushes",), pushes="combined"), 0)
    monitor.data["pushes"] = tuple(forge.Entry(f"{repo} {i:07x}", ("W" * 64,), AT - 98 * 86400 - i)
                                   for i, repo in enumerate(repos))
    section = monitor.section(AT)
    output = rendered(section, mode)
    assert "0000000" in output and "0000004" in output and "0000005" not in output
    if mode != "image":
        embed = getattr(view, mode)(section)
        assert len(embed) <= 6000 and len(embed.description or "") <= 4096
        assert all(len(f.value) <= 1024 for f in embed.fields)
    if mode == "text":
        plain = re.sub(r"\x1b\[[0-9;]*m", "", view.text(section).description)
        assert all(len(line) <= panel.WIDTH + 3 for line in plain.splitlines() if not line.startswith(("**", "```")))


def test_pinned_repos_can_exceed_latest_and_push_mode_is_validated(monkeypatch):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    raw = {"type": "github", "token_env": "TEST_FORGE_TOKEN", "repos": ["o/a", "o/b"],
           "latest": 1, "pinned": ["o/b", "o/a"], "pushes": "combined"}
    cfg = forges.validate([raw])[0]
    assert cfg.pinned == ("o/b", "o/a") and cfg.pushes == "combined"
    with pytest.raises(SystemExit, match="pushes"):
        forges.validate([{**raw, "pushes": "unknown"}])


@pytest.mark.parametrize("mode,latest,wanted", [("per_repo", 1, 3), ("per_repo", 5, 5),
                                               ("combined", 1, 3), ("combined", 5, 5)])
def test_monitor_fetches_enough_commits_for_the_combined_table_in_every_mode(monkeypatch, mode, latest, wanted):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monitor = forges.Monitor(forges.Settings("github", "https://forge.example", "TEST_FORGE_TOKEN", ("o/repo",),
                                            ("pushes",), latest=latest, pushes=mode), 0)
    session = api(Response([])).session
    asyncio.run(monitor.refresh(session))
    assert session.get.call_args.kwargs["params"] == {"page": 1, "per_page": wanted}
    assert monitor.data["pushes"] == (forge.Entry("o/repo", ("no commits",)),)


def test_per_repo_groups_show_the_newest_three_while_text_merges_all_fetched_commits():
    monitor = forges.Monitor(forges.Settings("github", "https://forge.example", "TEST_FORGE_TOKEN", ("o/repo",),
                                             ("pushes",)), 0)
    monitor.data = {"pushes": tuple(forge.Entry(f"o/repo {i:07x}", (f"m{i}",), AT - i) for i in range(5))}
    group = next(p for p in view._live(monitor.section(AT), "embed") if p.heading == "Pushes - repo")
    assert [cells[1] for _, cells in group.rows[1:]] == ["m0", "m1", "m2"]
    merged = next(p for p in view._live(monitor.section(AT), "text") if p.heading == "Pushes")
    assert [cells[2] for lv, cells in merged.rows[1:] if lv != panel.MORE] == ["m0", "m1", "m2", "m3", "m4"]


@pytest.mark.parametrize("repos,names,labels", [
    (("Owner/one", "Owner/two"), ("Owner/one", "Owner/two"), ("one", "two")),
    (("Owner/one", "Other/two"), ("Owner/one", "Other/two"), ("Owner/one", "Other/two")),
    (("Owner/one", "OWNER/two"), ("owner/one", "owner/two"), ("one", "two")),
])
@pytest.mark.parametrize("pushes", ["per_repo", "combined"])
@pytest.mark.parametrize("mode", ["text", "rich", "image"])
def test_repo_display_names_strip_only_a_shared_owner_and_keep_full_alerts(monkeypatch, repos, names, labels,
                                                                        pushes, mode):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    cfg = forges.Settings("forgejo", "https://forge.example", "TEST_FORGE_TOKEN", repos,
                          ("ci", "runs", "jobs", "pushes", "issues"), pushes=pushes)
    monitor = forges.Monitor(cfg, 0)
    monitor.data = {
        "ci": (forge.Entry(names[0], ("fail",), AT, panel.CRITICAL), forge.Entry(names[1], ("pass",), AT - 1)),
        "runs": (forge.Entry(names[0], ("Tests #1", "fail"), AT, panel.CRITICAL, AT + 5),
                 forge.Entry(names[1], ("Tests #2", "pass"), AT - 1, finished=AT + 5)),
        "jobs": (forge.Entry(names[0], ("deploy / build", "running"), AT),),
        "pushes": tuple(forge.Entry(f"{name} {i:07x}", (f"commit-{i}",), AT - i) for i, name in enumerate(names)),
        "issues": tuple(forge.Entry(name, ("1", "2")) for name in names),
    }
    section = monitor.section(AT + 60)
    live = view._live(section, "embed" if mode == "rich" else mode)
    for heading in ("CI", "Open issues and PRs", "Recent runs"):
        part = next(p for p in live if p.heading == heading)
        expected = ([panel.clip(label, 8) for label in labels]
                    if mode == "text" and heading == "Recent runs" else list(labels))
        assert [cells[0] for _, cells in part.rows[1:]] == expected
    jobs = next(p for p in live if p.heading == "Jobs")
    assert jobs.rows[1][1][0] == labels[0]
    if pushes == "combined" or mode == "text":
        part = next(p for p in live if p.heading == "Pushes")
        assert [cells[0] for _, cells in part.rows[1:]] == [
            panel.clip(label, 8) if mode == "text" else label for label in labels]
    else:
        assert [p.heading for p in live if p.heading.startswith("Pushes - ")] == [
            f"Pushes - {label}" for label in labels]
    assert section.issues == [(panel.CRITICAL, f"Forgejo CI: {names[0]} fail"),
                              (panel.CRITICAL, f"Forgejo Recent runs: {names[0]} Tests #1 fail")]
    output = rendered(section, mode)
    assert all(word in output for word in ("Tests #1", "Tests #2", "commit-0", "commit-1", "deploy / build"))
    assert monitor.data["ci"][0].name == names[0]


def test_workflows_with_the_same_display_name_alert_separately_by_workflow_id(monkeypatch):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monitor = forges.Monitor(setting(show=("runs",)), 0)
    monitor.ready = True
    monitor.data["runs"] = (
        forge.Entry("owner/repo", ("Tests #7", "fail"), AT - 20, panel.CRITICAL, workflow="11"),
        forge.Entry("owner/repo", ("Tests #8", "pass"), AT, workflow="22"))
    section = monitor.section(AT + 10)
    assert section.issues == [(panel.CRITICAL, "GitHub Recent runs: owner/repo Tests #7 fail")]
