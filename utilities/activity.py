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

# Handles keeping track of what people are doing
# - Statuses & which devices they're on
# - Games, music & custom statuses
# - Typing
# - Banners
# - Describing what changed for the log channels

import discord
import asyncio
import datetime
import hashlib
import json

from utilities.config import get_emoji
from utilities.database import fetch_rows, run_query
from utilities.logs import count_unsaved, fetch_state, save, save_event, save_state, utc_now
from utilities.output import Logger

# What was last saved for each person, as several changes at once would otherwise look like the same one
_current = {}

# Any other clients that each person is on, such as a console or VR, as discord.py only keeps desktop, mobile & web
_other_clients = {}

# Whether that matches the database, nothing is saved until it does
_is_synced = False

# Whether an activity that couldn't be read has already been logged, so it isn't repeated
_failure_logged = False

# Changes have to be saved in order, or something could be closed before it was opened
_lock = asyncio.Lock()

# Reads which clients people are on straight from what Discord sent, which is either one person's status or a server with everyone who's online
def read_clients(text: str):
    # Nearly everything else can be skipped without reading it properly
    if "\"PRESENCE_UPDATE\"" not in text and "\"GUILD_CREATE\"" not in text:
        return

    event = json.loads(text)
    data = event.get("d")

    if event.get("t") == "PRESENCE_UPDATE":
        presences = [data]
    elif event.get("t") == "GUILD_CREATE":
        presences = data.get("presences") or []
    else:
        return

    for presence in presences:
        user_id = int(presence.get("user").get("id"))
        _other_clients[user_id] = [name for name in presence.get("client_status") or {} if name not in ("desktop", "mobile", "web")]

# Fetch someone's status, along with what it is on each type of device
def get_status(member: discord.Member) -> dict:
    # Discord only says who's online after reconnecting, so this could be from before they went offline
    others = _other_clients.get(member.id, []) if str(member.raw_status) != "offline" else []

    return {
        "status": str(member.raw_status),
        "desktop": str(member.desktop_status),
        "mobile": str(member.mobile_status),
        "web": str(member.web_status),
        "others": ", ".join(sorted(others))
    }

# Fetch everything someone is doing, by what tells each one apart from the others
def get_activities(member: discord.Member) -> dict:
    global _failure_logged

    activities = {}

    for activity in member.activities:
        # Discord can send an empty custom status whilst someone is changing theirs
        if isinstance(activity, discord.CustomActivity) and not activity.emoji and not _get_custom_text(activity):
            continue

        # Skip any that can't be read, as one person's shouldn't stop everyone else's from being saved
        try:
            key, details = _read_activity(activity)
            activities[key] = details
        except Exception as e:
            if not _failure_logged:
                _failure_logged = True
                Logger.warning(f"Failed to read what \"{member.name}\" (ID: {member.id}) is doing, so it was skipped. Any others will be skipped without a warning. Check log.", str(e) or type(e).__name__)

    return activities

# Describes everything that changed about what someone is doing, for posting to the log channels
def describe_changes(old: dict, new: dict) -> list:
    status = new.get("status")
    lines = []

    if status != old.get("status"):
        devices = [device for device in ("desktop", "mobile", "web") if status.get(device) != "offline"]

        # Discord has its own names for these
        names = {"embedded": "console", "vr": "VR"}
        devices += [names.get(name, name) for name in status.get("others").split(", ") if name]

        if not devices and status.get("status") != "offline":
            devices = ["another device"]

        name = "do not disturb" if status.get("status") == "dnd" else status.get("status")
        line = f"Now **{name}**{f" on {" & ".join(devices)}" if devices else ""}"
        emoji = get_emoji(status.get("status"))
        lines.append(f"{emoji} {line}" if emoji else line)

    started = {key: activity for key, activity in new.get("activities").items() if key not in old.get("activities")}
    stopped = {key: activity for key, activity in old.get("activities").items() if key not in new.get("activities")}

    for activity in stopped.values():
        # Going from one song or custom status to another is already covered by the new one
        if activity.get("type") == "custom" or activity.get("name") == "Spotify":
            if any(other.get("type") == activity.get("type") for other in started.values()):
                continue

        if activity.get("type") == "custom":
            # Nobody can see it whilst they're offline, but they still have it
            if status.get("status") != "offline":
                lines.append("Removed their custom status")
        else:
            lines.append(f"Stopped {_describe_activity(activity)}")

    for key, activity in started.items():
        # They already had it before going offline
        if key == old.get("custom_status"):
            continue

        if activity.get("type") == "custom":
            emoji = activity.get("details").get("emoji")

            # The bot might not be able to use custom emojis, so only show their name
            if activity.get("details").get("emoji_id"):
                emoji = f":{emoji}:"

            text = discord.utils.escape_markdown(activity.get("name"))
            lines.append(f"Set their custom status to **{" ".join(part for part in (emoji, text) if part)}**")
        else:
            lines.append(f"Started {_describe_activity(activity)}")

    return lines

# ========
# TRACKING
# ========

# Stops saving changes until sync_sessions() is next used, as the bot could have missed some
def pause_tracking():
    global _is_synced

    _is_synced = False

# Updates sessions to match what everyone is actually doing, as it could have changed whilst the bot was offline
async def sync_sessions(members: list):
    global _is_synced

    async with _lock:
        # The database would be missing some if there are any waiting, so try again in a minute
        if count_unsaved():
            return

        try:
            statuses = await fetch_open_statuses()
            activities = await fetch_open_activities()
        except Exception as e:
            Logger.warning("Failed to fetch open activity sessions. They will be tried again in a minute. Check log.", str(e))
            return

        now = utc_now()
        _current.clear()

        for member in members:
            current = {
                "status": get_status(member),
                "activities": get_activities(member)
            }

            current["custom_status"] = _find_custom_status({}, current)
            _current[member.id] = current

        # Anything from here on comes from Discord as it changes
        _is_synced = True

        # Everything that needs a new session, which is all of it until it's found in the database
        new_statuses = {}
        new_activities = {}

        for user_id, current in _current.items():
            new_statuses[user_id] = current.get("status")

            for key, details in current.get("activities").items():
                new_activities[(user_id, key)] = details

        # Carry on with anything that's still the same if the bot was gone for less than 5 minutes
        for session in statuses:
            user_id = session.get("user_id")

            if new_statuses.get(user_id) == session.get("status") and now - session.get("last_seen_at") < datetime.timedelta(minutes=5):
                new_statuses.pop(user_id)
            else:
                await close_status(user_id, session.get("last_seen_at"))

        for session in activities:
            user_id, key = session.get("user_id"), session.get("key")

            if (user_id, key) in new_activities and now - session.get("last_seen_at") < datetime.timedelta(minutes=5):
                new_activities.pop((user_id, key))
            else:
                await close_activity(user_id, key, session.get("last_seen_at"))

        # Open whatever is left
        for user_id, status in new_statuses.items():
            await open_status(user_id, status, now)

        for (user_id, key), details in new_activities.items():
            await open_activity(user_id, key, details, now)

# Saves whatever is different about what someone is doing, returning a description of each change
async def save_changes(member: discord.Member) -> list:
    # Anything that changes before the sessions are matched is picked up by that instead
    if not _is_synced:
        return []

    # Fetch these before waiting for anything, as they change if something else happens in the meantime
    now = utc_now()
    new = {
        "status": get_status(member),
        "activities": get_activities(member)
    }

    async with _lock:
        is_new = member.id not in _current
        old = _current.get(member.id) or {"status": None, "activities": {}}
        new["custom_status"] = _find_custom_status(old, new)
        _current[member.id] = new

        if new.get("status") != old.get("status"):
            await close_status(member.id, now)
            await open_status(member.id, new.get("status"), now)

        for key in old.get("activities"):
            if key not in new.get("activities"):
                await close_activity(member.id, key, now)

        for key, details in new.get("activities").items():
            if key not in old.get("activities"):
                await open_activity(member.id, key, details, now)

    # Nothing has changed if they only just joined
    return [] if is_new else describe_changes(old, new)

# Closes everything for someone who left, as the bot can't see what they're doing any more
async def stop_tracking(user_id: int):
    now = utc_now()

    async with _lock:
        current = _current.pop(user_id, None)

        if not current:
            return

        await close_status(user_id, now)

        for key in current.get("activities"):
            await close_activity(user_id, key, now)

# Marks everything as still going, so it can be closed at the right time if the bot crashes
async def refresh_sessions(members: list):
    # The database might have been down when the bot connected
    if not _is_synced:
        await sync_sessions(members)
        return

    # The database would be missing some if there are any waiting
    if count_unsaved():
        return

    async with _lock:
        now = utc_now()
        await run_query("UPDATE status_sessions SET last_seen_at = %s WHERE ended_at IS NULL AND started_at <= %s", (now, now,))
        await run_query("UPDATE activity_sessions SET last_seen_at = %s WHERE ended_at IS NULL AND started_at <= %s", (now, now,))

# Saves someone's banner & profile colour if they've changed since they were last checked, returning which one did or None
async def save_banner(user: discord.User) -> str | None:
    state = f"banner_{user.id}"
    new = {
        "banner": user.banner.key if user.banner else None,
        "colour": str(user.accent_colour) if user.accent_colour else None
    }

    saved = await fetch_state(state)
    old = json.loads(saved) if saved else None

    if old == new:
        return None

    await save_state(state, json.dumps(new))

    # There is nothing to compare it to the first time
    if not old:
        return None

    await save_event("profiles", "banner", user_id=user.id, details={"before": old, "after": new})

    return "banner" if old.get("banner") != new.get("banner") else "profile colour"

# Fetch what's on someone's profile, which is either what's specific to a server or everything else. Images are named by their key
def get_profile(user: discord.User | discord.Member, is_server: bool) -> dict:
    if is_server:
        return {
            "nickname": user.nick,
            "server_avatar": user.guild_avatar.key if user.guild_avatar else None,
            "server_banner": user.guild_banner.key if user.guild_banner else None
        }

    return {
        "username": user.name,
        "display_name": user.global_name,
        "avatar": user.avatar.key if user.avatar else None,
        "avatar_decoration": user.avatar_decoration_sku_id,
        "server_tag": user.primary_guild.tag,
        "badges": [name for name, enabled in user.public_flags if enabled]
    }

# Fetch what one person's profile was last seen as & when that was, or nothing if it isn't saved yet
async def fetch_profile(user_id: int, guild_id: int) -> tuple:
    rows = await fetch_rows("SELECT details, saved_at FROM profiles WHERE user_id = %s AND guild_id = %s", (user_id, guild_id,))

    return (json.loads(rows[0][0]), rows[0][1]) if rows else (None, None)

# Fetch what everyone's profile was last seen as, along with when that was
async def fetch_profiles() -> dict:
    rows = await fetch_rows("SELECT user_id, guild_id, details, saved_at FROM profiles")

    return {(user_id, guild_id): (json.loads(details), saved_at) for user_id, guild_id, details, saved_at in rows}

# ======
# SAVING
# ======

# Saves what someone's profile is now, for working out what changed whilst the bot was offline
async def save_profile(user_id: int, guild_id: int, profile: dict):
    await save("""
        INSERT INTO profiles (user_id, guild_id, details, saved_at)
        VALUES (%s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE details = VALUES(details), saved_at = VALUES(saved_at)
    """, (user_id, guild_id, json.dumps(profile, ensure_ascii=False), utc_now(),))

# Opens a status session when someone's status changes
async def open_status(user_id: int, status: dict, timestamp: datetime.datetime):
    await save("""
        INSERT INTO status_sessions (user_id, status, desktop, mobile, web, others, started_at, last_seen_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE session_id = session_id
    """, (user_id, status.get("status"), status.get("desktop"), status.get("mobile"), status.get("web"), status.get("others"), timestamp, timestamp,))

# Closes someone's status session
async def close_status(user_id: int, timestamp: datetime.datetime):
    await save("""
        UPDATE status_sessions SET ended_at = %s, last_seen_at = %s
        WHERE user_id = %s AND ended_at IS NULL AND started_at <= %s
    """, (timestamp, timestamp, user_id, timestamp,))

# Opens an activity session when someone starts doing something
async def open_activity(user_id: int, key: str, activity: dict, timestamp: datetime.datetime):
    details = json.dumps(activity.get("details"), ensure_ascii=False, default=str)

    await save("""
        INSERT INTO activity_sessions (user_id, activity_key, type, name, details, started_at, last_seen_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE session_id = session_id
    """, (user_id, key, activity.get("type"), activity.get("name"), details, timestamp, timestamp,))

# Closes an activity session when someone stops doing something
async def close_activity(user_id: int, key: str, timestamp: datetime.datetime):
    await save("""
        UPDATE activity_sessions SET ended_at = %s, last_seen_at = %s
        WHERE user_id = %s AND activity_key = %s AND ended_at IS NULL AND started_at <= %s
    """, (timestamp, timestamp, user_id, key, timestamp,))

# Saves someone starting to type, which Discord sends again every few seconds until they stop
async def save_typing(user_id: int, guild_id: int | None, channel_id: int, timestamp: datetime.datetime):
    await save("""
        INSERT INTO typing_logs (user_id, guild_id, channel_id, timestamp)
        VALUES (%s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE event_id = event_id
    """, (user_id, guild_id, channel_id, timestamp.astimezone(datetime.UTC).replace(tzinfo=None),))

# =======
# LOOKUPS
# =======

# Fetch every status session that hasn't been closed
async def fetch_open_statuses() -> list:
    rows = await fetch_rows("SELECT user_id, status, desktop, mobile, web, others, last_seen_at FROM status_sessions WHERE ended_at IS NULL")

    sessions = []

    for user_id, status, desktop, mobile, web, others, last_seen_at in rows:
        sessions.append({
            "user_id": user_id,
            "status": {
                "status": status,
                "desktop": desktop,
                "mobile": mobile,
                "web": web,
                "others": others
            },
            "last_seen_at": last_seen_at
        })

    return sessions

# Fetch every activity session that hasn't been closed
async def fetch_open_activities() -> list:
    rows = await fetch_rows("SELECT user_id, activity_key, last_seen_at FROM activity_sessions WHERE ended_at IS NULL")

    sessions = []

    for user_id, key, last_seen_at in rows:
        sessions.append({
            "user_id": user_id,
            "key": key,
            "last_seen_at": last_seen_at
        })

    return sessions

# ================
# INTERNAL HELPERS
# ================

# Works out which custom status someone has, which is the last one they had if they're offline as nobody can see it
def _find_custom_status(old: dict, new: dict) -> str | None:
    for key, activity in new.get("activities").items():
        if activity.get("type") == "custom":
            return key

    was_visible = any(activity.get("type") == "custom" for activity in (old.get("activities") or {}).values())

    # They must have removed it, as it was there a moment ago
    if was_visible and new.get("status").get("status") != "offline":
        return None

    return old.get("custom_status")

# Fetch the text in a custom status. Discord leaves it out if there's only an emoji, and discord.py replaces that with "Custom Status"
def _get_custom_text(activity: discord.CustomActivity) -> str:
    return "" if activity.name == "Custom Status" else activity.name or ""

# Reads one thing someone is doing, returning what tells it apart from the others along with its details
def _read_activity(activity: discord.BaseActivity | discord.Spotify) -> tuple:
    # Each song is its own session
    if isinstance(activity, discord.Spotify):
        # Discord doesn't always say when it started or ends
        try:
            duration = activity.duration.total_seconds()
        except KeyError:
            duration = None

        # It doesn't always say who it's by either
        try:
            artists = activity.artists
        except AttributeError:
            artists = []

        kind = "listening"
        name = "Spotify"
        source = f"spotify:{activity.track_id}"
        details = {
            "track_id": activity.track_id,
            "title": activity.title,
            "artists": artists,
            "album": activity.album,
            "cover_url": activity.album_cover_url,
            "duration": duration
        }

    # Custom statuses can be only an emoji or only text
    elif isinstance(activity, discord.CustomActivity):
        kind = "custom"
        name = _get_custom_text(activity)
        source = f"custom:{name}:{activity.emoji}"
        details = {
            "emoji": activity.emoji.name if activity.emoji else None,
            "emoji_id": activity.emoji.id if activity.emoji else None
        }

    # Games & everything else, leaving out details when telling them apart as those can change every few seconds
    else:
        kind = activity.type.name
        name = activity.name or "Unknown"
        source = f"{kind}:{name}"
        details = {
            "details": getattr(activity, "details", None),
            "state": getattr(activity, "state", None),
            "platform": getattr(activity, "platform", None),
            "url": getattr(activity, "url", None),
            "game": getattr(activity, "game", None),
            "application_id": getattr(activity, "application_id", None)
        }

    key = hashlib.sha256(source.encode()).hexdigest()

    return key, {
        "type": kind,
        "name": name[:255],
        "details": details
    }

# Describes a single activity
def _describe_activity(activity: dict) -> str:
    name = discord.utils.escape_markdown(activity.get("name"))
    details = activity.get("details")
    kind = activity.get("type")

    if name == "Spotify" and details.get("title"):
        artists = discord.utils.escape_markdown(", ".join(details.get("artists")))
        return f"listening to **{discord.utils.escape_markdown(details.get("title"))}**{f" by {artists}" if artists else ""}"
    elif kind == "listening":
        return f"listening to **{name}**"
    elif kind == "competing":
        return f"competing in **{name}**"
    elif kind in ("playing", "streaming", "watching"):
        return f"{kind} **{name}**"

    return f"using **{name}**"
