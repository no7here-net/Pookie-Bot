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

# Handles posting to the log channels
# - Queueing, as Discord limits how fast messages can be sent
# - Everything that goes through Logger

import aiohttp
import discord
import asyncio
import io
import time

from collections import deque

from utilities.config import config
from utilities.embeds import Embeds
from utilities.logs import get_log_channels
from utilities.output import Logger

# Set once posting has started, nothing is posted before then
_bot = None

# Posts waiting to be sent in each channel
_waiting = {}

# Task sending the posts for each channel
_tasks = {}

# The last message in each channel that more can still be added to, along with the embeds already in it
_open_messages = {}

# Channels that couldn't be posted to, so it's only logged once
_failed_channels = set()

# When a log was last posted to any channel, to tell if Discord is working
_last_posted_at = None

# Starts posting everything that goes through Logger
def start_posting(bot: discord.Client):
    global _bot

    _bot = bot
    loop = asyncio.get_running_loop()

    # Logger is used from other threads too, but posts can only be queued from the bot's own one
    def listener(label: str, message: str, output: str | None):
        if not loop.is_closed():
            loop.call_soon_threadsafe(_post_log_entry, label, message, output)

    Logger.set_listener(listener)

# Gives anything still waiting up to 5 seconds to be sent, then stops
async def stop_posting():
    global _bot

    # Let the last few entries from Logger reach the queue first
    await asyncio.sleep(0)
    Logger.set_listener(None)

    for _ in range(50):
        if not any(_waiting.values()):
            break
        await asyncio.sleep(0.1)

    for task in _tasks.values():
        task.cancel()

    await asyncio.gather(*_tasks.values(), return_exceptions=True)

    _bot = None
    _waiting.clear()
    _tasks.clear()
    _open_messages.clear()

# Queues a log to be posted, or posts it in every server if it isn't about one
def post_log(category: str, embed: discord.Embed, guild_id: int = None, view: discord.ui.View = None, file: discord.File = None):
    if not _bot:
        return

    embed.timestamp = discord.utils.utcnow()

    for server_config in config.get("servers") or []:
        if guild_id and server_config.get("guild_id") != guild_id:
            continue

        channel_id = get_log_channels(server_config.get("guild_id")).get(category)

        if not channel_id:
            continue

        # Everything is already in the database, so drop the oldest if there are ever this many waiting
        waiting = _waiting.setdefault(channel_id, deque(maxlen=5000))
        waiting.append((embed, view, file))

        # The task stops once there is nothing left to send
        if channel_id not in _tasks or _tasks[channel_id].done():
            _tasks[channel_id] = asyncio.create_task(_send_posts(_bot, channel_id, category == "activity"))

# Cuts text down to fit in an embed
def shorten(text: str, length: int) -> str:
    return text if len(text) <= length else f"{text[:length - 3]}..."

# ================
# INTERNAL HELPERS
# ================

# Sends everything waiting for a channel. Batched ones are added to the last message until there are 10 in it
async def _send_posts(bot: discord.Client, channel_id: int, is_batched: bool):
    global _last_posted_at

    await bot.wait_until_ready()
    waiting = _waiting[channel_id]
    last_tried_at = None
    attempts = 0
    is_separate = False

    while waiting:
        message, embeds = _open_messages.get(channel_id) or (None, [])
        length = sum(len(embed) for embed in embeds)

        # Start a new one if the next post wouldn't fit
        if length + len(waiting[0][0]) > 6000:
            message, embeds, length = None, [], 0

        # Combine up to 10 embeds or 6000 characters into one message, as that's Discord's limit
        posts = []

        for post in waiting:
            embed, view, file = post
            length += len(embed)

            # Anything with a button or file is sent by itself, so it's clear which log it belongs to
            if posts and (is_separate or view or file or posts[0][1] or posts[0][2] or length > 6000 or len(embeds) + len(posts) == 10):
                break
            posts.append(post)

        try:
            channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)

            try:
                embeds = [*embeds, *[post[0] for post in posts]]

                if message:
                    await message.edit(embeds=embeds)
                else:
                    message = await _send(channel, posts)

                # There's no room for any more once it has 10
                if is_batched and len(embeds) < 10:
                    _open_messages[channel_id] = (message, embeds)
                else:
                    _open_messages.pop(channel_id, None)
            except discord.NotFound:
                # Someone deleted it, so start a new one. Anything else not being found is a problem with the channel
                if not _open_messages.pop(channel_id, None):
                    raise
                continue
            except discord.HTTPException as e:
                # Discord refuses the whole message if there's something wrong with one of them
                if e.status != 400 or len(posts) == 1:
                    raise
                await _send_separately(channel, posts, waiting)

            _failed_channels.discard(channel_id)
            _last_posted_at = time.monotonic()
        except Exception as e:
            is_outage = isinstance(e, (discord.DiscordServerError, aiohttp.ClientError, OSError))
            is_logged = channel_id in _failed_channels
            _failed_channels.add(channel_id)

            # If other channels have worked since the last try, something is wrong with these rather than Discord
            if last_tried_at and _last_posted_at and _last_posted_at > last_tried_at:
                attempts += 1

            last_tried_at = time.monotonic()

            # Keep them until Discord is back, however long that takes
            if is_outage and attempts < 10:
                if not is_logged:
                    Logger.warning(f"Failed to post to log channel (ID: {channel_id}), as Discord couldn't be reached. It will be tried again. Check log.", str(e) or type(e).__name__, post=False)

                await asyncio.sleep(10)
                continue

            # Only one of them could be the problem, so try them separately before giving up
            if is_outage and len(posts) > 1:
                is_separate = True
                attempts = 0
                continue

            if is_outage:
                Logger.warning(f"Gave up on a log for channel (ID: {channel_id}), as Discord keeps failing on it. It's still saved in the database. Check log.", str(e) or type(e).__name__, post=False)
            elif not is_logged:
                Logger.warning(f"Failed to post to log channel (ID: {channel_id}). Everything is still being saved to the database. Check log.", str(e), post=False)

        last_tried_at = None
        attempts = 0

        # Only removed once they're sent, so shutting down waits for them
        for post in posts:
            if waiting and waiting[0] is post:
                waiting.popleft()

        # They can be combined again once the rest have been sent
        if not waiting:
            is_separate = False

# Sends several posts as one message
async def _send(channel: discord.abc.Messageable, posts: list) -> discord.Message:
    file = posts[0][2]

    # Files can only be sent once, so use a copy in case it has to be tried again
    if file:
        file = discord.File(io.BytesIO(file.fp.getvalue()), filename=file.filename)

    return await channel.send(embeds=[post[0] for post in posts], view=posts[0][1], file=file, allowed_mentions=discord.AllowedMentions.none(), silent=True)

# Sends posts one at a time, so only the ones that Discord refuses are lost
async def _send_separately(channel: discord.abc.Messageable, posts: list, waiting: deque):
    for post in posts:
        try:
            await _send(channel, [post])
        except discord.HTTPException as e:
            # Anything else is a problem with the channel rather than the log
            if e.status != 400:
                raise
            Logger.warning(f"Discord refused a log for channel (ID: {channel.id}). It's still saved in the database. Check log.", str(e), post=False)

        # Removed straight away, or it would be sent again if a later one has to be tried again
        if waiting and waiting[0] is post:
            waiting.popleft()

# Posts an entry from Logger
def _post_log_entry(label: str, message: str, output: str | None):
    message = shorten(discord.utils.escape_markdown(message), 2000)

    # Errors say what went wrong at the end, so keep that part if it's too long
    if output:
        message += f"\n```\n{output[-1500:].replace("`", "'")}\n```"

    if label == "E":
        embed = Embeds.error(message)
    elif label == "W":
        embed = Embeds.warning(message)
    elif label == "S":
        embed = Embeds.success(message)
    else:
        embed = Embeds.info(message)

    post_log("bot", embed)
