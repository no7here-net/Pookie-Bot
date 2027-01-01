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

# Handles turning stats into the pages of wrapped
# - Personal pages
# - Server pages
# - Server awards

import datetime
import discord

from collections import Counter

from utilities.embeds import Embeds
from utilities.helpers import format_duration
from utilities.stats import fetch_stats, get_current_year, get_signature_word, get_top_words, get_year_start

# Fetch the names of the pages, a user ID of 0 is the whole server
def get_pages(user_id: int) -> list:
    return ["overview", "words", "people", "habits"] if user_id else ["overview", "words", "leaderboards", "awards"]

# Builds a page of wrapped, or returns None if there is nothing to show
async def build_page(client: discord.Client, guild: discord.Guild, year: int, user_id: int, page: str) -> discord.Embed | None:
    result = await fetch_stats(guild, year)
    server = result.get("server")
    users = result.get("users")

    # Personal pages
    if user_id:
        person = users.get(user_id)

        # Nothing to show if they haven't done anything
        if not person or not _has_stats(person):
            return None

        embed = Embeds.info(f"**<@{user_id}>'s {year} Wrapped - {page.capitalize()}**")

        # They might have left the server since
        user = guild.get_member(user_id) or client.get_user(user_id)

        if user:
            embed.set_thumbnail(url=user.display_avatar.url)

        if page == "overview":
            _add_overview(embed, client, guild, server, users, person, year)
        elif page == "words":
            _add_words(embed, guild, server, person)
        elif page == "people":
            _add_people(embed, person)
        else:
            _add_habits(embed, guild, person)

    # Server pages
    else:
        if not _has_stats(server):
            return None

        embed = Embeds.info(f"**{discord.utils.escape_markdown(guild.name)}'s {year} Wrapped - {page.capitalize()}**")

        if guild.icon:
            embed.set_thumbnail(url=guild.icon.url)

        if page == "overview":
            _add_server_overview(embed, guild, users, server, year)
        elif page == "words":
            _add_server_words(embed, client, guild, server)
        elif page == "leaderboards":
            _add_leaderboards(embed, users, server)
        else:
            _add_awards(embed, users)

    if not embed.fields:
        embed.description += "\n\nNot enough has happened to fill this page yet."

    embed.set_footer(text=f"{"So far this year. " if year == get_current_year() else ""}Private channels & DMs aren't included.")

    return embed

# ==============
# PERSONAL PAGES
# ==============

# Adds totals, along with their top channels, emojis & commands
def _add_overview(embed: discord.Embed, client: discord.Client, guild: discord.Guild, server: dict, users: dict, person: dict, year: int):
    lines = []

    if person.get("messages"):
        rank = sum(other.get("messages") > person.get("messages") for other in users.values()) + 1
        lines.append(f"{_count(person.get("messages"), "message")} (#{rank} in the server)")
    if person.get("words"):
        lines.append(_count(person.get("words").total(), "word"))
    if person.get("files"):
        lines.append(_count(person.get("files"), "file"))
    _add_field(embed, "Messages", lines)

    if person.get("voice"):
        rank = sum(other.get("voice") > person.get("voice") for other in users.values()) + 1

        # Only compare it to how much of the year has happened so far
        year_end = min(get_year_start(year + 1), datetime.datetime.now(datetime.UTC))
        share = min(person.get("voice") / max((year_end - get_year_start(year)).total_seconds(), 1), 1)

        _add_field(embed, "Voice", [
            f"**{format_duration(person.get("voice"))}** (#{rank} in the server)",
            f"**{share:.1%}** of the year",
            f"Longest call: **{format_duration(person.get("longest_call"))}**"
        ])

    if person.get("reactions") or person.get("reactions_received"):
        lines = [f"**{person.get("reactions"):,}** given"]

        if person.get("reactions_received"):
            lines.append(f"**{person.get("reactions_received"):,}** received")
        if person.get("top_message"):
            lines.append(f"[Most reacted message]({_get_link(guild, person.get("top_message"))}) (**{person.get("top_message").get("reactions"):,}**)")
        _add_field(embed, "Reactions", lines)

    _add_field(embed, "Top channels", _rank([(f"<#{channel_id}>", count) for channel_id, count in person.get("channels").most_common(3)]))
    _add_field(embed, "Top emojis", _rank([(_format_emoji(client, emoji, server.get("emoji_names")), count) for emoji, count in person.get("emojis").most_common(5)]))
    _add_field(embed, "Top commands", _rank([(f"`/{command}`", count) for command, count in person.get("commands").most_common(3)]))

# Adds what they say & how they say it
def _add_words(embed: discord.Embed, guild: discord.Guild, server: dict, person: dict):
    _add_top_words(embed, person)

    signature = get_signature_word(person.get("words"), server.get("words"))

    if signature:
        total = signature.get("count") + signature.get("others")
        _add_field(embed, "Says more than anyone else", [f"**{discord.utils.escape_markdown(signature.get("word")[:50])}**", f"**{signature.get("count"):,}** of the {total:,} times it was said"])

    if person.get("words"):
        lines = [f"{_count(len(person.get("words")), "different word")}"]

        # Messages can be turned off without turning off words
        if person.get("messages"):
            lines.append(f"**{person.get("words").total() / person.get("messages"):.1f}** words per message")
        _add_field(embed, "Vocabulary", lines)

    _add_text_counts(embed, person)
    _add_highlights(embed, guild, person, False)

# Adds who they talk to & react to the most
def _add_people(embed: discord.Embed, person: dict):
    _add_field(embed, "Most time in voice with", _rank([(f"<@{user_id}>", format_duration(seconds)) for user_id, seconds in person.get("voice_with").most_common(3)]))
    _add_field(embed, "Replies to the most", _rank([(f"<@{user_id}>", count) for user_id, count in person.get("replied_to").most_common(3)]))
    _add_field(embed, "Gets the most replies from", _rank([(f"<@{user_id}>", count) for user_id, count in person.get("replied_by").most_common(3)]))
    _add_field(embed, "Reacts to the most", _rank([(f"<@{user_id}>", count) for user_id, count in person.get("reacted_to").most_common(3)]))
    _add_field(embed, "Gets the most reactions from", _rank([(f"<@{user_id}>", count) for user_id, count in person.get("reacted_by").most_common(3)]))

# Adds when they're active & what they do
def _add_habits(embed: discord.Embed, guild: discord.Guild, person: dict):
    if person.get("days"):
        _add_activity(embed, person)

        # Hours start at midnight
        night = sum(person.get("hours")[hour] for hour in range(5))
        morning = sum(person.get("hours")[hour] for hour in range(5, 9))
        _add_field(embed, "Time of day", [f"**{night / person.get("messages"):.0%}** sent between midnight & 5am", f"**{morning / person.get("messages"):.0%}** sent between 5am & 9am"])

        # Find the longest run of days with a message, and the longest gap without one
        streak = longest_streak = longest_break = 0
        previous = None

        for day in sorted(person.get("days")):
            gap = (day - previous).days if previous else 1
            streak = streak + 1 if gap == 1 else 1
            longest_streak = max(longest_streak, streak)
            longest_break = max(longest_break, gap - 1)
            previous = day

        _add_field(embed, "Consistency", [f"Active on {_count(len(person.get("days")), "day")}", f"Longest streak: {_count(longest_streak, "day")}", f"Longest break: {_count(longest_break, "day")}"])

    # Changes they made, leaving out any they didn't
    lines = []

    if person.get("deleted"):
        lines.append(f"Deleted {_count(person.get("deleted"), "message")}")
    if person.get("edited"):
        lines.append(f"Edited messages {_count(person.get("edited"), "time")}")
    if person.get("profile_changes"):
        lines.append(f"Changed profile {_count(person.get("profile_changes").total(), "time")}")
    _add_field(embed, "Changes", lines)

    # What they do in voice channels
    actions = person.get("voice_actions")
    lines = []

    if actions["self_mute"]:
        lines.append(f"Muted {_count(actions["self_mute"], "time")}")
    if actions["self_deafen"]:
        lines.append(f"Deafened {_count(actions["self_deafen"], "time")}")
    if actions["stream_start"]:
        lines.append(f"Streamed {_count(actions["stream_start"], "time")}")
    if actions["camera_on"]:
        lines.append(f"Turned camera on {_count(actions["camera_on"], "time")}")
    if person.get("voice_channels"):
        lines.append(f"Top channel: <#{person.get("voice_channels").most_common(1)[0][0]}>")
    _add_field(embed, "Voice", lines)

    _add_first_message(embed, guild, person, False)

# ============
# SERVER PAGES
# ============

# Adds totals for the server, along with when it's active
def _add_server_overview(embed: discord.Embed, guild: discord.Guild, users: dict, server: dict, year: int):
    lines = []

    if server.get("messages"):
        lines.append(_count(server.get("messages"), "message"))
    if server.get("words"):
        lines.append(_count(server.get("words").total(), "word"))
    if server.get("reactions"):
        lines.append(_count(server.get("reactions"), "reaction"))
    if server.get("commands"):
        lines.append(_count(server.get("commands").total(), "command"))
    if server.get("files"):
        lines.append(_count(server.get("files"), "file"))
    if server.get("voice"):
        lines.append(f"**{format_duration(server.get("voice"))}** in voice")
    _add_field(embed, "Totals", lines)

    active = sum(1 for person in users.values() if person.get("messages") or person.get("voice"))
    lines = []

    if active:
        lines.append(f"**{active:,}** active")

    if server.get("member_changes"):
        lines += [f"**{server.get("member_changes")["join"]:,}** joined", f"**{server.get("member_changes")["leave"]:,}** left"]
    _add_field(embed, "Members", lines)

    if server.get("days"):
        _add_activity(embed, server)

    # Only look at months that have finished, as the current one would nearly always win
    now = datetime.datetime.now(get_year_start(year).tzinfo)
    finished_months = range(1, 13 if now.year > year else now.month)

    if server.get("months") and len(finished_months) > 1:
        month = min(finished_months, key=lambda month: server.get("months")[month])
        _add_field(embed, "Quietest month", [f"**{datetime.date(year, month, 1):%B}** ({_count(server.get("months")[month], "message")})"])

    if server.get("top_message"):
        message = server.get("top_message")
        _add_field(embed, "Most reacted message", [f"[This one]({_get_link(guild, message)}) by <@{message.get("user_id")}> ({_count(message.get("reactions"), "reaction")})"])

    _add_first_message(embed, guild, server, True)

# Adds what everyone says & how they say it
def _add_server_words(embed: discord.Embed, client: discord.Client, guild: discord.Guild, server: dict):
    _add_top_words(embed, server)
    _add_field(embed, "Top emojis", _rank([(_format_emoji(client, emoji, server.get("emoji_names")), count) for emoji, count in server.get("emojis").most_common(5)]))
    _add_text_counts(embed, server)
    _add_highlights(embed, guild, server, True)

# Adds who & what is used the most
def _add_leaderboards(embed: discord.Embed, users: dict, server: dict):
    messages = Counter({user_id: person.get("messages") for user_id, person in users.items() if person.get("messages")})
    voice = Counter({user_id: person.get("voice") for user_id, person in users.items() if person.get("voice")})

    _add_field(embed, "Most messages", _rank([(f"<@{user_id}>", count) for user_id, count in messages.most_common(5)]))
    _add_field(embed, "Most time in voice", _rank([(f"<@{user_id}>", format_duration(seconds)) for user_id, seconds in voice.most_common(5)]))
    _add_field(embed, "Top channels", _rank([(f"<#{channel_id}>", count) for channel_id, count in server.get("channels").most_common(5)]))
    _add_field(embed, "Most time in voice together", _rank([(f"<@{first_id}> & <@{second_id}>", format_duration(seconds)) for (first_id, second_id), seconds in server.get("voice_pairs").most_common(3)]))
    _add_field(embed, "Most replies to each other", _rank([(f"<@{first_id}> & <@{second_id}>", count) for (first_id, second_id), count in server.get("reply_pairs").most_common(3)]))
    _add_field(embed, "Top voice channels", _rank([(f"<#{channel_id}>", format_duration(seconds)) for channel_id, seconds in server.get("voice_channels").most_common(3)]))

# Adds an award for whoever does something the most
def _add_awards(embed: discord.Embed, users: dict):
    _add_award(embed, "Most deleted messages", {user_id: person.get("deleted") for user_id, person in users.items()}, "of their own")
    _add_award(embed, "Most edits", {user_id: person.get("edited") for user_id, person in users.items()}, "edits")
    _add_award(embed, "Most replies", {user_id: person.get("replies") for user_id, person in users.items()}, "replies")
    _add_award(embed, "Most reactions given", {user_id: person.get("reactions") for user_id, person in users.items()}, "reactions")
    _add_award(embed, "Most reactions received", {user_id: person.get("reactions_received") for user_id, person in users.items()}, "reactions")
    _add_award(embed, "Most times muted", {user_id: person.get("voice_actions")["self_mute"] for user_id, person in users.items()}, "times")
    _add_award(embed, "Most streams", {user_id: person.get("voice_actions")["stream_start"] for user_id, person in users.items()}, "streams")
    _add_award(embed, "Most profile changes", {user_id: person.get("profile_changes").total() for user_id, person in users.items()}, "changes")

    # These are out of how much someone talks, so they need enough messages that one at 3am doesn't win it
    regulars = {user_id: person for user_id, person in users.items() if person.get("messages") >= 20}

    _add_award(embed, "Up the latest", {user_id: sum(person.get("hours")[hour] for hour in range(5)) / person.get("messages") for user_id, person in regulars.items()}, "of messages sent after midnight", True)
    _add_award(embed, "Up the earliest", {user_id: sum(person.get("hours")[hour] for hour in range(5, 9)) / person.get("messages") for user_id, person in regulars.items()}, "of messages sent before 9am", True)
    _add_award(embed, "Laughs the most", {user_id: person.get("laughs") / person.get("messages") for user_id, person in regulars.items()}, "of messages", True)
    _add_award(embed, "Asks the most questions", {user_id: person.get("questions") / person.get("messages") for user_id, person in regulars.items()}, "of messages", True)
    _add_award(embed, "Uses caps lock the most", {user_id: person.get("shouts") / person.get("messages") for user_id, person in regulars.items()}, "of messages", True)
    _add_award(embed, "Writes the most per message", {user_id: person.get("words").total() / person.get("messages") for user_id, person in regulars.items()}, "words on average")

# ================
# INTERNAL HELPERS
# ================

# Check if there's anything to show. The names of emojis are only used for showing other stats
def _has_stats(stats: dict) -> bool:
    return any(value for name, value in stats.items() if name != "emoji_names")

# Adds a field, unless there is nothing to put in it
def _add_field(embed: discord.Embed, name: str, lines: list):
    if lines:
        embed.add_field(name=name, value="\n".join(lines))

# Adds an award for whoever has the highest score
def _add_award(embed: discord.Embed, name: str, scores: dict, description: str, is_percentage: bool = False):
    user_id = max(scores, key=scores.get, default=None)

    # Doing something once isn't enough to win anything
    if user_id is None or scores[user_id] < (0.01 if is_percentage else 2):
        return

    score = f"{scores[user_id]:.0%}" if is_percentage else f"{scores[user_id]:,.0f}"
    _add_field(embed, name, [f"<@{user_id}>", f"**{score}** {description}"])

# Adds the most active day, weekday & hour
def _add_activity(embed: discord.Embed, stats: dict):
    day, count = stats.get("days").most_common(1)[0]
    weekday = stats.get("weekdays").most_common(1)[0][0]
    hour = stats.get("hours").most_common(1)[0][0]

    _add_field(embed, "Most active", [f"**{day.day} {day:%B}** ({_count(count, "message")})", f"**{weekday}s**", f"**{hour:02}:00 - {(hour + 1) % 24:02}:00**"])

# Adds the most said words, with a field for the top one
def _add_top_words(embed: discord.Embed, stats: dict):
    words = [(discord.utils.escape_markdown(word[:50]), count) for word, count in get_top_words(stats.get("words"), 6)]

    if words:
        _add_field(embed, "Most said word", [f"**{words[0][0]}**", _count(words[0][1], "time")])
        _add_field(embed, "Other top words", _rank(words[1:], 2))

# Adds how many questions, laughs & so on there were
def _add_text_counts(embed: discord.Embed, stats: dict):
    lines = []

    if stats.get("questions"):
        lines.append(f"Asked {_count(stats.get("questions"), "question")}")
    if stats.get("laughs"):
        lines.append(f"Laughed {_count(stats.get("laughs"), "time")}")
    if stats.get("shouts"):
        lines.append(f"Used caps lock {_count(stats.get("shouts"), "time")}")
    if stats.get("links"):
        lines.append(f"Sent {_count(stats.get("links"), "link")}")
    _add_field(embed, "In messages", lines)

# Adds the most used GIF & longest message, along with who sent it for the server
def _add_highlights(embed: discord.Embed, guild: discord.Guild, stats: dict, show_author: bool):
    if stats.get("gifs"):
        gif, count = stats.get("gifs").most_common(1)[0]
        _add_field(embed, "Most used GIF", [f"[This one]({gif[:400]}) ({_count(count, "time")})"])

    if stats.get("longest_message"):
        message = stats.get("longest_message")
        _add_field(embed, "Longest message", [f"[This one]({_get_link(guild, message)}){f" by <@{message.get("user_id")}>" if show_author else ""} ({_count(message.get("words"), "word")})"])

# Adds a link to the first message, along with who sent it for the server
def _add_first_message(embed: discord.Embed, guild: discord.Guild, stats: dict, show_author: bool):
    if stats.get("first_message"):
        message = stats.get("first_message")
        _add_field(embed, "First message of the year", [f"[This one]({_get_link(guild, message)}){f" by <@{message.get("user_id")}>" if show_author else ""} <t:{int(message.get("sent_at").timestamp())}:f>"])

# Numbers a list of names & how many there were of each
def _rank(entries: list, start: int = 1) -> list:
    return [f"{position}. {name} - {f"{count:,}" if isinstance(count, int) else count}" for position, (name, count) in enumerate(entries, start)]

# Formats a number along with what it's counting
def _count(amount: int, name: str) -> str:
    return f"**{amount:,}** {name}{"s" if amount != 1 else ""}"

# Fetch the link to a message
def _get_link(guild: discord.Guild, message: dict) -> str:
    return f"https://discord.com/channels/{guild.id}/{message.get("channel_id")}/{message.get("message_id")}"

# Formats an emoji, showing the name of any custom ones the bot can't use
def _format_emoji(client: discord.Client, emoji: str | int, names: dict) -> str:
    if isinstance(emoji, int):
        return str(client.get_emoji(emoji) or f"`:{names.get(emoji)}:`")

    # Older emojis such as hearts show up as text without this invisible character
    return f"{emoji[0]}\uFE0F{emoji[1:]}" if emoji < "\U0001F000" and emoji[1:2] in ("", "\u20E3", "\u200D") else emoji
