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

# Handles keeping copies of media posted on Discord
# - Finding media in messages (attachments, stickers, GIFs, custom emojis, forwards & anything in an embed that Discord has its own copy of)
# - Downloading to local disk
# - Uploading to Backblaze
# - Viewing links, purging & deletion
#
# Files are named by their SHA-256 hash, so the same file is only ever stored once no matter how many times it's posted
# The queue lives in the database rather than memory, so nothing is forgotten if the bot restarts:
#   media_history (one row per use):   pending -> done, failed, blocked or purged
#   media_files   (one row per file):  cached -> uploaded, or purging -> purged, or deleting -> (row removed)

import aiohttp
import aiomysql
import discord
import asyncio
import datetime
import hashlib
import os
import re
import shutil
import time
import uuid

from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

from b2sdk.v3 import B2Api, InMemoryAccountInfo
from b2sdk.v3.exception import FileNotPresent

import utilities.database as db

from utilities import logs
from utilities.config import config
from utilities.output import Logger

_CACHE_PATH = "media_cache"

# Files above this size get their own worker, so one long video doesn't hold up everything else
_LARGE_FILE = 50 * 1024 * 1024

# How many small files can be downloaded & uploaded at once
_SMALL_DOWNLOADS = 4
_SMALL_UPLOADS = 2

_CHUNK_SIZE = 1024 * 1024

# Attempts at a download before giving up, by which point around an hour and a half has passed
_MAX_ATTEMPTS = 8

# How long links to view media last, in seconds
LINK_DURATION = 300

_EMOJI_PATTERN = re.compile(r"<(a?):(\w+):(\d+)>")

# Types of media that belong to a message, rather than a person or the server
_MESSAGE_CONTEXTS = ("attachment", "sticker", "embed", "forward")

_bot = None
_session = None
_bucket = None
_tasks = []

# One per worker, set whenever there may be something new to do
_wake_events = []

# Sources & files being worked on right now, so two workers never pick the same one
_active = set()

# Downloads are finished one at a time, as several adding files at once can leave the database waiting on itself
_finish_lock = asyncio.Lock()

# Space taken up by each file in the cache, including space reserved for downloads still running
_space = {}

# Custom emojis already queued since start-up, to avoid asking the database about every single use
_known_emojis = set()

# When a failed upload or deletion can be tried again, and how many times it has failed so far
_retries = {}

# Whether each warning is currently active, so they are logged once rather than constantly
_warned = {"space": False, "database": False}

# Raised when a file doesn't fit in the cache at the moment
class _CacheFull(Exception):
    pass

# Raised when there is no point in trying a download again
class _Unavailable(Exception):
    pass

# Raised when Discord doesn't have a file, although there might be a newer link to it
class _NotFound(_Unavailable):
    pass

# Raised when a file turns out to be large enough to need the other worker
class _LargeFile(Exception):
    pass

# ======
# SET-UP
# ======

# Whether Backblaze is set up. Without it files would pile up on the disk with nowhere to go
def is_enabled() -> bool:
    return all(_get_credentials())

# Starts the download & upload workers
async def start(bot: discord.Client):
    global _bot, _session

    if not is_enabled():
        Logger.warning("Backblaze is missing from config.json or the environment. Media won't be copied, but everything else will still be logged.")
        return

    _bot = bot
    _session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, connect=30, sock_read=60))

    await _tidy_cache()

    for _ in range(_SMALL_DOWNLOADS):
        _start_worker(_download_next, False)

    for _ in range(_SMALL_UPLOADS):
        _start_worker(_process_next_file, False)

    _start_worker(_download_next, True)
    _start_worker(_process_next_file, True)

# Stops the workers. Anything unfinished is picked up again on the next start
async def stop():
    global _session

    for task in _tasks:
        task.cancel()

    await asyncio.gather(*_tasks, return_exceptions=True)
    _tasks.clear()
    _wake_events.clear()
    _active.clear()

    if _session:
        await _session.close()
        _session = None

# ========
# QUEUEING
# ========

# Queues everything in a message
async def queue_message(message: discord.Message):
    if not is_enabled():
        return

    for context, source, url, filename, size, content_type, source_id in _find_media(message):
        await _queue(context, message.id, message.author.id, source, url, filename, logs.get_guild_id(message), message.channel.id, size, content_type, source_id)

    for animated, name, emoji_id in _EMOJI_PATTERN.findall(logs.get_content(message)):
        await queue_emoji(int(emoji_id), name, bool(animated))

# Queues a custom emoji. It belongs to nobody, so it's stored once rather than for every use
async def queue_emoji(emoji_id: int, name: str, animated: bool):
    if not is_enabled() or emoji_id in _known_emojis:
        return

    _known_emojis.add(emoji_id)
    extension = "gif" if animated else "png"

    await _queue("emoji", emoji_id, 0, f"emoji:{emoji_id}", f"https://cdn.discordapp.com/emojis/{emoji_id}.{extension}", f"{name}.{extension}")

# Queues someone's current profile picture, or their server one if given a member
async def queue_avatars(user: discord.User | discord.Member, known: set = ()):
    if not is_enabled():
        return

    avatars = [("avatar", user.avatar, None)]

    if isinstance(user, discord.Member):
        avatars.append(("server_avatar", user.guild_avatar, user.guild.id))

    for context, asset, guild_id in avatars:
        # Default profile pictures aren't worth keeping
        if not asset:
            continue

        source = f"{context}:{user.id}:{asset.key}"

        if _hash_source(source) in known:
            continue

        extension = "gif" if asset.is_animated() else "png"
        await _queue(context, user.id, user.id, source, asset.replace(size=4096, format=extension).url, f"{asset.key}.{extension}", guild_id)

# Queues the profile picture of everyone in a server that doesn't have theirs saved yet, as the old one can disappear once it's changed
async def snapshot_avatars(guild: discord.Guild):
    if not is_enabled():
        return

    try:
        rows = await _query("SELECT source_key FROM media_history WHERE context IN ('avatar', 'server_avatar')")
    except Exception as e:
        Logger.warning(f"Failed to check which profile pictures are already saved for \"{guild.name}\" (ID: {guild.id}). Check log.", str(e))
        return

    known = {row[0] for row in rows}

    for member in guild.members:
        await queue_avatars(member, known)

# =======
# VIEWING
# =======

# Fetches all media from a message, or every saved profile picture for a user. Newest first
async def fetch_media(kind: str, reference_id: int) -> list:
    contexts = _MESSAGE_CONTEXTS if kind == "message" else ("avatar", "server_avatar")

    rows = await _query(f"""
        SELECT h.original_filename, h.status, h.error, h.file_hash, f.status, f.size, f.content_type
        FROM media_history h
        LEFT JOIN media_files f ON f.file_hash = h.file_hash
        WHERE h.reference_id = %s AND h.context IN ({", ".join(["%s"] * len(contexts))})
        ORDER BY h.timestamp DESC
    """, (reference_id, *contexts))

    return [{
        "filename": row[0],
        "status": row[1],
        "error": row[2],
        "file_hash": row[3],
        "file_status": row[4],
        "size": row[5],
        "content_type": row[6]
    } for row in rows]

# Path of a file that hasn't been uploaded yet, or None if it isn't on the disk
def get_local_path(file_hash: str) -> str | None:
    path = _get_path(file_hash)
    return path if os.path.exists(path) else None

# Creates a link to a file in Backblaze which stops working after a few minutes
async def create_link(file_hash: str) -> str:
    return await asyncio.to_thread(_create_link, file_hash)

# Counts for the status command
async def fetch_status() -> dict:
    history = dict(await _query("SELECT status, COUNT(*) FROM media_history GROUP BY status"))
    files = {status: (count, int(size)) for status, count, size in await _query("SELECT status, COUNT(*), SUM(size) FROM media_files GROUP BY status")}

    return {
        "history": history,
        "files": files,
        "cache_used": sum(_space.values()),
        "cache_limit": _get_limits()[0]
    }

# =======
# REMOVAL
# =======

# Permanently removes every file in a message, along with anywhere else the same files were used. They will also be refused if posted again
async def purge_message(message_id: int, purged_by_id: int) -> int:
    contexts = ", ".join(["%s"] * len(_MESSAGE_CONTEXTS))

    async with db.conn_pool.acquire() as conn:
        await conn.begin()

        try:
            async with conn.cursor() as cur:
                await cur.execute(f"SELECT file_hash FROM media_history WHERE reference_id = %s AND context IN ({contexts}) FOR UPDATE", (message_id, *_MESSAGE_CONTEXTS))
                rows = await cur.fetchall()
                hashes = {row[0] for row in rows if row[0]}

                # Cancels anything that hasn't been downloaded yet
                await cur.execute(f"UPDATE media_history SET status = 'purged' WHERE reference_id = %s AND context IN ({contexts})", (message_id, *_MESSAGE_CONTEXTS))

                for file_hash in hashes:
                    await cur.execute("UPDATE media_history SET status = 'purged' WHERE file_hash = %s", (file_hash,))
                    await cur.execute("UPDATE media_files SET status = 'purging' WHERE file_hash = %s AND status != 'purged'", (file_hash,))
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise

    _wake()
    await logs.save_event("moderation", "media_purge", actor_id=purged_by_id, details={"message_id": message_id, "files": sorted(hashes)})

    return len(rows)

# Removes everything someone posted. Files someone else has also posted are kept, as they belong to them too
async def delete_user(user_id: int) -> int:
    async with db.conn_pool.acquire() as conn:
        await conn.begin()

        try:
            async with conn.cursor() as cur:
                await cur.execute("SELECT DISTINCT file_hash FROM media_history WHERE user_id = %s AND file_hash IS NOT NULL FOR UPDATE", (user_id,))
                hashes = [row[0] for row in await cur.fetchall()]

                await cur.execute("DELETE FROM media_history WHERE user_id = %s", (user_id,))
                deleted = cur.rowcount

                for file_hash in hashes:
                    await cur.execute("""
                        UPDATE media_files SET status = 'deleting'
                        WHERE file_hash = %s AND status IN ('cached', 'uploaded')
                        AND NOT EXISTS (SELECT 1 FROM media_history h WHERE h.file_hash = media_files.file_hash)
                    """, (file_hash,))
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise

    _wake()

    return deleted

# =============
# FINDING MEDIA
# =============

# Finds every file in a message, as (context, source, url, filename, size, content type, source ID)
def _find_media(message: discord.Message) -> list:
    media = []

    for part in [message, *message.message_snapshots]:
        forwarded = part is not message

        # An attachment keeps its ID when forwarded, so it won't be downloaded a second time
        for attachment in part.attachments:
            media.append(("forward" if forwarded else "attachment", f"attachment:{attachment.id}", attachment.url, attachment.filename, attachment.size, attachment.content_type, attachment.id))

        for sticker in part.stickers:
            media.append(("sticker", f"sticker:{sticker.id}", sticker.url, f"{sticker.name}.{sticker.format.file_extension}", None, None, sticker.id))

        # The bot's own embeds only contain what it put there
        if _bot and _bot.user and message.author.id == _bot.user.id and not forwarded:
            continue

        attachment_ids = {attachment.id for attachment in part.attachments}
        embedded = [item for embed in part.embeds for item in _get_embed_media(embed)]

        # Not every message Discord sends says whether it has components
        embedded += [item for component in getattr(part, "components", []) for item in _get_component_media(component, attachment_ids)]

        for kind, url, proxy_url in embedded:
            # Signed links change over time, so leave the signature out when checking if it's already been saved
            parts = urlsplit(url)
            source = f"{parts.netloc}{parts.path}" if _is_discord_url(url) else url
            filename = unquote(PurePosixPath(parts.path).name) or "embed"

            media.append(("embed", f"{kind}:{source}", proxy_url, filename, None, None, None))

    return media

# Returns embed media as (kind, original URL, Discord URL); only fetch Discord's copy to protect the bot's IP (YouTube etc. videos: thumbnail only)
def _get_embed_media(embed: discord.Embed) -> list:
    has_video = bool(embed.video and embed.video.proxy_url)

    media = [
        ("video", embed.video.url, embed.video.proxy_url),
        ("embed", embed.image.url, embed.image.proxy_url),
        # Just a still frame if the video itself is being saved
        ("embed", embed.thumbnail.url, None if has_video else embed.thumbnail.proxy_url),
        ("embed", embed.author.icon_url, embed.author.proxy_icon_url),
        ("embed", embed.footer.icon_url, embed.footer.proxy_icon_url)
    ]

    return [(kind, url or proxy_url, proxy_url) for kind, url, proxy_url in media if proxy_url]

# Finds the same in a component, which bots can use instead of embeds. Attachments shown in one are skipped, as they're already saved
def _get_component_media(component: discord.Component, attachment_ids: set) -> list:
    items = [getattr(component, "media", None), *(item.media for item in getattr(component, "items", []))]
    media = [("embed", item.url, item.proxy_url) for item in items if item and item.proxy_url and item.attachment_id not in attachment_ids]

    # Components can be nested inside each other
    for child in [*getattr(component, "children", []), getattr(component, "accessory", None)]:
        if child:
            media += _get_component_media(child, attachment_ids)

    return media

def _is_discord_url(url: str) -> bool:
    parts = urlsplit(url)
    host = parts.hostname or ""

    return parts.scheme == "https" and (host == "cdn.discordapp.com" or host.endswith(".discordapp.net"))

def _hash_source(source: str) -> str:
    return hashlib.sha256(source.encode()).hexdigest()

# Adds one use of a file to the queue
async def _queue(context: str, reference_id: int, user_id: int, source: str, url: str, filename: str, guild_id: int = None, channel_id: int = None, size: int = None, content_type: str = None, source_id: int = None):
    # Anything that isn't hosted by Discord is refused, no matter how it got here
    if not _is_discord_url(url):
        return

    await logs.save("media", (
        str(uuid.uuid4()), user_id, guild_id, channel_id, context, reference_id, _hash_source(source), source_id, url,
        filename[:255], size, content_type[:100] if content_type else None, "pending", logs.utc_now()
    ))
    _wake()

# =======
# WORKERS
# =======

def _start_worker(process, large: bool):
    event = asyncio.Event()
    _wake_events.append(event)
    _tasks.append(asyncio.create_task(_work(process, large, event)))

def _wake():
    for event in _wake_events:
        event.set()

# Keeps processing until there is nothing left, then waits for something new. Also checks every 15 seconds, for anything due to be retried
async def _work(process, large: bool, event: asyncio.Event):
    while True:
        event.clear()

        try:
            busy = await process(large)
            _warned["database"] = False
        except Exception as e:
            busy = False

            if not _warned["database"]:
                _warned["database"] = True
                Logger.warning("A media worker ran into an error. It will keep trying. Check log.", str(e) or type(e).__name__, task=True)

        if not busy:
            try:
                await asyncio.wait_for(event.wait(), timeout=15)
            except TimeoutError:
                pass

# ===========
# DOWNLOADING
# ===========

# Handles the next queued download, returning whether there was one
async def _download_next(large: bool) -> bool:
    size_check = "size > %s" if large else "(size IS NULL OR size <= %s)"

    rows = await _query(f"""
        SELECT event_uuid, context, reference_id, channel_id, source_key, source_id, source_url, original_filename, size, content_type, attempts
        FROM media_history
        WHERE status = 'pending' AND (next_attempt_at IS NULL OR next_attempt_at <= %s) AND {size_check}
        ORDER BY timestamp
        LIMIT 20
    """, (logs.utc_now(), _LARGE_FILE))

    # If the same GIF is queued twice, the second waits for the first so it can use the same copy
    row = next((row for row in rows if row[4] not in _active), None)

    if not row:
        return False

    names = ("event_uuid", "context", "reference_id", "channel_id", "source_key", "source_id", "url", "filename", "size", "content_type", "attempts")
    item = dict(zip(names, row, strict=True))

    _active.add(item["source_key"])

    try:
        await _download(item)
    finally:
        _active.discard(item["source_key"])
        _space.pop(f"{item["event_uuid"]}.part", None)

    return True

# Downloads a file unless it's already saved
async def _download(item: dict):
    path = _get_path(f"{item["event_uuid"]}.part")

    try:
        rows = await _query("SELECT file_hash FROM media_history WHERE source_key = %s AND file_hash IS NOT NULL LIMIT 1", (item["source_key"],))

        if rows and await _finish_download(item, rows[0][0]):
            return

        try:
            file_hash, size, content_type = await _fetch_file(item, item["url"], path)
        except _NotFound:
            # Links to attachments expire after a day, so check if the message has a newer one
            url = await _refresh_url(item)

            if not url:
                raise
            file_hash, size, content_type = await _fetch_file(item, url, path)

        await _finish_download(item, file_hash, path, size, content_type)
    except _LargeFile as e:
        # Now that the size is known, the worker for large files will pick it up
        await _query("UPDATE media_history SET size = %s WHERE event_uuid = %s", (int(str(e)), item["event_uuid"]))
        _wake()
    except _CacheFull:
        # Doesn't count as an attempt, there is nothing wrong with the file
        await _query("UPDATE media_history SET next_attempt_at = %s WHERE event_uuid = %s", (_in(15), item["event_uuid"]))
    except _Unavailable as e:
        await _fail(item, str(e))
    except aiomysql.MySQLError:
        # Nothing to do with the file, so leave it in the queue for when the database is back
        raise
    except Exception as e:
        attempts = item["attempts"] + 1

        if attempts >= _MAX_ATTEMPTS:
            await _fail(item, str(e) or type(e).__name__)
        else:
            await _query(
                "UPDATE media_history SET attempts = %s, next_attempt_at = %s, error = %s WHERE event_uuid = %s",
                (attempts, _in(min(5 * 3 ** (attempts - 1), 3600)), str(e) or type(e).__name__, item["event_uuid"])
            )
    finally:
        _remove_file(path)

# Streams a file to the disk, returning its hash, size & type
async def _fetch_file(item: dict, url: str, path: str) -> tuple:
    if not _is_discord_url(url):
        raise _Unavailable("Not hosted by Discord.")

    name = os.path.basename(path)

    # The size of an attachment is known upfront, so don't even start if it won't fit
    if item["size"]:
        _reserve(name, item["size"])

    async with _session.get(url, allow_redirects=False) as response:
        if response.status in (403, 404, 410, 415):
            raise _NotFound(f"Discord no longer has this file (Status: {response.status}).")
        if response.status != 200:
            raise aiohttp.ClientError(f"Unexpected status {response.status}.")

        # The size of embedded media isn't known until now
        if not item["size"] and (response.content_length or 0) > _LARGE_FILE:
            raise _LargeFile(response.content_length)

        if response.content_length:
            _reserve(name, response.content_length)

        digest = hashlib.sha256()
        size = 0
        file = await asyncio.to_thread(open, path, "wb")

        try:
            async for chunk in response.content.iter_chunked(_CHUNK_SIZE):
                size += len(chunk)

                # Not every response says how big it is
                if size > _space.get(name, 0):
                    _reserve(name, size)

                digest.update(chunk)
                await asyncio.to_thread(file.write, chunk)
        finally:
            await asyncio.to_thread(file.close)

        if item["source_id"] and item["size"] and size != item["size"]:
            raise aiohttp.ClientError(f"Expected {item["size"]} bytes but got {size}.")

        return digest.hexdigest(), size, item["content_type"] or response.content_type or "application/octet-stream"

# Links a use to its file, adding the file if it's new. Returns whether that was possible, as a file that's already known might have since been removed
async def _finish_download(item: dict, file_hash: str, path: str = None, size: int = None, content_type: str = None) -> bool:
    async with _finish_lock, db.conn_pool.acquire() as conn:
        await conn.begin()

        try:
            async with conn.cursor() as cur:
                await cur.execute("SELECT status FROM media_history WHERE event_uuid = %s FOR UPDATE", (item["event_uuid"],))
                row = await cur.fetchone()

                # Purged or deleted whilst downloading
                if not row or row[0] != "pending":
                    await conn.rollback()
                    return True

                await cur.execute("SELECT status FROM media_files WHERE file_hash = %s FOR UPDATE", (file_hash,))
                row = await cur.fetchone()
                file_status = row[0] if row else None

                # Still being removed from Backblaze, so wait until that has finished
                if file_status in ("purging", "deleting"):
                    raise _CacheFull()

                if file_status is None:
                    if not path:
                        await conn.rollback()
                        return False

                    await cur.execute(
                        "INSERT INTO media_files (file_hash, size, content_type, status, stored_at) VALUES (%s, %s, %s, 'cached', %s)",
                        (file_hash, size, content_type[:100], logs.utc_now())
                    )

                # Moved into place before the database is told about it, so a file in the queue is always complete
                if path and file_status in (None, "cached"):
                    os.replace(path, _get_path(file_hash))
                    _space[file_hash] = size
                    _space.pop(os.path.basename(path), None)

                status = "blocked" if file_status == "purged" else "done"
                await cur.execute("UPDATE media_history SET file_hash = %s, status = %s, error = NULL WHERE event_uuid = %s", (file_hash, status, item["event_uuid"]))
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise

    if status == "blocked":
        Logger.warning(f"\"{item["filename"]}\" (ID: {item["reference_id"]}) was not saved, as the same file has been purged before.", task=True)

    _wake()
    return True

# Finds a working link for an attachment through its message, or None if it's gone
async def _refresh_url(item: dict) -> str | None:
    if item["context"] not in ("attachment", "forward") or not item["channel_id"]:
        return None

    try:
        message = await _bot.get_partial_messageable(item["channel_id"]).fetch_message(item["reference_id"])
    except (discord.NotFound, discord.Forbidden):
        return None

    return next((a.url for part in [message, *message.message_snapshots] for a in part.attachments if a.id == item["source_id"]), None)

async def _fail(item: dict, reason: str):
    await _query("UPDATE media_history SET status = 'failed', error = %s WHERE event_uuid = %s AND status = 'pending'", (reason, item["event_uuid"]))
    Logger.warning(f"Failed to save a copy of \"{item["filename"]}\" ({item["context"]}, ID: {item["reference_id"]}). Check log.", reason, task=True)

# =========
# BACKBLAZE
# =========

# Handles the next file waiting to be uploaded or removed, returning whether there was one. Removals always go first
async def _process_next_file(large: bool) -> bool:
    rows = await _query(f"""
        SELECT file_hash, size, content_type, status
        FROM media_files
        WHERE status IN ('cached', 'purging', 'deleting') AND size {">" if large else "<="} %s
        ORDER BY status = 'cached', stored_at
        LIMIT 100
    """, (_LARGE_FILE,))

    now = time.monotonic()
    row = next((row for row in rows if row[0] not in _active and _retries.get(row[0], (0, 0))[0] <= now), None)

    if not row:
        return False

    file_hash, size, content_type, status = row
    _active.add(file_hash)

    try:
        if status == "cached":
            await _upload(file_hash, size, content_type)
        else:
            await _remove(file_hash, status)

        _retries.pop(file_hash, None)
    except Exception as e:
        failures = _retries.get(file_hash, (0, 0))[1] + 1
        _retries[file_hash] = (time.monotonic() + min(15 * 2 ** (failures - 1), 900), failures)

        # Logged the first time and then every so often, as an outage would repeat this for every file
        if failures % 10 == 1:
            Logger.warning(f"Failed to {"upload" if status == "cached" else "remove"} a file {"to" if status == "cached" else "from"} Backblaze (Hash: {file_hash}). It will be tried again. Check log.", str(e) or type(e).__name__, task=True)
    finally:
        _active.discard(file_hash)

    return True

async def _upload(file_hash: str, size: int, content_type: str):
    # Something deleted it from the disk, so download it again
    if not get_local_path(file_hash):
        await _query("UPDATE media_history SET status = 'pending', file_hash = NULL, next_attempt_at = NULL WHERE file_hash = %s AND status = 'done'", (file_hash,))
        await _query("DELETE FROM media_files WHERE file_hash = %s AND status = 'cached'", (file_hash,))
        Logger.warning(f"A file waiting to be uploaded is missing from the disk (Hash: {file_hash}). It will be downloaded again.", task=True)
        _wake()
        return

    await asyncio.to_thread(_upload_file, file_hash, size, content_type)

    # If it was purged in the meantime this changes nothing, and it gets removed again next
    await _query("UPDATE media_files SET status = 'uploaded' WHERE file_hash = %s AND status = 'cached'", (file_hash,))

    # Only safe to delete now that both Backblaze & the database have it
    _remove_file(_get_path(file_hash))
    _space.pop(file_hash, None)

    if sum(_space.values()) < _get_limits()[0] / 2:
        _warned["space"] = False

async def _remove(file_hash: str, status: str):
    _remove_file(_get_path(file_hash))
    _space.pop(file_hash, None)

    await asyncio.to_thread(_delete_file, file_hash)

    # A purged file keeps its row, so the same file can be refused if it's posted again
    if status == "purging":
        await _query("UPDATE media_files SET status = 'purged' WHERE file_hash = %s", (file_hash,))
        Logger.info(f"File purged from Backblaze (Hash: {file_hash}).", task=True)
    else:
        await _query("DELETE FROM media_files WHERE file_hash = %s AND status = 'deleting'", (file_hash,))

# Everything below runs in its own thread, as b2sdk would otherwise freeze the bot whilst it waits

def _get_bucket():
    global _bucket

    if _bucket is None:
        name, key_id, application_key = _get_credentials()
        api = B2Api(InMemoryAccountInfo())
        api.authorize_account(application_key_id=key_id, application_key=application_key)
        _bucket = api.get_bucket_by_name(name)

    return _bucket

def _upload_file(file_hash: str, size: int, content_type: str):
    bucket = _get_bucket()

    # Already there if the bot stopped right after a previous upload
    try:
        if bucket.get_file_info_by_name(file_hash).size == size:
            return
    except FileNotPresent:
        pass

    bucket.upload_local_file(_get_path(file_hash), file_hash, content_type=content_type)

# Backblaze keeps old versions of files, so every one of them has to go
def _delete_file(file_hash: str):
    bucket = _get_bucket()

    for version in list(bucket.list_file_versions(file_hash)):
        bucket.api.delete_file_version(version.id_, version.file_name)

def _create_link(file_hash: str) -> str:
    bucket = _get_bucket()
    token = bucket.get_download_authorization(file_hash, LINK_DURATION)

    return f"{bucket.get_download_url(file_hash)}?Authorization={token}"

# ================
# INTERNAL HELPERS
# ================

# Bucket name, key ID & application key, with the keys coming from the environment
def _get_credentials() -> tuple:
    backblaze = (config.get("auth") or {}).get("backblaze") or {}

    return (
        backblaze.get("bucket"),
        os.environ.get(backblaze.get("key_id") or ""),
        os.environ.get(backblaze.get("application_key") or "")
    )

# Cache limit & how much disk space must be left free, in bytes
def _get_limits() -> tuple:
    media = config.get("media") or {}

    return (media.get("cache_limit_mb") or 2048) * 1024 * 1024, (media.get("min_free_disk_mb") or 1024) * 1024 * 1024

def _get_path(name: str) -> str:
    return os.path.join(_CACHE_PATH, name)

# Sets aside space for a file before it's written
def _reserve(name: str, size: int):
    limit, min_free = _get_limits()

    if size > limit:
        raise _Unavailable("Larger than the entire media cache.")

    others = sum(used for key, used in _space.items() if key != name)

    # Downloads still running haven't taken up their space on the disk yet, so count them in full
    reserved = sum(used for key, used in _space.items() if key != name and key.endswith(".part"))

    if others + size > limit or shutil.disk_usage(_CACHE_PATH).free - reserved - size < min_free:
        _warn_space("The media cache is full. New files have to wait for space, and will be lost if they are deleted from Discord before then.")
        raise _CacheFull()

    _space[name] = size

    if others + size > limit * 0.8:
        _warn_space("The media cache is over 80% full. Files may be arriving faster than they can be uploaded to Backblaze.")

def _warn_space(message: str):
    if not _warned["space"]:
        _warned["space"] = True
        Logger.warning(message, task=True)

def _remove_file(path: str):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass

# Clears out unfinished downloads from the last run & works out how much space the rest is using
async def _tidy_cache():
    os.makedirs(_CACHE_PATH, exist_ok=True)
    _space.clear()

    # If this fails nothing is deleted, as there is no telling which files are still needed
    try:
        needed = {row[0] for row in await _query("SELECT file_hash FROM media_files WHERE status = 'cached'")}
    except Exception as e:
        needed = None
        Logger.warning("Failed to check the media cache for leftover files. Check log.", str(e))

    for name in os.listdir(_CACHE_PATH):
        path = _get_path(name)

        if name.endswith(".part") or (needed is not None and name not in needed):
            _remove_file(path)
        else:
            _space[name] = os.stat(path).st_size

# Current time plus some seconds, in the format the log tables use
def _in(seconds: int) -> datetime.datetime:
    return logs.utc_now() + datetime.timedelta(seconds=seconds)

async def _query(query: str, params: tuple = ()) -> tuple:
    async with db.conn_pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(query, params)
            return await cur.fetchall()
