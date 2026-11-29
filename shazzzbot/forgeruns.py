"""Validated recent workflow runs shared by read-only forge clients."""
import logging

from .forge import API, Entry, Problem, ci, count, items, obj, stamp

log = logging.getLogger(__name__)

LIMIT = 5


async def _page(api: API, repo: str, size: str, page: int) -> tuple[list[dict], int]:
    body = obj(await api.get(f"/repos/{repo}/actions/runs", {"page": page, size: LIMIT}))
    rows = items(body.get("workflow_runs"))
    total = count(body.get("total_count"))
    if total < (page - 1) * LIMIT + len(rows) or total and not rows or len(rows) > LIMIT:
        raise Problem("invalid data")
    return rows, total


async def _recent(api: API, repo: str, github: bool) -> list[dict]:
    size = "per_page" if github else "limit"
    first, total = await _page(api, repo, size, 1)
    if github or total <= LIMIT:
        return first
    page = (total + LIMIT - 1) // LIMIT
    last, _ = await _page(api, repo, size, page)
    if len(last) < LIMIT and page > 2:
        last = [*(await _page(api, repo, size, page - 1))[0], *last]
    # Forgejo 13 lists oldest first and 15 newest first; read() sorts, so keep both ends.
    return [*first, *last]


async def read(api: API, repo: str, *, github: bool = False) -> list[Entry]:
    rows = await _recent(api, repo, github)
    out = []
    seen: set[int] = set()
    for row in rows:
        state, level = ci(row.get("conclusion") if github and row.get("status") == "completed" else row.get("status"))
        start = stamp(row.get("run_started_at" if github else "started"))
        created = stamp(row.get("created_at" if github else "created"))
        start = start if start is not None and start > 0 else created
        end = None
        if state != "running":
            raw_end = row.get("updated_at" if github else "stopped")
            end = stamp(raw_end)
            if not github and (raw_end is None or end is not None and end <= 0):
                end = None
            elif end is None:
                raise Problem("invalid data")
        if start is None or start <= 0 or end is not None and end < start:
            raise Problem("invalid data")
        name = api.text(row.get("name" if github else "workflow_id"), 64)
        number = count(row.get("run_number" if github else "index_in_repo"))
        workflow = row.get("workflow_id")
        if not name or not number or not (type(workflow) is int and workflow > 0 if github
                                          else isinstance(workflow, str) and 0 < len(workflow) <= 255):
            raise Problem("invalid data")
        if not github:
            if number in seen:
                log.debug("forge runs %s: run #%d on two pages, kept once", repo, number)
                continue
            seen.add(number)
        out.append((start, 0 if github else number,
                    Entry(api.text(repo, 210), (f"{name} #{number}", state), start, level, end, str(workflow))))
    return [entry for _, _, entry in sorted(out, key=lambda item: item[:2], reverse=True)[:LIMIT]] \
        or [Entry(api.text(repo, 210), ("no runs",))]


def latest(entries: list[Entry]) -> list[Entry]:
    row = entries[0]
    return [Entry(row.name, (row.values[-1],), row.finished or row.at, row.level)]
