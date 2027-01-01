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

# Handles spotting compromised accounts & cleaning up after them
# - Comparing messages to what else someone has just sent or edited
# - Scanning images, comparing them to known scams, reading the text in them & asking Gemini about the rest
# - Quarantining the account, deleting what it sent & telling everyone

import asyncio
import datetime
import re
import time
import aiomysql
import discord

from collections import deque

from emoji import replace_emoji

from utilities import gemini, interactions, media, scanner
from utilities.config import config, get_guild_config
from utilities.database import fetch_rows, run_query
from utilities.embeds import Embeds
from utilities.helpers import fetch_username
from utilities.logs import fetch_recent_messages, save_event, utc_now
from utilities.output import Logger
from utilities.posts import post_log, shorten
from utilities.quarantine import quarantine_user
from utilities.scams import find_scam_image, get_image_confidence, get_text_limit, import_scams, is_forgotten, learn_images, learn_waiting, score_text

# Messages everyone has sent recently, used to compare them to each other & know what to delete
_recent = deque()

# Messages that were too short to mean anything until they were edited
_filled_in = deque(maxlen=1000)

# Accounts currently being dealt with & any extra messages to delete, so several messages at once don't all do the same thing
_responding = {}

# Who has been asked about for something sent whilst the bot was offline & when it was sent, so sending it to every channel only asks once
_asked = deque(maxlen=1000)

# Messages that have been dealt with, as each one can have several scam images in it
_handled = deque(maxlen=1000)

# Task that scans images
_worker = None

# Wakes the task up when there is something to scan
_wake_event = asyncio.Event()

# Responses to scams that are still running
_responses = set()

# Messages that Gemini is being asked about, along with the task for each one
_checking = {}

# How many times each file has failed to be scanned
_failures = {}

# Whether this has already been logged, so it isn't repeated
_error_logged = False

# When images held for Gemini were last checked & whether that's still running
_held_checked_at = 0
_is_checking_held = False

# Starts scanning images as they're saved
async def start(bot: discord.Client):
    global _worker

    if not media.is_enabled() or not (config.get("modules") or {}).get("logs"):
        Logger.warning("Images won't be scanned, as that needs the logs module & Backblaze.")
        await _skip_images()
        return

    gemini.check_key()
    await import_scams()
    _worker = asyncio.create_task(_run_worker(bot))

    # Let it start first, so images are kept for it from now on
    await asyncio.sleep(0)

# Stops scanning, anything unfinished carries on next time the bot starts
async def stop():
    tasks = [*([_worker] if _worker else []), *_checking.values()]

    for task in tasks:
        task.cancel()

    await asyncio.gather(*tasks, return_exceptions=True)

    await scanner.stop()

# Gives any accounts that are being dealt with up to 10 seconds to finish, used before the bot shuts down
async def finish_responding():
    for _ in range(50):
        if not _responding:
            break
        await asyncio.sleep(0.2)

# Compares a message to what else the same person has just sent, returning why it looks like a scam or None if it doesn't
def check_message(message: discord.Message) -> dict | None:
    antiscam = config.get("antiscam") or {}
    cutoff = discord.utils.utcnow() - _get_clean_up_time()

    while _recent and _get_sent_at(_recent[0]) < cutoff:
        _recent.popleft()

    _recent.append(message)

    # Discord lets people forward to several channels at once, so these have their own limit
    if message.message_snapshots or _is_comment(message):
        return _check_forward(message)

    if not _is_comparable(message):
        return None

    messages = [other for other in _get_recent(message.guild.id, message.author.id) if _is_comparable(other)]

    burst_limit = antiscam.get("burst_channels") or 2
    fingerprint = _get_fingerprint(message)
    has_text = _has_text(message.content)

    # Nobody can switch channel & send something this quickly, and bots shouldn't unless someone asked them to
    burst = [other for other in messages if _get_gap(message, other) <= (antiscam.get("burst_ms") or 1000)]
    found = _find_spread(message, burst, burst_limit)

    if found:
        return {
            "reason": f"Sent messages in {found.get("channels")} channels within {max(_get_gap(message, other) for other in found.get("matching"))}ms.",
            "confidence": found.get("confidence"),
            "messages": found.get("messages")
        }

    # Short messages without anything attached could easily be the same by accident
    if not message.attachments and not has_text and not _has_gif(message.content):
        return None

    # There's no reason to send something short to several channels & edit all of them to say the same thing, so this only has to be quick if they're different
    if message.id in _filled_in:
        filled_in = [other for other in messages if other.id in _filled_in]
        found = _find_spread(message, filled_in, burst_limit, needs_same=True) or _find_spread(message, [other for other in filled_in if _get_gap(message, other) <= (antiscam.get("duplicate_seconds") or 15) * 1000], burst_limit)

        if found:
            return {
                "reason": f"Sent short messages in {found.get("channels")} channels, then edited them to say something else.",
                "confidence": found.get("confidence"),
                "messages": found.get("messages")
            }

    duplicates = [other for other in messages if _get_gap(message, other) <= (antiscam.get("duplicate_seconds") or 15) * 1000 and _get_fingerprint(other) == fingerprint]
    channels = {other.channel.id for other in duplicates}

    duplicate_limit = antiscam.get("duplicate_channels") or 3

    # Anything that could easily be the same has to be in more channels
    if not _is_distinct(message, duplicates):
        duplicate_limit += 1

    if len(channels) >= duplicate_limit:
        return {
            "reason": f"Sent the same message in {len(channels)} channels within {max(_get_gap(message, other) for other in duplicates) / 1000:.1f} seconds.",
            "confidence": min(70 + 5 * (len(channels) - duplicate_limit), 95),
            "messages": {other.id: other.channel.id for other in duplicates if other.attachments}
        }

    return None

# Checks a message again after it was edited. The original is what it said to begin with
def check_edit(message: discord.Message, original: dict | None) -> dict | None:
    for other in [other for other in _recent if other.id == message.id]:
        _recent.remove(other)

    if original and message.id not in _filled_in and not original.get("extras").get("attachments") and not _has_text(original.get("content")):
        _filled_in.append(message.id)

    return check_message(message)

# Forgets what someone sent before they were released, or it could count towards quarantining them again
def forget_recent(guild_id: int, user_id: int):
    for message in _get_recent(guild_id, user_id):
        _recent.remove(message)

# Scans every image saved from a message without doing anything to whoever sent it, returning what was found
async def review_message(message_id: int) -> dict:
    # Leave everything as it was if nothing is going to scan it, or it would still be waiting the next time the bot starts
    if scanner.is_enabled():
        # Saved with the image, as it could be scanned after giving up below or restarting. Anything still being downloaded is scanned once it's done
        await run_query("UPDATE media_history SET is_review = TRUE, scan_status = IF(status IN ('pending', 'done') AND COALESCE(content_type, 'image/') LIKE 'image/%%', 'pending', scan_status) WHERE reference_id = %s AND context IN ('attachment', 'forward', 'embed')", (message_id,))
        _wake_event.set()

    # Give up after a minute, as there could be a lot of others waiting
    for _ in range(240):
        if not scanner.is_enabled() or not await fetch_rows("SELECT 1 FROM media_history WHERE reference_id = %s AND scan_status IN ('pending', 'reading', 'checking') LIMIT 1", (message_id,)):
            break
        await asyncio.sleep(0.25)

    rows = await fetch_rows("SELECT DISTINCT h.file_hash, s.phash, s.dhash FROM media_history h LEFT JOIN image_scans s ON s.file_hash = h.file_hash WHERE h.reference_id = %s AND h.scan_status IN ('checking', 'done')", (message_id,))

    known = [bool(find_scam_image(file_hash, phash, dhash)) for file_hash, phash, dhash in rows]

    return {
        "images": sum(is_known or row[1] is not None for is_known, row in zip(known, rows, strict=True)),
        "known": sum(known),
        "is_scam": any(known) or bool((await _judge_message(message_id)).get("scam"))
    }

# Quarantines a compromised account & deletes everything it sent recently. Webhooks & apps that aren't in the server only have their messages deleted
async def respond(guild: discord.Guild, user_id: int, username: str, scam: dict, can_quarantine: bool = True):
    reason = scam.get("reason")
    messages = scam.get("messages")
    added_by_id = scam.get("added_by_id") or guild.me.id

    if (guild.id, user_id) in _responding:
        _responding[(guild.id, user_id)].update(messages or {})
        return

    _responding[(guild.id, user_id)] = dict(messages or {})

    try:
        # Neither has to wait for the other, and both need to happen as soon as possible
        tasks = [quarantine_user(guild, user_id, username, added_by_id, f"Compromised account: {reason}")] if can_quarantine else []
        *results, removed = await asyncio.gather(*tasks, _clean_up(guild, user_id, scam.get("sent_at")))
        failed = results[0].get("failed") if results else []

        # The server owner can't be timed out, so only tell anyone the first time in case they carry on
        if results and results[0].get("is_new"):
            if not await _send_dm(guild, user_id, reason):
                failed.append("send them a DM")
            if not await _announce(guild, user_id, reason, scam.get("channel_id")):
                failed.append("tell everyone else")

        learnt = 0
        evidence_id = removed.get("evidence_id")

        # Anything else could have been sent by the account's owner, and learning a normal image would quarantine the next person to send it
        if evidence_id in _responding[(guild.id, user_id)] and scanner.is_enabled():
            try:
                learnt = await learn_images(guild.id, user_id, evidence_id)
            except Exception as e:
                Logger.warning(f"Failed to learn the images sent by a compromised account (ID: {user_id}). Check log.", str(e))

        # Check for anything else that arrived since the clean up finished
        messages = {message.id: message.channel.id for message in _get_recent(guild.id, user_id)}
        messages.update(_responding[(guild.id, user_id)])
        late = {message_id: channel_id for message_id, channel_id in messages.items() if message_id not in removed.get("tried")}

        # Delete it too & add it to the totals
        if late:
            deleted = await _delete_messages(guild, late)
            removed["count"] += len(deleted)
            removed["failed"] += len(late) - len(deleted)
            removed["channels"] = sorted({*removed.get("channels"), *deleted.values()})

        if can_quarantine:
            Logger.warning(f"\"{username}\" (ID: {user_id}) was quarantined in \"{guild.name}\" (ID: {guild.id}) as their account looks compromised, and {removed.get("count")} message(s) were deleted. {reason}")
            embed = Embeds.warning(f"<@{user_id}> was quarantined, as their account looks compromised.")
        else:
            Logger.warning(f"{removed.get("count")} message(s) from an app or webhook (ID: {user_id}) were deleted in \"{guild.name}\" (ID: {guild.id}) as they look like a scam. It couldn't be quarantined, as it isn't in the server. {reason}")
            embed = Embeds.warning(f"Messages from an app or webhook (ID: {user_id}) were deleted, as they look like a scam. It couldn't be quarantined, as it isn't in the server.")

        await save_event("moderation", "scam", guild.id, user_id, added_by_id, {"reason": reason, "message_id": evidence_id, "failed": failed, "messages": removed.get("count"), "channels": removed.get("channels"), "learnt": learnt, "confidence": scam.get("confidence"), "image": scam.get("image"), "phrases": scam.get("phrases"), "ai": scam.get("ai")})

        embed.add_field(name="Reason", value=reason, inline=False)

        if scam.get("added_by_id"):
            embed.add_field(name="Added by", value=f"<@{added_by_id}>", inline=False)
        if scam.get("image"):
            embed.add_field(name="Image", value=scam.get("image"), inline=False)
        if scam.get("phrases"):
            embed.add_field(name="Phrases", value=shorten("\n".join(scam.get("phrases")), 1024), inline=False)
        if scam.get("ai"):
            embed.add_field(name="AI", value=shorten(scam.get("ai"), 1024), inline=False)
        if scam.get("confidence"):
            embed.add_field(name="Confidence", value=f"{scam.get("confidence")}%", inline=False)

        embed.add_field(name="Deleted", value=f"{removed.get("count")} message(s) from {len(removed.get("channels"))} channel(s)", inline=False)

        if learnt:
            embed.add_field(name="Learnt", value=f"{learnt} new image(s), which will be recognised from now on", inline=False)

        if failed or removed.get("failed"):
            failed = [*failed, *([f"delete {removed.get("failed")} message(s)"] if removed.get("failed") else [])]
            embed.add_field(name="Couldn't", value="\n".join(failed), inline=False)

        embed.set_footer(text=f"Username: {username} | User ID: {user_id}")
        post_log("moderation", embed, guild.id, view=interactions.create_media_view("message", evidence_id) if evidence_id else None)
    finally:
        _responding.pop((guild.id, user_id))

# Quarantines someone by hand, telling them & everyone else if that's wanted. Anything they've sent is left alone
async def quarantine_by_hand(guild: discord.Guild, user_id: int, username: str, added_by_id: int, reason: str | None, send_dm: bool, tell_everyone: bool) -> dict:
    result = await quarantine_user(guild, user_id, username, added_by_id, reason or "No reason given.")
    failed = result.get("failed")
    is_locked_out = result.get("success")

    # They've already been told if everything is only being checked again
    if result.get("is_new"):
        if send_dm and not await _send_dm(guild, user_id, reason):
            failed.append("send them a DM")

        # It could say something private, so only they & moderators can see the reason
        if tell_everyone and not await _announce(guild, user_id, None, None):
            failed.append("tell everyone else")

    embed = Embeds.warning(f"<@{user_id}> was quarantined by <@{added_by_id}>.")

    if reason:
        embed.add_field(name="Reason", value=reason, inline=False)
    if failed:
        embed.add_field(name="Couldn't", value="\n".join(failed), inline=False)

    embed.set_footer(text=f"Username: {username} | User ID: {user_id}")
    post_log("moderation", embed, guild.id)

    return {
        "failed": failed,
        "is_new": result.get("is_new"),
        "is_locked_out": is_locked_out
    }

# Deletes what someone sent after they were quarantined by hand, returning how many messages were removed
async def delete_by_hand(guild: discord.Guild, user_id: int, deleted_by_id: int, messages: dict) -> int:
    removed = await _delete_messages(guild, messages)
    channels = sorted(set(removed.values()))

    # Saved the same way as anti-scam does, or wrapped would count them as being deleted by whoever sent them
    await save_event("moderation", "scam", guild.id, user_id, deleted_by_id, {"messages": len(removed), "channels": channels})

    embed = Embeds.warning(f"<@{deleted_by_id}> deleted {len(removed):,} message(s) from <@{user_id}> in {len(channels)} channel(s).")

    if len(removed) < len(messages):
        embed.add_field(name="Couldn't", value=f"delete {len(messages) - len(removed):,} message(s)", inline=False)

    embed.set_footer(text=f"User ID: {user_id}")
    post_log("moderation", embed, guild.id)

    return len(removed)

# ================
# INTERNAL HELPERS
# ================

# Keeps scanning until there is nothing left, then waits for something new or 15 seconds in case anything has to be tried again
async def _run_worker(bot: discord.Client):
    global _error_logged

    # It might have to be built first, which the rest of the bot shouldn't have to wait for
    if not await scanner.start():
        await _skip_images()
        return

    media.wake_when_saved(_wake_event)
    await bot.wait_until_ready()

    while True:
        _wake_event.clear()

        try:
            _start_checking_held()
            found = await _scan_next(bot)
            await _check_waiting(bot)
            _error_logged = False
        except Exception as e:
            found = False

            if not _error_logged:
                _error_logged = True
                Logger.warning("Failed to check for images to scan. It will be tried again. Check log.", str(e) or type(e).__name__, task=True)

        if not found:
            try:
                await asyncio.wait_for(_wake_event.wait(), timeout=15)
            except TimeoutError:
                pass

# Lets go of every image that was waiting, as nothing is going to scan them
async def _skip_images():
    try:
        rows = await fetch_rows("SELECT DISTINCT file_hash FROM media_history WHERE scan_status IN ('pending', 'reading', 'checking', 'held') AND file_hash IS NOT NULL")
        await run_query("UPDATE media_history SET scan_status = 'skipped' WHERE scan_status IN ('pending', 'reading', 'checking', 'held')")

        for row in rows:
            await media.release_file(row[0])
    except Exception as e:
        Logger.warning("Failed to skip images that were waiting to be scanned. Check log.", str(e))

# Checks anything held for Gemini in the background, every 5 minutes if something is down or every minute if it isn't
def _start_checking_held():
    global _is_checking_held

    seconds = 300 if gemini.is_down() or gemini.is_backblaze_down() else 60

    if _is_checking_held or not gemini.is_enabled() or (_held_checked_at and time.monotonic() - _held_checked_at < seconds):
        return

    _is_checking_held = True
    _start_response(_check_held())

# Goes back to everything that was held whilst Gemini was down, which is only one message if it still could be
async def _check_held():
    global _held_checked_at, _is_checking_held

    try:
        await _release_held()
        learnt = await learn_waiting()

        if learnt:
            Logger.info(f"Learnt {learnt} scam image(s) that were waiting for Gemini.", task=True)
    except Exception as e:
        # The worker has already said so if the database is down
        if not _error_logged:
            Logger.warning("Failed to check images that were held for Gemini. They will be tried again. Check log.", str(e) or type(e).__name__, task=True)
    finally:
        _held_checked_at = time.monotonic()
        _is_checking_held = False

# Lets images that were held go through everything again, as they could have become known scams in the meantime
async def _release_held():
    # Anything that has been deleted since can't trick anyone
    await run_query("UPDATE media_history h SET h.scan_status = 'done' WHERE h.scan_status = 'held' AND EXISTS (SELECT 1 FROM message_logs d WHERE d.message_id = h.reference_id AND d.action = 'delete')")

    # Picked at random, as one that never works would stop the rest from being tried
    rows = await fetch_rows("SELECT reference_id FROM media_history WHERE scan_status = 'held' GROUP BY reference_id ORDER BY RAND() LIMIT %s", (1 if gemini.is_down() else 50,))

    for row in rows:
        await run_query("UPDATE media_history SET scan_status = 'pending' WHERE reference_id = %s AND scan_status = 'held'", (row[0],))

    if rows:
        _wake_event.set()

# Scans the newest image that's waiting, returning whether there was one. Text is only read once everything has been compared to known scams, as that's a lot faster
async def _scan_next(bot: discord.Client) -> bool:
    rows = await fetch_rows("""
        SELECT h.event_uuid, h.status, h.scan_status, h.file_hash, h.guild_id, h.channel_id, h.reference_id, h.user_id, f.size, COALESCE(h.content_type, f.content_type), s.file_hash IS NOT NULL, s.phash, s.dhash, s.is_read, h.is_review, h.is_backlog,
            EXISTS (SELECT 1 FROM message_logs m WHERE m.message_id = h.reference_id AND m.is_bot = TRUE), h.is_offline OR h.timestamp < %s, s.error
        FROM media_history h
        LEFT JOIN media_files f ON f.file_hash = h.file_hash
        LEFT JOIN image_scans s ON s.file_hash = h.file_hash
        WHERE h.scan_status IN ('pending', 'reading') AND h.status != 'pending'
        ORDER BY h.scan_status = 'pending' DESC, h.timestamp DESC
        LIMIT 1
    """, (utc_now() - _get_clean_up_time(),))

    if not rows:
        return False

    try:
        return await _scan_image(bot, rows[0])
    except aiomysql.MySQLError:
        # There's nothing wrong with the image if the database is down
        raise
    except Exception as e:
        event_uuid, _, _, _, guild_id, channel_id, message_id, user_id, _, _, _, _, _, _, is_review, is_backlog = rows[0][:16]
        _failures[event_uuid] = _failures.get(event_uuid, 0) + 1

        if _failures.get(event_uuid) < 3:
            Logger.warning(f"Something went wrong with an image from a message (ID: {message_id}). It will be tried again. Check log.", str(e) or type(e).__name__, task=True)
            return False

        # Give up, as nothing else would ever be scanned
        _failures.pop(event_uuid)
        await run_query("UPDATE media_history SET scan_status = 'failed' WHERE event_uuid = %s", (event_uuid,))
        Logger.error(f"Gave up on an image from a message (ID: {message_id}), as something kept going wrong with it. Check log.", str(e) or type(e).__name__, task=True)

        # Whoever reported it isn't who sent it, and a backlog is only for learning from
        if not is_review and not is_backlog:
            _log_unchecked(guild_id, channel_id, message_id, user_id, "Something kept going wrong with it.")

        return True

# Scans one image, returning whether that worked
async def _scan_image(bot: discord.Client, row: tuple) -> bool:
    event_uuid, status, scan_status, file_hash, guild_id, channel_id, message_id, user_id, size, content_type, is_scanned, phash, dhash, is_read, is_review, is_backlog, is_bot, is_offline, scan_error = row
    is_image = status == "done" and (content_type or "").startswith("image/")

    # It has been removed since, such as if it was broken, so there's nothing left to open
    if is_image and size is None:
        is_image = False
        scan_error = "The file isn't saved any more."

    # The scanner won't open anything too large
    if is_image and not scanner.can_scan(size):
        is_image = False
        scan_error = "The file is too large."

    next_status = "done" if file_hash else "skipped"
    scam = None
    result = { "success": True }

    try:
        if scan_status == "reading":
            # There's no need to read the rest of a message once it has been dealt with, unless it's the only way of knowing what to learn
            if is_image and not is_read and scanner.can_read() and (message_id not in _handled or not gemini.is_enabled()):
                result = await _read_file(file_hash)

        # The exact same file doesn't have to be opened, and neither does anything that was scanned before
        elif is_image and not is_scanned and not find_scam_image(file_hash):
            result = await _scan_file(file_hash)
            phash = result.get("phash")
            dhash = result.get("dhash")
            scan_error = result.get("error")
    except Exception as e:
        result = {
            "success": False,
            "error": str(e) or type(e).__name__
        }

    if result.get("success"):
        _failures.pop(file_hash, None)
    else:
        _failures[file_hash] = _failures.get(file_hash, 0) + 1

        # Try again in a moment, only logging the first time
        if _failures.get(file_hash) < 3:
            if _failures.get(file_hash) == 1:
                Logger.warning(f"Failed to scan an image from a message (ID: {message_id}). It will be tried again. Check log.", result.get("error"), task=True)
            return False

        # Give up, as it would be kept in the cache forever. Gemini can still check it if only the text couldn't be read
        _failures.pop(file_hash)
        next_status = "done" if scan_status == "reading" else "failed"
        scan_error = "It couldn't be scanned after 3 tries."
        Logger.warning(f"Failed to scan an image from a message (ID: {message_id}) 3 times. Check log.", result.get("error"), task=True)

    if next_status == "done":
        # Checked again after reading the text, as someone else could've been quarantined for it in the meantime
        name = find_scam_image(file_hash, phash, dhash)

        if name:
            # Kept apart from the reason, as it can say who reported it
            scam = {
                "reason": "Sent a known scam image.",
                "image": name,
                "confidence": get_image_confidence(file_hash, phash, dhash)
            }
        elif scan_status == "reading":
            scam = await _check_text(message_id)
        elif phash is not None and scanner.can_read() and not is_forgotten(file_hash, phash, dhash):
            next_status = "reading"

    # Known scams don't need checking, and forgotten ones shouldn't be
    is_known = bool(find_scam_image(file_hash, phash, dhash)) or is_forgotten(file_hash, phash, dhash)

    # Gemini is asked about every image in a message together, so wait until the rest have been scanned too
    if next_status == "done" and is_image and phash is not None and not is_known and message_id not in _handled and gemini.is_enabled():
        next_status = "checking"
        scam = None

    await run_query("UPDATE media_history SET scan_status = %s WHERE event_uuid = %s", (next_status, event_uuid,))

    if file_hash and next_status not in ("reading", "checking"):
        await media.release_file(file_hash)

    if scam:
        await _act(bot, scam, guild_id, channel_id, message_id, user_id, is_review, is_backlog, is_bot, is_offline)
    elif scan_error and scan_status == "pending" and not is_review and not is_backlog and message_id not in _handled:
        _log_unchecked(guild_id, channel_id, message_id, user_id, scan_error)

    return True

# Asks Gemini about messages that have had all of their images scanned, a few at a time
async def _check_waiting(bot: discord.Client):
    if len(_checking) >= 4:
        return

    # Images that couldn't be downloaded the first time are left out, as it could be over an hour until they are
    rows = await fetch_rows("""
        SELECT h.reference_id, h.guild_id, h.channel_id, h.user_id, MAX(h.is_review), MAX(h.is_backlog),
            EXISTS (SELECT 1 FROM message_logs m WHERE m.message_id = h.reference_id AND m.is_bot = TRUE), MAX(h.is_offline OR h.timestamp < %s)
        FROM media_history h
        WHERE h.scan_status = 'checking' AND NOT EXISTS (
            SELECT 1 FROM media_history other
            WHERE other.reference_id = h.reference_id AND other.scan_status IN ('pending', 'reading') AND NOT (other.status = 'pending' AND other.attempts > 0)
        )
        GROUP BY h.reference_id, h.guild_id, h.channel_id, h.user_id
        ORDER BY MAX(h.timestamp) DESC
        LIMIT 10
    """, (utc_now() - _get_clean_up_time(),))

    for message_id, guild_id, channel_id, user_id, is_review, is_backlog, is_bot, is_offline in rows:
        if message_id not in _checking and len(_checking) < 4:
            _checking[message_id] = asyncio.create_task(_check_message(bot, guild_id, channel_id, message_id, user_id, is_review, is_backlog, is_bot, is_offline))

# Checks a message using Gemini & deals with whoever sent it if it's a scam
async def _check_message(bot: discord.Client, guild_id: int, channel_id: int, message_id: int, user_id: int, is_review: bool, is_backlog: bool, is_bot: bool, is_offline: bool):
    try:
        # More could be added by an edit in the meantime, so only finish the ones that are there now
        rows = await fetch_rows("SELECT event_uuid, file_hash FROM media_history WHERE reference_id = %s AND scan_status = 'checking'", (message_id,))
        result = await _judge_message(message_id) if message_id not in _handled else {}

        # Keep them until Gemini is back, unless their text was enough by itself
        is_held = result.get("is_down") and not result.get("scam") and not is_review

        for event_uuid, file_hash in rows:
            await run_query("UPDATE media_history SET scan_status = %s WHERE event_uuid = %s", ("held" if is_held else "done", event_uuid,))
            await media.release_file(file_hash)

        if result.get("scam"):
            await _act(bot, result.get("scam"), guild_id, channel_id, message_id, user_id, is_review, is_backlog, is_bot, is_offline)
        elif result.get("error") and not is_review and not is_backlog:
            _log_unchecked(guild_id, channel_id, message_id, user_id, result.get("error"))
    except Exception as e:
        # It's still in the database, so it will be tried again
        Logger.warning(f"Failed to check the images in a message (Message ID: {message_id}). Check log.", str(e) or type(e).__name__, task=True)
        await asyncio.sleep(15)
    finally:
        _checking.pop(message_id, None)
        _wake_event.set()

# Decides if the images in a message are a scam using Gemini, or only their text if it can't be asked. Includes an error if Gemini refused to look at them
async def _judge_message(message_id: int) -> dict:
    scam = await _check_text(message_id)

    # Fetch every image in the message that could be opened, starting with any that have suspicious text
    rows = await fetch_rows("""
        SELECT h.file_hash, s.phash, s.dhash
        FROM media_history h
        JOIN image_scans s ON s.file_hash = h.file_hash
        WHERE h.reference_id = %s AND h.status = 'done' AND h.scan_status IN ('checking', 'done') AND s.phash IS NOT NULL
        GROUP BY h.file_hash, s.phash, s.dhash
        ORDER BY MAX(s.text IS NOT NULL) DESC, MIN(h.timestamp)
    """, (message_id,))
    file_hashes = [row[0] for row in rows if not is_forgotten(*row)]
    result = await gemini.check_images(file_hashes, bool(scam))

    # They might have had to be downloaded again
    for row in rows:
        await media.release_file(row[0])

    # Gemini couldn't be used, so go by the text
    if not result or result.get("is_down"):
        return {
            "scam": scam,
            "is_down": bool(result)
        }

    if result.get("is_unchecked"):
        Logger.warning(f"Gemini didn't check all of the images in a message (Message ID: {message_id}). Check log.", result.get("error"), task=True)

        return {
            "scam": scam,
            "error": result.get("reason")
        }

    # Gemini has the final say
    if not result.get("is_scam"):
        if scam:
            Logger.info(f"Images with text from known scams were left alone, as Gemini doesn't think they're one (Message ID: {message_id}). {result.get("description")}", task=True)
        return { "scam": None }

    return {
        "scam": {
            "reason": "Sent images that look like a scam.",
            **(scam or {}),
            "confidence": max(result.get("confidence"), (scam or {}).get("confidence", 0)),
            "ai": result.get("description")
        }
    }

# Logs an image that couldn't be checked. Someone could do this on purpose, so it's left for a moderator to look at
def _log_unchecked(guild_id: int, channel_id: int, message_id: int, user_id: int, reason: str):
    embed = Embeds.warning(f"<@{user_id}> sent an image in <#{channel_id}> that couldn't be checked for scams.")
    embed.add_field(name="Reason", value=reason, inline=False)
    embed.set_footer(text=f"User ID: {user_id} | Message ID: {message_id}")
    post_log("moderation", embed, guild_id, view=interactions.create_media_view("message", message_id))

# Deals with whoever sent a scam image, depending on when & why it was scanned
async def _act(bot: discord.Client, scam: dict, guild_id: int, channel_id: int, message_id: int, user_id: int, is_review: bool, is_backlog: bool, is_bot: bool, is_offline: bool):
    guild = bot.get_guild(guild_id)

    # Nothing happens to whoever sent it if it was only being checked for someone else
    if guild and message_id not in _handled and not is_review:
        # The bot probably couldn't read the channel for a reason, so only learn from what was sent there
        if is_backlog:
            _handled.append(message_id)
            _start_response(_learn_backlog(message_id))
            return

        member = guild.get_member(user_id)
        username = member.name if member else await fetch_username(bot, user_id)

        # It could've already been dealt with if it was sent a while ago, so ask first
        if is_offline:
            _handled.append(message_id)
            _start_response(_ask_about_offline(guild, user_id, username, channel_id, message_id, scam))
            return

        # Carry on scanning in the meantime, as cleaning up takes a few seconds
        _start_response(respond(guild, user_id, username, {**scam, "messages": {message_id: channel_id}, "channel_id": channel_id}, bool(member) or not is_bot))

# Runs a response to a scam in the background, keeping hold of it until it's done
def _start_response(coroutine):
    response = asyncio.create_task(coroutine)
    _responses.add(response)
    response.add_done_callback(_finish_response)

# Lets go of a response once it's done, logging anything that went wrong as nothing else would
def _finish_response(response: asyncio.Task):
    _responses.discard(response)

    # Cancelled when the bot shuts down, which isn't an error
    if response.cancelled():
        return

    error = response.exception()

    if error:
        Logger.error("An unexpected error occurred whilst dealing with a scam, so it might not be finished. Check log.", str(error) or type(error).__name__)

# Asks what to do about a scam that couldn't be checked at the time, such as if the bot was offline
async def _ask_about_offline(guild: discord.Guild, user_id: int, username: str, channel_id: int, message_id: int, scam: dict):
    sent_at = discord.utils.snowflake_time(message_id)
    window = _get_clean_up_time()

    # Quarantining them deletes everything else they sent around the same time, so once is enough
    if any(other_id == (guild.id, user_id) and abs(sent_at - other_sent_at) <= window for other_id, other_sent_at in _asked):
        return

    _asked.append(((guild.id, user_id), sent_at))
    await save_event("moderation", "offline_scam", guild.id, user_id, guild.me.id, {**scam, "message_id": message_id, "channel_id": channel_id})

    embed = Embeds.warning(f"<@{user_id}> sent what looks like a scam in <#{channel_id}>, but it couldn't be checked at the time. Nothing has been done about it yet.")
    embed.add_field(name="Reason", value=scam.get("reason"), inline=False)

    if scam.get("image"):
        embed.add_field(name="Image", value=scam.get("image"), inline=False)
    if scam.get("phrases"):
        embed.add_field(name="Phrases", value=shorten("\n".join(scam.get("phrases")), 1024), inline=False)
    if scam.get("ai"):
        embed.add_field(name="AI", value=shorten(scam.get("ai"), 1024), inline=False)

    embed.add_field(name="Confidence", value=f"{scam.get("confidence")}%", inline=False)
    embed.add_field(name="Sent", value=discord.utils.format_dt(sent_at, "R"), inline=False)
    embed.set_footer(text=f"Username: {username} | User ID: {user_id} | Message ID: {message_id}")
    post_log("moderation", embed, guild.id, view=interactions.create_offline_view(user_id, channel_id, message_id))

# Learns the images in a scam from before the bot could read the channel, without doing anything to the message or whoever sent it
async def _learn_backlog(message_id: int):
    try:
        # There could be a lot of others to get through before the rest of its images
        while True:
            if not scanner.is_enabled() or not await fetch_rows("SELECT 1 FROM media_history WHERE reference_id = %s AND scan_status IN ('pending', 'reading', 'checking') LIMIT 1", (message_id,)):
                break
            await asyncio.sleep(5)

        learnt = await learn_images(0, 0, message_id, "found in an older message")
    except Exception as e:
        Logger.warning(f"Failed to learn the images in an older message (Message ID: {message_id}). Check log.", str(e) or type(e).__name__, task=True)
        return

    if learnt:
        Logger.info(f"Learnt {learnt} new scam image(s) from an older message (Message ID: {message_id}).", task=True)

# Scans a file & saves what it looks like. Both hashes are empty if it isn't an image that can be opened
async def _scan_file(file_hash: str) -> dict:
    result = await media.fetch_file(file_hash)

    if not result.get("success"):
        return result

    result = await scanner.scan(result.get("path"))

    if not result.get("success"):
        return result

    await run_query("INSERT INTO image_scans (file_hash, phash, dhash, error, scanned_at) VALUES (%s, %s, %s, %s, %s) ON DUPLICATE KEY UPDATE file_hash = file_hash", (file_hash, result.get("phash"), result.get("dhash"), result.get("error"), utc_now(),))

    return result

# Reads the text in a file, only saving it if there's something suspicious in it
async def _read_file(file_hash: str) -> dict:
    result = await media.fetch_file(file_hash)

    if not result.get("success"):
        return result

    result = await scanner.read_text(result.get("path"))

    if not result.get("success"):
        return result

    score, _ = score_text(result.get("text"))
    await run_query("UPDATE image_scans SET text = %s, is_read = TRUE WHERE file_hash = %s", (result.get("text") if score else None, file_hash,))

    return result

# Adds up the text from every image in a message, returning why it looks like a scam & how likely that is, or None if it doesn't
async def _check_text(message_id: int) -> dict | None:
    rows = await fetch_rows("SELECT DISTINCT s.file_hash, s.phash, s.dhash, s.text FROM media_history h JOIN image_scans s ON s.file_hash = h.file_hash WHERE h.reference_id = %s AND s.text IS NOT NULL", (message_id,))
    score, phrases = score_text("\n".join(text for file_hash, phash, dhash, text in rows if not is_forgotten(file_hash, phash, dhash)))

    limit = get_text_limit()

    if score < limit:
        return None

    # Kept apart from the reason, so whoever sent it can't find out what to change
    return {
        "reason": "Sent images with text from known scams.",
        "confidence": min(round(70 + 25 * (score - limit) / limit), 95),
        "phrases": phrases
    }

# Fetch how far back messages are deleted from
def _get_clean_up_time() -> datetime.timedelta:
    return datetime.timedelta(minutes=(config.get("antiscam") or {}).get("clean_up_minutes") or 10)

# Tells someone that they've been quarantined & what to do about it, returning whether it could be sent
async def _send_dm(guild: discord.Guild, user_id: int, reason: str | None) -> bool:
    member = guild.get_member(user_id)

    # They have to be in the server to be sent one
    if not member:
        return False

    # Bots can't be sent DMs by other bots
    if member.bot:
        return True

    embed = Embeds.warning(f"You were quarantined in **{discord.utils.escape_markdown(guild.name)}**, as your account looks compromised.")

    if reason:
        embed.add_field(name="Reason", value=reason, inline=False)

    embed.add_field(name="What to do", value="Change your password & scan your device for malware.", inline=False)

    try:
        await member.send(embed=embed)
        return True
    except Exception as e:
        Logger.warning(f"\"{member.name}\" (ID: {user_id}) could not be sent a DM about being quarantined. Check log.", str(e))
        return False

# Tells everyone else that someone was quarantined, using general if it wasn't because of one channel. Returns whether it could be sent
async def _announce(guild: discord.Guild, user_id: int, reason: str | None, channel_id: int | None) -> bool:
    channel_id = channel_id or (get_guild_config(guild.id).get("channels") or {}).get("general")

    # Nothing is posted if general isn't in the config
    if not channel_id:
        return True

    embed = Embeds.warning(f"<@{user_id}> was quarantined, as their account looks compromised.")

    if reason:
        embed.add_field(name="Reason", value=reason, inline=False)

    try:
        channel = guild.get_channel_or_thread(channel_id) or await guild.fetch_channel(channel_id)
        await channel.send(embed=embed)
        return True
    except Exception as e:
        Logger.warning(f"Failed to announce that someone was quarantined (ID: {user_id}) in channel (ID: {channel_id}). Check log.", str(e))
        return False

# Fetch everything someone has sent recently, oldest first
def _get_recent(guild_id: int, user_id: int) -> list:
    # Older ones are only removed once someone sends something else
    cutoff = discord.utils.utcnow() - _get_clean_up_time()

    return [message for message in _recent if message.guild.id == guild_id and message.author.id == user_id and _get_sent_at(message) >= cutoff]

# Forwards are compared separately, and Discord sends a message on someone's behalf when they start a thread or pin something
def _is_comparable(message: discord.Message) -> bool:
    return not message.message_snapshots and not message.is_system() and not _is_triggered(message) and not _is_comment(message)

# Check if a message was added when forwarding something, as Discord sends it separately to every channel it was forwarded to
def _is_comment(message: discord.Message) -> bool:
    # Only text can be added to a forward
    if message.attachments or message.message_snapshots:
        return False

    # Anything after the first message wasn't part of it
    earlier = [other for other in _recent if other.author.id == message.author.id and other.channel.id == message.channel.id and other.id < message.id]
    previous = max(earlier, key=lambda other: other.id, default=None)

    if not previous or not previous.message_snapshots:
        return False

    return (message.created_at - previous.created_at).total_seconds() <= 5

# Compares a forward to the others someone has just sent, or the comment on one to their other comments
def _check_forward(message: discord.Message) -> dict | None:
    antiscam = config.get("antiscam") or {}
    limit = antiscam.get("forward_channels") or 6
    seconds = antiscam.get("forward_seconds") or 5

    if message.is_system() or _is_triggered(message):
        return None

    is_forward = bool(message.message_snapshots)
    content = _get_forwarded(message)
    matching = []

    for other in _get_recent(message.guild.id, message.author.id):
        # Forwards & comments are never the same as each other
        if bool(other.message_snapshots) != is_forward or (not is_forward and not _is_comment(other)):
            continue

        if _get_gap(message, other) <= seconds * 1000 and _get_forwarded(other) == content:
            matching.append(other)

    channels = {other.channel.id for other in matching}

    if len(channels) < limit:
        return None

    action = "Forwarded the same message to" if is_forward else "Added the same comment to forwards in"

    return {
        "reason": f"{action} {len(channels)} channels within {max(_get_gap(message, other) for other in matching) / 1000:.1f} seconds.",
        "confidence": min(80 + 5 * (len(channels) - limit), 95),
        "messages": {other.id: other.channel.id for other in matching if _has_attachments(other)}
    }

# Fetch what makes a forward or a comment the same as another
def _get_forwarded(message: discord.Message) -> list:
    parts = [_get_fingerprint(part) for part in message.message_snapshots or [message]]

    # Some only have an embed or sticker in them, so go by which message it was
    if not any(text or attachments for text, attachments in parts):
        return [message.reference.message_id if message.reference else message.id]

    return parts

# Check if a bot only sent a message because of someone else, as several people could use the same command at once
def _is_triggered(message: discord.Message) -> bool:
    if not message.author.bot:
        return False

    # Commands & buttons say so on the message itself, along with replies
    if message.interaction_metadata or message.reference:
        return True

    # Anything else could be an answer to what someone has just said in the same channel
    return any(other.channel.id == message.channel.id and not other.author.bot and 0 <= (message.created_at - other.created_at).total_seconds() <= 10 for other in _recent)

# Removes links to GIFs, including ones from Discord's GIF picker. It has to be a file, as websites can end in ".gift"
def _remove_gifs(content: str) -> str:
    return re.sub(r"https?://(\w+\.)?(tenor|giphy|klipy)\.com/\S+|https?://[^\s/]+/\S+\.gifv?\b\S*", "", content)

# Check if a message has a GIF in it
def _has_gif(content: str) -> bool:
    return _remove_gifs(content) != content

# Check if everything attached to a message is a GIF
def _is_gif(message: discord.Message) -> bool:
    return bool(message.attachments) and all(attachment.filename.lower().endswith(".gif") for attachment in message.attachments)

# Check if a message has anything attached, including to what it's forwarding
def _has_attachments(message: discord.Message) -> bool:
    return any(part.attachments for part in [message, *message.message_snapshots])

# Check if a message has enough text in it to mean something
def _has_text(content: str) -> bool:
    # Leave out GIFs & normal emojis, as anyone could use the same one in several channels
    content = replace_emoji(_remove_gifs(content), "")

    # Do the same for custom emojis, timestamps & mentions of a person, channel or command
    content = re.sub(r"<(a?:\w+:|@!?|#|t:|/[^:>]+:)\d+(:\w)?>", "", content)
    content = " ".join(content.split())

    # Mentions of everyone, here & roles still count, as scams use them a lot
    return "@" in content or len(content) >= 10

# Fetch when a message last changed, as an edited one is treated as if it had only just been sent
def _get_sent_at(message: discord.Message) -> datetime.datetime:
    # Bots edit theirs all the time, so that doesn't count
    if message.author.bot:
        return message.created_at

    return message.edited_at or message.created_at

# Fetch how many milliseconds apart two messages were sent, as the bot can receive several at once after a delay
def _get_gap(message: discord.Message, other: discord.Message) -> int:
    return round(abs((_get_sent_at(message) - _get_sent_at(other)).total_seconds()) * 1000)

# Checks if messages were sent to enough channels to look like a scam, returning which ones or None if they weren't
def _find_spread(message: discord.Message, messages: list, limit: int, needs_same: bool = False) -> dict | None:
    fingerprint = _get_fingerprint(message)
    matching = [other for other in messages if _get_fingerprint(other) == fingerprint]
    confidence = 80

    # Someone's app can send whatever was waiting all at once after losing connection, so different messages have to be in more channels than the same one
    if not _is_distinct(message, matching) or len({other.channel.id for other in matching}) < limit:
        if needs_same:
            return None

        matching = messages
        limit += 1
        confidence = 70

    channels = {other.channel.id for other in matching}

    if len(channels) < limit:
        return None

    return {
        "matching": matching,
        "channels": len(channels),
        "confidence": min(confidence + 5 * (len(channels) - limit), 95),
        "messages": {other.id: other.channel.id for other in matching if other.attachments}
    }

# Fetch what makes a message the same as another. Images are compared by their dimensions, as scams save them again each time so the size & name change
def _get_fingerprint(message: discord.Message | discord.MessageSnapshot) -> tuple:
    attachments = [(attachment.width, attachment.height) if attachment.width else attachment.filename for attachment in message.attachments]

    return " ".join(message.content.lower().split()), attachments

# Check if it means anything for messages to be the same. Anyone could have a favourite GIF, and every screenshot from the same device has the same dimensions
def _is_distinct(message: discord.Message, messages: list) -> bool:
    if _has_text(message.content):
        return True

    return bool(message.attachments) and not _is_gif(message) and _is_same_file(messages)

# Check if messages all have the exact same files, rather than ones that only have the same dimensions
def _is_same_file(messages: list) -> bool:
    return len({tuple(attachment.size for attachment in message.attachments) for message in messages}) == 1

# Deletes everything an account has sent recently & around when the scam was sent, including anything that arrives whilst doing so
async def _clean_up(guild: discord.Guild, user_id: int, sent_at: datetime.datetime = None) -> dict:
    recent = _get_recent(guild.id, user_id)
    extra = _responding[(guild.id, user_id)]
    messages = {**{message.id: message.channel.id for message in recent}, **extra}
    evidence_id = next(iter(extra), None)
    removed = {}

    # Keep one message with attachments back, so they can be saved before Discord removes them. Only use one that didn't give the account away if nothing else did
    evidence = next((message for message in reversed(recent) if _has_attachments(message) and (message.id in extra or not extra)), None)

    if evidence:
        evidence_id = evidence.id

    try:
        # Anything from before the bot last restarted is only in the database
        window = _get_clean_up_time()
        messages.update(await fetch_recent_messages(guild.id, user_id, utc_now() - window))

        if sent_at:
            sent_at = sent_at.replace(tzinfo=None)
            messages.update(await fetch_recent_messages(guild.id, user_id, sent_at - window, sent_at + window))
    except Exception as e:
        Logger.warning(f"Failed to check the database for messages from a compromised account (ID: {user_id}). Only ones sent since the bot started will be deleted. Check log.", str(e))

    tried = set(messages)
    removed.update(await _delete_messages(guild, {message_id: channel_id for message_id, channel_id in messages.items() if not evidence or message_id != evidence.id}))

    if evidence:
        try:
            await media.wait_for_message(evidence, 5)
        except Exception as e:
            Logger.warning(f"Failed to check if the attachments from a compromised account (ID: {user_id}) were saved. Check log.", str(e))

        removed.update(await _delete_messages(guild, {evidence.id: evidence.channel.id}))

    # Keep going until nothing new has arrived for 2 seconds
    while True:
        await asyncio.sleep(2)
        messages = {**{message.id: message.channel.id for message in _get_recent(guild.id, user_id)}, **extra}
        messages = {message_id: channel_id for message_id, channel_id in messages.items() if message_id not in tried}

        if not messages:
            break

        tried.update(messages)
        removed.update(await _delete_messages(guild, messages))

    return {
        "count": len(removed),
        "tried": tried,
        "failed": len(tried) - len(removed),
        "channels": sorted(set(removed.values())),
        "evidence_id": evidence_id if media.is_enabled() else None
    }

# Deletes messages from every channel at the same time, returning the ones that were removed
async def _delete_messages(guild: discord.Guild, messages: dict) -> dict:
    channels = {}
    _handled.extend(messages)

    try:
        await media.cancel_messages(list(messages))
    except Exception as e:
        Logger.warning("Failed to cancel downloads for messages from a compromised account. Check log.", str(e))

    for message_id, channel_id in messages.items():
        channels.setdefault(channel_id, []).append(message_id)

    results = await asyncio.gather(*[_delete_from_channel(guild, channel_id, message_ids) for channel_id, message_ids in channels.items()])

    return {message_id: messages[message_id] for message_ids in results for message_id in message_ids}

# Deletes messages from one channel, returning the ones that were removed
async def _delete_from_channel(guild: discord.Guild, channel_id: int, message_ids: list) -> list:
    removed = []

    try:
        channel = guild.get_channel_or_thread(channel_id) or await guild.fetch_channel(channel_id)

        # Discord only allows 100 at a time, and anything over 14 days old has to be deleted by itself
        cutoff = discord.utils.time_snowflake(discord.utils.utcnow() - datetime.timedelta(days=13, hours=23))
        recent = [message_id for message_id in message_ids if message_id > cutoff]
        batches = [recent[start:start + 100] for start in range(0, len(recent), 100)]
        batches += [[message_id] for message_id in message_ids if message_id <= cutoff]

        for batch in batches:
            try:
                await channel.delete_messages([discord.Object(id=message_id) for message_id in batch], reason="Sent by a compromised account.")
            except discord.NotFound:
                # Something else already deleted it
                pass
            removed.extend(batch)
    except Exception as e:
        Logger.warning(f"Failed to delete messages from a compromised account in channel (ID: {channel_id}). Check log.", str(e))

    return removed
