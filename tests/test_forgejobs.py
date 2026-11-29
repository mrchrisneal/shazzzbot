import asyncio
import logging
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from shazzzbot import forge, forgejo, forges, panel, view
from shazzzbot.docker import Container
from tests.forgeskit import rendered
from tests.test_forge import AT, TOKEN, Response

NOW = AT + 10 * 3600


def iso(at):
    from datetime import UTC, datetime
    return datetime.fromtimestamp(at, UTC).isoformat()


def task(task_id, status="success", started=AT, workflow="ci.yml", name="test"):
    return {"id": task_id, "status": status, "workflow_id": workflow, "name": name, "run_started_at": iso(started)}


def page(rows, total=None):
    return Response({"workflow_runs": rows, "total_count": len(rows) if total is None else total})


def routed(tasks=None, waiting=None, health=None, version=None):
    session = Mock()
    routes = {"/actions/tasks": tasks or page([]), "/actions/runs": waiting or page([]),
              "/api/healthz": health or Response({"status": "pass"}),
              "/version": version or Response({"version": "13.0.2"})}

    def get(url, **_):
        return next(response for path, response in routes.items() if url.endswith(path))
    session.get.side_effect = get
    return session


def client(session):
    api = forge.API(session, "https://forge.example/api/v1", TOKEN, "token")
    api.root = "https://forge.example"
    return api


def jobs(monkeypatch, **routes):
    monkeypatch.setattr(forgejo, "time", SimpleNamespace(time=lambda: NOW))
    api = client(routed(**routes))
    return asyncio.run(forgejo.Client(1).jobs(api, "owner/repo")), api


def test_jobs_read_running_tasks_and_waiting_runs_and_record_every_task(monkeypatch):
    entries, api = jobs(monkeypatch, tasks=page([task(3, "running", NOW - 60, "ci.yml", "lint"), task(2), task(1)]),
                        waiting=page([{"workflow_id": "deploy.yml", "created": iso(NOW - 120)}]))
    assert entries == [forge.Entry("owner/repo", ("ci.yml / lint", "running"), NOW - 60),
                       forge.Entry("owner/repo", ("deploy.yml", "queued"), NOW - 120)]
    assert api.tasks == {3: "running", 2: "success", 1: "success"}
    calls = [(call.args[0], call.kwargs["params"]) for call in api.session.get.call_args_list]
    assert calls == [("https://forge.example/api/v1/repos/owner/repo/actions/tasks", {"page": 1, "limit": 50}),
                     ("https://forge.example/api/v1/repos/owner/repo/actions/runs",
                      {"status": "waiting", "page": 1, "limit": 50})]


@pytest.mark.parametrize("age,level", [(forgejo.STUCK, panel.FINE), (forgejo.STUCK + 1, panel.WARNING)])
def test_running_jobs_warn_only_after_the_stuck_threshold(monkeypatch, age, level):
    entries, _ = jobs(monkeypatch, tasks=page([task(1, "running", NOW - age)]))
    assert entries[0].level == level


@pytest.mark.parametrize("age,level", [(forgejo.QUEUED, panel.FINE), (forgejo.QUEUED + 1, panel.WARNING)])
def test_queued_jobs_warn_only_after_the_queue_threshold(monkeypatch, age, level):
    entries, _ = jobs(monkeypatch, waiting=page([{"workflow_id": "ci.yml", "created": iso(NOW - age)}]))
    assert entries[0].level == level


def test_missing_start_times_never_claim_a_stuck_job(monkeypatch):
    row = {**task(1, "running"), "run_started_at": "0001-01-01T00:00:00Z"}
    entries, _ = jobs(monkeypatch, tasks=page([row]), waiting=page([{"workflow_id": "ci.yml"}]))
    assert [(entry.at, entry.level) for entry in entries] == [(None, panel.FINE)] * 2


@pytest.mark.parametrize("tasks,waiting,label", [
    (page([]), page([]), "no jobs"),
    (page([task(i) for i in range(1, 51)], 51), page([]), forgejo.PARTIAL),
    (page([]), page([{"workflow_id": "ci.yml", "created": iso(NOW)}] * 50, 51), forgejo.PARTIAL),
    (page([]), page([], 0), "no jobs"),
])
def test_repos_say_whether_every_task_was_checked(monkeypatch, tasks, waiting, label):
    entries, _ = jobs(monkeypatch, tasks=tasks, waiting=waiting)
    assert entries[-1] == forge.Entry("owner/repo", (label,))


def test_partial_coverage_is_kept_next_to_active_jobs(monkeypatch):
    rows = [task(51, "running", NOW - 60), *(task(i) for i in range(1, 50))]
    entries, _ = jobs(monkeypatch, tasks=page(rows, 80))
    assert [entry.values for entry in entries] == [("ci.yml / test", "running"), (forgejo.PARTIAL,)]


@pytest.mark.parametrize("tasks", [
    Response([]), Response({"workflow_runs": None, "total_count": 0}), page([task(1)], 0), page([], 1),
    page([task(1), {**task(2), "id": 0}]), page([task(1), {**task(2), "status": None}]),
    page([task(1), {**task(2), "status": ""}]), page([task(1), {**task(2, "running"), "workflow_id": ""}]),
    page([task(1), {**task(2, "running"), "name": 5}]), page([task(i) for i in range(1, 52)], 60),
    page([task(7, "running"), task(7, "success")]), page([task(1, "success\nrunning")]),
    page([task(1, "Success")]), page([task(1, "s" * 17)]),
])
def test_invalid_task_pages_fail_without_publishing_partial_evidence(monkeypatch, tasks):
    with pytest.raises(forge.Problem, match="invalid data"):
        jobs(monkeypatch, tasks=tasks)
    api = client(routed(tasks=tasks))
    with pytest.raises(forge.Problem):
        asyncio.run(forgejo.Client(1).jobs(api, "owner/repo"))
    assert api.tasks == {}


def test_conflicting_task_ids_across_repos_are_never_orphan_evidence(monkeypatch):
    api = client(routed(tasks=page([task(7, "success"), task(8, "failure"), task(9, "success")])))
    api.tasks = {7: "running", 8: "failure"}
    with pytest.raises(forge.Problem, match="invalid data"):
        asyncio.run(forgejo.Client(1).jobs(api, "owner/repo"))
    assert api.tasks == {7: "conflict", 8: "failure"} and 9 not in api.tasks
    assert forges._orphans(api.tasks, [container(7), container(8)]) == [("8", "failure")]


def test_invalid_waiting_runs_fail_and_keep_task_evidence_unpublished(monkeypatch):
    api = client(routed(tasks=page([task(1)]), waiting=page([{"created": iso(NOW)}])))
    with pytest.raises(forge.Problem, match="invalid data"):
        asyncio.run(forgejo.Client(1).jobs(api, "owner/repo"))
    assert api.tasks == {}


@pytest.mark.parametrize("health,state,level", [
    (Response({"status": "pass"}), "up", panel.FINE),
    (Response({"status": "warn"}), "degraded", panel.WARNING),
    (Response({"status": "fail"}), "down", panel.CRITICAL),
    (Response({"status": "fail"}, status=424), "down", panel.CRITICAL),
    (Response({"status": ["pass"]}), "unknown", panel.CRITICAL),
    (Response([]), "unreachable", panel.CRITICAL),
    (Response(error=TimeoutError()), "unreachable", panel.CRITICAL),
    (Response(status=500), "unreachable", panel.CRITICAL),
])
def test_vitals_map_health_states_and_time_the_unauthenticated_check(monkeypatch, health, state, level):
    ticks = iter((10.0, 10.0123))
    monkeypatch.setattr(forgejo, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    api = client(routed(health=health))
    assert asyncio.run(forgejo.Client(1).vitals(api)) == [forge.Entry("Forge", (state, "13.0.2", "12 ms"), level=level)]
    first = api.session.get.call_args_list[0]
    assert first.args == ("https://forge.example/api/healthz",)
    assert first.kwargs["headers"] == {"Accept": "application/json"}


def test_versions_are_clipped_for_the_forge_grid():
    entry = asyncio.run(forgejo.Client(1).vitals(client(routed(version=Response({"version": "V" * 64})))))[0]
    assert entry.values[1] == panel.clip("V" * 64, 32)


@pytest.mark.parametrize("version", [Response([]), Response({"version": 13}), Response({}), Response(status=500),
                                     Response({"version": ""})])
def test_bad_version_bodies_show_a_dash(version):
    entry = asyncio.run(forgejo.Client(1).vitals(client(routed(version=version))))[0]
    assert entry.values[:2] == ("up", "-")


def test_repo_auth_failure_does_not_block_the_public_health_check():
    session = routed()
    api = client(session)
    api.auth_failed = True
    entry = asyncio.run(forgejo.Client(1).vitals(api))[0]
    assert entry.values[:2] == ("up", "-") and session.get.call_count == 1
    assert asyncio.run(api.get("/api/healthz", root=True)) == {"status": "pass"}
    with pytest.raises(forge.Problem, match="auth failed"):
        asyncio.run(api.get("/api/healthz"))


def settings(show=("jobs", "vitals"), repos=("owner/repo",), **extra):
    return forges.Settings("forgejo", "https://forge.example", "TEST_FORGE_TOKEN", repos, show, **extra)


def test_refresh_runs_health_first_and_publishes_task_evidence_only_from_good_polls(monkeypatch, caplog):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    caplog.set_level(logging.DEBUG)
    monitor = forges.Monitor(settings(), 0)
    session = routed(tasks=page([task(7, "cancelled")]))
    asyncio.run(monitor.refresh(session))
    assert session.get.call_args_list[0].args == ("https://forge.example/api/healthz",)
    assert monitor.tasks == {7: "cancelled"} and monitor.data["vitals"][0].values[:2] == ("up", "13.0.2")
    monitor.at = -forges.math.inf
    asyncio.run(monitor.refresh(routed(tasks=Response(status=401))))
    assert monitor.tasks == {} and monitor.data["jobs"][0].values == (forges.AUTH,)
    assert monitor.data["vitals"][0].values[0] == "up"
    monitor.at = -forges.math.inf
    monkeypatch.setenv("TEST_FORGE_TOKEN", "")
    monitor.tasks = {1: "success"}
    asyncio.run(monitor.refresh(routed()))
    assert monitor.tasks == {}
    assert TOKEN not in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.INFO and "owner/repo" in r.getMessage()]


def test_unexpected_health_errors_are_critical_forge_rows(monkeypatch):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monitor = forges.Monitor(settings(("vitals",)), 0)
    monitor.client.vitals = AsyncMock(side_effect=RuntimeError(TOKEN))
    asyncio.run(monitor.refresh(routed()))
    assert monitor.data["vitals"] == (forge.Entry("Forge", ("could not read (invalid data)",), level=panel.CRITICAL),)
    section = monitor.section(AT)
    assert section.parts[0].rows == [(panel.CRITICAL, ("Health", "could not read (invalid data)")),
                                     (panel.FINE, ("Version", "-")), (panel.FINE, ("Response", "-"))]
    assert section.issues == [(panel.CRITICAL, "Forgejo health: could not read (invalid data)")]


def test_jobs_filter_is_a_valid_repo_filter(monkeypatch):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    raw = {"type": "forgejo", "url": "https://forge.example", "token_env": "TEST_FORGE_TOKEN",
           "repos": ["o/a", "o/b"], "show": ["jobs"], "filter": {"jobs": ["o/b"]}}
    cfg = forges.validate([raw])[0]
    assert cfg.filter == {"jobs": ("o/b",)} and forges.Monitor(cfg, 0)._repos("jobs") == ("o/b",)
    with pytest.raises(SystemExit, match="show"):
        forges.validate([{**raw, "show": ["runners"], "filter": {}}])


def container(task_id, state="running"):
    return Container(f"id{task_id}", f"FORGEJO-ACTIONS-TASK-{task_id}_WORKFLOW-abc_JOB-test", state, "Up")


def test_only_live_containers_of_known_finished_tasks_are_orphans(monkeypatch):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monitor = forges.Monitor(settings(("jobs",)), 0)
    monitor.data["jobs"] = (forge.Entry("owner/repo", ("no jobs",)),)
    monitor.tasks = {5: "success", 6: "running", 7: "waiting", 8: "blocked", 9: "unknown", 10: "failure"}
    live = [container(5), container(6), container(7), container(8), container(9), container(10, "exited"),
            container(11), Container("x", "FORGEJO-ACTIONS-TASK-x_", "running", "Up"),
            Container("y", "web", "running", "")]
    section = monitor.section(AT, live)
    assert section.parts[0].rows[1:] == [(panel.WARNING, ("Task 5", "orphan container", "success", "-"))]
    assert section.issues == [(panel.WARNING, "Forgejo Jobs: task 5 container still running (success)")]
    quiet = monitor.section(AT)
    assert quiet.issues == [] and quiet.parts[0].rows[1:] == [(panel.FINE, ("-", "no jobs", "", ""))]


def test_orphans_are_claimed_only_for_a_lone_forgejo_with_fresh_inventory():
    live = [container(5)]
    one = [forges.Monitor(settings(), 0)]
    two = [*one, forges.Monitor(settings(), 1)]
    mixed = [*one, forges.Monitor(forges.Settings("github", "https://api.github.com", "T", ("o/r",), ("ci",)), 1)]
    assert forges.watched(one, live, True) == live and forges.watched(mixed, live, True) == live
    assert forges.watched(two, live, True) == () and forges.watched(one, live, False) == ()


def test_jobs_render_running_then_queued_oldest_first_with_hidden_count(monkeypatch):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monitor = forges.Monitor(settings(("jobs",), ("o/a", "o/b", "o/c"), latest=3), 0)
    monitor.data["jobs"] = (
        forge.Entry("o/a", ("q-new", "queued"), AT - 60), forge.Entry("o/a", ("r-new", "running"), AT - 60),
        forge.Entry("o/b", ("q-old", "queued"), AT - 7200, panel.WARNING),
        forge.Entry("o/b", ("r-old", "running"), AT - 9000, panel.WARNING),
        forge.Entry("o/a", ("r-none", "running")),
        forge.Entry("o/c", ("could not read (timeout)",), level=panel.WARNING))
    section = monitor.section(AT)
    rows = section.parts[0].rows
    assert rows[1:] == [(panel.WARNING, ("b", "r-old", "running", "2h30m")),
                        (panel.FINE, ("a", "r-new", "running", "1m")),
                        (panel.FINE, ("a", "r-none", "running", "-")),
                        (panel.MORE, ("3 additional jobs not visible", "", "", ""))]
    assert section.issues == [(panel.WARNING, "Forgejo Jobs: o/b r-old stuck running"),
                              (panel.WARNING, "Forgejo Jobs: o/b q-old queued too long"),
                              (panel.WARNING, "Forgejo Jobs: o/c could not read (timeout)")]


@pytest.mark.parametrize("mode", ["text", "rich", "image"])
def test_worst_case_jobs_vitals_and_orphans_fit_every_view(monkeypatch, mode):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    repos = tuple(f"r{index}" + "W" * 98 + "/" + "W" * 100 for index in range(3))
    monitor = forges.Monitor(settings(("jobs", "vitals"), repos), 0)
    long = 99 * 86400 + 23 * 3600
    monitor.data = {
        "jobs": (forge.Entry(repos[0], ("J" * 64 + " / " + "N" * 64, "running"), AT - long, panel.WARNING),
                 forge.Entry(repos[2], (forgejo.PARTIAL,))),
        "vitals": (forge.Entry("Forge", ("unreachable", "V" * 32, "10000 ms"), level=panel.CRITICAL),),
    }
    monitor.tasks = {10**9: "cancelled"}
    monitor.expires = AT
    section = monitor.section(AT, [container(10**9)])
    output = rendered(section, mode)
    shown = ["unreachable", "10000 ms", "99d 23h", "Task 1000000000", "orphan", "cancelled", "expired Nov 1, 2026"]
    if mode == "text":
        lines = re.sub(r"\x1b\[[0-9;]*m", "", view.text(section).description).splitlines()
        assert all(len(line) <= panel.WIDTH + 3 for line in lines if not line.startswith(("**", "```")))
    else:
        shown += ["V" * 32, panel.clip("J" * 64, 24), "orphan container", forgejo.PARTIAL]
    assert all(value in output for value in shown), [value for value in shown if value not in output]
    embed = view.text(section) if mode == "text" else view.rich(section)
    assert len(embed) <= 6000 and all(len(field.value) <= 1024 for field in embed.fields)


@pytest.mark.parametrize("states,row", [
    (("no jobs", "no jobs"), ("-", "no jobs")),
    (("no jobs", forgejo.PARTIAL), ("b", "none in newest 50")),
    ((forgejo.PARTIAL, forgejo.PARTIAL), ("2 repos", "none in newest 50")),
])
def test_idle_repos_collapse_into_one_row_that_keeps_partial_coverage(monkeypatch, states, row):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monitor = forges.Monitor(settings(("jobs",), ("o/a", "o/b")), 0)
    monitor.data["jobs"] = tuple(forge.Entry(repo, (state,)) for repo, state in zip(("o/a", "o/b"), states))
    assert monitor.section(AT).parts[0].rows[1:] == [(panel.FINE, (*row, "", ""))]


@pytest.mark.parametrize("latest,shown", [(1, 1), (2, 1), (5, 2)])
def test_partial_coverage_row_stays_beside_other_repos_jobs(monkeypatch, latest, shown):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monitor = forges.Monitor(settings(("jobs",), ("o/a", "o/b"), latest=latest), 0)
    monitor.data["jobs"] = (*(forge.Entry("o/a", (f"job{i}", "running"), AT - i) for i in range(4)),
                            forge.Entry("o/b", (forgejo.PARTIAL,)))
    rows = monitor.section(AT).parts[0].rows[1:]
    assert len(rows) == shown + 2 and rows[shown] == (panel.FINE, ("b", forgejo.PARTIAL, "", ""))
    assert rows[-1] == (panel.MORE, (f"{4 - shown} additional jobs not visible", "", "", ""))


def test_health_failures_log_a_fixed_category_once_and_recovery_once(caplog):
    caplog.set_level(logging.INFO)
    vitals = forgejo.Client(1)
    for health in (Response(error=TimeoutError()), Response(error=TimeoutError()), Response(status=500),
                   Response(body=b"not json"), Response({"status": "warn"}), Response({"status": "pass"}),
                   Response({"status": "pass"})):
        asyncio.run(vitals.vitals(client(routed(health=health))))
    assert [r.getMessage() for r in caplog.records if r.name == forgejo.__name__] == [
        "forge 1 health check failed: timeout", "forge 1 health check failed: HTTP 500",
        "forge 1 health check failed: invalid data", "forge 1 health check failed: status warn",
        "forge 1 health check recovered"]
    assert "forge.example" not in caplog.text and TOKEN not in caplog.text


@pytest.mark.parametrize("show", [("vitals",), ("jobs",)])
def test_token_expiry_joins_the_forge_grid_only_when_vitals_are_shown(monkeypatch, show):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monitor = forges.Monitor(settings(show), 0)
    monitor.expires = AT + 86400
    section = monitor.section(AT)
    token = (panel.WARNING, ("Token", "expires Nov 2, 2026"))
    if show == ("vitals",):
        assert [part.heading for part in section.parts] == ["Forge"] and section.parts[0].rows[-1] == token
    else:
        assert section.parts[-1].heading == "Token"
    assert section.issues == [(panel.WARNING, "Forgejo token expires Nov 2, 2026")]


def test_compose_hands_containers_to_the_forge_only_while_inventory_is_fresh(tmp_path, monkeypatch):
    from tests.botkit import make_bot

    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    b = make_bot(tmp_path, forges=[settings(("jobs",))])
    b._check_release = AsyncMock()
    b.http_session = routed(tasks=page([task(5)]))
    b.docker, b.containers = Mock(), [container(5)]
    b._inventory.success()

    def rows():
        section = next(s for s in asyncio.run(b.collect()) if s.key == "forge_0")
        return [cells[0] for _, cells in section.parts[0].rows[1:]]
    assert rows() == ["Task 5"]
    b._inventory.failed = True
    assert rows() == ["-"]


def test_health_logs_identify_the_configured_monitor_without_names_or_urls(monkeypatch, caplog):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    caplog.set_level(logging.INFO, logger=forgejo.__name__)
    first = forges.Monitor(settings(("vitals",), name="private-first"), 0)
    third = forges.Monitor(settings(("vitals",), name="private-third"), 2)
    for monitor in (first, third):
        asyncio.run(monitor.refresh(routed(health=Response(status=500))))
        monitor.at = -forges.math.inf
        asyncio.run(monitor.refresh(routed()))
    assert [r.getMessage() for r in caplog.records if r.name == forgejo.__name__] == [
        "forge 1 health check failed: HTTP 500", "forge 1 health check recovered",
        "forge 3 health check failed: HTTP 500", "forge 3 health check recovered"]
    assert all(value not in caplog.text for value in (TOKEN, "private", "forge.example"))
