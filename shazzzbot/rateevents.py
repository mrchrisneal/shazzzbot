"""Bounded, anonymous observations of actual Discord rate-limit responses."""
from __future__ import annotations

import contextvars
import math
import re
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields, replace
from typing import Any
from urllib.parse import urlsplit

from .schema import SECTIONS

MAXIMUM = 10
DAY = 86400.0
MAX_AT = 253402214400.0
KINDS = {"panel-post", "panel-edit", "cleanup", "command", "audit", "notice", "other"}
NOTICES = {"power", "task", "maintenance", "other", ""}
RESULTS = {"pending", "success", "http-failure", "cancelled", "timeout", "untraced", "interrupted", "unknown"}
SCOPES = {"user", "shared", "global", "unknown"}
BUCKET = re.compile(r"[a-fA-F0-9]{32,64}")
COMMAND = re.compile(r"[a-z][a-z0-9_-]{0,31}(?: [a-z][a-z0-9_-]{0,31}){0,2}")
ROUTES = {
    "message": r"/channels/[0-9]+/messages/[0-9]+",
    "messages": r"/channels/[0-9]+/messages",
    "bulk-delete": r"/channels/[0-9]+/messages/bulk-delete",
    "interaction": r"/interactions/[0-9]+/[^/]+/callback",
    "webhook": r"/webhooks/[0-9]+/[^/]+",
    "webhook-message": r"/webhooks/[0-9]+/[^/]+/messages/(?:[0-9]+|@original)",
    "command-permissions": r"/applications/[0-9]+/guilds/[0-9]+/commands/permissions",
    "commands": r"/applications/[0-9]+(?:/guilds/[0-9]+)?/commands(?:/[0-9]+)?",
    "member": r"/guilds/[0-9]+/members/[0-9]+",
    "gateway": r"/gateway(?:/bot)?", "self": r"/users/@me", "channel": r"/channels/[0-9]+",
}
_PATTERNS = {key: re.compile(pattern) for key, pattern in ROUTES.items()}


def route(method: str, path: str) -> str:
    if method not in {"GET", "POST", "PATCH", "PUT", "DELETE"}:
        return "other"
    try:
        path = re.sub(r"^/api/v[0-9]+", "", urlsplit(path).path)
    except ValueError:
        return "other"
    return next((method + " " + name for name, pattern in _PATTERNS.items() if pattern.fullmatch(path)), "other")


def numeric(value: Any, maximum: float = DAY) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (float, int)) \
            or not 0 <= value <= maximum or not math.isfinite(value):
        raise ValueError("invalid event measurement")
    return float(value)


@dataclass(frozen=True)
class Activity:
    kind: str = "other"
    channel: str = "other"
    command: str = ""
    notice: str = ""
    packet: int | None = None
    sections: tuple[str, ...] = ()

    def validate(self) -> None:
        if self.kind not in KINDS or self.notice not in NOTICES \
                or self.channel not in {"commands", "audit", "other"} \
                and re.fullmatch(r"o[1-9][0-9]{0,2}", self.channel) is None \
                or self.command and COMMAND.fullmatch(self.command) is None \
                or self.packet is not None and (type(self.packet) is not int or not 1 <= self.packet <= 99) \
                or len(self.sections) > len(SECTIONS) or any(s not in SECTIONS for s in self.sections):
            raise ValueError("invalid event activity")


@dataclass
class Event:
    at: float
    route: str
    activity: Activity
    media: bool
    scope: str
    bucket: str | None
    header: float | None
    body: float | None
    before: float | None
    after: float | None
    image_before: float | None = None
    image_after: float | None = None
    result: str = "pending"
    operation: object | None = field(default=None, repr=False, compare=False)

    def dump(self) -> dict:
        return {key: value for key, value in vars(self).items() if key not in {"activity", "operation"}} | {
            "activity": asdict(self.activity) | {"sections": list(self.activity.sections)}}


@dataclass
class Request:
    history: History
    route: str
    events: list[Event] = field(default_factory=list)

    def finish(self, result: str) -> None:
        for event in self.events:
            event.result = result


@dataclass(frozen=True)
class Frame:
    history: History | None = None
    activity: Activity = Activity()
    operation: object | None = None
    request: Request | None = None


CURRENT: contextvars.ContextVar[Frame | None] = contextvars.ContextVar("discord_rate_event", default=None)


def current() -> Frame:
    return CURRENT.get() or Frame()


@contextmanager
def scope(history: History | None, kind: str, channel: str, *, command: str | None = None,
          notice: str | None = None, packet: int | None = None, sections: tuple[str, ...] = ()) -> Iterator[None]:
    parent = current().activity
    activity = Activity(kind, channel, parent.command if command is None else command,
                        parent.notice if notice is None else notice, packet, sections)
    activity.validate()
    token = CURRENT.set(Frame(history, activity, object()))
    try:
        yield
    finally:
        CURRENT.reset(token)


@contextmanager
def request(history: History, method: str, path: str) -> Iterator[Request]:
    frame = current()
    local = Request(history, route(method, path))
    token = CURRENT.set(replace(frame, request=local))
    try:
        yield local
    finally:
        CURRENT.reset(token)


def command(data: Any, registered: dict[str, Any], qualified: str | None = None) -> str:
    names = []
    for _ in range(3):
        if not isinstance(data, dict) or not isinstance(data.get("name"), str):
            return ""
        names.append(data["name"])
        options = data.get("options", [])
        if not isinstance(options, list):
            return ""
        nested = [v for v in options if isinstance(v, dict) and type(v.get("type")) is int and v["type"] in {1, 2}]
        if not nested:
            key = " ".join(names)
            if key in registered and COMMAND.fullmatch(key):
                return key
            if qualified in registered and qualified is not None and COMMAND.fullmatch(qualified) \
                    and names == qualified.split()[-1:]:
                return qualified
            return ""
        if len(nested) != 1 or len(options) != 1:
            return ""
        data = nested[0]
    return ""


class History:
    def __init__(self) -> None:
        self.items: deque[Event] = deque(maxlen=MAXIMUM)
        self.unavailable = False
        self.transport: Callable[..., Any] | None = None

    def add(self, at: float, method: str, path: str, media: bool, scope: str, bucket: Any,
            header: float | None, body: float | None, before: float | None, after: float | None) -> Event:
        frame = current()
        local = frame.request if frame.request is not None and frame.request.history is self else None
        activity = frame.activity if frame.history is self else Activity()
        event = Event(at, route(method, path), activity, media, scope if scope in SCOPES else "unknown",
                      bucket if isinstance(bucket, str) and BUCKET.fullmatch(bucket) else None,
                      header, body, before, after, result="pending" if local is not None else "untraced",
                      operation=frame.operation if frame.history is self else None)
        self.items.append(event)
        self.unavailable = False
        if local is not None:
            local.events.append(event)
        return event

    def current(self) -> list[Event]:
        frame = current()
        if frame.request is not None and frame.request.history is self:
            return frame.request.events
        return [event for event in self.items if frame.operation is not None and event.operation is frame.operation]

    def refine(self, body: float, after: float | None) -> None:
        events = self.current()
        if events:
            events[-1].body, events[-1].after = body, after

    def spacing(self, before: float, after: float) -> None:
        for event in self.current():
            if event.media:
                if event.image_before is None:
                    event.image_before = before
                event.image_after = after

    def outcome(self, result: str) -> None:
        for event in self.current():
            event.result = result

    def dump(self) -> list[dict]:
        return [event.dump() for event in self.items]

    def restore(self, raw: Any) -> None:
        if not isinstance(raw, list) or len(raw) > MAXIMUM:
            raise ValueError("invalid event history")
        parsed: list[Event] = []
        allowed_routes = {"other", *(m + " " + path for m in ("GET", "POST", "PATCH", "DELETE", "PUT")
                                   for path in ROUTES)}
        for row in raw:
            if not isinstance(row, dict) or set(row) != {f.name for f in fields(Event) if f.name != "operation"}:
                raise ValueError("invalid event")
            fields_dict = dict(row)
            activity = dict(fields_dict.pop("activity"))
            if set(activity) != {f.name for f in fields(Activity)} or not isinstance(activity["sections"], list):
                raise ValueError("invalid event activity")
            activity["sections"] = tuple(activity["sections"])
            labels = Activity(**activity)
            labels.validate()
            event = Event(activity=labels, **fields_dict)
            if event.route not in allowed_routes or event.scope not in SCOPES or event.result not in RESULTS \
                    or type(event.media) is not bool or event.bucket is not None \
                    and (not isinstance(event.bucket, str) or BUCKET.fullmatch(event.bucket) is None):
                raise ValueError("invalid event fields")
            if numeric(event.at, MAX_AT) is None:
                raise ValueError("missing event time")
            if parsed and event.at < parsed[-1].at:
                raise ValueError("unordered event history")
            for key in ("header", "body", "before", "after", "image_before", "image_after"):
                numeric(getattr(event, key))
            if event.result == "pending":
                event.result = "interrupted"
            parsed.append(event)
        self.items = deque(parsed, maxlen=MAXIMUM)
