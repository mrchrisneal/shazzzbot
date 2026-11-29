"""Forgejo endpoints verified against the instance's public Swagger schema."""
import logging
import re
import time

from . import forgeruns
from .forge import API, Entry, Problem, ci, commits, count, items, latest_run, obj, stamp
from .panel import CRITICAL, FINE, WARNING

STUCK = 2 * 3600
QUEUED = 30 * 60
PAGE = 50
HEALTH = {"pass": ("up", FINE), "warn": ("degraded", WARNING), "fail": ("down", CRITICAL)}
PARTIAL = f"newest {PAGE} only"
log = logging.getLogger(__name__)


async def _page(api: API, path: str, params: dict[str, str | int]) -> tuple[list[dict], bool]:
    body = obj(await api.get(path, {**params, "page": 1, "limit": PAGE}))
    rows = items(body.get("workflow_runs"))
    total = count(body.get("total_count"))
    if total < len(rows) or total and not rows or len(rows) > PAGE:
        raise Problem("invalid data")
    return rows, total == len(rows)


def _name(api: API, value: object) -> str:
    if not (name := api.text(value, 64)):
        raise Problem("invalid data")
    return name


def _start(value: object) -> float | None:
    at = stamp(value)
    return at if at is not None and at > 0 else None


class Client:
    name = "forgejo"
    label = "Forgejo"
    default_url = ""
    prefix = "/api/v1"
    scheme = "token"
    features: tuple[str, ...] = ("ci", "runs", "jobs", "vitals", "pushes", "issues")

    def __init__(self, index: int) -> None:
        self.index = index
        self.health: str | None = None

    async def ci(self, api: API, repo: str) -> list[Entry]:
        if api.recent_runs:
            return forgeruns.latest(await self.runs(api, repo))
        row, at = await latest_run(api, repo, "limit", ("created", "started", "stopped", "updated"))
        if row is None:
            return [Entry(api.text(repo, 210), ("no runs",))]
        state, level = ci(row.get("status"))
        return [Entry(api.text(repo, 210), (state,), at, level)]

    async def runs(self, api: API, repo: str) -> list[Entry]:
        return await forgeruns.read(api, repo)

    async def jobs(self, api: API, repo: str) -> list[Entry]:
        tasks, all_tasks = await _page(api, f"/repos/{repo}/actions/tasks", {})
        runs, all_runs = await _page(api, f"/repos/{repo}/actions/runs", {"status": "waiting"})
        now, name = time.time(), api.text(repo, 210)
        seen: dict[int, str] = {}
        out: list[Entry] = []
        for row in tasks:
            task, status = count(row.get("id")), row.get("status")
            if not task or task in seen or not isinstance(status, str) or not re.fullmatch(r"[a-z_]{1,16}", status):
                raise Problem("invalid data")
            seen[task] = status
            if status == "running":
                at = _start(row.get("run_started_at"))
                job = f"{_name(api, row.get('workflow_id'))} / {_name(api, row.get('name'))}"
                late = at is not None and now - at > STUCK
                out.append(Entry(name, (job, "running"), at, WARNING if late else FINE))
        for row in runs:
            at = _start(row.get("created"))
            late = at is not None and now - at > QUEUED
            out.append(Entry(name, (_name(api, row.get("workflow_id")), "queued"), at, WARNING if late else FINE))
        conflicts = {task for task, status in seen.items() if api.tasks.get(task, status) != status}
        if conflicts:
            api.tasks.update((task, "conflict") for task in conflicts)
            raise Problem("invalid data")
        api.tasks.update(seen)
        if not (all_tasks and all_runs):
            out.append(Entry(name, (PARTIAL,)))
        return out or [Entry(name, ("no jobs",))]

    async def vitals(self, api: API) -> list[Entry]:
        start = time.monotonic()
        try:
            status = obj(await api.get("/api/healthz", root=True)).get("status")
            status = status if isinstance(status, str) and status in HEALTH else None
            state, level = HEALTH[status] if status else ("unknown", CRITICAL)
            problem = None if status == "pass" else f"status {status or 'unknown'}"
        except Problem as error:
            state, level = ("down", CRITICAL) if error.status == 424 else ("unreachable", CRITICAL)
            problem = str(error)
        ms = round((time.monotonic() - start) * 1000)
        if problem != self.health:
            if problem:
                log.warning("forge %d health check failed: %s", self.index, problem)
            else:
                log.info("forge %d health check recovered", self.index)
            self.health = problem
        try:
            version = api.text(obj(await api.get("/version")).get("version"), 32) or "-"
        except Problem:
            version = "-"
        return [Entry("Forge", (state, version, f"{ms} ms"), level=level)]

    async def pushes(self, api: API, repo: str) -> list[Entry]:
        return await commits(api, repo, f"/repos/{repo}/commits",
                             {"page": 1, "limit": api.commit_limit, "stat": "false", "verification": "false",
                              "files": "false"})

    async def issues(self, api: API, repo: str) -> list[Entry]:
        row = obj(await api.get(f"/repos/{repo}"))
        counts = (str(count(row.get("open_issues_count"))), str(count(row.get("open_pr_counter"))))
        return [Entry(api.text(repo, 210), counts, stamp(row.get("updated_at")))]
