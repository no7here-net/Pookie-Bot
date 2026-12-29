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

# Listens for Discord & bot events and passes them to utilities/logs.py
# - Messages & DMs (sent, edited, deleted)
# - Voice activity & sessions
# - Reactions & poll votes
# - Commands, buttons & modals
# - Members & profiles
# - Moderation & server changes (through Discord's audit log, as that's the only place that says who did something)
# - Media
# - Admin commands for viewing & removing what has been saved
# - Catching up on messages missed whilst offline

import asyncio
import datetime
import io
import json
import re
import time
import discord

from discord import app_commands
from discord.ext import commands, tasks

from utilities import logs, media
from utilities.output import Logger
from utilities.config import config
from utilities.embeds import Embeds
from utilities.helpers import is_admin
from utilities.interactions import MediaButton, create_media_view, send_media
from utilities.stats import clear_cache

# Catching up starts this far before the last known message, as messages aren't always saved in the exact order they were sent
_CATCH_UP_OVERLAP = 300

# A voice session carries on if the bot was gone for less than this many seconds and the person is still in the same channel
_SESSION_GAP = 300

# Voice states worth logging, along with what to call them when they switch on & off
_VOICE_STATES = {
    "self_mute": ("self_mute", "self_unmute"),
    "self_deaf": ("self_deafen", "self_undeafen"),
    "mute": ("server_mute", "server_unmute"),
    "deaf": ("server_deafen", "server_undeafen"),
    "self_stream": ("stream_start", "stream_stop"),
    "self_video": ("camera_on", "camera_off"),
    "suppress": ("suppress", "unsuppress")
}

# Voice events worth posting & how to describe them. Muting & deafening yourself is only saved, as it happens constantly
_VOICE_POSTS = {
    "join": "joined <#{new}>",
    "leave": "left <#{old}>",
    "move": "moved from <#{old}> to <#{new}>",
    "stream_start": "started streaming in <#{new}>",
    "stream_stop": "stopped streaming in <#{new}>",
    "camera_on": "turned on their camera in <#{new}>",
    "camera_off": "turned off their camera in <#{new}>",
    "server_mute": "was server muted in <#{new}>",
    "server_unmute": "was server unmuted in <#{new}>",
    "server_deafen": "was server deafened in <#{new}>",
    "server_undeafen": "was server undeafened in <#{new}>"
}

# Audit log entries that count as moderation & how to describe them
_MODERATION_POSTS = {
    "kick": "{actor} kicked {target}.",
    "ban": "{actor} banned {target}.",
    "unban": "{actor} unbanned {target}.",
    "member_prune": "{actor} pruned {count} inactive members.",
    "member_update": "{actor} updated {target}.",
    "member_role_update": "{actor} changed the roles of {target}.",
    "member_move": "{actor} moved {count} member(s) to {channel}.",
    "member_disconnect": "{actor} disconnected {count} member(s) from voice.",
    "bot_add": "{actor} added the bot {target}.",
    "message_delete": "{actor} deleted {count} message(s) from {target} in {channel}.",
    "message_bulk_delete": "{actor} bulk deleted {count} messages in {target_channel}.",
    "message_pin": "{actor} pinned a message from {target} in {channel}.",
    "message_unpin": "{actor} unpinned a message from {target} in {channel}.",
    "automod_block_message": "AutoMod blocked a message from {target} in {channel}.",
    "automod_flag_message": "AutoMod flagged a message from {target} in {channel}.",
    "automod_timeout_member": "AutoMod timed out {target}.",
    "automod_quarantine_user": "AutoMod quarantined {target}."
}

# What each type of server change is called. Anything not listed here or under moderation is still logged, just by its name in the audit log
_SERVER_POSTS = {
    "guild": "the server settings",
    "channel": "the channel {target}",
    "overwrite": "the permissions of {extra} in {target}",
    "role": "the role {target}",
    "invite": "the invite {target}",
    "webhook": "the webhook {target}",
    "emoji": "the emoji {target}",
    "sticker": "the sticker {target}",
    "soundboard_sound": "the soundboard sound {target}",
    "integration": "the integration {target}",
    "stage_instance": "the stage in {channel}",
    "scheduled_event": "the event {target}",
    "thread": "the thread {target}",
    "app_command_permission": "the command permissions of {target}",
    "automod_rule": "the AutoMod rule {target}",
    "onboarding_prompt": "the onboarding question {target}",
    "onboarding": "the onboarding settings",
    "home_settings": "the server guide"
}

# Changes that aren't worth posting, as they're either duplicates of another one or only mean something to Discord
_IGNORED_CHANGES = ("id", "color", "secondary_color", "tertiary_color", "expire_behavior", "guild", "application_id")

class Logs(commands.Cog):
    logs_group = app_commands.Group(name="logs", description="View & manage everything Pookie Bot has logged.")

    def __init__(self, bot):
        self.bot = bot

        # Message ID to catch up from on start-up, read before connecting as new messages would move it
        self.catch_up_point = None
        self.catch_up_lock = asyncio.Lock()

        # When the connection to Discord dropped, or None whilst connected
        self.disconnected_at = None

        # Voice events are handled one at a time, so quickly leaving after joining can't be saved the wrong way round
        self.voice_lock = asyncio.Lock()

        # Starts retrying events the database missed when cog starts
        self.unsaved_retry.start()

        # Starts keeping voice sessions up to date when cog starts
        self.session_refresher.start()

    async def cog_load(self):
        logs.start_posting(self.bot)
        self.bot.add_dynamic_items(MediaButton)
        self.catch_up_point = await logs.fetch_catch_up_point()
        await media.start(self.bot)

    async def cog_unload(self):
        self.unsaved_retry.cancel()
        self.session_refresher.cancel()
        await media.stop()

    # Everything in this module is for bot admins only
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not is_admin(interaction.user.id):
            raise app_commands.CheckFailure("Not a bot admin.")

        return True

    # ==============
    # ADMIN COMMANDS
    # ==============

    @logs_group.command(name="status", description="Check how logging is doing.")
    async def status(self, interaction: discord.Interaction):
        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True)

        lines = [f"**Events waiting for the database:** {logs.count_unsaved()}"]

        if media.is_enabled():
            result = await media.fetch_status()
            history, files = result.get("history"), result.get("files")
            uploaded, uploaded_size = files.get("uploaded", (0, 0))

            lines += [
                f"**Media waiting to download:** {history.get("pending", 0)}",
                f"**Media waiting to upload:** {files.get("cached", (0, 0))[0]}",
                f"**Media that couldn't be saved:** {history.get("failed", 0)}",
                f"**Files in Backblaze:** {uploaded} ({uploaded_size / 1024 ** 3:.2f} GB)",
                f"**Cache used:** {result.get("cache_used") / 1024 ** 2:.0f} MB of {result.get("cache_limit") / 1024 ** 2:.0f} MB"
            ]
        else:
            lines.append("**Media:** Not being saved, as Backblaze isn't set up.")

        embed = Embeds.info("\n".join(lines))
        await interaction.followup.send(embed=embed, ephemeral=True)

    @logs_group.command(name="media", description="View the saved media from a message, even if it has been deleted.")
    @app_commands.describe(message="Link to or ID of the message.")
    async def view_media(self, interaction: discord.Interaction, message: str):
        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True)

        message_id = self._parse_message_id(message)

        if not message_id:
            embed = Embeds.error("That isn't a valid message link or ID.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        await send_media(interaction, "message", message_id)

    @logs_group.command(name="purge", description="Permanently remove all saved media from a message & refuse it if it's posted again.")
    @app_commands.describe(message="Link to or ID of the message.", confirm="This can't be undone, and applies to every message the same files were posted in.")
    async def purge(self, interaction: discord.Interaction, message: str, confirm: bool):
        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True)

        message_id = self._parse_message_id(message)

        if not message_id or not confirm:
            embed = Embeds.error("Nothing was purged, as you didn't confirm." if message_id else "That isn't a valid message link or ID.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        count = await media.purge_message(message_id, interaction.user.id)

        if not count:
            embed = Embeds.error("There is no saved media for that message.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        Logger.info(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) purged {count} file(s) from a message (Message ID: {message_id}).")
        embed = Embeds.success(f"{count} file(s) are being removed from Backblaze, and will be refused if they're posted again. The message itself hasn't been deleted from Discord.")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @logs_group.command(name="delete_user", description="Permanently delete everything logged about someone, besides moderation logs.")
    @app_commands.describe(user="Whose data to delete.", confirm="This can't be undone.")
    async def delete_user(self, interaction: discord.Interaction, user: discord.User, confirm: bool):
        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True)

        if not confirm:
            embed = Embeds.error("Nothing was deleted, as you didn't confirm.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        deleted = await logs.delete_user(user.id)
        deleted += await media.delete_user(user.id)
        clear_cache()

        Logger.info(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) deleted all data logged about \"{user.name}\" (ID: {user.id}).")
        embed = Embeds.success(f"Deleted {deleted} entries about <@{user.id}>. Anything already posted to a log channel has to be deleted by hand.")
        await interaction.followup.send(embed=embed, ephemeral=True)

    # ==========
    # CONNECTION
    # ==========

    # Runs on start-up, and again whenever Discord couldn't resume the last connection, meaning events were missed
    @commands.Cog.listener()
    async def on_ready(self):
        point = self.catch_up_point

        if self.disconnected_at:
            dropped = discord.utils.time_snowflake(self.disconnected_at)
            point = min(point, dropped) if point else dropped

        self.disconnected_at = None
        self.catch_up_point = None

        # Anything still waiting has to be saved first, or the open voice sessions would be out of date
        await logs.retry_unsaved()

        for server_config in config.get("servers") or []:
            guild = self.bot.get_guild(server_config.get("guild_id"))

            if guild:
                await self._check_channels(guild)
                await self._sync_sessions(guild)

        await self._catch_up(point)

        # Last, as saving everyone's profile picture isn't urgent
        for server_config in config.get("servers") or []:
            guild = self.bot.get_guild(server_config.get("guild_id"))

            if guild:
                await media.snapshot_avatars(guild)

    @commands.Cog.listener()
    async def on_disconnect(self):
        # Fires on every failed attempt to reconnect too, so only the first one counts
        if self.disconnected_at is None:
            self.disconnected_at = discord.utils.utcnow()
            Logger.warning("Lost connection to Discord. Reconnecting.")

    # Discord sends everything that was missed when a connection resumes, so there is nothing to catch up on
    @commands.Cog.listener()
    async def on_resumed(self):
        self.disconnected_at = None
        Logger.info("Connection to Discord resumed.")

    # ========
    # MESSAGES
    # ========

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        await self._handle_message(message)

    # Uses the raw event, as the normal one only fires for messages the bot still has in memory
    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent):
        message = payload.message

        if not logs.is_logged(logs.get_guild_id(message), payload.channel_id):
            return

        saved = await self._fetch_saved(message.id, payload.cached_message)
        extras = json.loads(logs.get_extras(message) or "{}")

        # Link previews usually arrive here rather than with the message. Anything already queued is ignored
        await media.queue_message(message)

        # Without an older version to compare to, the only sign of a real edit is that it only just happened
        if not saved and message.edited_at and (discord.utils.utcnow() - message.edited_at).total_seconds() > 60:
            return

        # Discord also sends an edit when it adds a link preview, or when a message is pinned
        if message.edited_at and self._is_edited(message, saved, extras):
            await logs.save_edit(message)

            # Bots edit their own messages constantly, so those are only saved
            if not message.author.bot:
                self._post_edit(message, saved)
        elif saved and extras != saved.get("extras"):
            await logs.save_extras(message)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        if not logs.is_logged(payload.guild_id, payload.channel_id):
            return

        saved = await self._handle_deletion(payload.message_id, payload.guild_id, payload.channel_id, payload.cached_message)
        self._post_deletion(payload, saved)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent):
        if not logs.is_logged(payload.guild_id, payload.channel_id):
            return

        cached = {message.id: message for message in payload.cached_messages}

        lines = []

        for message_id in sorted(payload.message_ids):
            saved = await self._handle_deletion(message_id, payload.guild_id, payload.channel_id, cached.get(message_id))
            sent_at = f"{discord.utils.snowflake_time(message_id):%Y-%m-%d %H:%M:%S} UTC"

            if saved:
                lines.append(f"[ {sent_at} ] [ User ID: {saved.get("user_id")} ] [ Message ID: {message_id} ]\n{self._describe_message(saved)}\n")
            else:
                lines.append(f"[ {sent_at} ] [ Message ID: {message_id} ]\nThis message was never logged.\n")

        # Too many to show in an embed, so attach them all as a file
        embed = Embeds.warning(f"{len(lines)} messages were bulk deleted in <#{payload.channel_id}>.")
        file = discord.File(io.BytesIO("\n".join(lines).encode()), filename="deleted_messages.txt")
        logs.post("messages", embed, payload.guild_id, file=file)

    # ========
    # PROFILES
    # ========

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if not logs.is_logged(member.guild.id):
            return

        await logs.save_event("members", "join", member.guild.id, member.id, details={"username": member.name, "created_at": member.created_at, "is_bot": member.bot})
        await media.queue_avatars(member)

        embed = Embeds.success(f"<@{member.id}> joined the server. Their account was created <t:{int(member.created_at.timestamp())}:R>.")
        self._post_member(member, embed)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        if not logs.is_logged(member.guild.id):
            return

        roles = [role for role in member.roles if not role.is_default()]
        await logs.save_event("members", "leave", member.guild.id, member.id, details={"username": member.name, "joined_at": member.joined_at, "roles": [role.id for role in roles]})

        embed = Embeds.warning(f"<@{member.id}> left the server{f", after joining <t:{int(member.joined_at.timestamp())}:R>" if member.joined_at else ""}.")

        if roles:
            embed.add_field(name="Roles", value=logs.shorten(" ".join(role.mention for role in roles), 1024), inline=False)
        self._post_member(member, embed)

    # Changes that only apply to one server
    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if not logs.is_logged(after.guild.id):
            return

        if before.nick != after.nick:
            await self._handle_profile_change(after, "nickname", before.nick, after.nick, after.guild.id)

        if before.guild_avatar != after.guild_avatar:
            await media.queue_avatars(after)
            await self._handle_profile_change(after, "server_avatar", before.guild_avatar, after.guild_avatar, after.guild.id)

        if before.premium_since != after.premium_since:
            action = "boost_start" if after.premium_since else "boost_stop"
            await logs.save_event("members", action, after.guild.id, after.id)

            embed = Embeds.info(f"<@{after.id}> {"started" if after.premium_since else "stopped"} boosting the server.")
            self._post_member(after, embed)

        # Only saved, as the audit log posts this along with who did it
        if before.roles != after.roles:
            added = [role for role in after.roles if role not in before.roles]
            removed = [role for role in before.roles if role not in after.roles]
            await logs.save_event("members", "roles", after.guild.id, after.id, details={"added": [role.id for role in added], "removed": [role.id for role in removed]})

    # Changes that apply everywhere on Discord
    @commands.Cog.listener()
    async def on_user_update(self, before: discord.User, after: discord.User):
        if before.name != after.name:
            await self._handle_profile_change(after, "username", before.name, after.name)

        if before.global_name != after.global_name:
            await self._handle_profile_change(after, "display_name", before.global_name, after.global_name)

        if before.avatar != after.avatar:
            await media.queue_avatars(after)
            await self._handle_profile_change(after, "avatar", before.avatar, after.avatar)

    # ==========
    # MODERATION
    # ==========

    # Requires the View Audit Log permission
    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry):
        if not logs.is_logged(entry.guild.id):
            return

        action = entry.action.name
        target_id = getattr(entry, "_target_id", None)
        category = "moderation" if action in _MODERATION_POSTS else "server"

        # People changing their own nickname aren't moderating, and it's already logged as a profile change
        if action == "member_update" and entry.user_id == target_id:
            return

        # Discord adds new kinds of changes that discord.py can't always read, which shouldn't stop the rest from being logged
        try:
            changes = {key: [self._describe_change(getattr(entry.before, key, None)), self._describe_change(value)] for key, value in entry.after}
        except Exception as e:
            changes = {}
            Logger.warning(f"Failed to read what changed in an audit log entry (ID: {entry.id}). Check log.", str(e) or type(e).__name__)

        channel = getattr(entry.extra, "channel", None)
        count = getattr(entry.extra, "count", None) or getattr(entry.extra, "members_removed", None)

        details = {
            "reason": entry.reason,
            "changes": changes,
            "channel_id": channel.id if channel else None,
            "count": count,
            "message_id": getattr(entry.extra, "message_id", None),
            "rule": getattr(entry.extra, "automod_rule_name", None)
        }

        # Only moderation is about a person, so for anything else the target goes with the details instead
        if category == "server":
            details["target_id"] = target_id

        user_id = target_id if category == "moderation" else None
        is_new = await logs.save_event(category, action, entry.guild.id, user_id, entry.user_id, details, entry.id)

        if not is_new:
            return

        if category == "moderation":
            self._post_moderation(entry, action, target_id, changes, channel, count)
        else:
            self._post_server_change(entry, action, target_id, changes)

    # =====
    # VOICE
    # =====

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
        if not logs.is_logged(member.guild.id):
            return

        # Taken before waiting for the lock, as discord.py updates the voice state in place if something else happens in the meantime
        now = logs.utc_now()
        actions = self._get_voice_actions(before, after)
        old_channel, new_channel = before.channel, after.channel

        async with self.voice_lock:
            for action in actions:
                # Someone leaving has no current channel, so use the one they left
                channel = new_channel or old_channel
                await logs.save("voice", (member.id, member.guild.id, channel.id, action, now))

                if action in _VOICE_POSTS:
                    details = _VOICE_POSTS[action].format(old=old_channel.id if old_channel else None, new=channel.id)
                    embed = Embeds.info(f"<@{member.id}> {details}.")
                    embed.set_footer(text=f"User ID: {member.id}")
                    logs.post("voice", embed, member.guild.id)

            if old_channel != new_channel:
                await logs.close_session(member.guild.id, member.id, now)

                if new_channel:
                    await logs.open_session(member.guild.id, member.id, new_channel.id, now)

    # =================
    # REACTIONS & POLLS
    # =================

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        await self._handle_reaction(payload, "add", payload.emoji, payload.user_id, payload.burst)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent):
        await self._handle_reaction(payload, "remove", payload.emoji, payload.user_id, payload.burst)

    # Someone removed every reaction from a message. Discord doesn't say who
    @commands.Cog.listener()
    async def on_raw_reaction_clear(self, payload: discord.RawReactionClearEvent):
        await self._handle_reaction(payload, "clear")

    # Someone removed every reaction of one emoji from a message
    @commands.Cog.listener()
    async def on_raw_reaction_clear_emoji(self, payload: discord.RawReactionClearEmojiEvent):
        await self._handle_reaction(payload, "clear_emoji", payload.emoji)

    @commands.Cog.listener()
    async def on_raw_poll_vote_add(self, payload: discord.RawPollVoteActionEvent):
        await self._handle_vote(payload, "add")

    @commands.Cog.listener()
    async def on_raw_poll_vote_remove(self, payload: discord.RawPollVoteActionEvent):
        await self._handle_vote(payload, "remove")

    # ========
    # COMMANDS
    # ========

    # Saved as soon as it arrives, so a command that crashes the bot still leaves a trace
    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if not logs.is_logged(interaction.guild_id):
            return

        if interaction.type is discord.InteractionType.application_command:
            interaction.extras["started"] = time.monotonic()
            await self._save_command("command_start", interaction, "started")

        # Buttons, menus & modals don't report back when they finish, so only being used is saved
        elif interaction.type in (discord.InteractionType.component, discord.InteractionType.modal_submit):
            await self._save_command("command_start", interaction, "used")

    @commands.Cog.listener()
    async def on_app_command_completion(self, interaction: discord.Interaction, command: app_commands.Command | app_commands.ContextMenu):
        await self._handle_command_result(interaction, "completed")

    # Sent by the command error handler in index.py
    @commands.Cog.listener()
    async def on_app_command_failure(self, interaction: discord.Interaction, status: str, error: str):
        await self._handle_command_result(interaction, status, error)

    # =====
    # TASKS
    # =====

    # Saves events that were kept in the local file whilst the database was down
    @tasks.loop(seconds=10)
    async def unsaved_retry(self):
        try:
            await logs.retry_unsaved()
        except Exception as e:
            Logger.warning("A critical error occurred whilst saving waiting events, but was caught by the global task exception capture to prevent the task stopping.", str(e), task=True)

    # Marks everyone in voice as still being there, so if the bot crashes their session can be closed at the right time
    @tasks.loop(seconds=60)
    async def session_refresher(self):
        try:
            # What the bot remembers can't be trusted whilst it's disconnected
            if self.disconnected_at:
                return

            for server_config in config.get("servers") or []:
                guild = self.bot.get_guild(server_config.get("guild_id"))

                if guild:
                    await logs.refresh_sessions(guild.id, list(self._get_voice_members(guild).items()))
        except Exception as e:
            Logger.warning("A critical error occurred whilst refreshing voice sessions, but was caught by the global task exception capture to prevent the task stopping.", str(e), task=True)

    # Ensure bot & cache is ready first before task starts
    @session_refresher.before_loop
    async def before_session_refresher(self):
        await self.bot.wait_until_ready()

    # ================
    # INTERNAL HELPERS
    # ================

    # Warns about log channels that can't be found, or that people other than bot admins can see
    async def _check_channels(self, guild: discord.Guild):
        for channel_id in {channel_id for channel_id in logs.get_log_channels(guild.id).values() if channel_id}:
            try:
                # Archived threads have to be fetched, as Discord only lists the active ones
                channel = guild.get_channel_or_thread(channel_id) or await guild.fetch_channel(channel_id)
            except Exception as e:
                Logger.warning(f"Log channel (ID: {channel_id}) could not be found in \"{guild.name}\" (ID: {guild.id}). Check log.", str(e))
                continue

            # Includes anyone with the Administrator permission, as they can see every channel no matter what
            viewers = [member.name for member in guild.members if member != guild.me and not is_admin(member.id) and channel.permissions_for(member).view_channel]

            if viewers:
                names = ", ".join(f"\"{name}\"" for name in viewers[:5]) + (f" & {len(viewers) - 5} more" if len(viewers) > 5 else "")
                Logger.warning(f"Log channel \"{channel.name}\" (ID: {channel_id}) can be seen by people who aren't bot admins: {names}.")

    # Accepts a link to a message or just its ID. The message ID is always the last part of a link
    def _parse_message_id(self, value: str) -> int | None:
        match = re.fullmatch(r"(?:https://\S+/)?(\d{15,20})", value.strip())

        return int(match[1]) if match else None

    # Shared by new messages and ones found whilst catching up. Returns whether the message is new
    async def _handle_message(self, message: discord.Message) -> bool:
        if not logs.is_logged(logs.get_guild_id(message), message.channel.id):
            return False

        is_new = await logs.save_message(message)

        if is_new:
            await media.queue_message(message)

            if logs.get_guild_id(message) is None:
                await self._post_dm(message)

        return is_new

    # Fetches the last known version of a message, using the bot's memory if it isn't in the database or that can't be reached
    async def _fetch_saved(self, message_id: int, cached: discord.Message | None) -> dict | None:
        saved = await logs.fetch_message(message_id)

        if saved or not cached:
            return saved

        return {
            "user_id": cached.author.id,
            "content": logs.get_content(cached),
            "extras": json.loads(logs.get_extras(cached) or "{}"),
            "is_bot": cached.author.bot
        }

    # Saves a deletion, returning the last known version of the message if there is one
    async def _handle_deletion(self, message_id: int, guild_id: int | None, channel_id: int, cached: discord.Message | None) -> dict | None:
        saved = await self._fetch_saved(message_id, cached)

        # An ID of 0 means nobody knows who sent it
        await logs.save_deletion(message_id, guild_id, channel_id, saved["user_id"] if saved else 0, saved["is_bot"] if saved else False)

        return saved

    # Text of a saved message, along with the names of anything attached to it
    def _describe_message(self, saved: dict) -> str:
        extras = saved.get("extras") or {}
        lines = [saved.get("content")] if saved.get("content") else []

        lines += [f"Attachment: {a["filename"]}" for a in extras.get("attachments", [])]
        lines += [f"Sticker: {sticker["name"]}" for sticker in extras.get("stickers", [])]

        if extras.get("poll"):
            lines.append(f"Poll: {extras["poll"]["question"]}")

        # Mostly messages from bots, which are often nothing but an embed
        if not lines:
            lines += [embed.get("description") or embed.get("title") or "Embed" for embed in extras.get("embeds", [])]

        return "\n".join(lines) or "No text."

    # Adds the button for viewing media, if a message has any
    def _get_media_view(self, message_id: int, extras: dict | None) -> discord.ui.View | None:
        if not media.is_enabled() or not any((extras or {}).get(key) for key in ("attachments", "stickers", "embeds")):
            return None

        return create_media_view("message", message_id)

    def _post_edit(self, message: discord.Message, saved: dict | None):
        guild_id = logs.get_guild_id(message)
        old = self._describe_message(saved) if saved else "Unknown, as it was sent before logging started."
        new = self._describe_message({"content": logs.get_content(message), "extras": json.loads(logs.get_extras(message) or "{}")})

        embed = Embeds.info(f"<@{message.author.id}> edited [a message]({message.jump_url}) in {"a DM" if guild_id is None else f"<#{message.channel.id}>"}.")
        embed.add_field(name="Before", value=logs.shorten(old, 1024), inline=False)
        embed.add_field(name="After", value=logs.shorten(new, 1024), inline=False)
        embed.set_footer(text=f"User ID: {message.author.id} | Message ID: {message.id}")

        logs.post("bot" if guild_id is None else "messages", embed, guild_id)

    def _post_deletion(self, payload: discord.RawMessageDeleteEvent, saved: dict | None):
        place = "a DM" if payload.guild_id is None else f"<#{payload.channel_id}>"

        if saved:
            embed = Embeds.warning(f"A message from <@{saved.get("user_id")}> was deleted in {place}.\n\n{logs.shorten(self._describe_message(saved), 3500)}")
            embed.set_footer(text=f"User ID: {saved.get("user_id")} | Message ID: {payload.message_id}")
        else:
            embed = Embeds.warning(f"A message was deleted in {place}, but it was sent before logging started.")
            embed.set_footer(text=f"Message ID: {payload.message_id}")

        view = self._get_media_view(payload.message_id, saved.get("extras") if saved else None)
        logs.post("bot" if payload.guild_id is None else "messages", embed, payload.guild_id, view=view)

    async def _post_dm(self, message: discord.Message):
        extras = json.loads(logs.get_extras(message) or "{}")
        content = logs.shorten(self._describe_message({"content": logs.get_content(message), "extras": extras}), 3500)

        # Discord doesn't always say who the other person is, so the bot's own messages might only have the channel
        if message.author.id == self.bot.user.id:
            recipient = getattr(message.channel, "recipient", None)
            title = f"Sent a DM to {f"<@{recipient.id}>" if recipient else "someone"}."
        else:
            title = f"Received a DM from <@{message.author.id}>."

        embed = Embeds.info(f"{title}\n\n{content}")
        embed.set_footer(text=f"User ID: {message.author.id} | Channel ID: {message.channel.id} | Message ID: {message.id}")

        logs.post("bot", embed, view=self._get_media_view(message.id, extras))

    # Whether someone actually changed a message, rather than Discord updating it
    def _is_edited(self, message: discord.Message, saved: dict | None, extras: dict) -> bool:
        if not saved or logs.get_content(message) != saved.get("content"):
            return True

        old_extras = saved.get("extras") or {}

        if [a["id"] for a in extras.get("attachments", [])] != [a["id"] for a in old_extras.get("attachments", [])]:
            return True

        # Only bots can edit embeds themselves, for anyone else it's just a link preview
        return message.author.bot and extras.get("embeds") != old_extras.get("embeds")

    # Works out what changed in someone's voice state
    def _get_voice_actions(self, before: discord.VoiceState, after: discord.VoiceState) -> list:
        actions = []

        if before.channel != after.channel:
            if not before.channel:
                actions.append("join")
            elif not after.channel:
                actions.append("leave")
            else:
                actions.append("move")

        # Joining already muted or leaving isn't the same as switching something on or off
        if not before.channel or not after.channel:
            return actions

        for name, (on, off) in _VOICE_STATES.items():
            old, new = getattr(before, name), getattr(after, name)

            if old != new:
                actions.append(on if new else off)

        return actions

    # Everyone currently in voice, as user ID to channel ID
    def _get_voice_members(self, guild: discord.Guild) -> dict:
        return {user_id: channel.id for channel in [*guild.voice_channels, *guild.stage_channels] for user_id in channel.voice_states}

    # Matches the saved voice sessions with who is actually in voice, as people may have joined or left whilst the bot was offline
    async def _sync_sessions(self, guild: discord.Guild):
        async with self.voice_lock:
            sessions = await logs.fetch_open_sessions(guild.id)

            # Can't be checked right now, so leave them alone
            if sessions is None:
                return

            now = logs.utc_now()
            members = self._get_voice_members(guild)

            for user_id, channel_id, last_seen_at in sessions:
                if members.get(user_id) == channel_id and (now - last_seen_at).total_seconds() < _SESSION_GAP:
                    del members[user_id]
                else:
                    # Close it when they were last seen, rather than counting time nobody can vouch for
                    await logs.close_session(guild.id, user_id, last_seen_at)

            for user_id, channel_id in members.items():
                await logs.open_session(guild.id, user_id, channel_id, now)

    # Saves & posts a change to someone's profile. Without a server it's posted to every one they are in
    async def _handle_profile_change(self, user: discord.User | discord.Member, field: str, before, after, guild_id: int = None):
        guilds = [guild for guild in user.mutual_guilds if logs.is_logged(guild.id) and guild_id in (None, guild.id)]

        if not guilds:
            return

        is_avatar = field in ("avatar", "server_avatar")

        # The link to a profile picture might stop working, but the key matches the filename of the saved copy
        old, new = (before.key if before else None, after.key if after else None) if is_avatar else (before, after)
        await logs.save_event("profiles", field, guild_id, user.id, details={"before": old, "after": new})

        name = {"avatar": "profile picture", "server_avatar": "server profile picture"}.get(field, field.replace("_", " "))
        embed = Embeds.info(f"<@{user.id}> changed their {name}.")
        embed.set_footer(text=f"User ID: {user.id}")

        if is_avatar:
            embed.set_thumbnail(url=user.display_avatar.url)
        else:
            embed.add_field(name="Before", value=discord.utils.escape_markdown(before or "None"))
            embed.add_field(name="After", value=discord.utils.escape_markdown(after or "None"))

        for guild in guilds:
            view = create_media_view("user", user.id) if is_avatar and media.is_enabled() else None
            logs.post("members", embed.copy(), guild.id, view=view)

    def _post_member(self, member: discord.Member, embed: discord.Embed):
        embed.set_footer(text=f"Username: {member.name} | User ID: {member.id}")
        embed.set_thumbnail(url=member.display_avatar.url)
        logs.post("members", embed, member.guild.id)

    def _add_role_fields(self, embed: discord.Embed, added: list, removed: list):
        for name, roles in (("Added", added), ("Removed", removed)):
            if roles:
                embed.add_field(name=name, value=logs.shorten(" ".join(f"<@&{role.id}>" for role in roles), 1024), inline=False)

    # Turns the value of an audit log change into something that can be saved & read
    def _describe_change(self, value):
        # discord.py's enums are secretly tuples, so these have to be checked before actual lists
        if isinstance(value, tuple) and hasattr(value, "name"):
            return value.name

        if isinstance(value, (list, tuple)):
            return [self._describe_change(item) for item in value]

        # Permissions can only be compared by name later on if they're kept as they are
        if isinstance(value, discord.Permissions):
            return [name for name, allowed in value if allowed]

        if isinstance(value, discord.PermissionOverwrite):
            return {name: allowed for name, allowed in value if allowed is not None}

        if isinstance(value, discord.AutoModTrigger):
            return value.to_metadata_dict()

        if isinstance(value, discord.Asset):
            return value.key

        return getattr(value, "id", value)

    def _post_moderation(self, entry: discord.AuditLogEntry, action: str, target_id: int | None, changes: dict, channel, count: int | None):
        description = _MODERATION_POSTS[action].format(
            actor=f"<@{entry.user_id}>",
            target=f"<@{target_id}>",
            target_channel=f"<#{target_id}>",
            channel=f"<#{channel.id}>" if channel else "an unknown channel",
            count=count
        )

        embed = Embeds.warning(description) if action in ("kick", "ban", "member_prune", "bot_add") or action.startswith("automod") else Embeds.info(description)

        # Discord lists added roles under after & removed ones under before
        if action == "member_role_update":
            self._add_role_fields(embed, getattr(entry.after, "roles", []), getattr(entry.before, "roles", []))

        elif action == "member_update":
            names = {"nick": "Nickname", "mute": "Server muted", "deaf": "Server deafened", "timed_out_until": "Timed out until"}

            for key, (old, new) in changes.items():
                if key == "timed_out_until":
                    old, new = (f"<t:{int(value.timestamp())}:f>" if value else "None" for value in (old, new))
                embed.add_field(name=names.get(key, key), value=logs.shorten(f"{old} → {new}", 1024), inline=False)

        if getattr(entry.extra, "automod_rule_name", None):
            embed.add_field(name="Rule", value=entry.extra.automod_rule_name, inline=False)

        # Bans through the bot list the bot itself as the moderator, but the reason says who pressed the button
        if entry.reason:
            embed.add_field(name="Reason", value=logs.shorten(entry.reason, 1024), inline=False)

        embed.set_footer(text=f"Moderator ID: {entry.user_id}{f" | Target ID: {target_id}" if target_id else ""}")
        logs.post("moderation", embed, entry.guild.id)

    def _post_server_change(self, entry: discord.AuditLogEntry, action: str, target_id: int | None, changes: dict):
        name, _, verb = action.rpartition("_")
        verb = {"create": "created", "update": "updated", "delete": "deleted"}.get(verb)
        channel = getattr(entry.extra, "channel", None)

        if verb and name in _SERVER_POSTS:
            # Changing who can see a channel counts as creating, updating & deleting an overwrite, which wouldn't mean much to anyone
            verb = "changed" if name == "overwrite" else verb
            subject = _SERVER_POSTS[name].format(
                target=self._describe_target(entry, target_id, changes, verb == "deleted"),
                extra=getattr(entry.extra, "mention", None) or f"<@&{getattr(entry.extra, "id", 0)}>",
                channel=f"<#{channel.id}>" if channel else "an unknown channel"
            )
        else:
            verb, subject = "did", f"something else ({action.replace("_", " ")})"

        create = {"created": Embeds.success, "deleted": Embeds.warning}.get(verb, Embeds.info)
        embed = create(f"<@{entry.user_id}> {verb} {subject}.")
        lines = []

        for key, (old, new) in changes.items():
            # Nothing was there before something is created or after it's deleted, so skip anything left empty
            if key in _IGNORED_CHANGES or old == new or (not old and not new):
                continue

            lines.append(f"**{key.replace("_", " ").capitalize()}:** {self._compare_change(entry.guild, old, new)}")

        if lines:
            embed.add_field(name="Details", value=logs.shorten("\n".join(lines), 1024), inline=False)

        if entry.reason:
            embed.add_field(name="Reason", value=logs.shorten(entry.reason, 1024), inline=False)

        embed.set_footer(text=f"User ID: {entry.user_id}{f" | Target ID: {target_id}" if target_id else ""}")
        logs.post("server", embed, entry.guild.id)

    # Mentions whatever was changed. Once it's deleted a mention no longer works, so use its old name
    def _describe_target(self, entry: discord.AuditLogEntry, target_id: int | None, changes: dict, is_deleted: bool) -> str:
        kind = entry.action.target_type

        if not is_deleted and target_id and kind in ("channel", "thread"):
            return f"<#{target_id}>"
        if not is_deleted and target_id and kind == "role":
            return f"<@&{target_id}>"

        for key in ("name", "code", "title"):
            name = next((value for value in reversed(changes.get(key, [])) if value), None)

            if name:
                return f"**{discord.utils.escape_markdown(str(name))}**"

        try:
            name = getattr(entry.target, "name", None)
        except Exception:
            name = None

        return f"**{discord.utils.escape_markdown(name)}**" if name else f"**{target_id}**"

    # Shows the difference between two values
    def _compare_change(self, guild: discord.Guild, old, new) -> str:
        # Lists such as permissions are only readable as what was added & removed
        if isinstance(old, list) or isinstance(new, list):
            added = [self._format_change(guild, item) for item in new or [] if item not in (old or [])]
            removed = [self._format_change(guild, item) for item in old or [] if item not in (new or [])]

            return ", ".join([f"+{item}" for item in added] + [f"-{item}" for item in removed]) or "Reordered"

        if old in (None, ""):
            return self._format_change(guild, new)
        if new in (None, ""):
            return f"{self._format_change(guild, old)} → None"

        return f"{self._format_change(guild, old)} → {self._format_change(guild, new)}"

    # Turns a single value into text, with IDs as mentions where possible
    def _format_change(self, guild: discord.Guild, value) -> str:
        if isinstance(value, bool):
            return "Yes" if value else "No"

        if isinstance(value, datetime.datetime):
            return f"<t:{int(value.timestamp())}:f>"

        # Pairs of who a permission applies to & what it's set to
        if isinstance(value, list):
            return " ".join(self._format_change(guild, item) for item in value)
        if isinstance(value, dict):
            return f"({", ".join(f"{"+" if item else "-"}{self._format_change(guild, name)}" if isinstance(item, bool) else f"{self._format_change(guild, name)}: {self._format_change(guild, item) or "None"}" for name, item in value.items())})"

        if isinstance(value, int):
            if guild.get_role(value):
                return f"<@&{value}>"
            if guild.get_channel_or_thread(value):
                return f"<#{value}>"
            if guild.get_member(value):
                return f"<@{value}>"

        # discord.py still uses the old name for this permission
        value = "view_channel" if value == "read_messages" else str(value)

        return logs.shorten(discord.utils.escape_markdown(value), 200)

    # Shared by every type of reaction event. An ID of 0 means Discord didn't say who did it
    async def _handle_reaction(self, payload, action: str, emoji: discord.PartialEmoji = None, user_id: int = 0, is_super: bool = False):
        if not logs.is_logged(payload.guild_id, payload.channel_id):
            return

        # The name is missing if it's a custom emoji that has since been deleted
        name = (emoji.name or "unknown") if emoji else ""
        emoji_id = emoji.id if emoji else None

        await logs.save("reaction", (payload.message_id, user_id, payload.guild_id, payload.channel_id, name, emoji_id, is_super, action, logs.utc_now()))

        if emoji_id:
            await media.queue_emoji(emoji_id, name, emoji.animated)

    async def _handle_vote(self, payload: discord.RawPollVoteActionEvent, action: str):
        if not logs.is_logged(payload.guild_id, payload.channel_id):
            return

        await logs.save("poll", (payload.message_id, payload.user_id, payload.guild_id, payload.channel_id, payload.answer_id, action, logs.utc_now()))

    async def _handle_command_result(self, interaction: discord.Interaction, status: str, error: str = None):
        if not logs.is_logged(interaction.guild_id):
            return

        started = interaction.extras.get("started")
        duration = int((time.monotonic() - started) * 1000) if started else None

        await self._save_command("command_finish", interaction, status, error, duration)

        options = "\n".join(f"**{name}:** {discord.utils.escape_markdown(str(value))}" for name, value in logs.get_command_options(interaction).items())
        create = {"completed": Embeds.success, "failed": Embeds.error}.get(status, Embeds.warning)

        embed = create(f"<@{interaction.user.id}> used `/{logs.get_command_name(interaction)}` in <#{interaction.channel_id}>.{f"\n\n{logs.shorten(options, 2000)}" if options else ""}")
        embed.set_footer(text=f"User ID: {interaction.user.id} | Result: {status}{f" | Took: {duration}ms" if duration is not None else ""}")
        logs.post("bot", embed, interaction.guild_id)

    async def _save_command(self, query: str, interaction: discord.Interaction, status: str, error: str = None, duration: int = None):
        await logs.save(query, (
            interaction.id,
            interaction.user.id,
            interaction.guild_id,
            interaction.channel_id,
            interaction.type.name,
            logs.get_command_name(interaction),
            json.dumps(logs.get_command_options(interaction), ensure_ascii=False),
            status,
            error,
            duration,
            logs.to_utc(interaction.created_at)
        ))

    # Saves every message sent since the given message ID
    async def _catch_up(self, point: int | None):
        # Nothing has been logged before, so there is nothing to catch up on
        if not point:
            return

        async with self.catch_up_lock:
            # Kept in the database until this finishes. If the bot stops halfway, newer messages will already be saved and the gap would otherwise be forgotten
            await logs.save("state", ("catch_up", str(point)))

            started = time.monotonic()
            after = discord.Object(id=max(point - (_CATCH_UP_OVERLAP * 1000 << 22), 0))
            recovered = 0
            failed = False

            for channel in await self._get_readable_channels(after.id):
                try:
                    async for message in channel.history(limit=None, after=after, oldest_first=True):
                        recovered += await self._handle_message(message)
                except Exception as e:
                    failed = True
                    Logger.warning(f"Failed to catch up on messages in channel (ID: {channel.id}). It will be tried again on the next restart. Check log.", str(e))

            if failed:
                # Go back to the same point next time, or reconnecting would start from a later one & leave a gap
                self.catch_up_point = point
            else:
                await logs.save("state_clear", ("catch_up",))

            if recovered:
                Logger.info(f"Caught up on {recovered} messages sent whilst offline in {time.monotonic() - started:.1f}s.")

    # Finds every channel with messages newer than the given ID that the bot is able to read
    async def _get_readable_channels(self, after_id: int) -> list:
        channels = []

        for server_config in config.get("servers") or []:
            guild = self.bot.get_guild(server_config.get("guild_id"))

            if not guild:
                continue

            for channel in [*guild.text_channels, *guild.voice_channels, *guild.stage_channels, *guild.threads]:
                permissions = channel.permissions_for(guild.me)

                if not logs.is_logged(guild.id, channel.id) or not (permissions.view_channel and permissions.read_message_history):
                    continue

                # Discord already says what the newest message is, so quiet channels don't need a request
                if channel.last_message_id and channel.last_message_id > after_id:
                    channels.append(channel)

        for channel_id in await logs.fetch_dm_channels():
            channels.append(self.bot.get_partial_messageable(channel_id, type=discord.ChannelType.private))

        return channels

async def setup(bot):
    await bot.add_cog(Logs(bot))
