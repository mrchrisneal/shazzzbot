"""Forge settings, cached polling, and one shared section renderer."""
import asyncio
import contextlib
import hashlib
import ipaddress
import logging
import math
import os
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import cast
from urllib.parse import urlsplit

import aiohttp

from . import forgejo, github, schema
from .collectors import Runs
from .docker import Container
from .forge import API, Client, Entry, Problem, clean, credential, display
from .panel import CRITICAL, FINE, WARNING, Part, Row, Section, clip, more, plural
from .tasktimes import elapsed

CLIENTS: dict[str, type[Client]] = {"forgejo": forgejo.Client, "github": github.Client}
EVERY = 60
EXPIRY_WARNING = 14 * 86400
AUTH = "auth failed (expired or revoked?)"
log = logging.getLogger(__name__)
HEADS = {"ci": ("CI", ("Repo", "Latest CI", "Age")),
         "runs": ("Recent runs", ("Repo", "Run", "Result", "Duration", "Age")),
         "jobs": ("Jobs", ("Repo", "Job", "State", "Time")),
         "pushes": ("Pushes", ("SHA", "Commit", "Age")),
         "issues": ("Open issues and PRs", ("Repo", "Issues", "PRs"))}
REPOLESS = ("vitals",)
TASK = re.compile(r"FORGEJO-ACTIONS-TASK-([0-9]{1,10})_")
FINISHED = frozenset(("success", "failure", "cancelled", "skipped"))
JOBS = 3


@dataclass(frozen=True)
class Settings:
    type: str
    url: str
    token_env: str
    repos: tuple[str, ...]
    show: tuple[str, ...]
    name: str = schema.default("forges", "name")
    system_row: bool = schema.default("forges", "system_row")
    latest: int = schema.default("forges", "latest")
    pinned: tuple[str, ...] = tuple(schema.default("forges", "pinned"))
    filter: dict[str, tuple[str, ...]] = field(default_factory=lambda: schema.default("forges", "filter"))
    pushes: str = schema.default("forges", "pushes")
    allow_http: bool = schema.default("forges", "allow_http")


def _url(value: object) -> str:
    if not isinstance(value, str) or not value.isascii() or len(value) > 2048 or any(c.isspace() for c in value):
        raise ValueError
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None \
            or "?" in value or "#" in value or parsed.port == 0 or parsed.netloc.endswith(":") \
            or not re.fullmatch(r"[A-Za-z0-9_.:\[\]-]+", parsed.netloc) \
            or not re.fullmatch(r"/[A-Za-z0-9_./~-]*|", parsed.path) \
            or any(part in (".", "..") for part in parsed.path.split("/")):
        raise ValueError
    host = parsed.hostname
    if "[" in parsed.netloc:
        ipaddress.IPv6Address(host)
    elif "." in host and all(c in "0123456789." for c in host):
        ipaddress.IPv4Address(host)
    elif len(host) > 253 or not all(re.fullmatch(r"[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?", label)
                                   for label in host.removesuffix(".").split(".")):
        raise ValueError
    return parsed._replace(scheme=parsed.scheme.lower(), netloc=parsed.netloc.lower()).geturl().rstrip("/")


def _references(value: list[str], known: dict[str, str], setting: str, prefix: str) -> tuple[str, ...]:
    keys = [repo.casefold() for repo in value]
    if any(key not in known for key in keys):
        raise SystemExit(f"{prefix}: {setting} contains an unknown repo; use tracked repos")
    if len(set(keys)) != len(keys):
        raise SystemExit(f"{prefix}: {setting} contains duplicate repos")
    return tuple(known[key] for key in keys)


def _preferences(entry: dict, repos: list[str], show: list[str],
                 prefix: str) -> tuple[tuple[str, ...], dict[str, tuple[str, ...]]]:
    known = {repo.casefold(): repo for repo in repos}
    pinned = _references(entry.get("pinned", schema.default("forges", "pinned")), known, "pinned", prefix)
    filters = entry.get("filter", schema.default("forges", "filter"))
    allowed = set(schema.names("forge_filter")).intersection(show)
    if set(filters) - allowed:
        raise SystemExit(f"{prefix}: filter must be a table with enabled repo sections: {sorted(allowed)}")
    return pinned, {kind: _references(value, known, f"filter.{kind}", prefix)
                    for kind, value in filters.items()}


def validate(raw: object) -> list[Settings]:
    schema.validate_field("config", "forges", raw, "forges", items=False)
    out: list[Settings] = []
    seen = set()
    for i, entry in enumerate(cast(list, raw), 1):
        prefix = f"forges entry {i}"
        schema.validate("forges", entry, prefix)
        kind = entry["type"]
        client = CLIENTS[kind]
        name = entry.get("name", schema.default("forges", "name", discriminator=kind))
        try:
            url = _url(entry.get("url", schema.default("forges", "url", discriminator=kind)))
        except ValueError:
            raise SystemExit(f"{prefix}: url must be an HTTP or HTTPS base URL without credentials or query") from None
        allow_http = entry.get("allow_http", schema.default("forges", "allow_http"))
        if url.startswith("http://") and not allow_http:
            raise SystemExit(f"{prefix}: url uses HTTP. Set it to an HTTPS URL, or set allow_http = true in this "
                             "[[forges]] entry to send the token over HTTP.")
        if (kind, url) in seen:
            raise SystemExit(f"{prefix}: duplicate forge")
        seen.add((kind, url))
        env = entry["token_env"]
        if env == schema.UNRAID_KEY_ENV:
            raise SystemExit(f"{prefix}: token_env cannot reference {schema.UNRAID_KEY_ENV}")
        try:
            credential(os.environ.get(env, ""))
        except Problem:
            raise SystemExit(f"{prefix}: token_env {env} is unset or invalid") from None
        repos = entry["repos"]
        if any(any(part in (".", "..") for part in repo.split("/")) for repo in repos):
            raise SystemExit(f"{prefix}: repos must list 1 to 10 owner/name repositories")
        if len({repo.casefold() for repo in repos}) != len(repos):
            raise SystemExit(f"{prefix}: duplicate repository")
        show = entry.get("show", schema.default("forges", "show", discriminator=kind))
        if set(show) - set(client.features):
            raise SystemExit(f"{prefix}: show must list items of {list(client.features)}, without duplicates")
        system_row = entry.get("system_row", schema.default("forges", "system_row"))
        if system_row and any(c.system_row for c in out):
            raise SystemExit(f"{prefix}: system_row must be a bool and true for at most one forge")
        latest = entry.get("latest", schema.default("forges", "latest"))
        pinned, filters = _preferences(entry, repos, show, prefix)
        features = tuple(item for item in client.features if item in show)
        pushes = entry.get("pushes", schema.default("forges", "pushes"))
        out.append(Settings(kind, url, env, tuple(repos), features, name, system_row, latest, pinned, filters,
                            pushes, allow_http=allow_http))
    return out


def key(index: int) -> str:
    return f"forge_{index}"


def group(name: str) -> str:
    return "forges" if re.fullmatch(r"forge_[0-9]+", name) else name


def _latest(entries: tuple[Entry, ...], limit: int) -> tuple[Entry, ...]:
    return tuple(sorted(entries, key=lambda entry: entry.at if entry.at is not None else -math.inf,
                        reverse=True)[:limit])


def _prefix(repos: tuple[str, ...]) -> str:
    owners = {repo.split("/", 1)[0].casefold() for repo in repos}
    return repos[0].split("/", 1)[0] + "/" if len(owners) == 1 else ""


def _short(name: str, prefix: str) -> str:
    return name[len(prefix):] if prefix and name.casefold().startswith(prefix.casefold()) else name


def _summary(part: Part, hidden: int, noun: str) -> Part:
    tail = [(lv, (text, *("",) * (len(part.rows[0][1]) - 1))) for lv, text in more([(hidden, noun)])]
    return part._replace(rows=[*part.rows, *tail])


def _part(kind: str, entries: tuple[Entry, ...], now: float, token: str, source: str,
          repo: str, hidden: int = 0, prefix: str = "") -> tuple[Part, list[Row]]:
    title, heads = HEADS[kind]
    if kind == "pushes":
        title = "Pushes - " + clip(_short(clean(repo, token), prefix), 32)
    rows: list[tuple[int, tuple[str, ...]]] = [(FINE, heads)]
    issues = []
    for entry in entries:
        name = clean(entry.name, token, 210)
        values = tuple(clean(value, token, 64) for value in entry.values)
        if kind == "issues":
            values = (*values, "")[:2]
        else:
            age = f"{elapsed(now - entry.at)} ago" if entry.at is not None and entry.at <= now else "-"
            values = (values[0], age)
        label = clip(_short(name, prefix), 24)
        if kind == "pushes" and " " in name:
            label = name.rsplit(" ", 1)[1]
        elif kind == "pushes":
            label = "-"
        rows.append((entry.level, (label, *values)))
        if entry.level > FINE:
            state = " ".join(value for value in entry.values if value).strip()
            issues.append((entry.level, f"{source} {HEADS[kind][0]}: {name} {clean(state, token)}"))
    part = Part(rows, title, "lll" if kind != "issues" else "lrr", heads=True, cut=1 if kind == "pushes" else 0)
    return _summary(part, hidden, "repo"), issues


def _runs(entries: tuple[Entry, ...], now: float, token: str, source: str,
          hidden: int = 0, prefix: str = "") -> tuple[list[Part], list[Row]]:
    rows = [(FINE, HEADS["runs"][1])]
    issues = []
    for entry in entries:
        name = clean(entry.name, token, 210)
        if len(entry.values) == 2:
            run, state = (clean(value, token, 64) for value in entry.values)
            end = now if state == "running" else entry.finished
            duration = elapsed(max(0, end - entry.at)) if entry.at is not None and end is not None else "-"
            age = elapsed(now - entry.at) + " ago" if entry.at is not None and entry.at <= now else "-"
        else:
            run, state, duration, age = "-", clean(entry.values[0], token, 64), "-", "-"
        rows.append((entry.level, (clip(_short(name, prefix), 24), run, state, duration, age)))
        if entry.level > FINE:
            detail = f"{clean(entry.values[0], token, 80)} {state}" if len(entry.values) == 2 else state
            issues.append((entry.level, f"{source} Recent runs: {name} {detail}"))
    part = Part(rows, "Recent runs", "lllrr", heads=True, cut=1, only="embed image")
    narrow = [(lv, (clip(c[0], 8), c[1], clip(c[2], 9), c[3], c[4])) for lv, c in rows]
    return [_summary(part, hidden, "run"), _summary(part._replace(rows=narrow, only="text"), hidden, "run")], issues


def _orphans(tasks: dict[int, str], containers: Sequence[Container]) -> list[tuple[str, str]]:
    found = ((c, TASK.match(c.name)) for c in containers if c.state == "running")
    return [(m[1], tasks[int(m[1])]) for _, m in found if m and tasks.get(int(m[1])) in FINISHED]


def _jobs(entries: tuple[Entry, ...], orphans: list[tuple[str, str]], now: float, token: str, source: str,
          latest: int, prefix: str = "") -> tuple[list[Part], list[Row]]:
    active = sorted((entry for entry in entries if len(entry.values) == 2),
                    key=lambda entry: (entry.values[1] != "running", entry.at if entry.at is not None else math.inf))
    lines, issues = [], []
    for entry in active:
        name = clean(entry.name, token, 210)
        job, state = (clean(value, token, 64) for value in entry.values)
        age = elapsed(now - entry.at) if entry.at is not None and entry.at <= now else "-"
        lines.append((entry.level, (clip(_short(name, prefix), 24), clip(job, 24), state, age)))
        if entry.level > FINE:
            late = "stuck running" if state == "running" else "queued too long"
            issues.append((entry.level, f"{source} Jobs: {name} {job} {late}"))
    for task, status in orphans:
        status = clean(status, token, 16)
        lines.append((WARNING, (f"Task {task}", "orphan container", status, "-")))
        issues.append((WARNING, f"{source} Jobs: task {task} container still running ({status})"))
    partial = []
    for entry in (entry for entry in entries if len(entry.values) != 2):
        name, state = clean(entry.name, token, 210), clean(entry.values[0], token, 64)
        if entry.level == FINE and state in ("no jobs", forgejo.PARTIAL):
            partial += [name] if state == forgejo.PARTIAL else []
            continue
        lines.append((entry.level, (clip(_short(name, prefix), 24), state, "", "")))
        if entry.level > FINE:
            issues.append((entry.level, f"{source} Jobs: {name} {state}"))
    shown = max(1, latest - bool(partial))
    rows = [(FINE, HEADS["jobs"][1]), *lines[:shown]]
    if partial:
        label = clip(_short(partial[0], prefix), 24) if len(partial) == 1 else plural(len(partial), "repo")
        rows.append((FINE, (label, forgejo.PARTIAL if lines else f"none in newest {forgejo.PAGE}", "", "")))
    elif not lines:
        rows.append((FINE, ("-", "no jobs", "", "")))
    part = Part(rows, "Jobs", "lllr", heads=True, cut=1, only="embed image")
    narrow = [(lv, (clip(c[0], 15), c[1], clip(c[2], 9), c[3])) for lv, c in rows]
    hidden = len(lines) - min(len(lines), shown)
    return [_summary(part, hidden, "job"), _summary(part._replace(rows=narrow, only="text"), hidden, "job")], issues


def _vitals(entries: tuple[Entry, ...], token: str, source: str, expiry: Part | None) -> tuple[Part, list[Row]]:
    entry = entries[0]
    state, version, ms = (*(clean(value, token, 64) for value in entry.values), "-", "-")[:3]
    rows: list[tuple[int, tuple[str, ...]]] = [(entry.level, ("Health", state)), (FINE, ("Version", version)),
                                                (FINE, ("Response", ms))]
    rows += [(lv, ("Token", *cells)) for lv, cells in (expiry.rows if expiry else ())]
    issues = [(entry.level, f"{source} health: {state}")] if entry.level > FINE else []
    return Part(rows, "Forge", cut=1, on_value=True, grid=True), issues


def _token(expires: float | None, now: float, source: str) -> tuple[Part | None, list[Row]]:
    if expires is None or expires - now > EXPIRY_WARNING:
        return None, []
    day = time.gmtime(expires)
    state = f"{'expired' if expires <= now else 'expires'} {time.strftime('%b', day)} {day.tm_mday}, {day.tm_year}"
    return Part([(WARNING, (state,))], "Token", cut=None), [(WARNING, f"{source} token {state}")]


def _combined(entries: tuple[Entry, ...], repos: list[str], now: float, token: str, latest: int,
              prefix: str = "") -> list[Part]:
    commits = [(entry, repo) for entry, repo in zip(entries, repos) if entry.name != "Status" and " " in entry.name]
    commits.sort(key=lambda pair: pair[0].at if pair[0].at is not None else -math.inf, reverse=True)
    rows: list[tuple[int, tuple[str, ...]]] = [(FINE, ("Repo", "SHA", "Commit", "Age"))]
    for entry, repo in commits[:latest]:
        age = f"{elapsed(now - entry.at)} ago" if entry.at is not None and entry.at <= now else "-"
        rows.append((FINE, (clip(_short(repo, prefix), 24), entry.name.rsplit(" ", 1)[1],
                            clean(entry.values[0], token, 64), age)))
    if not commits:
        rows += [(entry.level, (clean(entry.values[0], token, 64), "", "", "")) for entry in entries
                 if entry.name == "Status"] or [(FINE, ("no pushes", "", "", ""))]
    part = Part(rows, "Pushes", "llll", heads=True, cut=2, only="embed image")
    narrow = [(lv, (clip(c[0], 8) if c[1] else c[0], *c[1:])) for lv, c in rows]
    hidden = len(commits) - min(len(commits), latest)
    return [_summary(part, hidden, "commit"), _summary(part._replace(rows=narrow, only="text"), hidden, "commit")]


class Monitor:
    def __init__(self, settings: Settings, index: int):
        self.settings, self.index = settings, index
        self.client: Client = forgejo.Client(index + 1) if settings.type == "forgejo" else github.Client()
        self.data: dict[str, tuple[Entry, ...]] = {kind: (Entry("Status", ("checking",)),) for kind in settings.show}
        self.at = -math.inf
        self.lock = asyncio.Lock()
        self.task: asyncio.Task | None = None
        self.ready = False
        self._fetch_error: str | None = None
        self._run_groups: tuple[int, int] | None = None
        self._owners: dict[int, str] = {}
        self.expires: float | None = None
        self._credential = ""
        self.tasks: dict[int, str] = {}

    def _repos(self, kind: str) -> tuple[str, ...]:
        allowed = {repo.casefold() for repo in self.settings.filter.get(kind, self.settings.repos)}
        return tuple(repo for repo in self.settings.repos if repo.casefold() in allowed)

    def _repo(self, kind: str, entry: Entry, token: str) -> str:
        if id(entry) in self._owners:
            return self._owners[id(entry)]
        name = entry.name.rsplit(" ", 1)[0] if kind == "pushes" else entry.name
        for repo in self.settings.repos:
            if name.casefold() in {repo.casefold(), display(repo, token, self.settings.url, 210).casefold()}:
                return repo
        return name

    def _entries(self, kind: str, token: str) -> tuple[Entry, ...]:
        entries = self.data[kind]
        if kind not in self.settings.filter:
            return entries
        allowed = {repo.casefold() for repo in self._repos(kind)}
        return tuple(entry for entry in entries if entry.name == "Status"
                     or self._repo(kind, entry, token).casefold() in allowed)

    def _active_runs(self, entries: tuple[Entry, ...], token: str) -> tuple[Entry, ...]:
        latest: dict[tuple[str, str], Entry] = {}
        for entry in entries:
            if len(entry.values) != 2:
                continue
            key = (self._repo("runs", entry, token), entry.workflow or entry.values[0].rsplit(" #", 1)[0])
            previous = latest.get(key)
            at = entry.at if entry.at is not None else -math.inf
            before = previous.at if previous is not None and previous.at is not None else -math.inf
            if previous is None or at > before:
                latest[key] = entry
        active = {id(entry) for entry in latest.values()}
        groups = (len(latest), sum(1 for e in latest.values() if e.workflow))
        if groups != self._run_groups:
            self._run_groups = groups
            log.debug("run alerts: %d workflows, %d grouped by workflow id", *groups)
        return tuple(entry for entry in entries if len(entry.values) != 2 or id(entry) in active)

    def _selected(self, entries: tuple[Entry, ...], token: str) -> tuple[Entry, ...]:
        order = {repo.casefold(): i for i, repo in enumerate(self.settings.repos)}
        entries = tuple(sorted(entries, key=lambda entry:
                               order.get(self._repo("runs", entry, token).casefold(), len(order))))
        return _latest(entries, self.settings.latest)

    def _ordered(self, kind: str, entries: tuple[Entry, ...], token: str) -> tuple[Entry, ...]:
        rank: dict[str, int] = {}
        for repo in (*self.settings.pinned, *self.settings.repos):
            rank.setdefault(repo.casefold(), len(rank))
        return tuple(sorted(entries, key=lambda entry: rank.get(self._repo(kind, entry, token).casefold(), len(rank))))

    def _groups(self, entries: tuple[Entry, ...], token: str) -> dict[str, tuple[Entry, ...]]:
        grouped: dict[str, list[Entry]] = {}
        for entry in entries:
            grouped.setdefault(self._repo("pushes", entry, token), []).append(entry)
        return {repo: tuple(rows) for repo, rows in grouped.items()}

    def start(self, session: aiohttp.ClientSession, runs: Runs | None = None) -> asyncio.Task | None:
        if time.monotonic() - self.at >= EVERY and (self.task is None or self.task.done()):
            self.task = asyncio.create_task(self.refresh(session, runs))
            return self.task
        return None

    async def close(self) -> None:
        if self.task is not None:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task

    async def _one(self, api: API, kind: str, repo: str | None) -> list[Entry]:
        reason = "could not read (invalid data)"
        start = time.monotonic()
        try:
            method = getattr(self.client, kind)
            return await method(api, repo) if repo is not None else await method(api)
        except Problem as error:
            self._fetch_error = type(error).__name__
            reason = AUTH if str(error) == "auth failed" else f"could not read ({error})"
            log.debug("forge %d %s %s failed after %.1fs: %s (HTTP %d)", self.index + 1, kind,
                      api.text(repo or "forge", 210), time.monotonic() - start, reason, error.status)
        except Exception as error:
            self._fetch_error = type(error).__name__
            log.exception("forge %d %s poll failed (%s)", self.index + 1, kind, type(error).__name__, exc_info=False)
        return [Entry(api.text(repo or "Forge", 210), (api.text(reason),), level=WARNING if repo else CRITICAL)]

    async def refresh(self, session: aiohttp.ClientSession, runs: Runs | None = None) -> None:
        async with self.lock:
            if time.monotonic() - self.at < EVERY:
                return
            self.at = time.monotonic()
            started, self._fetch_error = time.monotonic(), None
            cfg = self.settings
            secret = os.environ.get(cfg.token_env, "").strip()
            digest = hashlib.sha256(secret.encode()).hexdigest()
            if digest != self._credential:
                self.expires, self._credential = None, digest
            try:
                api = API(session, cfg.url + self.client.prefix, secret, self.client.scheme)
                api.recent_runs = "runs" in cfg.show
                api.commit_limit = max(3, cfg.latest)
                api.root = cfg.url
                work = [*((kind, None) for kind in cfg.show if kind in REPOLESS),
                        *((kind, repo) for kind in cfg.show if kind not in REPOLESS for repo in self._repos(kind))]
                result = await asyncio.gather(*(self._one(api, kind, repo) for kind, repo in work))
                groups: dict[str, list[Entry]] = {kind: [] for kind in cfg.show}
                owners: dict[int, str] = {}
                for (kind, repo), entries in zip(work, result):
                    groups[kind].extend(entries)
                    if repo is not None:
                        owners.update((id(entry), repo) for entry in entries)
                self.data = {kind: tuple(entries) for kind, entries in groups.items()}
                self._owners = owners
                self.tasks = api.tasks
                if api.expires is not None:
                    self.expires = api.expires
                log.debug("forge %d ran %d checks; access expires %s", self.index + 1, len(work),
                          "unknown" if self.expires is None else time.strftime("%Y-%m-%d", time.gmtime(self.expires)))
            except Problem as error:
                self._fetch_error = type(error).__name__
                log.debug("forge %d token is unset or invalid", self.index + 1)
                self.data = {kind: (Entry("Status", (AUTH,), level=WARNING),) for kind in cfg.show}
                self._owners, self.tasks = {}, {}
            except (Exception, asyncio.CancelledError) as error:
                self._fetch_error = type(error).__name__
                raise
            finally:
                self.at = time.monotonic()
                if runs is not None:
                    runs.done(f"forges {self.index + 1}", started, self._fetch_error)
            self.ready = True

    def summary(self) -> Row:
        token = os.environ.get(self.settings.token_env, "").strip()
        entries = [entry for kind in self.data for entry in (
            self._active_runs(self._entries(kind, token), token) if kind == "runs" else self._entries(kind, token))]
        if not self.ready:
            return FINE, "checking"
        down = ("could not read (unreachable)", "could not read (timeout)", "unreachable")
        if entries and all(entry.values[0] in down for entry in entries):
            return CRITICAL, "unreachable"
        ci = self._entries("ci", token) if "ci" in self.data else ()
        counts = {state: sum(entry.values[0] == state for entry in ci)
                  for state in ("pass", "fail", "running", "cancelled", "no runs")}
        words = {"pass": "passing",  # a CI state word, not a password. reviewed 2026-11  # nosec B105
                 "fail": "failing", "running": "running", "cancelled": "cancelled", "no runs": "without runs"}
        detail = ", ".join(f"{n} {words[state]}" for state, n in counts.items() if n)
        text = plural(len(self.settings.repos), "repo") + (": " + detail if detail else "")
        expiry = WARNING if _token(self.expires, time.time(), "")[0] else FINE
        return max([entry.level for entry in entries] + [expiry]), text

    def section(self, now: float | None = None, containers: Sequence[Container] = ()) -> Section:
        now = time.time() if now is None else now
        cfg = self.settings
        token = os.environ.get(cfg.token_env, "").strip()
        title = display(cfg.name or self.client.label, token, cfg.url, 120)
        parts = []
        issues = []
        prefix = _prefix(cfg.repos)
        token_part, token_issues = _token(self.expires, now, title)
        for kind in cfg.show:
            entries = self._entries(kind, token)
            if kind == "runs":
                _, problems = _runs(self._active_runs(entries, token), now, token, title, prefix=prefix)
                shown = self._selected(entries, token)
                run_parts, _ = _runs(shown, now, token, title, len(entries) - len(shown), prefix)
                parts.extend(run_parts)
                issues.extend(problems)
                continue
            if kind == "jobs":
                job_parts, problems = _jobs(self._ordered(kind, entries, token), _orphans(self.tasks, containers),
                                            now, token, title, min(cfg.latest, JOBS), prefix)
                parts.extend(job_parts)
                issues.extend(problems)
                continue
            if kind == "vitals":
                part, problems = _vitals(entries, token, title, token_part)
                parts.append(part)
                issues.extend(problems)
                continue
            if kind != "pushes":
                part, problems = _part(kind, self._ordered(kind, entries, token), now, token, title, "",
                                       prefix=prefix)
                parts.append(part)
                issues.extend(problems)
                continue
            batches = self._groups(entries, token)
            for repo, batch in batches.items():
                issues.extend(_part(kind, batch, now, token, title, display(repo, token, cfg.url, 210))[1])
            names = [display(self._repo(kind, entry, token), token, cfg.url, 210) for entry in entries]
            combined = _combined(entries, names, now, token, cfg.latest, prefix)
            if cfg.pushes == "combined":
                parts.extend(combined)
                continue
            for entry in self._ordered(kind, tuple(_latest(batch, 1)[0] for batch in batches.values()), token):
                repo = self._repo(kind, entry, token)
                part = _part(kind, _latest(batches[repo], 3), now, token, title, display(repo, token, cfg.url, 210),
                             prefix=prefix)[0]
                parts.append(part._replace(only="embed image"))
            parts.append(combined[1])
        if token_part is not None and "vitals" not in cfg.show:
            parts.append(token_part)
        issues.extend(token_issues)
        return Section(key(self.index), title, parts, issues=issues, issues_limit=5)


def watched(monitors: list[Monitor], containers: Sequence[Container], fresh: bool) -> Sequence[Container]:
    """Task ids are per forge, so job containers are attributed only to a lone Forgejo monitor."""
    return containers if fresh and sum(monitor.settings.type == "forgejo" for monitor in monitors) == 1 else ()


async def poll(monitors: list[Monitor], session: aiohttp.ClientSession, wait: float, runs: Runs | None = None) -> None:
    first = []
    for monitor in monitors:
        task = monitor.start(session, runs)
        if task is not None and not monitor.ready:
            first.append(task)
    if first:
        await asyncio.wait(first, timeout=wait)
