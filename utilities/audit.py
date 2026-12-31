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

# Handles describing entries from Discord's audit log, as that's the only place that says who did something
# - Moderation
# - Server changes

import datetime
import discord

from utilities.embeds import Embeds
from utilities.posts import shorten

# Fetch what changed in an entry, as the old & new value of each thing
def get_changes(entry: discord.AuditLogEntry) -> dict:
    changes = {}

    for key, value in entry.after:
        # Skip duplicates that discord.py adds for the American spelling
        if key in ("color", "secondary_color", "tertiary_color", "expire_behavior"):
            continue

        changes[key] = [_simplify(getattr(entry.before, key, None)), _simplify(value)]

    return changes

# Describes a moderation action, or returns None if the entry isn't about moderation
def describe_moderation(entry: discord.AuditLogEntry, target_id: int | None) -> str | None:
    action = entry.action.name
    actor = f"<@{entry.user_id}>"
    target = f"<@{target_id}>"

    # Only some actions have these
    count = getattr(entry.extra, "count", 0)
    channel = getattr(entry.extra, "channel", None)
    channel = f"<#{channel.id}>" if channel else "an unknown channel"

    # Members
    if action == "kick":
        return f"{actor} kicked {target}."
    elif action == "ban":
        return f"{actor} banned {target}."
    elif action == "unban":
        return f"{actor} unbanned {target}."
    elif action == "member_prune":
        return f"{actor} pruned {entry.extra.members_removed} inactive members."
    elif action == "member_update":
        return f"{actor} updated {target}."
    elif action == "member_role_update":
        return f"{actor} changed the roles of {target}."
    elif action == "member_move":
        return f"{actor} moved {count} member(s) to {channel}."
    elif action == "member_disconnect":
        return f"{actor} disconnected {count} member(s) from voice."
    elif action == "bot_add":
        return f"{actor} added the bot {target}."
    # Messages
    elif action == "message_delete":
        return f"{actor} deleted {count} message(s) from {target} in {channel}."
    elif action == "message_bulk_delete":
        return f"{actor} bulk deleted {count} messages in <#{target_id}>."
    elif action == "message_pin":
        return f"{actor} pinned a message from {target} in {channel}."
    elif action == "message_unpin":
        return f"{actor} unpinned a message from {target} in {channel}."
    # AutoMod does these by itself, so there's no actor
    elif action == "automod_block_message":
        return f"AutoMod blocked a message from {target} in {channel}."
    elif action == "automod_flag_message":
        return f"AutoMod flagged a message from {target} in {channel}."
    elif action == "automod_timeout_member":
        return f"AutoMod timed out {target}."
    elif action == "automod_quarantine_user":
        return f"AutoMod quarantined {target}."

    return None

# Creates the embed for a moderation action
def create_moderation_embed(entry: discord.AuditLogEntry, description: str, target_id: int | None, changes: dict) -> discord.Embed:
    action = entry.action.name

    if action in ("kick", "ban", "member_prune", "bot_add") or action.startswith("automod_"):
        embed = Embeds.warning(description)
    else:
        embed = Embeds.info(description)

    if action == "member_role_update":
        removed, added = changes.get("roles") or [[], []]

        if added:
            embed.add_field(name="Added", value=shorten(" ".join(f"<@&{role_id}>" for role_id in added), 1024), inline=False)
        if removed:
            embed.add_field(name="Removed", value=shorten(" ".join(f"<@&{role_id}>" for role_id in removed), 1024), inline=False)
    else:
        _add_changes(embed, entry.guild, changes)

    if getattr(entry.extra, "automod_rule_name", None):
        embed.add_field(name="Rule", value=entry.extra.automod_rule_name, inline=False)

    # The gatekeeper's bans are done by the bot, but the reason includes who pressed the button
    if entry.reason:
        embed.add_field(name="Reason", value=shorten(entry.reason, 1024), inline=False)

    embed.set_footer(text=f"Moderator ID: {entry.user_id}{f" | Target ID: {target_id}" if target_id else ""}")

    return embed

# Creates the embed for a change to the server
def create_server_embed(entry: discord.AuditLogEntry, target_id: int | None, changes: dict) -> discord.Embed:
    action = entry.action.name
    target = _describe_target(entry, target_id, changes)
    channel = getattr(entry.extra, "channel", None)

    if action.startswith("guild_"):
        subject = "the server settings"
    elif action.startswith("overwrite_"):
        subject = f"the permissions of {getattr(entry.extra, "mention", None) or "someone"} in {target}"
    elif action.startswith("stage_instance_"):
        subject = f"the stage in <#{channel.id}>" if channel else "a stage"
    elif action.startswith("scheduled_event_"):
        subject = f"the event {target}"
    elif action.startswith("app_command_permission_"):
        subject = f"the command permissions of {target}"
    elif action.startswith("automod_rule_"):
        subject = f"the AutoMod rule {target}"
    elif action.startswith("onboarding_prompt_"):
        subject = f"the onboarding question {target}"
    elif action.startswith("onboarding_"):
        subject = "the onboarding settings"
    elif action.startswith("home_settings_"):
        subject = "the server guide"
    elif action.endswith(("_create", "_update", "_delete")):
        # The rest are just called what they are, such as a channel or role
        subject = f"the {action.rpartition("_")[0].replace("_", " ")} {target}"
    else:
        # Discord sometimes adds new types before discord.py knows what they are
        subject = f"something unknown ({action.replace("_", " ")})"

    if action.startswith("overwrite_"):
        embed = Embeds.info(f"<@{entry.user_id}> changed {subject}.")
    elif action.endswith("_create"):
        embed = Embeds.success(f"<@{entry.user_id}> created {subject}.")
    elif action.endswith("_delete"):
        embed = Embeds.warning(f"<@{entry.user_id}> deleted {subject}.")
    else:
        embed = Embeds.info(f"<@{entry.user_id}> updated {subject}.")

    _add_changes(embed, entry.guild, changes)

    if entry.reason:
        embed.add_field(name="Reason", value=shorten(entry.reason, 1024), inline=False)

    embed.set_footer(text=f"User ID: {entry.user_id}{f" | Target ID: {target_id}" if target_id else ""}")

    return embed

# ================
# INTERNAL HELPERS
# ================

# Turns a value from discord.py into something that can be saved
def _simplify(value):
    # Things like verification levels are secretly a tuple with a name
    if isinstance(value, tuple) and hasattr(value, "name"):
        return value.name
    elif isinstance(value, (list, tuple)):
        return [_simplify(item) for item in value]
    elif isinstance(value, discord.Permissions):
        return [name for name, allowed in value if allowed]
    elif isinstance(value, discord.PermissionOverwrite):
        return {name: allowed for name, allowed in value if allowed is not None}
    elif isinstance(value, discord.AutoModTrigger):
        return value.to_metadata_dict()
    elif isinstance(value, discord.Asset):
        return value.key
    elif isinstance(value, discord.PartialEmoji):
        return value.id or value.name

    # Everything else that isn't text or a number has an ID, such as channels & roles
    return getattr(value, "id", value)

# Mentions whatever an entry is about, or uses its name if it can't be mentioned
def _describe_target(entry: discord.AuditLogEntry, target_id: int | None, changes: dict) -> str:
    if target_id and (not entry.action.name.endswith("_delete") or entry.action.name.startswith("overwrite_")):
        if entry.action.target_type in ("channel", "thread"):
            return f"<#{target_id}>"
        elif entry.action.target_type == "role":
            return f"<@&{target_id}>"

    # Invites have a code instead of a name, and onboarding questions have a title
    for key in ("name", "code", "title"):
        old, new = changes.get(key) or [None, None]

        if new or old:
            return f"**{discord.utils.escape_markdown(str(new or old))}**"

    # Fall back to whatever discord.py knows about it
    try:
        name = getattr(entry.target, "name", None)
    except Exception:
        name = None

    return f"**{discord.utils.escape_markdown(name or str(target_id))}**"

# Adds a field listing everything that changed
def _add_changes(embed: discord.Embed, guild: discord.Guild, changes: dict):
    lines = []

    for key, (old, new) in changes.items():
        # Skip anything that was left empty, or only means something to Discord
        if key in ("id", "guild", "application_id") or old == new or (not old and not new):
            continue

        name = key.replace("_", " ").capitalize()

        if isinstance(old, list) or isinstance(new, list):
            # Lists are only readable as what was added to & removed from them
            added = [f"+{_format_value(guild, item)}" for item in new or [] if item not in (old or [])]
            removed = [f"-{_format_value(guild, item)}" for item in old or [] if item not in (new or [])]
            lines.append(f"**{name}:** {", ".join(added + removed) or "Reordered"}")
        elif old in (None, ""):
            lines.append(f"**{name}:** {_format_value(guild, new)}")
        else:
            lines.append(f"**{name}:** {_format_value(guild, old)} → {_format_value(guild, new)}")

    if lines:
        embed.add_field(name="Details", value=shorten("\n".join(lines), 1024), inline=False)

# Turns a value into text, mentioning whatever it's the ID of if possible
def _format_value(guild: discord.Guild, value) -> str:
    if value in (None, "", []):
        return "None"
    elif isinstance(value, bool):
        return "Yes" if value else "No"
    elif isinstance(value, datetime.datetime):
        return f"<t:{int(value.timestamp())}:f>"
    elif isinstance(value, list):
        return " ".join(_format_value(guild, item) for item in value)
    elif isinstance(value, dict):
        return f"({", ".join(f"{_format_value(guild, name)}: {_format_value(guild, item)}" for name, item in value.items())})"
    elif isinstance(value, int) and guild.get_role(value):
        return f"<@&{value}>"
    elif isinstance(value, int) and guild.get_channel_or_thread(value):
        return f"<#{value}>"
    elif isinstance(value, int) and guild.get_member(value):
        return f"<@{value}>"
    elif value == "read_messages":
        # discord.py still uses the old name for this permission
        return "view channel"

    return shorten(discord.utils.escape_markdown(str(value)), 200)
