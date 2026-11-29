import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from shazzzbot import bot as B
from shazzzbot import commands as C
from shazzzbot.config import Config, Output
from shazzzbot.docker import Container
from shazzzbot.host import Snapshot
from tests.test_unraid import DISKS, VAR

GUILD, PANEL, AUDIT = 10, 20, 30

OPER, VIEWER, STRANGER, VIEW_ROLE = 1, 2, 3, 99

PERMS = {"operate": {"users": [OPER]}, "view": {"roles": [VIEW_ROLE]}}

WEB = Container("c1", "web", "running", "Up 1 hour")

def make_bot(tmp_path, *, outputs=None, **kw) -> B.Bot:
    C._refusal_logged.clear()
    cfg = Config(token="t", guild_id=GUILD, outputs=[Output(PANEL)] if outputs is None else outputs,
                 audit_channel_id=AUDIT, perms=PERMS,
                 state_file=str(tmp_path / "data" / "state.json"), emhttp=str(tmp_path / "emhttp"),
                 host_root=str(tmp_path / "host"), **kw)
    b = B.Bot(cfg)
    b.host.poll = MagicMock(return_value=Snapshot(load=(1.0, 1.0, 1.0)))
    return b

async def sampled(b: B.Bot, n: int = 1) -> None:
    """The first sample only sets the baseline, so n recorded samples take n + 1 polls."""
    for _ in range(n + 1):
        await b.sample()

def with_array(tmp_path) -> None:
    (tmp_path / "emhttp").mkdir()
    (tmp_path / "emhttp" / "var.ini").write_text(VAR)
    (tmp_path / "emhttp" / "disks.ini").write_text(DISKS)

def channel(*old) -> MagicMock:
    """A panel channel whose history holds old, newest first."""
    ch = MagicMock(spec=discord.TextChannel)
    ch.guild = SimpleNamespace(id=GUILD)
    ch.send = AsyncMock(return_value=SimpleNamespace(id=777))
    ch.fetch_message = AsyncMock()

    async def history(limit):
        for m in old:
            yield m
    ch.history = history
    return ch

def wire(b: B.Bot, panel_ch=None, audit_ch=None) -> None:
    if isinstance(audit_ch, MagicMock) and isinstance(audit_ch, discord.TextChannel) and "guild" not in vars(audit_ch):
        audit_ch.guild = SimpleNamespace(id=b.cfg.guild_id)
    chans = {PANEL: panel_ch, AUDIT: audit_ch}
    b.get_channel = lambda cid: chans.get(cid)  # type: ignore[method-assign]

def ctx(user: int, roles=(), guild: int = GUILD) -> MagicMock:
    c = MagicMock()
    c.author = SimpleNamespace(id=user, roles=[SimpleNamespace(id=r) for r in roles])
    c.guild_id = guild
    c.guild = SimpleNamespace(id=guild, fetch_member=AsyncMock(side_effect=lambda _: c.author))
    c.respond, c.defer, c.edit = AsyncMock(), AsyncMock(), AsyncMock()
    return c

def commands(b: B.Bot) -> dict:
    from tests.command_context import prepare

    out = {}
    for c in b.pending_application_commands:
        for s in c.walk_commands() if isinstance(c, discord.SlashCommandGroup) else [c]:
            if isinstance(s, discord.SlashCommand):
                out[s.qualified_name] = prepare(s)
    return out

def not_found() -> discord.NotFound:
    return discord.NotFound(MagicMock(status=404, reason="Not Found"), "gone")

def titles(embeds) -> list:
    return [e.title for e in embeds]

def stub_render(b: B.Bot, keys=("history",)):
    b.collect = AsyncMock(return_value=[])  # type: ignore[method-assign]
    b._fit = MagicMock(return_value=["E"])  # type: ignore[method-assign]
    b.image_keys = lambda board=None: keys  # type: ignore[method-assign]
    b.image_files = AsyncMock(side_effect=lambda board=None: ["F"] if keys else [])  # type: ignore[method-assign]
    if not keys:
        for board in b.boards:
            board.mode = "text"

def edited(msg) -> MagicMock:
    msg.edit = AsyncMock(return_value=msg)
    return msg

def limited() -> discord.HTTPException:
    return discord.HTTPException(MagicMock(status=429, reason="Too Many Requests"),
                                 {"code": 400009, "message": "upload limit"})

def cmd_bot(tmp_path) -> tuple[B.Bot, dict]:
    b = make_bot(tmp_path, restart_allow=["w*"])
    C.register(b)
    b.refresh = AsyncMock()  # type: ignore[method-assign]
    b.build = AsyncMock(return_value=["E"])  # type: ignore[method-assign]
    b.image_files = AsyncMock(return_value=["F"])  # type: ignore[method-assign]
    b.status_reply = AsyncMock(return_value=(["E"], ["F"]))  # type: ignore[method-assign]
    b.audit = AsyncMock(return_value=True)  # type: ignore[method-assign]
    b.docker = MagicMock(restart=AsyncMock(), list=AsyncMock(return_value=[WEB]))
    b.containers = [WEB]
    wire(b, audit_ch=channel())
    return b, commands(b)

def release_reply(status, body):
    async def chunks(size):
        yield json.dumps(body).encode()
    response = MagicMock(status=status, headers={})
    response.content.iter_chunked = chunks
    return MagicMock(__aenter__=AsyncMock(return_value=response), __aexit__=AsyncMock(return_value=False))

def press(index: int | None, user: int = OPER):
    async def respond(prompt, view, ephemeral):
        assert ephemeral
        hit = SimpleNamespace(user=SimpleNamespace(id=user), response=SimpleNamespace(edit_message=AsyncMock()))
        if index is None:
            view._dispatch_timeout()  # py-cord's own timeout path: no button was pressed
        else:
            assert await view.interaction_check(hit)
            await view.children[index].callback(hit)
            hit.response.edit_message.assert_awaited_once()
    return respond

def named(user: int, command: str | None) -> MagicMock:
    c = ctx(user)
    c.command = SimpleNamespace(qualified_name=command) if command else None
    return c
