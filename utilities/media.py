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

# Handles saving copies of media posted on Discord
# - Finding media in messages, profile pictures, banners & emojis
# - Downloading to local disk, then uploading to Backblaze
# - Keeping images on local disk until they've been scanned
# - Viewing & removing what has been saved

import aiohttp
import aiomysql
import discord
import asyncio
import contextlib
import datetime
import hashlib
import os
import re
import shutil
import string
import time
import uuid
import yarl

from collections import Counter, deque
from pathlib import PurePosixPath
from urllib.parse import quote, unquote, urlsplit

from b2sdk.v3 import B2Api, InMemoryAccountInfo
from b2sdk.v3.exception import ChecksumMismatch, FileNotPresent

import utilities.database as db

from utilities import scanner
from utilities.config import config
from utilities.database import fetch_rows, run_query
from utilities.logs import get_guild_id, save, save_event, utc_now
from utilities.output import Logger
from utilities.posts import post_entry

# Used to fetch messages again once the link to an attachment stops working
_bot = None

# Everything that can be in a link as it is. Anything else has to be escaped first, such as letters with accents
_URL_CHARACTERS = string.ascii_letters + string.digits + string.punctuation

# Creates the button for trying a file again, given when starting as that file needs this one first
_create_retry_view = None

# How many things are using each file in the cache
_in_use = Counter()

# Shared HTTP session for all downloads
_http_session = None

# Backblaze bucket, set after logging in the first time
_b2_bucket = None

# Workers for downloading & uploading
_workers = []

# Events that wake something up when there is a new file, including ones from other modules
_wake_events = []

# Events that belong to the workers above
_worker_events = []

# Downloads & uploads currently being worked on, so two workers can't pick the same one
_in_progress = set()

# Size of every file in the local cache, including ones still being downloaded
_cache_sizes = {}

# Custom emojis that have already been queued, to avoid checking the database every time one is used
_queued_emojis = set()

# When to next try each file that Backblaze failed to upload or remove, along with how many times it has failed
_failures = {}

# Messages that had their downloads cancelled, as some of them might not have been queued yet
_cancelled = deque(maxlen=1000)

# Whether the cache being nearly full has already been logged, so it isn't repeated
_space_logged = False

# Whether an error from a worker has already been logged, so it isn't repeated
_error_logged = False

# Downloads finish one at a time, as the database could otherwise end up waiting on itself
_finish_lock = asyncio.Lock()

# Several uploads can start at the same time, but only one of them has to log in
_bucket_lock = asyncio.Lock()

# Check if Backblaze is set up, as media would otherwise have nowhere to go
def is_enabled() -> bool:
    backblaze = (config.get("auth") or {}).get("backblaze") or {}

    return bool(backblaze.get("bucket") and os.environ.get(backblaze.get("key_id") or "") and os.environ.get(backblaze.get("application_key") or ""))

# Starts downloading & uploading anything that's waiting
async def start(bot: discord.Client, create_retry_view):
    global _bot, _http_session, _create_retry_view

    if not is_enabled():
        Logger.warning("Backblaze is missing from config.json or the environment. Media won't be saved.")
        return

    _bot = bot
    _create_retry_view = create_retry_view
    _http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, connect=30, sock_read=60))

    try:
        await _clean_cache()
    except Exception as e:
        Logger.warning("Failed to clean up the media cache. Check log.", str(e))

    try:
        event_uuids = await retry_failed()

        if event_uuids:
            Logger.info(f"Trying to save {len(event_uuids)} file(s) again that failed before.")
    except Exception as e:
        Logger.warning("Failed to check for any media to try again. Check log.", str(e))

    # Large files get their own workers, so one long video doesn't hold up everything else
    for work, large in [(_download_next, False)] * 4 + [(_download_next, True)] + [(_upload_next, False)] * 2 + [(_upload_next, True)]:
        event = asyncio.Event()
        _wake_events.append(event)
        _worker_events.append(event)
        _workers.append(asyncio.create_task(_run_worker(work, large, event)))

# Stops everything, anything unfinished carries on next time the bot starts
async def stop():
    for worker in _workers:
        worker.cancel()

    await asyncio.gather(*_workers, return_exceptions=True)
    _workers.clear()

    # Leave anything added by wake_when_saved() alone, as that isn't part of this
    _wake_events[:] = [event for event in _wake_events if event not in _worker_events]
    _worker_events.clear()
    _in_progress.clear()

    if _http_session:
        await _http_session.close()

# ========
# QUEUEING
# ========

# Queues everything in a message, including anything inside a forwarded one. A backlog is anything from before the bot could read the channel
async def queue_message(message: discord.Message, is_backlog: bool = False, is_offline: bool = False):
    if not is_enabled() or message.id in _cancelled:
        return

    guild_id = get_guild_id(message)

    # DMs can't be moderated, and there's no reason for the bot to check itself
    is_scanned = scanner.is_enabled() and bool(guild_id) and message.author.id != _bot.user.id

    for part in [message, *message.message_snapshots]:
        # Attachments keep their ID when forwarded, so the same one is never downloaded twice
        for attachment in part.attachments:
            context = "attachment" if part is message else "forward"
            await _queue(context, message.id, message.author.id, f"attachment:{attachment.id}", attachment.url, attachment.filename, guild_id, message.channel.id, attachment.id, attachment.size, attachment.content_type, is_scanned, is_backlog, is_offline)

        for sticker in part.stickers:
            await _queue("sticker", message.id, message.author.id, f"sticker:{sticker.id}", sticker.url, f"{sticker.name}.{sticker.format.file_extension}", guild_id, message.channel.id, sticker.id)

        for animated, name, emoji_id in re.findall(r"<(a?):(\w+):(\d{17,20})>", part.content):
            await queue_emoji(int(emoji_id), name, bool(animated))

        # Skip the bot's own embeds, they only have what it put there
        if message.author.id == _bot.user.id and part is message:
            continue

        for url, proxy_url in _find_embedded_media(part):
            # Discord's own links have a signature that changes, so leave it out when checking if it's already saved
            source = url.split("?")[0] if _is_discord_url(url) else url
            await _queue("embed", message.id, message.author.id, f"embed:{source}", proxy_url, unquote(PurePosixPath(urlsplit(url).path).name) or "embed", guild_id, message.channel.id, is_scanned=is_scanned, is_backlog=is_backlog, is_offline=is_offline)

# Queues a custom emoji, which only has to be saved once no matter who uses it
async def queue_emoji(emoji_id: int, name: str, animated: bool):
    if not is_enabled() or emoji_id in _queued_emojis:
        return

    _queued_emojis.add(emoji_id)
    extension = "gif" if animated else "png"

    await _queue("emoji", emoji_id, 0, f"emoji:{emoji_id}", f"https://cdn.discordapp.com/emojis/{emoji_id}.{extension}", f"{name}.{extension}")

# Queues someone's profile picture, along with their server one & server banner if they have them
async def queue_avatars(user: discord.User | discord.Member):
    if not is_enabled():
        return

    if user.avatar:
        await _queue_avatar("avatar", user.id, user.avatar)

    # Users don't have anything specific to a server
    if not isinstance(user, discord.Member):
        return

    if user.guild_avatar:
        await _queue_avatar("server_avatar", user.id, user.guild_avatar, user.guild.id)

    if user.guild_banner:
        await _queue_avatar("server_banner", user.id, user.guild_banner, user.guild.id)

# Queues someone's banner, which is only included if they were fetched from Discord rather than the bot's memory
async def queue_banner(user: discord.User):
    if is_enabled() and user.banner:
        await _queue_avatar("banner", user.id, user.banner)

# Queues the profile picture & server banner of everyone who doesn't have theirs saved
async def queue_missing_avatars(guild: discord.Guild):
    if not is_enabled():
        return

    try:
        saved = {row[0] for row in await fetch_rows("SELECT original_filename FROM media_history WHERE context IN ('avatar', 'server_avatar', 'server_banner')")}
    except Exception as e:
        Logger.warning(f"Failed to check which profile pictures are saved for \"{guild.name}\" (ID: {guild.id}). Check log.", str(e))
        return

    for member in guild.members:
        for image in (member.avatar, member.guild_avatar, member.guild_banner):
            if image and f"{image.key}.{"gif" if image.is_animated() else "png"}" not in saved:
                # This covers all of them, so there's no need to check the rest
                await queue_avatars(member)
                break

# Waits for the attachments in a message to be downloaded before it's deleted, as Discord removes them along with it. Returns whether they all were in time
async def wait_for_message(message: discord.Message, seconds: int) -> bool:
    # Nothing would ever be downloaded
    count = sum(len(part.attachments) for part in [message, *message.message_snapshots])

    if not _workers or not count:
        return False

    for _ in range(seconds * 4):
        rows = await fetch_rows("SELECT COUNT(*) FROM media_history WHERE reference_id = %s AND context IN ('attachment', 'forward') AND status != 'pending'", (message.id,))

        if rows[0][0] >= count:
            return True
        await asyncio.sleep(0.25)

    return False

# Cancels the downloads for messages that are about to be deleted, as every one of them would fail
async def cancel_messages(message_ids: list):
    _cancelled.extend(message_ids)

    if message_ids:
        await run_query(f"UPDATE media_history SET status = 'failed', error = 'The message was deleted by anti-scam.' WHERE reference_id IN ({", ".join(["%s"] * len(message_ids))}) AND context IN ('attachment', 'forward', 'sticker', 'embed') AND status = 'pending'", tuple(message_ids))

# Gives everything that failed one more try, or only one file or what's in one message, as whatever went wrong could have been fixed since. Returns which ones they are
async def retry_failed(message_id: int = None, event_uuid: str = None) -> list:
    conditions = "status = 'failed' AND COALESCE(error, '') != 'The message was deleted by anti-scam.'"
    params = ()

    if event_uuid:
        conditions += " AND event_uuid = %s"
        params = (event_uuid,)
    elif message_id:
        conditions += " AND reference_id = %s AND context IN ('attachment', 'forward', 'sticker', 'embed')"
        params = (message_id,)
    else:
        # These are gone for good, so it's only worth trying if someone asks for that message
        conditions += " AND COALESCE(error, '') NOT LIKE %s"
        params = ("Discord no longer has this file%",)

    rows = await fetch_rows(f"SELECT event_uuid FROM media_history WHERE {conditions}", params)
    event_uuids = [row[0] for row in rows]

    if event_uuids:
        await run_query(f"UPDATE media_history SET status = 'pending', attempts = 8, next_attempt_at = NULL WHERE status = 'failed' AND event_uuid IN ({", ".join(["%s"] * len(event_uuids))})", tuple(event_uuids))
        _wake_workers()

    return event_uuids

# Check if a file is being tried right now
async def is_pending(event_uuid: str) -> bool:
    return bool(await fetch_rows("SELECT 1 FROM media_history WHERE event_uuid = %s AND status = 'pending'", (event_uuid,)))

# Waits up to a minute for files that are being tried again, returning how each of them went
async def wait_for_retry(event_uuids: list) -> dict:
    placeholders = ", ".join(["%s"] * len(event_uuids))
    rows = []

    for _ in range(60):
        rows = await fetch_rows(f"SELECT original_filename, status, error, context, guild_id, channel_id, reference_id FROM media_history WHERE event_uuid IN ({placeholders})", tuple(event_uuids))

        if not any(row[1] == "pending" for row in rows):
            break
        await asyncio.sleep(1)

    return {
        "saved": sum(row[1] == "done" for row in rows),
        "pending": sum(row[1] == "pending" for row in rows),
        "purged": sum(row[1] in ("purged", "blocked") for row in rows),
        "failed": [{
            "filename": filename,
            "error": error,
            "source": _describe_source({ "context": context, "guild_id": guild_id, "channel_id": channel_id, "message_id": reference_id })
        } for filename, status, error, context, guild_id, channel_id, reference_id in rows if status == "failed"]
    }

# =======
# VIEWING
# =======

# Fetch all media from a message, or every saved profile picture & banner for a user
async def fetch_media(kind: str, reference_id: int) -> list:
    # Emojis are left out, as they aren't really part of a message
    contexts = "'attachment', 'forward', 'sticker', 'embed'" if kind == "message" else "'avatar', 'server_avatar', 'banner', 'server_banner'"

    # Messages go from the original to the latest edit, but the newest profile picture is the most useful
    order = "ASC" if kind == "message" else "DESC"

    rows = await fetch_rows(f"""
        SELECT h.original_filename, h.status, h.error, h.file_hash, f.status, f.size, h.context, h.source_id, h.source_url, h.timestamp
        FROM media_history h
        LEFT JOIN media_files f ON f.file_hash = h.file_hash
        WHERE h.reference_id = %s AND h.context IN ({contexts})
        ORDER BY h.timestamp {order}, h.source_id
    """, (reference_id,))

    return [{
        "filename": filename,
        "status": status,
        "error": error,
        "file_hash": file_hash,
        "file_status": file_status,
        "size": size,
        "context": context,
        "source_id": source_id,
        "url": url,
        "timestamp": timestamp
    } for filename, status, error, file_hash, file_status, size, context, source_id, url, timestamp in rows]

# Check if a message has ever had any files, even if they've been edited out since
async def has_media(message_id: int) -> bool:
    return bool(await fetch_rows("SELECT 1 FROM media_history WHERE reference_id = %s AND context IN ('attachment', 'forward', 'sticker', 'embed') LIMIT 1", (message_id,)))

# Fetch the path to a file that hasn't been uploaded yet, or None if it isn't there
def get_cached_file(file_hash: str) -> str | None:
    path = f"media_cache/{file_hash}"

    return path if os.path.exists(path) else None

# Fetch the path to a file, downloading it from Backblaze if it's no longer in the cache. It has to be released again afterwards
async def fetch_file(file_hash: str) -> dict:
    path = f"media_cache/{file_hash}"

    # Nothing to download if it's still in the cache
    if get_cached_file(file_hash):
        return {
            "success": True,
            "path": path
        }

    rows = await fetch_rows("SELECT size FROM media_files WHERE file_hash = %s AND status = 'uploaded'", (file_hash,))

    if not rows:
        return {
            "success": False,
            "error": "This file isn't saved any more.",
            "is_missing": True
        }

    # Use a different name until it has finished, so half a file is never used. Something else could be downloading the same one
    name = f"{file_hash}.{uuid.uuid4()}.part"
    result = _reserve_space(name, rows[0][0])

    if not result.get("success"):
        return result

    try:
        bucket = await _get_bucket()

        # It could have only gone wrong on the way here, so make sure by downloading it again
        if not await asyncio.to_thread(_sync_download_file, bucket, file_hash, f"media_cache/{name}") and not await asyncio.to_thread(_sync_download_file, bucket, file_hash, f"media_cache/{name}"):
            return await _forget_file(file_hash, "is broken")

        os.replace(f"media_cache/{name}", path)
        _cache_sizes[file_hash] = rows[0][0]
    except FileNotPresent:
        return await _forget_file(file_hash, "isn't there any more")
    except Exception as e:
        return {
            "success": False,
            "error": f"Failed to download it from Backblaze ({str(e) or type(e).__name__})."
        }
    finally:
        _remove_from_cache(name)

    return {
        "success": True,
        "path": path
    }

# Stops a file from being removed from the cache whilst it's being used
@contextlib.contextmanager
def keep_in_cache(file_hash: str):
    _in_use[file_hash] += 1

    try:
        yield
    finally:
        _in_use[file_hash] -= 1

        if not _in_use[file_hash]:
            del _in_use[file_hash]

# Removes a file from the cache once it's in Backblaze & nothing is waiting to scan it
async def release_file(file_hash: str):
    # Whatever is using it will do this once it's done
    if _in_use[file_hash]:
        return

    if await fetch_rows("SELECT 1 FROM media_files WHERE file_hash = %s AND status = 'cached'", (file_hash,)):
        return

    if _is_scanning_used() and await fetch_rows("SELECT 1 FROM media_history WHERE file_hash = %s AND scan_status IN ('pending', 'reading', 'checking') LIMIT 1", (file_hash,)):
        return

    # Something could have started using it whilst the database was being checked
    if _in_use[file_hash]:
        return

    _remove_from_cache(file_hash)

# Sets something that gets woken up whenever a file is saved
def wake_when_saved(event: asyncio.Event):
    if event not in _wake_events:
        _wake_events.append(event)

# Creates a link to a file in Backblaze that stops working after a certain number of seconds
async def create_link(file_hash: str, duration: int) -> str:
    bucket = await _get_bucket()
    token = await asyncio.to_thread(bucket.get_download_authorization, file_hash, duration)

    return f"{bucket.get_download_url(file_hash)}?Authorization={token}"

# Fetch how much media is waiting & saved
async def fetch_status() -> dict:
    history = dict(await fetch_rows("SELECT status, COUNT(*) FROM media_history GROUP BY status"))
    files = {status: (count, int(size)) for status, count, size in await fetch_rows("SELECT status, COUNT(*), SUM(size) FROM media_files GROUP BY status")}

    return {
        "pending": history.get("pending", 0),
        "failed": history.get("failed", 0),
        "cached": files.get("cached", (0, 0))[0],
        "uploaded": files.get("uploaded", (0, 0))[0],
        "uploaded_size": files.get("uploaded", (0, 0))[1],
        "cache_used": sum(_cache_sizes.values())
    }

# ========
# REMOVING
# ========

# Permanently removes every file in a message & anywhere else they were posted, refusing them if they're posted again
async def purge_message(message_id: int, purged_by_id: int) -> dict:
    # Files are refused by what's in them, so give anything that was only just posted up to 15 seconds to finish downloading
    for _ in range(60):
        if not await fetch_rows("SELECT 1 FROM media_history WHERE reference_id = %s AND status = 'pending' AND attempts = 0 LIMIT 1", (message_id,)):
            break
        await asyncio.sleep(0.25)

    async with _finish_lock:
        rows = await fetch_rows("SELECT file_hash FROM media_history WHERE reference_id = %s AND context IN ('attachment', 'forward', 'sticker', 'embed')", (message_id,))
        file_hashes = {row[0] for row in rows if row[0]}

        # Also stops anything that hasn't been downloaded yet
        await run_query("UPDATE media_history SET status = 'purged' WHERE reference_id = %s AND context IN ('attachment', 'forward', 'sticker', 'embed')", (message_id,))

        for file_hash in file_hashes:
            await run_query("UPDATE media_files SET status = 'purging' WHERE file_hash = %s AND status != 'purged'", (file_hash,))
            await run_query("UPDATE media_history SET status = 'purged' WHERE file_hash = %s", (file_hash,))

    await save_event("moderation", "media_purge", actor_id=purged_by_id, details={"message_id": message_id, "files": sorted(file_hashes)})
    _wake_workers()

    return {
        "files": len(rows),
        "missed": sum(row[0] is None for row in rows)
    }

# Permanently removes everything someone posted, besides files that someone else has posted too
async def delete_user_media(user_id: int) -> int:
    async with _finish_lock:
        rows = await fetch_rows("SELECT DISTINCT file_hash FROM media_history WHERE user_id = %s AND file_hash IS NOT NULL", (user_id,))
        deleted = await run_query("DELETE FROM media_history WHERE user_id = %s", (user_id,))

        for row in rows:
            if not await fetch_rows("SELECT 1 FROM media_history WHERE file_hash = %s LIMIT 1", (row[0],)):
                await run_query("UPDATE media_files SET status = 'deleting' WHERE file_hash = %s AND status IN ('cached', 'uploaded')", (row[0],))

    _wake_workers()

    return deleted

# =============
# FINDING MEDIA
# =============

# Finds everything Discord has its own copy of in embeds & components, as the original URL & Discord's one
def _find_embedded_media(message: discord.Message | discord.MessageSnapshot) -> list:
    media = []

    for embed in message.embeds:
        # The thumbnail of a video is just a still frame, so only save it if there isn't a copy of the video itself such as for YouTube
        if embed.video.proxy_url:
            media.append((embed.video.url, embed.video.proxy_url))
        elif embed.thumbnail.proxy_url:
            media.append((embed.thumbnail.url, embed.thumbnail.proxy_url))

        if embed.image.proxy_url:
            media.append((embed.image.url, embed.image.proxy_url))
        if embed.author.proxy_icon_url:
            media.append((embed.author.icon_url, embed.author.proxy_icon_url))
        if embed.footer.proxy_icon_url:
            media.append((embed.footer.icon_url, embed.footer.proxy_icon_url))

    # Bots can use components instead of embeds, which can also be inside each other
    components = list(getattr(message, "components", []))
    attachment_ids = [attachment.id for attachment in message.attachments]

    while components:
        component = components.pop()
        components += getattr(component, "children", [])

        if getattr(component, "accessory", None):
            components.append(component.accessory)

        for item in [component, *getattr(component, "items", [])]:
            file = getattr(item, "media", None)

            # Attachments shown in a component have already been saved
            if file and file.proxy_url and file.attachment_id not in attachment_ids:
                media.append((file.url, file.proxy_url))

    return [(url or proxy_url, proxy_url) for url, proxy_url in media]

# Check if a URL belongs to Discord, going anywhere else would expose the bot's IP & let people choose what it connects to
def _is_discord_url(url: str) -> bool:
    parts = urlsplit(url)
    host = parts.hostname or ""

    return parts.scheme == "https" and (host == "cdn.discordapp.com" or host.endswith(".discordapp.net"))

# Queues a single profile picture or banner
async def _queue_avatar(context: str, user_id: int, avatar: discord.Asset, guild_id: int = None):
    extension = "gif" if avatar.is_animated() else "png"
    url = avatar.replace(size=4096, format=extension).url

    await _queue(context, user_id, user_id, f"{context}:{user_id}:{avatar.key}", url, f"{avatar.key}.{extension}", guild_id)

# Adds a file to the queue, with the source used to tell if it has already been saved from somewhere else
async def _queue(context: str, reference_id: int, user_id: int, source: str, url: str, filename: str, guild_id: int = None, channel_id: int = None, source_id: int = None, size: int = None, content_type: str = None, is_scanned: bool = False, is_backlog: bool = False, is_offline: bool = False):
    if not _is_discord_url(url):
        return

    # The type of anything embedded isn't known until it's downloaded, so it's checked again before scanning
    is_scanned = is_scanned and (content_type or "image/").startswith("image/")

    await save("""
        INSERT INTO media_history (event_uuid, user_id, guild_id, channel_id, context, reference_id, source_key, source_id, source_url, original_filename, size, content_type, status, scan_status, is_backlog, is_offline, timestamp)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending', %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE event_uuid = event_uuid
    """, (
        str(uuid.uuid4()),
        user_id,
        guild_id,
        channel_id,
        context,
        reference_id,
        hashlib.sha256(source.encode()).hexdigest(),
        source_id,
        url,
        filename[:255],
        size,
        content_type[:100] if content_type else None,
        "pending" if is_scanned else "none",
        is_backlog,
        is_offline,
        utc_now(),
    ))
    _wake_workers()

# =======
# WORKERS
# =======

# Wakes up everything that's waiting for a new file
def _wake_workers():
    for event in _wake_events:
        event.set()

# Keeps working until there is nothing left, then waits for something new or 15 seconds in case anything has to be tried again
async def _run_worker(work, large: bool, event: asyncio.Event):
    global _error_logged

    while True:
        event.clear()

        try:
            found = await work(large)
            _error_logged = False
        except Exception as e:
            found = False

            if not _error_logged:
                _error_logged = True
                Logger.warning("A media worker ran into an error. It will keep trying. Check log.", str(e) or type(e).__name__, task=True)

        if not found:
            try:
                await asyncio.wait_for(event.wait(), timeout=15)
            except TimeoutError:
                pass

# Downloads the next file in the queue starting with anything that has to be scanned, returning whether there was one
async def _download_next(large: bool) -> bool:
    # If the same GIF was sent a lot, wait for the first one so it doesn't have to be downloaded again. Everything else can carry on
    in_progress = list(_in_progress)
    skipped = f"AND source_key NOT IN ({", ".join(["%s"] * len(in_progress))})" if in_progress else ""

    rows = await fetch_rows(f"""
        SELECT event_uuid, context, reference_id, guild_id, channel_id, source_key, source_id, source_url, original_filename, size, content_type, attempts
        FROM media_history
        WHERE status = 'pending' AND (next_attempt_at IS NULL OR next_attempt_at <= %s) AND COALESCE(size, 0) {">" if large else "<="} %s {skipped}
        ORDER BY scan_status = 'pending' DESC, timestamp
        LIMIT 20
    """, (utc_now(), _get_large_size(), *in_progress,))

    for event_uuid, context, reference_id, guild_id, channel_id, source_key, source_id, url, filename, size, content_type, attempts in rows:
        # Another worker could have started on it since
        if source_key in _in_progress:
            continue

        _in_progress.add(source_key)
        item = {
            "event_uuid": event_uuid,
            "context": context,
            "message_id": reference_id,
            "guild_id": guild_id,
            "channel_id": channel_id,
            "source_key": source_key,
            "attachment_id": source_id if context in ("attachment", "forward") else None,
            "url": url,
            "size": size,
            "content_type": content_type,
            "filename": filename,
            "attempts": attempts
        }

        try:
            try:
                result = await _download(item)
            except aiomysql.MySQLError:
                # Nothing is wrong with the file, so leave it in the queue until the database is back
                raise
            except Exception as e:
                result = {
                    "success": False,
                    "error": str(e) or type(e).__name__
                }

            if not result.get("success"):
                await _handle_failure(item, result)
            elif attempts >= 8:
                await _finish_retry(item)
        finally:
            _in_progress.discard(source_key)
            _remove_from_cache(f"{event_uuid}.part")

        return True

    return False

# Logs that a file which failed before has been saved, and has it scanned if the message is still there
async def _finish_retry(item: dict):
    rows = await fetch_rows("SELECT 1 FROM media_history WHERE event_uuid = %s AND status = 'done'", (item.get("event_uuid"),))

    # It was passed on to the worker for large files, or removed in the meantime
    if not rows:
        return

    Logger.info(f"Saved \"{item.get("filename")}\" from {_describe_source(item)}, which failed before.", task=True)

    # It would be kept in the cache forever if nothing is going to scan it
    if not _is_scanning_used() or scanner.has_failed():
        return

    await run_query("""
        UPDATE media_history h SET h.scan_status = 'pending'
        WHERE h.event_uuid = %s AND h.scan_status = 'skipped'
        AND NOT EXISTS (SELECT 1 FROM message_logs d WHERE d.message_id = h.reference_id AND d.action = 'delete')
    """, (item.get("event_uuid"),))
    _wake_workers()

# Tries a download again later, or gives up on it
async def _handle_failure(item: dict, result: dict):
    event_uuid = item.get("event_uuid")
    message_id = item.get("message_id")
    error = result.get("error")

    # Nothing is wrong with the file, so this doesn't count as an attempt
    if result.get("should_wait"):
        await run_query("UPDATE media_history SET next_attempt_at = %s WHERE event_uuid = %s", (utc_now() + datetime.timedelta(seconds=15), event_uuid,))
        return

    attempts = item.get("attempts") + 1

    # Wait longer after each attempt, up to an hour
    if not result.get("should_give_up") and attempts < 8:
        next_attempt_at = utc_now() + datetime.timedelta(seconds=min(5 * 3 ** (attempts - 1), 3600))
        await run_query("UPDATE media_history SET attempts = %s, next_attempt_at = %s, error = %s WHERE event_uuid = %s", (attempts, next_attempt_at, error, event_uuid,))
        return

    # Give up if Discord doesn't have it, or after 8 attempts which takes about an hour & a half
    is_updated = await run_query("UPDATE media_history SET status = 'failed', error = %s WHERE event_uuid = %s AND status = 'pending'", (error, event_uuid,))

    # The scanner could be waiting for this one
    _wake_workers()

    # It isn't worth a warning if it was cancelled, even if that was before it had been queued. There was already one if this was from trying it again
    if is_updated and message_id not in _cancelled and attempts <= 8:
        text = f"Failed to save \"{item.get("filename")}\" from {_describe_source(item)}. Check log."
        Logger.warning(text, error, task=True, post=False)

        # Posted from here instead, so it can have a button
        post_entry("W", text, error, _create_retry_view(event_uuid) if _create_retry_view else None)

# Check if what's at a link never changes. Discord gives each of its own files a new one & so do the GIF sites, but anything could be swapped on other websites
def _is_permanent(item: dict) -> bool:
    url = item.get("url")

    return item.get("context") != "embed" or "/external/" not in url or bool(re.search(r"/https?/([\w-]+\.)*(tenor|giphy|klipy)\.com/", url))

# Downloads a file, unless it has already been saved from the same place
async def _download(item: dict) -> dict:
    rows = []

    if _is_permanent(item):
        rows = await fetch_rows("SELECT file_hash, content_type FROM media_history WHERE source_key = %s AND file_hash IS NOT NULL ORDER BY content_type IS NULL LIMIT 1", (item.get("source_key"),))

    if rows:
        result = await _finish_download(item, rows[0][0], content_type=rows[0][1])

        # Carry on if that one isn't saved any more
        if not result.get("is_missing"):
            return result

    name = f"{item.get("event_uuid")}.part"
    url = item.get("url")

    if item.get("size"):
        result = _reserve_space(name, item.get("size"))

        if not result.get("success"):
            return result

    # Discord signs its links, so they have to be sent exactly how they are. They'd be tidied up otherwise, which breaks any with a question mark in the original
    async with _http_session.get(yarl.URL(quote(url, safe=_URL_CHARACTERS), encoded=True), allow_redirects=False) as response:
        status = response.status

        if status == 200:
            size = response.content_length or 0

            # The size of anything embedded isn't known until now, so pass it on to the other worker if it's large
            if not item.get("size") and size > _get_large_size():
                await run_query("UPDATE media_history SET size = %s WHERE event_uuid = %s", (size, item.get("event_uuid"),))
                _wake_workers()
                return { "success": True }

            result = await _write_to_cache(name, response)

            if not result.get("success"):
                return result

            size = result.get("size")

            # Make sure it's all there
            if item.get("attachment_id") and size != item.get("size"):
                return {
                    "success": False,
                    "error": f"Expected {item.get("size")} bytes but got {size}."
                }

            return await _finish_download(item, result.get("file_hash"), size, item.get("content_type") or response.content_type)

    if status not in (403, 404, 410, 415):
        return {
            "success": False,
            "error": f"Discord responded with an unexpected status ({status})."
        }

    # Links to attachments stop working after a day, so check if the message has a newer one
    new_url = await _fetch_attachment_url(item) if item.get("attachment_id") else None

    if not new_url:
        return {
            "success": False,
            "error": f"Discord no longer has this file (Status: {status}).",
            "should_give_up": True
        }

    await run_query("UPDATE media_history SET source_url = %s WHERE event_uuid = %s", (new_url, item.get("event_uuid"),))

    # Use it straight away, as this could be the last attempt. Only once, or one that never works would go on forever
    if not item.get("is_new_url"):
        return await _download({**item, "url": new_url, "is_new_url": True})

    return {
        "success": False,
        "error": "The link to this attachment stopped working."
    }

# Writes a download to the cache, returning its hash & size
async def _write_to_cache(name: str, response: aiohttp.ClientResponse) -> dict:
    if response.content_length:
        result = _reserve_space(name, response.content_length)

        if not result.get("success"):
            return result

    file_hash = hashlib.sha256()
    size = 0
    f = await asyncio.to_thread(open, f"media_cache/{name}", "wb")

    try:
        async for chunk in response.content.iter_chunked(1024 * 1024):
            size += len(chunk)

            # Not everything says how large it is beforehand
            if size > _cache_sizes.get(name, 0):
                result = _reserve_space(name, size)

                if not result.get("success"):
                    return result

            file_hash.update(chunk)
            await asyncio.to_thread(f.write, chunk)
    finally:
        await asyncio.to_thread(f.close)

    return {
        "success": True,
        "file_hash": file_hash.hexdigest(),
        "size": size
    }

# Marks a download as finished. Nothing is given for the size if the file should already be saved, so it might turn out to be missing
async def _finish_download(item: dict, file_hash: str, size: int = None, content_type: str = None) -> dict:
    event_uuid = item.get("event_uuid")

    async with _finish_lock, db.conn_pool.acquire() as conn:
        async with conn.cursor() as cur:
            # If anything goes wrong before the commit, the pool closes the connection & the database undoes everything
            await conn.begin()

            await cur.execute("SELECT status FROM media_history WHERE event_uuid = %s FOR UPDATE", (event_uuid,))
            row = await cur.fetchone()

            # It was purged or deleted whilst downloading
            if not row or row[0] != "pending":
                await conn.rollback()
                return { "success": True }

            await cur.execute("SELECT status FROM media_files WHERE file_hash = %s FOR UPDATE", (file_hash,))
            row = await cur.fetchone()
            file_status = row[0] if row else None

            # Wait until it has finished being removed, or it would be removed again straight after
            if file_status in ("purging", "deleting"):
                await conn.rollback()

                return {
                    "success": False,
                    "error": "The same file is still being removed.",
                    "should_wait": True
                }

            if not file_status:
                # Nothing was downloaded, which isn't the same as a file that's empty
                if size is None:
                    await conn.rollback()

                    return {
                        "success": False,
                        "error": "This file isn't saved any more.",
                        "is_missing": True
                    }

                await cur.execute("INSERT INTO media_files (file_hash, size, content_type, status, stored_at) VALUES (%s, %s, %s, 'cached', %s)", (file_hash, size, (content_type or "application/octet-stream")[:100], utc_now(),))

                # Move it into place first, so the upload can never start before the file is there
                os.replace(f"media_cache/{event_uuid}.part", f"media_cache/{file_hash}")
                _cache_sizes.pop(f"{event_uuid}.part", None)
                _cache_sizes[file_hash] = size

            # Links don't say what they are until they've been downloaded, and the same file could have been sent as something else before
            await cur.execute("""
                UPDATE media_history SET file_hash = %s, status = %s, error = NULL, content_type = COALESCE(content_type, %s)
                WHERE event_uuid = %s
            """, (file_hash, "blocked" if file_status == "purged" else "done", content_type[:100] if content_type else None, event_uuid,))
            await conn.commit()

    _wake_workers()

    return { "success": True }

# Fetch a new link to an attachment from its message, or None if it's gone
async def _fetch_attachment_url(item: dict) -> str | None:
    try:
        message = await _bot.get_partial_messageable(item.get("channel_id")).fetch_message(item.get("message_id"))
    except (discord.NotFound, discord.Forbidden):
        return None

    for part in [message, *message.message_snapshots]:
        for attachment in part.attachments:
            if attachment.id == item.get("attachment_id"):
                return attachment.url

    return None

# Uploads or removes the next file, returning whether there was one
async def _upload_next(large: bool) -> bool:
    # Removing files is more important than uploading them
    rows = await fetch_rows(f"""
        SELECT file_hash, size, content_type, status
        FROM media_files
        WHERE status IN ('cached', 'purging', 'deleting') AND size {">" if large else "<="} %s
        ORDER BY status = 'cached', stored_at
        LIMIT 100
    """, (_get_large_size(),))

    for file_hash, size, content_type, status in rows:
        next_attempt, failures = _failures.get(file_hash, (0, 0))

        if file_hash in _in_progress or next_attempt > time.monotonic():
            continue

        _in_progress.add(file_hash)

        try:
            if status == "cached":
                await _upload(file_hash, size, content_type)
            else:
                await _remove(file_hash, status)
            _failures.pop(file_hash, None)
        except Exception as e:
            # Wait longer after each failure, up to 15 minutes
            _failures[file_hash] = (time.monotonic() + min(15 * 2 ** failures, 900), failures + 1)

            if failures % 10 == 0:
                Logger.warning(f"Failed to {"upload a file to" if status == "cached" else "remove a file from"} Backblaze (Hash: {file_hash}). It will be tried again. Check log.", str(e) or type(e).__name__, task=True)
        finally:
            _in_progress.discard(file_hash)

        return True

    return False

# Uploads a file to Backblaze, then removes it from the cache unless it still has to be scanned
async def _upload(file_hash: str, size: int, content_type: str):
    global _space_logged

    # Something else removed it, so download it again
    if not get_cached_file(file_hash):
        # Another download of the same file could be finishing right now
        async with _finish_lock:
            if get_cached_file(file_hash):
                return

            await run_query("UPDATE media_history SET status = 'pending', file_hash = NULL, attempts = 0, next_attempt_at = NULL WHERE file_hash = %s AND status = 'done'", (file_hash,))
            await run_query("DELETE FROM media_files WHERE file_hash = %s AND status = 'cached'", (file_hash,))
            _cache_sizes.pop(file_hash, None)

        _wake_workers()
        Logger.warning(f"A file is missing from the media cache (Hash: {file_hash}). It will be downloaded again.", task=True)
        return

    bucket = await _get_bucket()

    # Check if it's already there, in case the bot stopped right after uploading it
    try:
        existing = await asyncio.to_thread(bucket.get_file_info_by_name, file_hash)
        is_uploaded = existing.size == size
    except FileNotPresent:
        is_uploaded = False

    if not is_uploaded:
        await asyncio.to_thread(bucket.upload_local_file, f"media_cache/{file_hash}", file_hash, content_type)

    await run_query("UPDATE media_files SET status = 'uploaded' WHERE file_hash = %s AND status = 'cached'", (file_hash,))
    await release_file(file_hash)
    _space_logged = False

# Removes a file from Backblaze, including any older versions as those are kept by default
async def _remove(file_hash: str, status: str):
    _remove_from_cache(file_hash)

    bucket = await _get_bucket()
    versions = await asyncio.to_thread(_sync_get_versions, bucket, file_hash)

    for version in versions:
        await asyncio.to_thread(bucket.api.delete_file_version, version.id_, version.file_name)

    await run_query("DELETE FROM image_scans WHERE file_hash = %s", (file_hash,))

    if status == "purging":
        # Keep a record of it, so it can be refused if it's posted again
        await run_query("UPDATE media_files SET status = 'purged' WHERE file_hash = %s", (file_hash,))
        Logger.info(f"File purged from Backblaze (Hash: {file_hash}).", task=True)
    else:
        await run_query("DELETE FROM media_files WHERE file_hash = %s AND status = 'deleting'", (file_hash,))

# ================
# INTERNAL HELPERS
# ================

# Removes a file that can't be used any more, so it's saved again the next time someone sends it
async def _forget_file(file_hash: str, problem: str) -> dict:
    await run_query("UPDATE media_files SET status = 'deleting' WHERE file_hash = %s AND status = 'uploaded'", (file_hash,))
    _wake_workers()
    Logger.warning(f"A file in Backblaze {problem}, so it was removed (Hash: {file_hash}). It will be saved again if anyone sends it.", task=True)

    return {
        "success": False,
        "error": f"The file in Backblaze {problem}.",
        "is_missing": True
    }

# Fetch the Backblaze bucket, logging in if that hasn't been done yet
async def _get_bucket():
    global _b2_bucket

    async with _bucket_lock:
        if not _b2_bucket:
            backblaze = (config.get("auth") or {}).get("backblaze") or {}
            api = B2Api(InMemoryAccountInfo())

            # Anything from b2sdk has to run in a thread, or the bot would freeze until it's done
            await asyncio.to_thread(api.authorize_account, os.environ.get(backblaze.get("key_id")), os.environ.get(backblaze.get("application_key")))
            _b2_bucket = await asyncio.to_thread(api.get_bucket_by_name, backblaze.get("bucket"))

    return _b2_bucket

# Describes where a file came from, which is a link if it was in a message. The brackets stop Discord from adding a full stop to it
def _describe_source(item: dict) -> str:
    if item.get("context") in ("attachment", "forward", "sticker", "embed") and item.get("channel_id"):
        return f"<https://discord.com/channels/{item.get("guild_id") or "@me"}/{item.get("channel_id")}/{item.get("message_id")}>"

    # These belong to a person, or an emoji that anyone could have used
    return f"{item.get("context").replace("_", " ")} (ID: {item.get("message_id")})"

# Check if anything is going to scan images, even if the scanner hasn't started yet as media starts first
def _is_scanning_used() -> bool:
    return bool((config.get("modules") or {}).get("moderation"))

# Fetch the size in bytes that counts as a large file
def _get_large_size() -> int:
    return ((config.get("media") or {}).get("large_file_mb") or 50) * 1024 * 1024

# Reserves space in the cache, so several downloads at once can't go over the limit
def _reserve_space(name: str, size: int) -> dict:
    global _space_logged

    media = config.get("media") or {}
    limit = (media.get("cache_limit_mb") or 2048) * 1024 * 1024
    min_free = (media.get("min_free_disk_mb") or 1024) * 1024 * 1024

    if size > limit:
        return {
            "success": False,
            "error": "Larger than the entire media cache.",
            "should_give_up": True
        }

    used = sum(other_size for other, other_size in _cache_sizes.items() if other != name)

    # Unfinished downloads aren't fully on the disk yet, so count them separately
    downloading = sum(other_size for other, other_size in _cache_sizes.items() if other != name and other.endswith(".part"))
    free = shutil.disk_usage("media_cache").free - downloading

    is_full = used + size > limit or free - size < min_free

    if not _space_logged and (is_full or used + size > limit * 0.8):
        _space_logged = True
        Logger.warning("The media cache is nearly full. New files will have to wait, and are lost if they're deleted from Discord before then.", task=True)

    if is_full:
        return {
            "success": False,
            "error": "The media cache is full.",
            "should_wait": True
        }

    _cache_sizes[name] = size

    return { "success": True }

# Removes a file from the cache if it's there
def _remove_from_cache(name: str):
    _cache_sizes.pop(name, None)

    if os.path.exists(f"media_cache/{name}"):
        os.remove(f"media_cache/{name}")

# Removes anything left over from the last run that isn't waiting to be uploaded or scanned
async def _clean_cache():
    os.makedirs("media_cache", exist_ok=True)
    _cache_sizes.clear()
    waiting = {row[0] for row in await fetch_rows("SELECT file_hash FROM media_files WHERE status = 'cached'")}

    if _is_scanning_used():
        waiting.update(row[0] for row in await fetch_rows("SELECT DISTINCT file_hash FROM media_history WHERE scan_status IN ('pending', 'reading', 'checking') AND file_hash IS NOT NULL"))

    for name in os.listdir("media_cache"):
        if name in waiting:
            _cache_sizes[name] = os.stat(f"media_cache/{name}").st_size
        else:
            os.remove(f"media_cache/{name}")

# These are run in a thread to avoid freezing the bot

# Downloads a file from Backblaze
def _sync_download_file(bucket, file_hash: str, path: str) -> bool:
    try:
        bucket.download_file_by_name(file_hash).save_to(path)
    except ChecksumMismatch:
        return False

    # Files are named after what's in them, which also covers any that Backblaze doesn't check itself
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest() == file_hash

# Fetch every version of a file in Backblaze
def _sync_get_versions(bucket, file_hash: str) -> list:
    return list(bucket.list_file_versions(file_hash))
