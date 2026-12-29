# Pookie Bot - Discord bot for GYATatouille
# Copyright (C) 2026 no7here
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.

# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

# ========================================================================
# Listens for Discord & bot events and passes them to utilities/logs.py
# - Messages & DMs (sent, edited, deleted)
# - Catching up on messages missed whilst offline

import asyncio
import json
import time
import discord

from discord.ext import commands, tasks

from utilities import logs
from utilities.output import Logger
from utilities.config import config

# Catching up starts this far before the last known message, as messages aren't always saved in the exact order they were sent
_CATCH_UP_OVERLAP = 300

class Logs(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

        # Message ID to catch up from on start-up, read before connecting as new messages would move it
        self.catch_up_point = None
        self.catch_up_lock = asyncio.Lock()

        # When the connection to Discord dropped, or None whilst connected
        self.disconnected_at = None

        # Starts retrying events the database missed when cog starts
        self.unsaved_retry.start()

    async def cog_load(self):
        self.catch_up_point = await logs.fetch_catch_up_point()

    def cog_unload(self):
        self.unsaved_retry.cancel()

    # ==========
    # CONNECTION
    # ==========

    # Runs on start-up, and again whenever Discord couldn't resume the last connection, meaning events were missed
    @commands.Cog.listener()
    async def on_ready(self):
        point = self.catch_up_point

        if self.disconnected_at:
            dropped = discord.utils.time_snowflake(self.disconnected_at)
            point = min(point, dropped) if point else dropped

        self.disconnected_at = None
        self.catch_up_point = None

        await self._catch_up(point)

    @commands.Cog.listener()
    async def on_disconnect(self):
        # Fires on every failed attempt to reconnect too, so only the first one counts
        if self.disconnected_at is None:
            self.disconnected_at = discord.utils.utcnow()
            Logger.warning("Lost connection to Discord. Reconnecting.")

    # Discord sends everything that was missed when a connection resumes, so there is nothing to catch up on
    @commands.Cog.listener()
    async def on_resumed(self):
        self.disconnected_at = None
        Logger.info("Connection to Discord resumed.")

    # ========
    # MESSAGES
    # ========

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        await self._handle_message(message)

    # Uses the raw event, as the normal one only fires for messages the bot still has in memory
    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent):
        message = payload.message

        if not logs.is_logged(logs.get_guild_id(message), payload.channel_id):
            return

        saved = await logs.fetch_message(message.id)
        extras = json.loads(logs.get_extras(message) or "{}")

        # Discord also sends an edit when it adds a link preview, or when a message is pinned
        if message.edited_at and self._is_edited(message, saved, extras):
            await logs.save_edit(message)
        elif saved and extras != saved.get("extras"):
            await logs.save_extras(message)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        if not logs.is_logged(payload.guild_id, payload.channel_id):
            return

        await self._handle_deletion(payload.message_id, payload.guild_id, payload.channel_id, payload.cached_message)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent):
        if not logs.is_logged(payload.guild_id, payload.channel_id):
            return

        cached = {message.id: message for message in payload.cached_messages}

        for message_id in sorted(payload.message_ids):
            await self._handle_deletion(message_id, payload.guild_id, payload.channel_id, cached.get(message_id))

    # =====
    # TASKS
    # =====

    # Saves events that were kept in the local file whilst the database was down
    @tasks.loop(seconds=10)
    async def unsaved_retry(self):
        try:
            await logs.retry_unsaved()
        except Exception as e:
            Logger.warning("A critical error occurred whilst saving waiting events, but was caught by the global task exception capture to prevent the task stopping.", str(e), task=True)

    # ================
    # INTERNAL HELPERS
    # ================

    # Shared by new messages and ones found whilst catching up. Returns whether the message is new
    async def _handle_message(self, message: discord.Message) -> bool:
        if not logs.is_logged(logs.get_guild_id(message), message.channel.id):
            return False

        return await logs.save_message(message)

    # Saves a deletion, returning the last known version of the message if there is one
    async def _handle_deletion(self, message_id: int, guild_id: int | None, channel_id: int, cached: discord.Message | None) -> dict | None:
        saved = await logs.fetch_message(message_id)

        # The database might be down, or the message might be older than the logs
        if not saved and cached:
            saved = {
                "user_id": cached.author.id,
                "content": logs.get_content(cached),
                "extras": json.loads(logs.get_extras(cached) or "{}"),
                "is_bot": cached.author.bot
            }

        # An ID of 0 means nobody knows who sent it
        await logs.save_deletion(message_id, guild_id, channel_id, saved["user_id"] if saved else 0, saved["is_bot"] if saved else False)

        return saved

    # Whether someone actually changed a message, rather than Discord updating it
    def _is_edited(self, message: discord.Message, saved: dict | None, extras: dict) -> bool:
        if not saved or logs.get_content(message) != saved.get("content"):
            return True

        old_extras = saved.get("extras") or {}

        if [a["id"] for a in extras.get("attachments", [])] != [a["id"] for a in old_extras.get("attachments", [])]:
            return True

        # Only bots can edit embeds themselves, for anyone else it's just a link preview
        return message.author.bot and extras.get("embeds") != old_extras.get("embeds")

    # Saves every message sent since the given message ID
    async def _catch_up(self, point: int | None):
        # Nothing has been logged before, so there is nothing to catch up on
        if not point:
            return

        async with self.catch_up_lock:
            # Kept in the database until this finishes. If the bot stops halfway, newer messages will already be saved and the gap would otherwise be forgotten
            await logs.save("state", ("catch_up", str(point)))

            started = time.monotonic()
            after = discord.Object(id=max(point - (_CATCH_UP_OVERLAP * 1000 << 22), 0))
            recovered = 0
            failed = False

            for channel in await self._get_readable_channels(after.id):
                try:
                    async for message in channel.history(limit=None, after=after, oldest_first=True):
                        recovered += await self._handle_message(message)
                except Exception as e:
                    failed = True
                    Logger.warning(f"Failed to catch up on messages in channel (ID: {channel.id}). It will be tried again on the next restart. Check log.", str(e))

            if not failed:
                await logs.save("state_clear", ("catch_up",))

            if recovered:
                Logger.info(f"Caught up on {recovered} messages sent whilst offline in {time.monotonic() - started:.1f}s.")

    # Finds every channel with messages newer than the given ID that the bot is able to read
    async def _get_readable_channels(self, after_id: int) -> list:
        channels = []

        for server_config in config.get("servers") or []:
            guild = self.bot.get_guild(server_config.get("guild_id"))

            if not guild:
                continue

            for channel in [*guild.text_channels, *guild.voice_channels, *guild.stage_channels, *guild.threads]:
                permissions = channel.permissions_for(guild.me)

                if not logs.is_logged(guild.id, channel.id) or not (permissions.view_channel and permissions.read_message_history):
                    continue

                # Discord already says what the newest message is, so quiet channels don't need a request
                if channel.last_message_id and channel.last_message_id > after_id:
                    channels.append(channel)

        for channel_id in await logs.fetch_dm_channels():
            channels.append(self.bot.get_partial_messageable(channel_id, type=discord.ChannelType.private))

        return channels

async def setup(bot):
    await bot.add_cog(Logs(bot))
