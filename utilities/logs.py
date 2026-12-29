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

# Handles saving Discord & bot events to the database
# - Event saving (immediate, with a local file as backup if the database is down)
# - Message lookups
# - Voice session tracking
# - Log channel helpers

import aiomysql
import discord
import asyncio
import datetime
import json
import os
import uuid

import utilities.database as db

from utilities.config import get_guild_config
from utilities.output import Logger

# Events waiting for the database to come back, one per line
_UNSAVED_PATH = "logs/unsaved_events.jsonl"

# Events the database refused outright, kept so nothing is silently thrown away
_REJECTED_PATH = "logs/rejected_events.jsonl"

# How long a single save can take before it goes to the local file instead
_SAVE_TIMEOUT = 15

# Every event that can be saved. Each one can safely run twice, as a connection dropping mid-save leaves no way to tell if it went through
_QUERIES = {
    "message": """
        INSERT INTO message_logs (message_id, user_id, guild_id, channel_id, action, content, extras, message_type, reply_to_id, is_forward, is_bot, timestamp)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE event_id = event_id
    """,
    "message_extras": "UPDATE message_logs SET extras = %s WHERE message_id = %s AND action != 'delete' ORDER BY timestamp DESC, event_id DESC LIMIT 1",
    "voice": """
        INSERT INTO vc_logs (user_id, guild_id, channel_id, action, timestamp)
        VALUES (%s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE event_id = event_id
    """,
    "session_open": """
        INSERT INTO vc_sessions (user_id, guild_id, channel_id, started_at, last_seen_at)
        VALUES (%s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE session_id = session_id
    """,
    "session_close": "UPDATE vc_sessions SET ended_at = %s, last_seen_at = %s WHERE user_id = %s AND guild_id = %s AND ended_at IS NULL AND started_at <= %s",
    "reaction": """
        INSERT INTO reaction_logs (message_id, user_id, guild_id, channel_id, emoji, emoji_id, is_super, action, timestamp)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE event_id = event_id
    """,
    "poll": """
        INSERT INTO poll_logs (message_id, user_id, guild_id, channel_id, answer_id, action, timestamp)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE event_id = event_id
    """,
    "command_start": """
        INSERT INTO command_logs (interaction_id, user_id, guild_id, channel_id, type, command, options, status, error, duration_ms, timestamp)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE interaction_id = interaction_id
    """,
    "command_finish": """
        INSERT INTO command_logs (interaction_id, user_id, guild_id, channel_id, type, command, options, status, error, duration_ms, timestamp)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE status = VALUES(status), error = VALUES(error), duration_ms = VALUES(duration_ms)
    """,
    "event": """
        INSERT INTO event_logs (event_uuid, guild_id, user_id, actor_id, category, action, details, timestamp)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE event_uuid = event_uuid
    """,
    "media": """
        INSERT INTO media_history (event_uuid, user_id, guild_id, channel_id, context, reference_id, source_key, source_id, source_url, original_filename, size, content_type, status, timestamp)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE event_uuid = event_uuid
    """,
    "state": "INSERT INTO log_state (name, value) VALUES (%s, %s) ON DUPLICATE KEY UPDATE value = VALUES(value)",
    "state_clear": "DELETE FROM log_state WHERE name = %s"
}

# True whilst events are waiting in the local file. Set on start-up if the last run left any behind
_has_unsaved = os.path.exists(_UNSAVED_PATH)

# Saves currently running, so shutdown can wait for them
_in_flight = set()

# =======
# HELPERS
# =======

# Current time in the format the log tables use (UTC, without a time zone attached)
def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)

# Converts a Discord timestamp to the format the log tables use
def to_utc(value: datetime.datetime) -> datetime.datetime:
    return value.astimezone(datetime.UTC).replace(tzinfo=None)

# Every channel logs are posted to in a server
def get_log_channels(guild_id: int) -> set:
    channels = get_guild_config(guild_id).get("channels") or {}

    return {channel_id for name, channel_id in channels.items() if channel_id and (name == "logs" or name.startswith("log_"))}

# Whether an event from this place should be logged. DMs always are, servers only if they are in the config, and log channels never are or the bot would log itself forever
def is_logged(guild_id: int | None, channel_id: int | None = None) -> bool:
    if guild_id is None:
        return True

    return bool(get_guild_config(guild_id)) and channel_id not in get_log_channels(guild_id)

# Server a message was sent in, or None for DMs. Until a server has loaded, its messages have no server attached but the channel still knows the ID
def get_guild_id(message: discord.Message) -> int | None:
    return message.guild.id if message.guild else getattr(message.channel, "guild_id", None)

# Text of a message. A forwarded message has no text itself, the original is attached as a snapshot
def get_content(message: discord.Message) -> str:
    if message.content:
        return message.content

    return "\n".join(snapshot.content for snapshot in message.message_snapshots if snapshot.content)

# Everything in a message besides its text
def get_extras(message: discord.Message) -> str | None:
    # Forwarded content sits inside snapshots, so treat them the same as the message itself
    sources = [message, *message.message_snapshots]

    extras = {
        "attachments": [{"id": a.id, "filename": a.filename, "size": a.size} for source in sources for a in source.attachments],
        "stickers": [{"id": sticker.id, "name": sticker.name} for source in sources for sticker in source.stickers],
        "embeds": [embed.to_dict() for source in sources for embed in source.embeds]
    }

    if message.poll:
        extras["poll"] = {
            "question": message.poll.question,
            "answers": [{"id": answer.id, "text": answer.text} for answer in message.poll.answers]
        }

    # Drop the empty parts, most messages only have text
    extras = {key: value for key, value in extras.items() if value}

    return json.dumps(extras, ensure_ascii=False, default=str) if extras else None

# Name of a command including its group, or the ID of a button or modal
def get_command_name(interaction: discord.Interaction) -> str:
    data = interaction.data or {}
    names = [data.get("name") or data.get("custom_id") or "unknown"]
    options = data.get("options") or []

    # Groups & subcommands (types 1 & 2) are nested inside each other as options
    while options and options[0].get("type") in (1, 2):
        names.append(options[0]["name"])
        options = options[0].get("options") or []

    return " ".join(names)[:100]

# What was typed into a command's options, or picked from a menu
def get_command_options(interaction: discord.Interaction) -> dict:
    data = interaction.data or {}

    if data.get("custom_id"):
        values = {"message_id": str(interaction.message.id)} if interaction.message else {}

        if data.get("values"):
            values["values"] = data["values"]
        if data.get("components"):
            values["fields"] = data["components"]
        return values

    options = data.get("options") or []

    while options and options[0].get("type") in (1, 2):
        options = options[0].get("options") or []

    return {option["name"]: option.get("value") for option in options}

# ======
# SAVING
# ======

# Saves an event immediately (queued in a local file and retried if the database is down) and returns whether it's new, as catch-up can repeat messages
async def save(name: str, params: tuple) -> bool:
    # Anything already waiting has to go first, otherwise a voice session could be closed before it was opened
    if _has_unsaved:
        _write_unsaved(name, params)
        return True

    # Shielded so an event isn't cut off halfway if the bot shuts down
    task = asyncio.ensure_future(_save_or_store(name, params))
    _in_flight.add(task)
    task.add_done_callback(_in_flight.discard)

    return await asyncio.shield(task)

# Retries everything in the local file, in the order it happened. Stops at the first connection failure and leaves the rest for next time
async def retry_unsaved():
    global _has_unsaved

    if not _has_unsaved:
        return

    lines = _read_unsaved()
    done = 0

    for line in lines:
        try:
            name, params = _decode(line)
        except (ValueError, KeyError, TypeError):
            # A power cut can leave half a line at the end of the file
            _append(_REJECTED_PATH, line)
            done += 1
            continue

        try:
            await _execute(name, params)
        except Exception as e:
            if _is_temporary(e):
                break

            _reject(name, params, e)
        done += 1

    if _remove_unsaved(done):
        _has_unsaved = False
        Logger.success(f"Database is reachable again. Saved {done} waiting events.", task=True)

# How many events are waiting for the database
def count_unsaved() -> int:
    return len(_read_unsaved()) if _has_unsaved else 0

# Waits for running saves to finish, called before the database connection closes
async def finish_saving():
    if _in_flight:
        await asyncio.wait(set(_in_flight), timeout=_SAVE_TIMEOUT + 1)

# ========
# MESSAGES
# ========

# Saves a new message
async def save_message(message: discord.Message) -> bool:
    return await save("message", _message_params(message, "create", message.created_at))

# Saves an edit as its own row, so earlier versions are kept
async def save_edit(message: discord.Message) -> bool:
    return await save("message", _message_params(message, "edit", message.edited_at))

# Saves a deletion as its own row. The text is already in the original row, so it isn't repeated
async def save_deletion(message_id: int, guild_id: int | None, channel_id: int, user_id: int, is_bot: bool) -> bool:
    return await save("message", (message_id, user_id, guild_id, channel_id, "delete", "", None, 0, None, False, is_bot, utc_now()))

# Updates the latest version of a message when Discord adds an embed after it was sent
async def save_extras(message: discord.Message):
    await save("message_extras", (get_extras(message), message.id))

# Fetches the latest saved version of a message, or None if it was never saved or can't be checked
async def fetch_message(message_id: int) -> dict | None:
    rows = await _fetch("""
        SELECT user_id, guild_id, channel_id, content, extras, is_bot
        FROM message_logs
        WHERE message_id = %s AND action != 'delete'
        ORDER BY timestamp DESC, event_id DESC
        LIMIT 1
    """, (message_id,))

    if not rows:
        return None

    row = rows[0]

    return {
        "user_id": row[0],
        "guild_id": row[1],
        "channel_id": row[2],
        "content": row[3],
        "extras": json.loads(row[4]) if row[4] else {},
        "is_bot": bool(row[5])
    }

# Works out which message to start from when catching up after downtime, or None if nothing has ever been saved
async def fetch_catch_up_point() -> int | None:
    # An unfinished catch-up takes priority, as newer messages will have been saved since
    rows = await _fetch("SELECT value FROM log_state WHERE name = 'catch_up'")

    if rows:
        return int(rows[0][0])

    rows = await _fetch("SELECT MAX(message_id) FROM message_logs WHERE action = 'create'")

    return rows[0][0] if rows else None

# Every DM channel the bot has messages from, as Discord doesn't list them for bots
async def fetch_dm_channels() -> list:
    rows = await _fetch("SELECT DISTINCT channel_id FROM message_logs WHERE guild_id IS NULL")

    return [row[0] for row in rows or ()]

# =====
# VOICE
# =====

# Opens a session when someone joins a voice channel
async def open_session(guild_id: int, user_id: int, channel_id: int, now: datetime.datetime):
    await save("session_open", (user_id, guild_id, channel_id, now, now))

# Closes someone's open session
async def close_session(guild_id: int, user_id: int, now: datetime.datetime):
    await save("session_close", (now, now, user_id, guild_id, now))

# Marks sessions as still running, so a crash loses a minute at most. Not worth retrying, as the next one replaces it
async def refresh_sessions(guild_id: int, members: list):
    if not members or _has_unsaved:
        return

    now = utc_now()

    try:
        async with db.conn_pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.executemany(
                    "UPDATE vc_sessions SET last_seen_at = %s WHERE guild_id = %s AND user_id = %s AND channel_id = %s AND ended_at IS NULL",
                    [(now, guild_id, user_id, channel_id) for user_id, channel_id in members]
                )
    except Exception as e:
        Logger.warning("Failed to refresh voice sessions. Check log.", str(e), task=True)

# Fetch every session that hasn't been closed, or None if it can't be checked
async def fetch_open_sessions(guild_id: int) -> tuple | None:
    return await _fetch("SELECT user_id, channel_id, last_seen_at FROM vc_sessions WHERE guild_id = %s AND ended_at IS NULL ORDER BY started_at", (guild_id,))

# ============
# OTHER EVENTS
# ============

# Saves an event that doesn't have its own table
async def save_event(category: str, action: str, guild_id: int = None, user_id: int = None, actor_id: int = None, details: dict = None) -> bool:
    details = json.dumps(details, ensure_ascii=False, default=str) if details else None

    return await save("event", (str(uuid.uuid4()), guild_id, user_id, actor_id, category, action, details, utc_now()))

# =======
# REMOVAL
# =======

# Permanently deletes everything saved about someone. Moderation logs are kept, as they're a record of what the moderators did
async def delete_user(user_id: int) -> int:
    deleted = 0

    async with db.conn_pool.acquire() as conn:
        await conn.begin()

        try:
            async with conn.cursor() as cur:
                # The bot's replies in their DMs are about them too
                await cur.execute("SELECT DISTINCT channel_id FROM message_logs WHERE user_id = %s AND guild_id IS NULL AND is_bot = FALSE", (user_id,))

                for row in await cur.fetchall():
                    await cur.execute("DELETE FROM message_logs WHERE channel_id = %s AND guild_id IS NULL", (row[0],))
                    deleted += cur.rowcount

                for table in ("message_logs", "vc_logs", "vc_sessions", "reaction_logs", "poll_logs", "command_logs"):
                    await cur.execute(f"DELETE FROM {table} WHERE user_id = %s", (user_id,))
                    deleted += cur.rowcount

                await cur.execute("DELETE FROM event_logs WHERE user_id = %s AND category != 'moderation'", (user_id,))
                deleted += cur.rowcount
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise

    return deleted

# ================
# INTERNAL HELPERS
# ================

# Builds a message row
def _message_params(message: discord.Message, action: str, timestamp: datetime.datetime) -> tuple:
    is_forward = bool(message.message_snapshots)
    reply_to_id = message.reference.message_id if message.reference and not is_forward else None

    return (
        message.id,
        message.author.id,
        get_guild_id(message),
        message.channel.id,
        action,
        get_content(message),
        get_extras(message),
        message.type.value,
        reply_to_id,
        is_forward,
        message.author.bot,
        to_utc(timestamp)
    )

# Runs one save, returning whether it added or changed anything
async def _execute(name: str, params: tuple) -> bool:
    async with asyncio.timeout(_SAVE_TIMEOUT):
        async with db.conn_pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(_QUERIES[name], params)
                return cur.rowcount > 0

# Saves an event, falling back to the local file
async def _save_or_store(name: str, params: tuple) -> bool:
    global _has_unsaved

    try:
        return await _execute(name, params)
    except Exception as e:
        if not _is_temporary(e):
            _reject(name, params, e)
            return False

        # Only log the first failure, otherwise an outage would log every single event
        if not _has_unsaved:
            _has_unsaved = True
            Logger.error("Failed to save an event to the database. Events will be kept in a local file until it's back. Check log.", str(e) or type(e).__name__)

        _write_unsaved(name, params)
        return True

# Whether a failure is down to the connection rather than the event itself. RuntimeError is the pool being closed
def _is_temporary(e: Exception) -> bool:
    return db.conn_pool is None or isinstance(e, (aiomysql.OperationalError, aiomysql.InterfaceError, aiomysql.InternalError, OSError, TimeoutError, RuntimeError))

# Keeps an event the database refused, as retrying would only fail again
def _reject(name: str, params: tuple, e: Exception):
    _append(_REJECTED_PATH, _encode(name, params))
    Logger.error(f"The database refused a \"{name}\" event. It has been kept in \"{_REJECTED_PATH}\". Check log.", str(e))

# Runs a lookup, returning None if it fails
async def _fetch(query: str, params: tuple = ()) -> tuple | None:
    try:
        async with asyncio.timeout(_SAVE_TIMEOUT):
            async with db.conn_pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(query, params)
                    return await cur.fetchall()
    except Exception as e:
        Logger.warning("Failed to look up saved events in the database. Check log.", str(e) or type(e).__name__)
        return None

def _write_unsaved(name: str, params: tuple):
    _append(_UNSAVED_PATH, _encode(name, params))

def _read_unsaved() -> list:
    if not os.path.exists(_UNSAVED_PATH):
        return []

    with open(_UNSAVED_PATH, encoding="utf-8") as f:
        return f.read().splitlines()

# Drops the first few events from the local file and returns whether it's empty, re-reading it with no awaits so newly arrived events can't slip in between
def _remove_unsaved(count: int) -> bool:
    remaining = _read_unsaved()[count:]

    if remaining:
        with open(f"{_UNSAVED_PATH}.tmp", "w", encoding="utf-8") as f:
            f.writelines(f"{line}\n" for line in remaining)
        os.replace(f"{_UNSAVED_PATH}.tmp", _UNSAVED_PATH)
        return False

    if os.path.exists(_UNSAVED_PATH):
        os.remove(_UNSAVED_PATH)
    return True

# Flushed to the disk itself, as this file is the only copy
def _append(path: str, line: str):
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"{line}\n")
        f.flush()
        os.fsync(f.fileno())

# JSON has no date type, so they are stored as {"utc": "..."}. Non-ASCII is escaped, as some unicode characters count as line breaks
def _encode(name: str, params: tuple) -> str:
    return json.dumps([name, [{"utc": p.isoformat()} if isinstance(p, datetime.datetime) else p for p in params]])

def _decode(line: str) -> tuple:
    name, params = json.loads(line)

    if name not in _QUERIES:
        raise KeyError(name)

    return name, tuple(datetime.datetime.fromisoformat(p["utc"]) if isinstance(p, dict) else p for p in params)
