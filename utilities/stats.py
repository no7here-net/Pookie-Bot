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

# Handles working out stats from everything that has been logged
# - Messages, words & emojis
# - Reactions
# - Voice time
# - Commands, files & profile changes

import asyncio
import bisect
import datetime
import math
import re
import time
import discord

from collections import Counter, defaultdict
from emoji import emoji_list
from zoneinfo import ZoneInfo

import utilities.database as db

from utilities.config import config, get_guild_config
from utilities.logs import fetch_visible_channels

# Stats that were worked out recently by server & year, as doing it again for every page would take too long
_cache = {}
# Prevents several people asking at once from doing the same work
_cache_lock = asyncio.Lock()

# Words too common to be interesting
_common_words = set("""
    a about actually after again all also always am an and any anything are aren't around as at away back be because been before being but by
    came can can't cause come could couldn't cos did didn't do does doesn't doing don't dont done down even ever every for from get gets getting
    go goes going gonna good got gotta had has hasn't have haven't having he he'd he'll he's her here him his how i i'd i'll i'm i've if im in into
    is isn't it it'll it's its just know let like literally look lot made make maybe me mean more most much my need never no not now of off oh ok okay
    on one only or other our out over probably put quite rather really right said same say see she she's should so some someone something still such
    take than that that's thats the their them then there there's these they they'd they'll they're they've thing things think this those though to
    too tried try two up us use very want wanna was wasn't way we we'd we'll we're we've well went were weren't what what's when where which who
    why will with won't would wouldn't yeah yep yes yet you you'd you'll you're you've your
""".split())

# Fetch the time zone used for years, days & hours
def get_timezone() -> ZoneInfo:
    return ZoneInfo((config.get("wrapped") or {}).get("timezone") or "Europe/London")

# Fetch the first year that counts, as logging started partway through the one before
def get_first_year() -> int:
    return (config.get("wrapped") or {}).get("first_year") or 2027

# Fetch the current year
def get_current_year() -> int:
    return datetime.datetime.now(get_timezone()).year

# Fetch when a year starts
def get_year_start(year: int) -> datetime.datetime:
    return datetime.datetime(year, 1, 1, tzinfo=get_timezone())

# Fetch every channel & thread that everyone verified can see
def get_visible_channels(guild: discord.Guild) -> set:
    role_id = (get_guild_config(guild.id).get("roles") or {}).get("verified") or 0
    role = guild.get_role(role_id) or guild.default_role
    visible = set()

    for channel in [*guild.channels, *guild.threads]:
        if channel.permissions_for(role).view_channel and channel.type != discord.ChannelType.private_thread:
            visible.add(channel.id)

    return visible

# Forget everything that was worked out recently
async def clear_cache():
    # Wait for anything that's still being worked out, or it would be saved again straight after
    async with _cache_lock:
        _cache.clear()

# Works out stats for the whole server & everyone in it
async def fetch_stats(guild: discord.Guild, year: int) -> dict:
    cache_minutes = (config.get("wrapped") or {}).get("cache_minutes") or 10

    # Prevent several people asking at once from doing the same work
    async with _cache_lock:
        cached = _cache.get((guild.id, year))

        if cached and time.monotonic() - cached.get("worked_out_at") < cache_minutes * 60:
            return cached

        # The log tables store UTC without a time zone attached
        start = get_year_start(year).astimezone(datetime.UTC).replace(tzinfo=None)
        end = get_year_start(year + 1).astimezone(datetime.UTC).replace(tzinfo=None)

        # Anyone can look at wrapped, so only use channels that everyone verified can see
        visible = get_visible_channels(guild)
        hidden = {channel.id for channel in [*guild.channels, *guild.threads]} - visible

        # Channels that were hidden later on still count, but only for what everyone could see
        archived = _get_archived_channels(guild, hidden, await fetch_visible_channels())
        hidden -= set(archived)

        bots = {member.id for member in guild.members if member.bot}
        afk_channel_id = guild.afk_channel.id if guild.afk_channel else None

        # The server is counted in the same way as a person, so both have the same stats
        server = _create_stats()
        users = defaultdict(_create_stats)

        async with db.conn_pool.acquire() as conn:
            async with conn.cursor() as cur:
                # Bots that have left aren't in the server any more, so check for any that were seen before
                await cur.execute("""
                    SELECT user_id FROM message_logs WHERE guild_id = %s AND is_bot = TRUE
                    UNION
                    SELECT user_id FROM event_logs WHERE guild_id = %s AND category = 'members' AND action = 'join' AND JSON_VALUE(details, '$.is_bot') = 1
                """, (guild.id, guild.id,))
                bots.update(row[0] for row in await cur.fetchall())

                last_id = 0

                # Read messages a few thousand at a time, as a whole year could fill the memory. Uses what each one says now, in case something was edited out
                while True:
                    await cur.execute(f"""
                        SELECT m.event_id, m.message_id, m.channel_id, m.user_id,
                            COALESCE((SELECT edited.content FROM message_logs edited WHERE edited.message_id = m.message_id AND edited.action = 'edit' ORDER BY edited.timestamp DESC LIMIT 1), m.content),
                            m.timestamp, m.is_forward, reply.user_id,
                            EXISTS (SELECT 1 FROM message_logs deleted WHERE deleted.message_id = m.message_id AND deleted.action = 'delete')
                        FROM message_logs m
                        LEFT JOIN message_logs reply ON reply.message_id = m.reply_to_id AND reply.action = 'create' AND reply.is_bot = FALSE
                        WHERE m.guild_id = %s AND m.timestamp >= %s AND m.timestamp < %s AND m.event_id > %s
                        AND m.action = 'create' AND m.is_bot = FALSE AND m.message_type IN (0, 19)
                        AND {_filter_archived(archived, "m.channel_id", "m.timestamp")} AND {_filter_scams("m.message_id", "m.user_id")}
                        ORDER BY m.event_id
                        LIMIT 5000
                    """, (guild.id, start, end, last_id,))
                    rows = await cur.fetchall()

                    # Run in a thread, otherwise the bot would freeze whilst it's counting
                    await asyncio.to_thread(_count_messages, rows, server, users, visible, hidden, archived)

                    if len(rows) < 5000:
                        break
                    last_id = rows[-1][0]

                # Fetch reactions that weren't removed again or cleared, along with who wrote the message. Emojis can be renamed, so custom ones go by their ID
                await cur.execute(f"""
                    SELECT r.message_id, r.channel_id, r.user_id, MAX(r.emoji), r.emoji_id, m.user_id,
                        EXISTS (SELECT 1 FROM message_logs deleted WHERE deleted.message_id = r.message_id AND deleted.action = 'delete')
                    FROM reaction_logs r
                    LEFT JOIN message_logs m ON m.message_id = r.message_id AND m.action = 'create' AND m.is_bot = FALSE
                    WHERE r.guild_id = %s AND r.timestamp >= %s AND r.timestamp < %s AND r.action IN ('add', 'remove')
                    AND {_filter_archived(archived, "r.channel_id", "r.timestamp")}
                    AND NOT EXISTS (
                        SELECT 1 FROM reaction_logs cleared
                        WHERE cleared.message_id = r.message_id AND cleared.timestamp >= r.timestamp
                        AND (cleared.action = 'clear' OR (cleared.action = 'clear_emoji' AND COALESCE(cleared.emoji_id, cleared.emoji) = COALESCE(r.emoji_id, r.emoji)))
                    )
                    GROUP BY r.message_id, r.channel_id, r.user_id, r.emoji_id, COALESCE(r.emoji_id, r.emoji), r.is_super, m.user_id
                    HAVING MAX(IF(r.action = 'add', r.timestamp, NULL)) > COALESCE(MAX(IF(r.action = 'remove', r.timestamp, NULL)), TIMESTAMP'1970-01-01 00:00:00')
                """, (guild.id, start, end,))
                await asyncio.to_thread(_count_reactions, await cur.fetchall(), server, users, visible, hidden, archived, bots)

                # Fetch voice sessions, counting up to now for anyone who is still in there
                await cur.execute("""
                    SELECT user_id, channel_id, started_at, COALESCE(ended_at, IF(last_seen_at > UTC_TIMESTAMP(3) - INTERVAL 2 MINUTE, GREATEST(last_seen_at, UTC_TIMESTAMP(3)), last_seen_at)) AS finished_at
                    FROM vc_sessions
                    WHERE guild_id = %s AND started_at < %s
                    HAVING finished_at > %s
                    ORDER BY started_at
                """, (guild.id, end, start,))
                # Voice channels aren't private, so ones that were deleted or hidden afterwards still count
                sessions = [
                    (user_id, channel_id, max(started_at, start), min(finished_at, end))
                    for user_id, channel_id, started_at, finished_at in await cur.fetchall()
                    if user_id not in bots and channel_id != afk_channel_id
                ]
                await asyncio.to_thread(_count_voice, sessions, server, users, visible)

                # Fetch how many times people muted, streamed & so on, besides in the AFK channel
                await cur.execute("""
                    SELECT user_id, action, COUNT(*)
                    FROM vc_logs
                    WHERE guild_id = %s AND timestamp >= %s AND timestamp < %s AND channel_id != %s
                    GROUP BY user_id, action
                """, (guild.id, start, end, afk_channel_id or 0,))

                for user_id, action, count in await cur.fetchall():
                    if user_id not in bots:
                        users[user_id]["voice_actions"][action] += count

                # Fetch how many times people edited their messages
                await cur.execute(f"""
                    SELECT user_id, channel_id, COUNT(*)
                    FROM message_logs
                    WHERE guild_id = %s AND timestamp >= %s AND timestamp < %s AND action = 'edit' AND is_bot = FALSE
                    AND {_filter_archived(archived, "channel_id", "timestamp")} AND {_filter_scams("message_logs.message_id", "message_logs.user_id")}
                    GROUP BY user_id, channel_id
                """, (guild.id, start, end,))

                for user_id, channel_id, count in await cur.fetchall():
                    if channel_id not in hidden:
                        users[user_id]["edited"] += count

                # Fetch how many messages moderators deleted from each person, besides the bot as those are already left out below
                await cur.execute(f"""
                    SELECT user_id, CAST(JSON_VALUE(details, '$.channel_id') AS UNSIGNED), CAST(JSON_VALUE(details, '$.count') AS UNSIGNED), timestamp
                    FROM event_logs
                    WHERE guild_id = %s AND timestamp >= %s AND timestamp < %s AND category = 'moderation' AND action = 'message_delete' AND COALESCE(actor_id, 0) != %s
                    AND {_filter_archived(archived, "CAST(JSON_VALUE(details, '$.channel_id') AS UNSIGNED)", "timestamp")}
                    ORDER BY timestamp
                """, (guild.id, start, end, guild.me.id,))
                actions = await cur.fetchall()

                # Messages from before logging started aren't counted below, as nobody knows who sent them
                # Any that a moderator deleted have to be left out here too, besides bulk deletions as those aren't in the count
                await cur.execute(f"""
                    SELECT d.channel_id, d.timestamp
                    FROM message_logs d
                    WHERE d.guild_id = %s AND d.timestamp >= %s AND d.timestamp < %s AND d.action = 'delete' AND d.user_id = 0 AND JSON_VALUE(d.extras, '$.is_missed') IS NULL
                    AND {_filter_archived(archived, "d.channel_id", "d.timestamp")}
                    AND NOT EXISTS (
                        SELECT 1 FROM event_logs e
                        WHERE e.guild_id = d.guild_id AND e.category = 'moderation' AND e.action = 'message_bulk_delete' AND e.user_id = d.channel_id
                        AND e.timestamp BETWEEN d.timestamp - INTERVAL 10 SECOND AND d.timestamp + INTERVAL 10 SECOND
                    )
                """, (guild.id, start, end,))
                unknown = await cur.fetchall()
                known = []

                # Anything that's known to be from that person is already covered, so it can't have been one of those
                if unknown and actions:
                    user_ids = list({action[0] for action in actions})
                    await cur.execute(f"""
                        SELECT d.user_id, d.channel_id, d.timestamp
                        FROM message_logs d
                        WHERE d.guild_id = %s AND d.timestamp >= %s AND d.timestamp < %s AND d.action = 'delete' AND d.user_id IN ({", ".join(["%s"] * len(user_ids))}) AND JSON_VALUE(d.extras, '$.is_missed') IS NULL
                        AND NOT EXISTS (
                            SELECT 1 FROM event_logs e
                            WHERE e.guild_id = d.guild_id AND e.category = 'moderation' AND e.action = 'message_bulk_delete' AND e.user_id = d.channel_id
                            AND e.timestamp BETWEEN d.timestamp - INTERVAL 10 SECOND AND d.timestamp + INTERVAL 10 SECOND
                        )
                    """, (guild.id, start, end, *user_ids,))
                    known = await cur.fetchall()

                moderated = await asyncio.to_thread(_count_moderated, actions, known, unknown)

                # Fetch every message that was deleted, besides bulk deletions, ones removed by a ban or anti-scam & any from whilst the bot was offline
                await cur.execute(f"""
                    SELECT d.user_id, d.channel_id, COUNT(*)
                    FROM message_logs d
                    WHERE d.guild_id = %s AND d.timestamp >= %s AND d.timestamp < %s AND d.action = 'delete' AND d.is_bot = FALSE AND d.user_id != 0 AND JSON_VALUE(d.extras, '$.is_missed') IS NULL
                    AND {_filter_archived(archived, "d.channel_id", "d.timestamp")}
                    AND NOT EXISTS (
                        SELECT 1 FROM event_logs e
                        WHERE e.guild_id = d.guild_id AND e.category = 'moderation' AND e.action = 'message_bulk_delete' AND e.user_id = d.channel_id
                        AND e.timestamp BETWEEN d.timestamp - INTERVAL 10 SECOND AND d.timestamp + INTERVAL 10 SECOND
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM event_logs e
                        WHERE e.guild_id = d.guild_id AND e.category = 'moderation' AND e.action = 'ban' AND e.user_id = d.user_id
                        AND e.timestamp BETWEEN d.timestamp - INTERVAL 10 SECOND AND d.timestamp + INTERVAL 10 SECOND
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM event_logs e
                        WHERE e.guild_id = d.guild_id AND e.category = 'moderation' AND e.action = 'scam' AND e.user_id = d.user_id
                        AND e.timestamp BETWEEN d.timestamp - INTERVAL 10 SECOND AND d.timestamp + INTERVAL 5 MINUTE
                    )
                    GROUP BY d.user_id, d.channel_id
                """, (guild.id, start, end,))

                for user_id, channel_id, count in await cur.fetchall():
                    # Discord doesn't say when someone deletes their own message, so it's whatever is left over
                    if channel_id not in hidden:
                        users[user_id]["deleted"] += max(count - moderated.get((user_id, channel_id), 0), 0)

                # Fetch commands, besides the ones for admins
                await cur.execute(f"""
                    SELECT user_id, channel_id, command, COUNT(*)
                    FROM command_logs
                    WHERE guild_id = %s AND timestamp >= %s AND timestamp < %s AND type = 'application_command' AND status = 'completed'
                    AND command NOT REGEXP '^(logs |scam |echo$|quarantine$|blacklist$)'
                    AND {_filter_archived(archived, "channel_id", "timestamp")}
                    GROUP BY user_id, channel_id, command
                """, (guild.id, start, end,))

                for user_id, channel_id, command, count in await cur.fetchall():
                    if channel_id not in hidden:
                        server["commands"][command] += count
                        users[user_id]["commands"][command] += count

                # Fetch how many files people sent. The message ID is used for when, as the timestamp is when it was queued. IDs start with how many milliseconds it's been since 2015
                sent_at = "'2015-01-01' + INTERVAL (reference_id >> 22) * 1000 MICROSECOND"

                await cur.execute(f"""
                    SELECT user_id, channel_id, COUNT(*)
                    FROM media_history
                    WHERE guild_id = %s AND reference_id >= %s AND reference_id < %s AND context = 'attachment'
                    AND {_filter_archived(archived, "channel_id", sent_at)} AND {_filter_scams("reference_id", "media_history.user_id")}
                    GROUP BY user_id, channel_id
                """, (guild.id, discord.utils.time_snowflake(get_year_start(year)), discord.utils.time_snowflake(get_year_start(year + 1)),))

                for user_id, channel_id, count in await cur.fetchall():
                    if user_id not in bots and channel_id not in hidden:
                        server["files"] += count
                        users[user_id]["files"] += count

                # Fetch profile changes, along with how many people joined & left. Usernames & normal profile pictures don't belong to a server
                # Leaves out nicknames that someone else changed, as those are in the audit log. Nobody knows who did if the bot was offline
                await cur.execute("""
                    SELECT e.user_id, e.category, e.action, COUNT(*)
                    FROM event_logs e
                    WHERE (e.guild_id = %s OR e.guild_id IS NULL) AND e.timestamp >= %s AND e.timestamp < %s AND e.category IN ('members', 'profiles')
                    AND NOT (e.action = 'nickname' AND EXISTS (
                        SELECT 1 FROM event_logs m
                        WHERE m.guild_id = e.guild_id AND m.category = 'moderation' AND m.action = 'member_update' AND m.user_id = e.user_id
                        AND JSON_EXISTS(m.details, '$.changes.nick') AND m.timestamp BETWEEN e.timestamp - INTERVAL 10 SECOND AND e.timestamp + INTERVAL 10 SECOND
                    ))
                    AND NOT (e.action = 'nickname' AND JSON_EXISTS(e.details, '$.is_offline'))
                    GROUP BY e.user_id, e.category, e.action
                """, (guild.id, start, end,))

                for user_id, category, action, count in await cur.fetchall():
                    if user_id in bots:
                        continue

                    if category == "members":
                        server["member_changes"][action] += count
                    else:
                        users[user_id]["profile_changes"][action] += count

        # Empty anything that's turned off, as wrapped leaves out whatever is empty
        for stats in (server, *users.values()):
            _remove_excluded(stats)

        result = {
            "worked_out_at": time.monotonic(),
            "server": server,
            "users": dict(users)
        }

        _cache[(guild.id, year)] = result

        return result

# Finds the word someone says far more than everyone else does, or None if there isn't one
def get_signature_word(words: Counter, server_words: Counter) -> dict | None:
    total = words.total()
    others_total = server_words.total() - total
    best_score = 0
    result = None

    for word, count in words.items():
        # Has to be said at least 5 times to mean anything
        if count < 5 or len(word) < 3 or word in _common_words:
            continue

        others = server_words[word] - count

        # How many times more often they say it than everyone else, with 1 added to prevent dividing by 0
        ratio = (count / total) / ((others + 1) / (others_total + 1))

        # Words they say a lot are more interesting than rare ones
        score = count * math.log(ratio)

        if ratio > 1.5 and score > best_score:
            best_score = score
            result = {
                "word": word,
                "count": count,
                "others": others
            }

    return result

# Fetch the most used words, without the ones everybody uses
def get_top_words(words: Counter, amount: int) -> list:
    return Counter({word: count for word, count in words.items() if len(word) > 2 and word not in _common_words}).most_common(amount)

# ================
# INTERNAL HELPERS
# ================

# Finds hidden channels & threads that everyone could see before, along with the first & last message ID they could
def _get_archived_channels(guild: discord.Guild, hidden: set, saved: dict) -> dict:
    archived = {channel_id: saved.get(channel_id) for channel_id in hidden if channel_id in saved}

    # Threads are hidden along with the channel they're in
    for thread in guild.threads:
        if thread.parent_id in archived and thread.type != discord.ChannelType.private_thread:
            archived[thread.id] = archived.get(thread.parent_id)

    # It hasn't been saved as hidden yet if the last one is 0, so there's no way of telling when it was
    return {channel_id: message_ids for channel_id, message_ids in archived.items() if message_ids[1]}

# Counts how many messages moderators deleted from each person in each channel, leaving out any that were sent before logging started
def _count_moderated(actions: tuple, known: tuple, unknown: tuple) -> dict:
    channels = defaultdict(list)

    for user_id, channel_id, count, timestamp in actions:
        channels[channel_id].append({ "user_id": user_id, "count": count or 0, "spare": count or 0, "timestamp": timestamp })

    # Kept in order, so the ones from around the same time can be found without going through all of them
    times = {}

    for channel_id, entries in channels.items():
        entries.sort(key=lambda action: action.get("timestamp"))
        times[channel_id] = [action.get("timestamp") for action in entries]

    # Whatever is left over after the ones that are known must be from before logging started
    for user_id, channel_id, deleted_at in known:
        action = _find_action(channels[channel_id], times.get(channel_id) or [], deleted_at, user_id)

        if action:
            action["spare"] -= 1

    for channel_id, deleted_at in unknown:
        action = _find_action(channels[channel_id], times.get(channel_id) or [], deleted_at)

        if action:
            action["spare"] -= 1
            action["count"] -= 1

    moderated = defaultdict(int)

    for channel_id, entries in channels.items():
        for action in entries:
            moderated[(action.get("user_id"), channel_id)] += action.get("count")

    return moderated

# Fetch what a moderator did that could have deleted a message, as long as it isn't already covered by others
def _find_action(actions: list, times: list, deleted_at: datetime.datetime, user_id: int = None) -> dict | None:
    # Discord adds to the same entry if a moderator carries on deleting someone's messages, so it could have been made a few minutes before
    first = bisect.bisect_left(times, deleted_at - datetime.timedelta(minutes=10))
    last = bisect.bisect_right(times, deleted_at + datetime.timedelta(seconds=10))

    for action in reversed(actions[first:last]):
        if action.get("spare") and user_id in (None, action.get("user_id")):
            return action

    return None

# Creates the part of a query that leaves out messages that were deleted after an account was compromised, as its owner didn't send them. Mistakes still count
def _filter_scams(message_id: str, user_id: str) -> str:
    return f"""NOT EXISTS (
        SELECT 1 FROM message_logs removed
        JOIN event_logs scam ON scam.guild_id = removed.guild_id AND scam.user_id = {user_id} AND scam.category = 'moderation' AND scam.action = 'scam' AND JSON_VALUE(scam.details, '$.is_mistake') IS NULL
        AND scam.timestamp BETWEEN removed.timestamp - INTERVAL 10 SECOND AND removed.timestamp + INTERVAL 5 MINUTE
        WHERE removed.message_id = {message_id} AND removed.action = 'delete'
    )"""

# Creates the part of a query that leaves out anything from an archived channel that not everyone could see
def _filter_archived(archived: dict, channel: str, timestamp: str) -> str:
    conditions = ["TRUE"]

    for channel_id, (first_id, last_id) in archived.items():
        first = f"{discord.utils.snowflake_time(first_id):%Y-%m-%d %H:%M:%S}"
        last = f"{discord.utils.snowflake_time(last_id):%Y-%m-%d %H:%M:%S}"
        conditions.append(f"({channel} != {channel_id} OR {timestamp} BETWEEN '{first}' AND '{last}')")

    return " AND ".join(conditions)

# Empties anything that's turned off for wrapped in config.json
def _remove_excluded(stats: dict):
    include = (config.get("wrapped") or {}).get("include") or {}
    empty = _create_stats()
    keys = []

    # Anything that isn't in the config is included
    if not include.get("messages", True):
        keys += ["messages", "days", "weekdays", "hours", "months", "longest_message", "first_message", "replies"]
    if not include.get("channels", True):
        keys += ["channels"]
    if not include.get("words", True):
        keys += ["words", "questions", "laughs", "shouts", "links", "longest_message"]
    if not include.get("emojis", True):
        keys += ["emojis"]
    if not include.get("gifs", True):
        keys += ["gifs"]
    if not include.get("files", True):
        keys += ["files"]
    if not include.get("people", True):
        keys += ["replied_to", "replied_by", "reply_pairs", "reacted_to", "reacted_by", "voice_with", "voice_pairs"]
    if not include.get("reactions", True):
        keys += ["reactions", "reactions_received", "reacted_to", "reacted_by", "top_message"]
    if not include.get("voice", True):
        keys += ["voice", "voice_channels", "voice_with", "voice_pairs", "voice_actions", "longest_call"]
    if not include.get("commands", True):
        keys += ["commands"]
    if not include.get("active_times", True):
        keys += ["days", "weekdays", "hours", "months"]
    if not include.get("deleted_messages", True):
        keys += ["deleted"]
    if not include.get("edited_messages", True):
        keys += ["edited"]
    if not include.get("profile_changes", True):
        keys += ["profile_changes"]
    if not include.get("members", True):
        keys += ["member_changes"]

    for key in keys:
        stats[key] = empty.get(key)

# Creates empty stats for a person or the server
def _create_stats() -> dict:
    # Counters start at 0 for anything that isn't in them yet
    return {
        # Messages
        "messages": 0,
        "days": Counter(),
        "weekdays": Counter(),
        "hours": Counter(),
        "months": Counter(),
        "channels": Counter(),

        # What was said
        "words": Counter(),
        "emojis": Counter(),
        "emoji_names": {},
        "gifs": Counter(),
        "links": 0,
        "questions": 0,
        "laughs": 0,
        "shouts": 0,

        # What happened to them
        "edited": 0,
        "deleted": 0,
        "files": 0,

        # Messages that stand out
        "longest_message": None,
        "first_message": None,
        "top_message": None,

        # Replies & reactions
        "replies": 0,
        "replied_to": Counter(),
        "replied_by": Counter(),
        "reactions": 0,
        "reactions_received": 0,
        "reacted_to": Counter(),
        "reacted_by": Counter(),

        # Voice
        "voice": 0,
        "voice_channels": Counter(),
        "voice_with": Counter(),
        "voice_actions": Counter(),
        "longest_call": 0,

        # Everything else
        "commands": Counter(),
        "profile_changes": Counter(),

        # Only used for the server
        "member_changes": Counter(),
        "reply_pairs": Counter(),
        "voice_pairs": Counter()
    }

# Adds messages to the stats
def _count_messages(rows: tuple, server: dict, users: dict, visible: set, hidden: set, archived: dict):
    timezone = get_timezone()

    for _, message_id, channel_id, user_id, content, timestamp, is_forward, replied_to_id, is_deleted in rows:
        if channel_id in hidden:
            continue

        sent_at = timestamp.replace(tzinfo=datetime.UTC).astimezone(timezone)

        for stats in (server, users[user_id]):
            stats["messages"] += 1
            stats["days"][sent_at.date()] += 1
            stats["weekdays"][f"{sent_at:%A}"] += 1
            stats["hours"][sent_at.hour] += 1
            stats["months"][sent_at.month] += 1

        # Archived threads & deleted channels can't be checked for who could see them, so only count them towards the totals
        if channel_id not in visible and channel_id not in archived:
            continue

        # Links to a channel that was hidden don't work
        if channel_id in visible:
            for stats in (server, users[user_id]):
                stats["channels"][channel_id] += 1

        if replied_to_id and replied_to_id != user_id:
            users[user_id]["replies"] += 1
            users[user_id]["replied_to"][replied_to_id] += 1
            users[replied_to_id]["replied_by"][user_id] += 1
            server["reply_pairs"][tuple(sorted((user_id, replied_to_id)))] += 1

        # Don't bring back anything that was deleted, or count someone else's words
        if is_deleted or is_forward:
            continue

        links = re.findall(r"https?://\S+", content)

        # Leaves out anything that isn't part of the link, such as a bracket after it
        gifs = re.findall(r"https?://(?:www\.)?(?:tenor\.com/view|giphy\.com/gifs|klipy\.com/gifs?)/[\w.%-]+", content)

        # Custom emojis are counted by ID as they can be renamed, but keep the latest name as the bot might not be able to use them
        custom_emojis = {int(emoji_id): name for name, emoji_id in re.findall(r"<a?:(\w+):(\d+)>", content)}
        server["emoji_names"].update(custom_emojis)
        emojis = [int(emoji_id) for emoji_id in re.findall(r"<a?:\w+:(\d+)>", content)]

        # Remove code, links, mentions & custom emojis
        text = re.sub(r"```.*?```|`[^`]*`|https?://\S+|<[^>\s]+>", " ", content, flags=re.DOTALL)
        emojis += [found["emoji"].replace("\uFE0F", "") for found in emoji_list(text)]

        # Count "Pookie's" as "Pookie", but leave words such as "it's" alone
        words = re.findall(r"[^\W\d_]+(?:'[^\W\d_]+)*", text.lower().replace("’", "'"))
        words = [word if word in _common_words else word.removesuffix("'s") for word in words]

        is_question = text.rstrip().endswith("?")
        is_laugh = bool(re.search(r"\b(lo+l+|lma+o+|lmfa+o+|(a?ha){2,}h?|(he){2,}h?)\b|[😂🤣💀]", text, re.IGNORECASE))

        # Short messages like "OK" aren't shouting
        is_shout = text.isupper() and sum(character.isalpha() for character in text) > 5

        message = {
            "message_id": message_id,
            "channel_id": channel_id,
            "user_id": user_id,
            "sent_at": sent_at,
            "words": len(words)
        }

        for stats in (server, users[user_id]):
            stats["words"].update(words)
            stats["emojis"].update(emojis)
            stats["gifs"].update(gifs)
            stats["links"] += len(links)
            stats["questions"] += is_question
            stats["laughs"] += is_laugh
            stats["shouts"] += is_shout

            # These are shown as links too
            if channel_id not in visible:
                continue

            if len(words) > (stats.get("longest_message") or {}).get("words", 0):
                stats["longest_message"] = message
            if not stats.get("first_message") or sent_at < stats.get("first_message").get("sent_at"):
                stats["first_message"] = message

# Adds reactions to the stats
def _count_reactions(rows: tuple, server: dict, users: dict, visible: set, hidden: set, archived: dict, bots: set):
    include = (config.get("wrapped") or {}).get("include") or {}
    messages = {}

    for message_id, channel_id, user_id, emoji, emoji_id, author_id, is_deleted in rows:
        if user_id in bots or channel_id in hidden:
            continue

        for stats in (server, users[user_id]):
            stats["reactions"] += 1

        # Same as messages, archived threads & deleted channels only count towards the totals
        if channel_id not in visible and channel_id not in archived:
            continue

        # Some normal emojis have an invisible character on the end that isn't always sent
        if emoji_id:
            server["emoji_names"].setdefault(emoji_id, emoji)
            emoji = emoji_id
        else:
            emoji = emoji.replace("\uFE0F", "")

        # These are part of the top emojis, so leave them out if reactions are turned off
        if include.get("reactions", True):
            for stats in (server, users[user_id]):
                stats["emojis"][emoji] += 1

        # Skip messages from bots, and people reacting to themselves
        if not author_id or author_id == user_id:
            continue

        users[user_id]["reacted_to"][author_id] += 1
        users[author_id]["reacted_by"][user_id] += 1
        users[author_id]["reactions_received"] += 1

        # This is shown as a link too
        if not is_deleted and channel_id in visible:
            message = messages.setdefault(message_id, { "message_id": message_id, "channel_id": channel_id, "user_id": author_id, "reactions": 0 })
            message["reactions"] += 1

    # Find the message with the most reactions
    for message in messages.values():
        for stats in (server, users[message.get("user_id")]):
            if not stats.get("top_message") or message.get("reactions") > stats.get("top_message").get("reactions"):
                stats["top_message"] = message

# Adds voice sessions to the stats, which have to be in the order they started
def _count_voice(sessions: list, server: dict, users: dict, visible: set):
    active = defaultdict(list)
    calls = {}

    for user_id, channel_id, started_at, ended_at in sessions:
        seconds = (ended_at - started_at).total_seconds()

        for stats in (server, users[user_id]):
            stats["voice"] += seconds

            # Links to a channel that was deleted or hidden don't work
            if channel_id in visible:
                stats["voice_channels"][channel_id] += seconds

        # Work out who else was in the channel, and for how long they were both there
        active[channel_id] = [session for session in active[channel_id] if session[1] > started_at]

        for other_id, other_ended_at in active[channel_id]:
            if other_id != user_id:
                together = (min(ended_at, other_ended_at) - started_at).total_seconds()
                users[user_id]["voice_with"][other_id] += together
                users[other_id]["voice_with"][user_id] += together
                server["voice_pairs"][tuple(sorted((user_id, other_id)))] += together

        active[channel_id].append((user_id, ended_at))

        # Moving channel starts a new session, so treat it as the same call if it follows straight on
        call_started_at, call_ended_at = calls.get(user_id, (started_at, started_at))

        if (started_at - call_ended_at).total_seconds() > 1:
            call_started_at = started_at

        calls[user_id] = (call_started_at, ended_at)
        users[user_id]["longest_call"] = max(users[user_id]["longest_call"], (ended_at - call_started_at).total_seconds())
