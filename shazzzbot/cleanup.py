"""Bounded cleanup of expired channel messages."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from typing import TYPE_CHECKING

import discord
from discord.ext import tasks

from . import discordauth, rateevents

if TYPE_CHECKING:
    from .bot import Bot

log = logging.getLogger("shazzzbot")
LIMIT = 500
TIMEOUT = 600
BACKLOG_MINUTES = 10


class Cleanup:
    def __init__(self, bot: Bot):
        self.bot = bot
        self.warned: set[int] = set()
        self.resume: dict[int, int] = {}

    def start(self) -> None:
        if self.bot.cfg.cleanup_hours and not self.loop.is_running():
            self.loop.start()

    def cancel(self) -> None:
        self.loop.cancel()

    @tasks.loop(hours=1)
    async def loop(self) -> None:
        backlog = await self.sweep()
        minutes = BACKLOG_MINUTES if backlog else 60
        if 60 * (self.loop.hours or 0) + (self.loop.minutes or 0) != minutes:
            log.info("cleanup: sweep interval now %d minutes%s", minutes, " (backlog remains)" if backlog else "")
            self.loop.change_interval(hours=0, minutes=minutes)

    async def _warn(self, channel: discord.TextChannel) -> None:
        if channel.id in self.warned:
            return
        self.warned.add(channel.id)
        text = (f"Channel cleanup is unavailable in <#{channel.id}>; give Shazzzbot Manage Messages in "
                f"<#{channel.id}> to enable cleanup, and allow View Channel and Read Message History.")
        log.warning("%s", text)
        try:
            if self.bot.user is not None:
                async with asyncio.timeout(TIMEOUT):
                    await self.bot.audit(self.bot.user, text)
        except TimeoutError:
            log.warning("cleanup warning audit timed out for channel %d", channel.id)
        except Exception as error:
            log.warning("could not post cleanup warning for channel %d (%s)", channel.id, type(error).__name__,
                        exc_info=True)

    async def sweep(self) -> bool:
        """Returns True when a channel may still hold expired messages beyond this sweep's limit."""
        backlog = False
        if not self.bot.cfg.cleanup_hours:
            return backlog
        channels = {board.channel_id for board in self.bot.boards}
        if self.bot.cfg.commands_channel_id:
            channels.add(self.bot.cfg.commands_channel_id)
        if self.bot.cfg.audit_channel_id:
            channels.discard(self.bot.cfg.audit_channel_id)
        cutoff = discord.utils.utcnow() - timedelta(hours=self.bot.cfg.cleanup_hours)
        for channel_id in sorted(channels):
            channel = self.bot.get_channel(channel_id)
            if not isinstance(channel, discord.TextChannel) or channel.guild.id != self.bot.cfg.guild_id:
                log.debug("cleanup skipped channel %d: not a text channel in the configured guild", channel_id)
                continue
            started = time.monotonic()
            counts = {"kept": 0, "inspected": 0, "last": 0}
            deleted: int | None = None
            after = self.resume.get(channel_id)

            def delete(message: discord.Message, counts: dict[str, int] = counts, channel_id: int = channel_id) -> bool:
                counts["inspected"] += 1
                counts["last"] = message.id
                own = self.bot.user is not None and message.author.id == self.bot.user.id
                other_bot = message.author.bot and not own
                live = [item for board in self.bot.boards for item in board.messages]
                protected = any(item.message_id == message.id for item in live)
                # recovery may adopt an own message after this check while a post is uncertain
                pending = own and any(item.post_nonce is not None for board in self.bot.boards
                                      if board.channel_id == channel_id for item in board.messages)
                keep = protected or pending or message.pinned or message.created_at >= cutoff or other_bot
                counts["kept"] += int(keep)
                return not keep

            try:
                me = channel.guild.me
                permissions = channel.permissions_for(me) if me is not None else None
                if permissions is None or not (permissions.view_channel and permissions.read_message_history
                                               and permissions.manage_messages):
                    await self._warn(channel)
                    continue
                async with asyncio.timeout(TIMEOUT):
                    with rateevents.scope(self.bot.rate_budget.events, "cleanup", self.bot.rate_channel(channel_id)):
                        deleted = len(await channel.purge(
                            limit=LIMIT, before=cutoff, after=discord.Object(after) if after else None,
                            oldest_first=True, check=delete, bulk=True, reason="Expired channel history"))
            except TimeoutError:
                backlog = True
                log.warning("cleanup timed out in channel %d; retrying at the next sweep", channel_id)
            except discord.Forbidden:
                await self._warn(channel)
            except discordauth.Blocked:
                log.warning("cleanup blocked in channel %d; retrying at the next sweep", channel_id)
            except Exception as error:
                log.warning("cleanup delayed in channel %d (%s); retrying at the next sweep", channel_id,
                            type(error).__name__, exc_info=True)
            finally:
                backlog = backlog or counts["inspected"] >= LIMIT
                if deleted is not None and counts["inspected"] >= LIMIT:
                    self.resume[channel_id] = counts["last"]
                elif deleted is not None:
                    self.resume.pop(channel_id, None)
                log.debug("cleanup channel %d: deleted=%s kept=%d inspected=%d elapsed=%.3fs", channel_id,
                          deleted if deleted is not None else "unknown", counts["kept"], counts["inspected"],
                          time.monotonic() - started)
        return backlog
