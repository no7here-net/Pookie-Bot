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

# Handles saving everything that gets logged to the database
# - Messages, voice, reactions, polls, commands & any other events
# - Local file for events whilst the database is down
# - Looking up & deleting what has been saved

import aiomysql
import discord
import asyncio
import datetime
import io
import json
import os
import re
import uuid
import zipfile

import utilities.database as db

from utilities.config import get_guild_config
from utilities.database import fetch_rows, run_query
from utilities.output import Logger

# Whether there are events in the local file waiting for the database to come back
_has_unsaved = os.path.exists("logs/unsaved_events.jsonl")

# Saves currently running, so they can finish before the bot shuts down
_running_saves = set()

# The local file can only be worked through by one thing at a time
_retry_lock = asyncio.Lock()

# ===============
# GENERAL HELPERS
# ===============

# Fetch the current time in UTC, without a time zone attached as the database doesn't store one
def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)

# Fetch where each type of log is posted
def get_log_channels(guild_id: int) -> dict:
    return (get_guild_config(guild_id).get("channels") or {}).get("logs") or {}

# Check if something should be logged, ignoring unknown servers & the log channels themselves so the bot can't log itself forever
def is_logged(guild_id: int | None, channel_id: int = None) -> bool:
    # DMs don't have a server
    if guild_id is None:
        return True

    if channel_id and channel_id in get_log_channels(guild_id).values():
        return False

    return bool(get_guild_config(guild_id))

# Check if a channel is used for logs, or is a thread in one that is
def is_log_channel(channel: discord.abc.GuildChannel | discord.Thread) -> bool:
    return any(channel_id in get_log_channels(channel.guild.id).values() for channel_id in (channel.id, getattr(channel, "parent_id", None)) if channel_id)

# Fetch the server a message was sent in, as it's only attached to the message once the server has loaded
def get_guild_id(message: discord.Message) -> int | None:
    return message.guild.id if message.guild else getattr(message.channel, "guild_id", None)

# Turn a message into what gets saved, forwarded messages keep everything inside a snapshot of the original
def get_message_data(message: discord.Message) -> dict:
    content = message.content or "\n".join(snapshot.content for snapshot in message.message_snapshots if snapshot.content)
    extras = {}

    for part in [message, *message.message_snapshots]:
        for attachment in part.attachments:
            extras.setdefault("attachments", []).append({"id": attachment.id, "filename": attachment.filename, "size": attachment.size})
        for sticker in part.stickers:
            extras.setdefault("stickers", []).append({"id": sticker.id, "name": sticker.name})
        for embed in part.embeds:
            extras.setdefault("embeds", []).append(embed.to_dict())

    if message.poll:
        extras["poll"] = {
            "question": message.poll.question,
            "answers": [{"id": answer.id, "text": answer.text} for answer in message.poll.answers]
        }

    # Convert anything that can't be saved as JSON to text, so it can be compared to what was saved before
    return {
        "user_id": message.author.id,
        "is_bot": message.author.bot,
        "content": content,
        "extras": json.loads(json.dumps(extras, default=str))
    }

# ======
# SAVING
# ======

# Saves an event immediately & returns whether it's new, falling back to a local file if the database is down
async def save(query: str, params: tuple) -> bool:
    # Anything already waiting has to go first, or a voice session could be closed before it was opened
    if _has_unsaved:
        _write_line("unsaved_events", query, params)
        return True

    # Let it finish even if whatever asked for it gets cancelled
    task = asyncio.create_task(_save(query, params))
    _running_saves.add(task)
    task.add_done_callback(_running_saves.discard)

    return await asyncio.shield(task)

# Turns a private reply into what gets saved, without any links to saved media as those work for anyone who has them
def get_private_data(message: discord.Message) -> dict:
    text = json.dumps(get_message_data(message), ensure_ascii=False)

    # Keep the name of each file
    text = re.sub(r"\]\(https?://[^\s)\"\\]*[?&]Authorization=[^\s)\"\\]*\)", "]", text)

    return json.loads(re.sub(r"https?://[^\s)\"\\]*[?&]Authorization=[^\s)\"\\]*", "(link removed)", text))

# Saves a message, an edit is its own row so older versions are kept
async def save_message(message: discord.Message, action: str = "create", is_private: bool = False, private_to: int = None) -> bool:
    data = get_private_data(message) if is_private else get_message_data(message)

    # These don't have a server either, so this tells them apart from DMs
    if is_private:
        data.get("extras")["is_private"] = True

        # For when someone's data is deleted, as the bot is who sent it
        if private_to:
            data.get("extras")["private_to"] = private_to

    is_forward = bool(message.message_snapshots)
    timestamp = message.edited_at if action == "edit" else message.created_at

    # Saving the same one twice does nothing, as the bot could see it again after reconnecting
    return await save("""
        INSERT INTO message_logs (message_id, user_id, guild_id, channel_id, action, content, extras, message_type, reply_to_id, is_forward, is_bot, timestamp)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE event_id = event_id
    """, (
        message.id,
        message.author.id,
        get_guild_id(message),
        message.channel.id,
        action,
        data.get("content"),
        json.dumps(data.get("extras"), ensure_ascii=False),
        message.type.value,
        # Forwarded messages have a reference too, but they aren't replies
        message.reference.message_id if message.reference and not is_forward else None,
        is_forward,
        message.author.bot,
        timestamp.astimezone(datetime.UTC).replace(tzinfo=None),
    ))

# Updates the attachments, embeds & so on of a message, used when Discord adds a link preview after it was sent
async def save_extras(message: discord.Message):
    extras = json.dumps(get_message_data(message).get("extras"), ensure_ascii=False)

    await save("UPDATE message_logs SET extras = %s WHERE message_id = %s AND action != 'delete' ORDER BY timestamp DESC, event_id DESC LIMIT 1", (extras, message.id,))

# Saves that a message was deleted, a user ID of 0 means nobody knows who sent it
async def save_deletion(message_id: int, guild_id: int | None, channel_id: int, user_id: int, is_bot: bool, is_missed: bool = False):
    # There's no way of telling who deleted it if the bot was offline
    extras = json.dumps({"is_missed": True}) if is_missed else None

    await save("""
        INSERT INTO message_logs (message_id, user_id, guild_id, channel_id, action, content, extras, is_bot, timestamp)
        VALUES (%s, %s, %s, %s, 'delete', '', %s, %s, %s)
        ON DUPLICATE KEY UPDATE event_id = event_id
    """, (message_id, user_id, guild_id, channel_id, extras, is_bot, utc_now(),))

# Saves someone joining, leaving or doing something in a voice channel
async def save_voice(guild_id: int, user_id: int, channel_id: int, action: str, timestamp: datetime.datetime):
    await save("""
        INSERT INTO vc_logs (user_id, guild_id, channel_id, action, timestamp)
        VALUES (%s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE event_id = event_id
    """, (user_id, guild_id, channel_id, action, timestamp,))

# Opens a voice session when someone joins a channel
async def open_session(guild_id: int, user_id: int, channel_id: int, timestamp: datetime.datetime):
    await save("""
        INSERT INTO vc_sessions (user_id, guild_id, channel_id, started_at, last_seen_at)
        VALUES (%s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE session_id = session_id
    """, (user_id, guild_id, channel_id, timestamp, timestamp,))

# Closes someone's voice session when they leave a channel
async def close_session(guild_id: int, user_id: int, timestamp: datetime.datetime):
    await save("""
        UPDATE vc_sessions SET ended_at = %s, last_seen_at = %s
        WHERE user_id = %s AND guild_id = %s AND ended_at IS NULL AND started_at <= %s
    """, (timestamp, timestamp, user_id, guild_id, timestamp,))

# Marks everyone's voice session as still running, so one can be closed at the right time if the bot crashes
async def refresh_sessions(guild_id: int, members: dict):
    if _has_unsaved:
        return

    for user_id, channel_id in members.items():
        await run_query("UPDATE vc_sessions SET last_seen_at = %s WHERE guild_id = %s AND user_id = %s AND channel_id = %s AND ended_at IS NULL", (utc_now(), guild_id, user_id, channel_id,))

# Saves a reaction being added or removed, a user ID of 0 means Discord didn't say who did it
async def save_reaction(message_id: int, guild_id: int | None, channel_id: int, user_id: int, emoji: str, emoji_id: int | None, is_super: bool, action: str):
    await save("""
        INSERT INTO reaction_logs (message_id, user_id, guild_id, channel_id, emoji, emoji_id, is_super, action, timestamp)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE event_id = event_id
    """, (message_id, user_id, guild_id, channel_id, emoji, emoji_id, is_super, action, utc_now(),))

# Saves a poll vote being added or removed
async def save_vote(message_id: int, guild_id: int | None, channel_id: int, user_id: int, answer_id: int, action: str):
    await save("""
        INSERT INTO poll_logs (message_id, user_id, guild_id, channel_id, answer_id, action, timestamp)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE event_id = event_id
    """, (message_id, user_id, guild_id, channel_id, answer_id, action, utc_now(),))

# Saves a command, button or modal, called again with the result once it's finished
async def save_command(interaction: discord.Interaction, name: str, options: dict, status: str, error: str = None, duration: int = None):
    # Only replace what's there with newer info, as the result could be saved before the start of it is
    await save("""
        INSERT INTO command_logs (interaction_id, user_id, guild_id, channel_id, type, command, options, status, error, duration_ms, timestamp)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE status = IF(VALUES(status) = 'started', status, VALUES(status)), error = COALESCE(VALUES(error), error), duration_ms = COALESCE(VALUES(duration_ms), duration_ms)
    """, (
        interaction.id,
        interaction.user.id,
        interaction.guild_id,
        interaction.channel_id,
        interaction.type.name,
        name[:100],
        json.dumps(options, ensure_ascii=False),
        status,
        error,
        duration,
        interaction.created_at.astimezone(datetime.UTC).replace(tzinfo=None),
    ))

# Saves an event that doesn't have its own table, using Discord's ID for it if there is one so it can't be saved twice
async def save_event(category: str, action: str, guild_id: int = None, user_id: int = None, actor_id: int = None, details: dict = None, event_id: int = None, timestamp: datetime.datetime = None) -> bool:
    return await save("""
        INSERT INTO event_logs (event_uuid, guild_id, user_id, actor_id, category, action, details, timestamp)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE event_uuid = event_uuid
    """, (str(event_id or uuid.uuid4()), guild_id, user_id, actor_id, category, action, json.dumps(details or {}, ensure_ascii=False, default=str), timestamp or utc_now(),))

# Saves someone joining whilst the bot was offline, unless it was already saved
async def save_missed_join(member: discord.Member):
    joined_at = member.joined_at.astimezone(datetime.UTC).replace(tzinfo=None)
    rows = await fetch_rows("SELECT 1 FROM event_logs WHERE guild_id = %s AND user_id = %s AND category = 'members' AND action = 'join' AND timestamp >= %s - INTERVAL 1 MINUTE LIMIT 1", (member.guild.id, member.id, joined_at,))

    if rows:
        return

    details = {"username": member.name, "created_at": member.created_at, "is_bot": member.bot, "invite": None}
    await save_event("members", "join", member.guild.id, member.id, details=details, timestamp=joined_at)

# Saves a small value that has to survive a restart. Urgent ones skip anything still waiting to be saved
async def save_state(name: str, value: str, is_urgent: bool = False):
    query = "INSERT INTO log_state (name, value) VALUES (%s, %s) ON DUPLICATE KEY UPDATE value = VALUES(value)"

    if is_urgent:
        await run_query(query, (name, value,))
    else:
        await save(query, (name, value,))

# Removes a saved value once it's no longer needed
async def clear_state(name: str):
    await save("DELETE FROM log_state WHERE name = %s", (name,))

# Remembers a channel the bot can't read & which message to start from once it can, keeping the first one if it's already there
async def save_skipped_channel(channel_id: int, message_id: int):
    await save("INSERT INTO log_state (name, value) VALUES (%s, %s) ON DUPLICATE KEY UPDATE value = value", (f"skipped_{channel_id}", str(message_id),))

# Saves everything in the local file in the order it happened, stopping if the database goes down again
async def retry_unsaved():
    global _has_unsaved

    # Starting up & the task that repeats this can both get here at once, and each would remove what the other had saved
    async with _retry_lock:
        if not _has_unsaved:
            return

        saved = 0

        for line in _read_unsaved():
            try:
                query, params = json.loads(line)
                params = tuple(datetime.datetime.fromisoformat(param.get("utc")) if isinstance(param, dict) else param for param in params)
                await asyncio.wait_for(run_query(query, params), timeout=15)
            except Exception as e:
                if _is_database_down(e):
                    break

                # Trying again won't help, so keep it somewhere else
                _write_text("rejected_events", line)
                Logger.error("The database refused an event. It has been kept in \"logs/rejected_events.jsonl\". Check log.", str(e))
            saved += 1

        # The database is still down, so there's nothing to remove
        if not saved and _read_unsaved():
            return

        # More could have been added in the meantime, so read it again & only remove what was just saved
        remaining = _read_unsaved()[saved:]

        _replace_unsaved(remaining)

        if not remaining:
            _has_unsaved = False
            Logger.success(f"Database is reachable again. Saved {saved} waiting events.", task=True)

# Count how many events are waiting for the database
def count_unsaved() -> int:
    return len(_read_unsaved())

# Waits for any saves still running, used before the database closes
async def finish_saving():
    if _running_saves:
        await asyncio.wait(set(_running_saves), timeout=15)

# =======
# LOOKUPS
# =======

# Fetch the latest version of a message, or None if it was never saved
async def fetch_message(message_id: int) -> dict | None:
    # Edits are saved separately, so the newest one is what it says now
    try:
        rows = await fetch_rows("""
            SELECT user_id, is_bot, content, extras
            FROM message_logs
            WHERE message_id = %s AND action != 'delete'
            ORDER BY timestamp DESC, event_id DESC
            LIMIT 1
        """, (message_id,))
    except Exception as e:
        # Only worth logging once whilst the database is down
        if not _has_unsaved:
            Logger.warning(f"Failed to fetch a saved message (Message ID: {message_id}). Check log.", str(e))
        return None

    if not rows:
        return None

    return {
        "user_id": rows[0][0],
        "is_bot": bool(rows[0][1]),
        "content": rows[0][2],
        "extras": json.loads(rows[0][3] or "{}")
    }

# Fetch what a message said when it was first sent, or None if that wasn't saved
async def fetch_original(message_id: int) -> dict | None:
    rows = await fetch_rows("SELECT content, extras FROM message_logs WHERE message_id = %s AND action = 'create'", (message_id,))

    if not rows:
        return None

    return {
        "content": rows[0][0],
        "extras": json.loads(rows[0][1] or "{}")
    }

# Fetch every version of a message that was saved, starting with the original
async def fetch_versions(message_id: int) -> list:
    rows = await fetch_rows("SELECT action, extras, timestamp FROM message_logs WHERE message_id = %s AND action != 'delete' ORDER BY action = 'edit', timestamp, event_id", (message_id,))
    versions = []
    edits = 0

    for action, extras, timestamp in rows:
        edits += action == "edit"
        versions.append({
            "number": edits,
            "extras": json.loads(extras or "{}"),
            "timestamp": timestamp
        })

    return versions

# Fetch the ID of every message saved in a channel between two others, besides any that were already deleted. Private replies don't have a server, and can't be found again
async def fetch_saved_ids(guild_id: int | None, channel_id: int, after_id: int, before_id: int) -> set:
    rows = await fetch_rows("""
        SELECT m.message_id
        FROM message_logs m
        LEFT JOIN message_logs d ON d.message_id = m.message_id AND d.action = 'delete'
        WHERE m.guild_id <=> %s AND m.channel_id = %s AND m.message_id > %s AND m.message_id < %s AND m.action = 'create' AND d.message_id IS NULL AND JSON_VALUE(m.extras, '$.is_private') IS NULL
    """, (guild_id, channel_id, after_id, before_id,))

    return {row[0] for row in rows}

# Fetch the last message that was saved, or where it was up to if it was interrupted whilst catching up
async def fetch_catch_up_point() -> int | None:
    unfinished = await fetch_state("catch_up")

    if unfinished:
        return int(unfinished)

    rows = await fetch_rows("SELECT MAX(message_id) FROM message_logs WHERE action = 'create'")

    return rows[0][0]

# Fetch every DM channel, as Discord doesn't list them for bots
async def fetch_dm_channels() -> list:
    rows = await fetch_rows("SELECT DISTINCT channel_id FROM message_logs WHERE guild_id IS NULL AND JSON_VALUE(extras, '$.is_private') IS NULL")

    return [row[0] for row in rows]

# Fetch every voice session that hasn't been closed
async def fetch_open_sessions(guild_id: int) -> tuple:
    return await fetch_rows("SELECT user_id, channel_id, last_seen_at FROM vc_sessions WHERE guild_id = %s AND ended_at IS NULL ORDER BY started_at", (guild_id,))

# Fetch a saved value, or None if it isn't there
async def fetch_state(name: str) -> str | None:
    rows = await fetch_rows("SELECT value FROM log_state WHERE name = %s", (name,))

    return rows[0][0] if rows else None

# Remembers which message to catch up from. An older one is kept, as that means catching up from it never finished
async def save_catch_up_point(message_id: int):
    await save("INSERT INTO log_state (name, value) VALUES ('catch_up', %s) ON DUPLICATE KEY UPDATE value = LEAST(CAST(value AS UNSIGNED), CAST(VALUES(value) AS UNSIGNED))", (str(message_id),))

# Fetch every channel that was skipped whilst catching up, along with which message to start from
async def fetch_skipped_channels() -> dict:
    rows = await fetch_rows("SELECT name, value FROM log_state WHERE LEFT(name, 8) = 'skipped_'")

    return {int(name.removeprefix("skipped_")): int(message_id) for name, message_id in rows}

# Remembers which messages in a channel everyone could see, going by the first & last message ID. The last is 0 if they still can
async def save_visible_channel(channel_id: int, first_id: int, last_id: int):
    await save_state(f"channel_{channel_id}", f"{first_id}-{last_id}")

# Fetch every channel that everyone could see at some point, along with the first & last message ID
async def fetch_visible_channels() -> dict:
    rows = await fetch_rows("SELECT name, value FROM log_state WHERE LEFT(name, 8) = 'channel_'")
    channels = {}

    for name, value in rows:
        first_id, last_id = value.split("-")
        channels[int(name.removeprefix("channel_"))] = (int(first_id), int(last_id))

    return channels

# Fetch everyone whose data was deleted, along with the message ID it was deleted up to
async def fetch_deleted_users() -> dict:
    rows = await fetch_rows("SELECT name, value FROM log_state WHERE LEFT(name, 8) = 'deleted_'")

    return {int(name.removeprefix("deleted_")): int(message_id) for name, message_id in rows}

# Fetch the ID & channel of every message someone has sent or edited since a certain time, besides any that were already deleted. Can also stop at a certain time
async def fetch_recent_messages(guild_id: int, user_id: int, since: datetime.datetime, until: datetime.datetime = None) -> tuple:
    # Bots edit theirs all the time, so only go by when those were sent
    return await fetch_rows("""
        SELECT DISTINCT m.message_id, m.channel_id
        FROM message_logs m
        LEFT JOIN message_logs d ON d.message_id = m.message_id AND d.action = 'delete'
        WHERE m.guild_id = %s AND m.user_id = %s AND (m.action = 'create' OR (m.action = 'edit' AND m.is_bot = FALSE)) AND m.timestamp >= %s AND m.timestamp <= COALESCE(%s, m.timestamp) AND d.message_id IS NULL
    """, (guild_id, user_id, since, until,))

# Fetch the ID & channel of every message someone sent between two times, oldest first & besides any that were already deleted
async def fetch_sent_messages(guild_id: int, user_id: int, start: datetime.datetime, end: datetime.datetime) -> tuple:
    return await fetch_rows("""
        SELECT m.message_id, m.channel_id
        FROM message_logs m
        LEFT JOIN message_logs d ON d.message_id = m.message_id AND d.action = 'delete'
        WHERE m.guild_id = %s AND m.user_id = %s AND m.action = 'create' AND m.timestamp >= %s AND m.timestamp <= %s AND d.message_id IS NULL
        ORDER BY m.message_id
    """, (guild_id, user_id, start.astimezone(datetime.UTC).replace(tzinfo=None), end.astimezone(datetime.UTC).replace(tzinfo=None),))

# Updates how many messages each moderator deletion was for, as Discord only sends the first & adds the rest to it afterwards. Returns whether it worked
async def update_deletion_counts(guild: discord.Guild, days: int = 1) -> bool:
    after = discord.utils.utcnow() - datetime.timedelta(days=days)

    try:
        async for entry in guild.audit_logs(limit=None, after=after, oldest_first=True, action=discord.AuditLogAction.message_delete):
            # Anything that isn't saved happened whilst the bot was offline, so it doesn't have the deletions either
            await run_query("UPDATE event_logs SET details = JSON_SET(details, '$.count', %s) WHERE event_uuid = %s", (entry.extra.count, str(entry.id),))

        return True
    except Exception as e:
        Logger.warning(f"Failed to update how many messages moderators deleted in \"{guild.name}\" (ID: {guild.id}). Check log.", str(e), task=True)
        return False

# Permanently deletes everything saved about someone, besides moderation logs. Returns None if the database can't be reached
async def delete_user_logs(user_id: int, dm_channel_id: int = None) -> int | None:
    # Anything still waiting would be saved again afterwards
    await retry_unsaved()

    if count_unsaved():
        return None

    # The bot's side of their DMs is about them too
    rows = await fetch_rows("SELECT DISTINCT channel_id FROM message_logs WHERE user_id = %s AND guild_id IS NULL AND is_bot = FALSE", (user_id,))
    channel_ids = {row[0] for row in rows}
    deleted = 0

    # They might not have ever replied
    if dm_channel_id:
        channel_ids.add(dm_channel_id)

    # Remember when, or catching up after a restart could save some of it again
    message_id = discord.utils.time_snowflake(discord.utils.utcnow())
    await run_query("INSERT INTO log_state (name, value) VALUES (%s, %s) ON DUPLICATE KEY UPDATE value = VALUES(value)", (f"deleted_{user_id}", str(message_id),))

    for channel_id in channel_ids:
        deleted += await run_query("DELETE FROM message_logs WHERE channel_id = %s AND guild_id IS NULL", (channel_id,))

    deleted += await run_query("DELETE FROM message_logs WHERE guild_id IS NULL AND is_bot = TRUE AND JSON_VALUE(extras, '$.private_to') = %s", (str(user_id),))

    for table in ("message_logs", "vc_logs", "vc_sessions", "reaction_logs", "poll_logs", "command_logs", "status_sessions", "activity_sessions", "typing_logs", "profiles"):
        deleted += await run_query(f"DELETE FROM {table} WHERE user_id = %s", (user_id,))

    deleted += await run_query("DELETE FROM event_logs WHERE user_id = %s AND category != 'moderation'", (user_id,))
    deleted += await run_query("DELETE FROM log_state WHERE name = %s", (f"banner_{user_id}",))

    return deleted

# Fetch the name of every log file, newest first. A new one is made each time the bot starts, so the first is the current one
def list_log_files() -> list:
    return sorted((name for name in os.listdir("logs") if name.endswith(".log")), reverse=True)

# Fetch a log file to send, making it smaller if it's over the limit
async def fetch_log_file(name: str, limit: int) -> dict:
    return await asyncio.to_thread(_sync_read_log, name, limit)

# ================
# INTERNAL HELPERS
# ================

# Reads a log file, zipping it if it's too large. If that isn't enough, only the newest part is kept
def _sync_read_log(name: str, limit: int) -> dict:
    path = f"logs/{name}"
    size = os.path.getsize(path)

    if size <= limit:
        with open(path, "rb") as f:
            return {
                "filename": name,
                "file": f.read(),
                "note": None
            }

    zipped = io.BytesIO()

    with zipfile.ZipFile(zipped, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(path, name)

    if zipped.tell() <= limit:
        return {
            "filename": f"{name}.zip",
            "file": zipped.getvalue(),
            "note": "It was too large to send by itself, so it's zipped."
        }

    with open(path, "rb") as f:
        f.seek(size - limit)

        # Start from a whole line
        f.readline()

        return {
            "filename": name,
            "file": f.read(limit),
            "note": "It was too large to send, so this is only the newest part. The rest is on the server."
        }

# Saves an event to the database, or the local file if that isn't possible
async def _save(query: str, params: tuple) -> bool:
    global _has_unsaved

    try:
        # Stop waiting if the database doesn't respond
        return await asyncio.wait_for(run_query(query, params), timeout=15) > 0
    except Exception as e:
        if not _is_database_down(e):
            _write_line("rejected_events", query, params)
            Logger.error("The database refused an event. It has been kept in \"logs/rejected_events.jsonl\". Check log.", str(e))
            return False

        # Only log the first one, or an outage would log every single event
        if not _has_unsaved:
            _has_unsaved = True
            Logger.error("Failed to save an event to the database. Events will be kept in a local file until it's back. Check log.", str(e) or type(e).__name__)

        _write_line("unsaved_events", query, params)
        return True

# Check if saving failed because of the connection rather than the event itself, a RuntimeError means the bot is shutting down
def _is_database_down(e: Exception) -> bool:
    return db.conn_pool is None or isinstance(e, (aiomysql.OperationalError, aiomysql.InterfaceError, aiomysql.InternalError, OSError, TimeoutError, RuntimeError))

# Adds an event to one of the local files, with dates marked as such since JSON doesn't have them
def _write_line(name: str, query: str, params: tuple):
    params = [{"utc": param.isoformat()} if isinstance(param, datetime.datetime) else param for param in params]
    _write_text(name, json.dumps([query, params]))

# Adds a line to one of the local files, making sure it has actually reached the disk
def _write_text(name: str, line: str):
    with open(f"logs/{name}.jsonl", "a", encoding="utf-8") as f:
        f.write(f"{line}\n")
        f.flush()
        os.fsync(f.fileno())

# Fetch every line in the local file
def _read_unsaved() -> list:
    if not os.path.exists("logs/unsaved_events.jsonl"):
        return []

    with open("logs/unsaved_events.jsonl", encoding="utf-8") as f:
        return f.read().splitlines()

# Replaces what's in the local file, writing it elsewhere first so a crash can't lose anything
def _replace_unsaved(lines: list):
    if not lines:
        if os.path.exists("logs/unsaved_events.jsonl"):
            os.remove("logs/unsaved_events.jsonl")
        return

    with open("logs/unsaved_events.jsonl.tmp", "w", encoding="utf-8") as f:
        f.writelines(f"{line}\n" for line in lines)
    os.replace("logs/unsaved_events.jsonl.tmp", "logs/unsaved_events.jsonl")
