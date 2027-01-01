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

# Handles logging everything that happens in the server & to the bot
# - Admin commands for viewing & removing what has been logged
# - Messages & DMs, including any missed whilst offline
# - Members & profiles
# - Moderation & server changes
# - Voice
# - Reactions & polls
# - Statuses, activities & typing
# - Threads & events
# - Commands, buttons & modals

import asyncio
import datetime
import io
import time
import discord

from discord import app_commands
from discord.ext import commands, tasks

from utilities import activity, logs, media
from utilities.audit import create_moderation_embed, create_server_embed, describe_moderation, get_changes
from utilities.config import config
from utilities.embeds import Embeds
from utilities.helpers import get_message_id, is_admin
from utilities.interactions import MediaButton, create_media_view, send_media
from utilities.output import Logger
from utilities.posts import post_log, shorten, start_posting
from utilities.stats import clear_cache, get_visible_channels

class Logs(commands.Cog):
    logs_group = app_commands.Group(name="logs", description="View & manage everything Pookie Bot has logged.")

    def __init__(self, bot):
        self.bot = bot

        # Message ID to catch up from, fetched before connecting as new messages would move it
        self.catch_up_point = None
        self.catch_up_lock = asyncio.Lock()

        # When the connection to Discord was lost, or None whilst connected
        self.disconnected_at = None

        # Whether Discord hasn't sent the server yet
        self.is_waiting = False

        # Voice events have to be saved in order, or leaving quickly after joining could end up the wrong way round
        self.voice_lock = asyncio.Lock()

        # Only one check for hidden channels at a time, as moving a category changes several at once
        self.hidden_lock = asyncio.Lock()

        # Servers where the open voice sessions match who is actually there
        self.voice_synced = set()

        # Whether every moderator deletion that Discord still has was checked since starting
        self.deletions_checked = False

        # How many times each invite has been used, for working out which one someone joined with
        self.invites = {}
        self.invite_lock = asyncio.Lock()

        # Private replies that Discord hasn't said what's in yet, as they start off empty
        self.loading_replies = set()

        # When each log thread was last refreshed
        self.threads_refreshed_at = {}

        # What everyone's profile was last seen as. Only one change at a time, or it could be logged by both the start-up check & Discord saying so
        self.profiles = {}
        self.profile_lock = asyncio.Lock()

        # Starts saving events the database missed when cog starts
        self.unsaved_retry.start()

        # Starts keeping voice & activity sessions up to date when cog starts
        self.session_refresher.start()

        # Starts updating how many messages moderators deleted when cog starts
        self.deletion_counter.start()

        # Starts checking for new banners when cog starts
        self.banner_checker.start()

        # Starts keeping the log threads open when cog starts
        self.thread_keeper.start()

    async def cog_load(self):
        start_posting(self.bot)

        # Keeps the buttons on old logs working after a restart
        self.bot.add_dynamic_items(MediaButton)

        try:
            self.catch_up_point = await logs.fetch_catch_up_point()
        except Exception as e:
            Logger.warning("Failed to fetch the last logged message. Any sent whilst offline will be missed. Check log.", str(e))

        await media.start(self.bot)

    async def cog_unload(self):
        self.unsaved_retry.cancel()
        self.session_refresher.cancel()
        self.deletion_counter.cancel()
        self.banner_checker.cancel()
        self.thread_keeper.cancel()
        await media.stop()

    # Require bot admin for every command in this module
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not is_admin(interaction.user.id):
            raise app_commands.CheckFailure("Not a bot admin.")

        return True

    @logs_group.command(name="status", description="Check how logging is doing.")
    async def status(self, interaction: discord.Interaction):
        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True)

        lines = [f"**Events waiting for the database:** {logs.count_unsaved()}"]

        try:
            result = await media.fetch_status() if media.is_enabled() else None
        except Exception as e:
            result = {}
            Logger.warning("Failed to check how much media is saved. Check log.", str(e) or type(e).__name__)

        if result:
            lines.append(f"**Media waiting to download:** {result.get("pending")}")
            lines.append(f"**Media waiting to upload:** {result.get("cached")}")
            lines.append(f"**Media that couldn't be saved:** {result.get("failed")}")
            lines.append(f"**Files in Backblaze:** {result.get("uploaded")} ({result.get("uploaded_size") / 1024 ** 3:.2f} GB)")
            lines.append(f"**Cache used:** {result.get("cache_used") / 1024 ** 2:.0f} MB")
        elif media.is_enabled():
            lines.append("**Media:** Couldn't be checked, as the database can't be reached.")
        else:
            lines.append("**Media:** Not being saved, as Backblaze isn't set up.")

        embed = Embeds.info("\n".join(lines))
        await interaction.followup.send(embed=embed, ephemeral=True)

    @logs_group.command(name="file", description="Send the bot's log file, which only you can see.")
    @app_commands.describe(log="Which one to send. Uses the current one if this is empty.")
    async def send_log(self, interaction: discord.Interaction, log: str = None):
        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True)

        names = logs.list_log_files()
        name = log or names[0]

        # Only ever send something from the list, as anything can be typed in
        if name not in names:
            embed = Embeds.error("That log doesn't exist. Pick one from the list.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        # Leave some room for the rest of the message
        result = await logs.fetch_log_file(name, interaction.filesize_limit - 64 * 1024)
        note = f" {result.get("note")}" if result.get("note") else ""

        Logger.info(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) viewed the log \"{name}\".")
        embed = Embeds.success(f"Here's the {"current log" if name == names[0] else "log"}.{note}")
        await interaction.followup.send(embed=embed, file=discord.File(io.BytesIO(result.get("file")), filename=result.get("filename")), ephemeral=True)

    # Lists the newest logs, or any that match what has been typed so far
    @send_log.autocomplete("log")
    async def list_logs(self, interaction: discord.Interaction, current: str) -> list:
        if not is_admin(interaction.user.id):
            return []

        # Discord only allows 25
        names = [name for name in logs.list_log_files() if current.lower() in name.lower()]
        return [app_commands.Choice(name=name, value=name) for name in names[:25]]

    @logs_group.command(name="media", description="View the saved media from a message, even if it has been deleted.")
    @app_commands.describe(message="Link to or ID of the message.")
    async def view_media(self, interaction: discord.Interaction, message: str):
        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True)

        message_id = get_message_id(message)

        if not message_id:
            embed = Embeds.error("That isn't a valid message link or ID.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        await send_media(interaction, "message", message_id)

    @logs_group.command(name="retry", description="Try to save any media that failed before. This also happens each time the bot starts.")
    @app_commands.describe(message="Link to or ID of a message to only try what's in that one.")
    async def retry_media(self, interaction: discord.Interaction, message: str = None):
        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True)

        if not media.is_enabled():
            embed = Embeds.error("Media isn't being saved, as Backblaze isn't set up.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        message_id = get_message_id(message) if message else None

        if message and not message_id:
            embed = Embeds.error("That isn't a valid message link or ID.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        event_uuids = await media.retry_failed(message_id)

        if not event_uuids:
            embed = Embeds.info(f"There's nothing to try again{" in that message" if message_id else ""}.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        Logger.info(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) is trying to save {len(event_uuids)} file(s) again that failed before.")
        result = await media.wait_for_retry(event_uuids)
        failed = result.get("failed")
        description = f"Saved {result.get("saved")} of {len(event_uuids)} file(s)."

        if result.get("pending"):
            description += f" {result.get("pending")} are still being tried, and will be logged once they're saved."

        for item in failed[:10]:
            description += f"\n- **{discord.utils.escape_markdown(item.get("filename")[:80])}** from {item.get("source")} - {shorten(item.get("error") or "Unknown error.", 200)}"

        if len(failed) > 10:
            description += f"\n...and {len(failed) - 10} more that failed."

        embed = Embeds.warning(description) if failed else Embeds.success(description)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @logs_group.command(name="purge", description="Permanently remove all saved media from a message & refuse it if it's posted again.")
    @app_commands.describe(message="Link to or ID of the message.", confirm="This can't be undone, and applies to every message the same files were posted in.")
    async def purge(self, interaction: discord.Interaction, message: str, confirm: bool):
        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True)

        message_id = get_message_id(message)

        if not message_id:
            embed = Embeds.error("That isn't a valid message link or ID.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        if not confirm:
            embed = Embeds.error("Nothing was purged, as you didn't confirm.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        result = await media.purge_message(message_id, interaction.user.id)
        count = result.get("files")

        if not count:
            embed = Embeds.error("There is no saved media for that message.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        Logger.info(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) purged {count} file(s) from a message (Message ID: {message_id}).")

        if result.get("missed"):
            embed = Embeds.warning(f"{count} file(s) are being removed, but {result.get("missed")} of them hadn't been saved yet so they won't be refused if they're posted again. The message itself hasn't been deleted from Discord.")
        else:
            embed = Embeds.success(f"{count} file(s) are being removed from Backblaze, and will be refused if they're posted again. The message itself hasn't been deleted from Discord.")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @logs_group.command(name="delete_user", description="Permanently delete everything logged about someone, besides moderation & server logs.")
    @app_commands.describe(user="Whose data to delete.", confirm="This can't be undone.")
    async def delete_user(self, interaction: discord.Interaction, user: discord.User, confirm: bool):
        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True)

        if not confirm:
            embed = Embeds.error("Nothing was deleted, as you didn't confirm.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        channel_id = None

        try:
            # The bot could have sent them something without them ever replying. This only finds the channel, it doesn't send anything
            if not user.bot:
                channel = user.dm_channel or await user.create_dm()
                channel_id = channel.id
        except Exception as e:
            Logger.warning(f"Failed to find the DMs with \"{user.name}\" (ID: {user.id}), so anything sent to them might not be deleted. Check log.", str(e))

        deleted = await logs.delete_user_logs(user.id, channel_id)

        if deleted is None:
            embed = Embeds.error("Nothing was deleted, as some events are still waiting to be saved. Try again shortly.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        deleted += await media.delete_user_media(user.id)

        # What they have now is saved again the next time the bot connects
        for key in [key for key in self.profiles if key[0] == user.id]:
            del self.profiles[key]

        # Remove them from wrapped too
        await clear_cache()

        Logger.info(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) deleted all data logged about \"{user.name}\" (ID: {user.id}).")
        embed = Embeds.success(f"Deleted {deleted} entries about <@{user.id}>. Anything already posted to a log channel has to be deleted by hand, along with the files in logs/ on the server.")
        await interaction.followup.send(embed=embed, ephemeral=True)

    # ==========
    # CONNECTION
    # ==========

    # Runs on start-up, and again if the bot was disconnected for long enough to have missed something
    @commands.Cog.listener()
    async def on_ready(self):
        activity.pause_tracking()
        self.voice_synced.clear()

        # Start from whichever is the furthest back
        points = [self.catch_up_point] if self.catch_up_point else []

        if self.disconnected_at:
            points.append(discord.utils.time_snowflake(self.disconnected_at))

        self.disconnected_at = None
        self.catch_up_point = None

        # Save anything still waiting first, or the open voice sessions would be out of date
        await logs.retry_unsaved()

        # Remember where to catch up from before anything else, in case something goes wrong before then
        if points:
            await logs.save_catch_up_point(min(points))

        # Discord can take longer to send the server if it's having problems. Nothing can be checked until then, so on_guild_available() starts this again
        guilds = [self.bot.get_guild(server_config.get("guild_id")) for server_config in config.get("servers") or []]
        self.is_waiting = any(guild and guild.unavailable for guild in guilds)

        if self.is_waiting:
            self.catch_up_point = min(points, default=None)
            Logger.warning("Discord hasn't sent the server yet. Logging will start once it does.")
            return

        for server_config in config.get("servers") or []:
            guild = self.bot.get_guild(server_config.get("guild_id"))

            if guild:
                await self._sync_sessions(guild)
                await self._check_log_channels(guild)
                await self._find_used_invite(guild)
                await self._check_hidden(guild, min(points, default=None))

        await activity.sync_sessions(self._get_tracked_members())

        if points:
            await self._catch_up(min(points))

        for server_config in config.get("servers") or []:
            guild = self.bot.get_guild(server_config.get("guild_id"))

            if guild:
                await self._check_access(guild, min(points, default=None))

        # Check if anyone changed their profile in the meantime, as Discord only says so whilst the bot is connected
        for server_config in config.get("servers") or []:
            guild = self.bot.get_guild(server_config.get("guild_id"))

            if guild:
                await self._check_profiles(guild)

        # Save everyone's profile picture & server banner, as the old one might disappear when it's changed
        for server_config in config.get("servers") or []:
            guild = self.bot.get_guild(server_config.get("guild_id"))

            if guild:
                await media.queue_missing_avatars(guild)

    # Runs for every server when connecting, so only do something if on_ready() was too early
    @commands.Cog.listener()
    async def on_guild_available(self, guild: discord.Guild):
        if self.is_waiting:
            await self.on_ready()

    # Discord can lose a server without the bot disconnecting. Nothing is sent until it's back, so treat it the same as starting again
    @commands.Cog.listener()
    async def on_guild_unavailable(self, guild: discord.Guild):
        if not logs.is_logged(guild.id):
            return

        Logger.warning(f"Discord has lost \"{guild.name}\" (ID: {guild.id}). Logging will carry on once it's back.")
        self.is_waiting = True
        activity.pause_tracking()

        # Keep an older one if it didn't finish catching up last time
        if not self.catch_up_point:
            self.catch_up_point = discord.utils.time_snowflake(discord.utils.utcnow())

        # Forget who was in voice, as discord.py would still think they're there even if they left in the meantime
        guild._voice_states.clear()

    @commands.Cog.listener()
    async def on_disconnect(self):
        # Runs for every failed attempt to reconnect too, so only keep the first
        if not self.disconnected_at:
            self.disconnected_at = discord.utils.utcnow()
            Logger.warning("Lost connection to Discord. Reconnecting.")

    # Runs for everything Discord sends, before discord.py has done anything with it
    @commands.Cog.listener()
    async def on_socket_raw_receive(self, text: str):
        activity.read_clients(text)

    # Only runs for a new connection rather than one that's resumed, so changes could have been missed. Nothing is compared until on_ready()
    @commands.Cog.listener()
    async def on_connect(self):
        activity.pause_tracking()

    # Discord sends everything that was missed when resuming, so there is nothing to catch up on
    @commands.Cog.listener()
    async def on_resumed(self):
        self.disconnected_at = None
        Logger.info("Connection to Discord resumed.")

    # ========
    # MESSAGES
    # ========

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        # Discord doesn't say which server these are in, so they would look like DMs
        if message.flags.ephemeral:
            await self._log_private_reply(message)
            return

        await self._log_message(message)

    # The raw events are used for edits & deletions, as the normal ones only work for messages the bot still has in memory
    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent):
        message = payload.message

        # Only the first one matters, as that's when it finishes loading
        if message.flags.ephemeral:
            if message.id in self.loading_replies and not message.flags.loading:
                await self._log_private_reply(message)
            return

        # Pinning an old message sends this too, so ask first rather than treating it as if it was just sent
        sent_at = message.edited_at or message.created_at
        clean_up_minutes = (config.get("antiscam") or {}).get("clean_up_minutes") or 10
        is_old = discord.utils.utcnow() - sent_at > datetime.timedelta(minutes=clean_up_minutes)

        await self._log_edit(message, payload.cached_message, is_old)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        if not self._is_logged(payload.guild_id, payload.channel_id):
            return

        await self._post_deletion(payload.message_id, payload.guild_id, payload.channel_id, payload.cached_message)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent):
        if not self._is_logged(payload.guild_id, payload.channel_id):
            return

        cached = {message.id: message for message in payload.cached_messages}
        lines = []

        for message_id in sorted(payload.message_ids):
            message = await self._log_deletion(message_id, payload.guild_id, payload.channel_id, cached.get(message_id))
            sent_at = f"{discord.utils.snowflake_time(message_id):%Y-%m-%d %H:%M:%S} UTC"

            if message:
                lines.append(f"[ {sent_at} ] [ User ID: {message.get("user_id")} ] [ Message ID: {message_id} ]\n{self._describe_message(message)}\n")
            else:
                lines.append(f"[ {sent_at} ] [ Message ID: {message_id} ]\nSent before logging started.\n")

        # There are too many to fit in an embed, so attach them as a file
        embed = Embeds.warning(f"{len(lines)} messages were bulk deleted in <#{payload.channel_id}>.")
        file = discord.File(io.BytesIO("\n".join(lines).encode()), filename="deleted_messages.txt")
        post_log("messages", embed, payload.guild_id, file=file)

    # ==============
    # CHANNEL ACCESS
    # ==============

    # Changing a category does this for every channel that's synced to it too
    @commands.Cog.listener()
    async def on_guild_channel_update(self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel):
        if before.overwrites != after.overwrites:
            await self._check_hidden(after.guild)
            await self._check_access(after.guild)

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel):
        await self._check_hidden(channel.guild)
        await self._check_access(channel.guild)

    @commands.Cog.listener()
    async def on_guild_role_update(self, before: discord.Role, after: discord.Role):
        if before.permissions == after.permissions:
            return

        await self._check_hidden(after.guild)

        if after in after.guild.me.roles:
            await self._check_access(after.guild)

    # ==================
    # MEMBERS & PROFILES
    # ==================

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if not logs.is_logged(member.guild.id):
            return

        # Bots are added rather than invited
        invite = None if member.bot else await self._find_used_invite(member.guild)

        await logs.save_event("members", "join", member.guild.id, member.id, details={"username": member.name, "created_at": member.created_at, "is_bot": member.bot, "invite": invite})
        await media.queue_avatars(member)

        # Anything that changed whilst they weren't here isn't worth logging
        async with self.profile_lock:
            await self._save_profile((member.id, 0), activity.get_profile(member, False))
            await self._save_profile((member.id, member.guild.id), activity.get_profile(member, True))

        # Discord only sends changes from here on, so save what they're like to begin with
        if self._is_tracked(member):
            await activity.save_changes(member)

        embed = Embeds.success(f"<@{member.id}> joined the server. Their account was created <t:{int(member.created_at.timestamp())}:R>.")

        if invite:
            embed.add_field(name="Invite", value=f"`{invite.get("code")}`{f" by <@{invite.get("inviter_id")}>" if invite.get("inviter_id") else ""}", inline=False)

        embed.set_thumbnail(url=member.display_avatar.url)
        embed.set_footer(text=f"Username: {member.name} | User ID: {member.id}")
        post_log("members", embed, member.guild.id)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        if not logs.is_logged(member.guild.id):
            return

        # They could still be in another server the bot is in
        if not any(logs.is_logged(guild.id) for guild in member.mutual_guilds if guild != member.guild):
            await activity.stop_tracking(member.id)

        roles = [role for role in member.roles if not role.is_default()]
        await logs.save_event("members", "leave", member.guild.id, member.id, details={"username": member.name, "joined_at": member.joined_at, "roles": [role.id for role in roles]})

        embed = Embeds.warning(f"<@{member.id}> left the server.")

        if member.joined_at:
            embed.add_field(name="Joined", value=f"<t:{int(member.joined_at.timestamp())}:R>", inline=False)
        if roles:
            embed.add_field(name="Roles", value=shorten(" ".join(role.mention for role in roles), 1024), inline=False)

        embed.set_thumbnail(url=member.display_avatar.url)
        embed.set_footer(text=f"Username: {member.name} | User ID: {member.id}")
        post_log("members", embed, member.guild.id)

    # Remember new invites, or the first person to use one wouldn't have anything to compare it to
    @commands.Cog.listener()
    async def on_invite_create(self, invite: discord.Invite):
        if invite.guild and invite.guild.id in self.invites:
            self.invites[invite.guild.id][invite.code] = self._get_invite_data(invite)

    # The audit log doesn't have boosts, as nobody changes them directly
    @commands.Cog.listener()
    async def on_guild_update(self, before: discord.Guild, after: discord.Guild):
        if not logs.is_logged(after.id):
            return

        if before.premium_subscription_count != after.premium_subscription_count or before.premium_tier != after.premium_tier:
            await logs.save_event("server", "boosts", after.id, details={"boosts": after.premium_subscription_count, "level": after.premium_tier})
            post_log("server", Embeds.info(f"The server now has {after.premium_subscription_count} boost(s) & is level {after.premium_tier}."), after.id)

    # Changes to someone's profile in this server
    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if not logs.is_logged(after.guild.id):
            return

        await self._update_profile(after, activity.get_profile(before, True), activity.get_profile(after, True), after.guild.id)

        if before.pending and not after.pending:
            await logs.save_event("members", "accepted_rules", after.guild.id, after.id)

            embed = Embeds.info(f"<@{after.id}> accepted the rules.")
            embed.set_footer(text=f"Username: {after.name} | User ID: {after.id}")
            post_log("members", embed, after.guild.id)

        # Only save these, as they're mostly for Discord's own use
        if before.flags != after.flags:
            await logs.save_event("members", "flags", after.guild.id, after.id, details={"flags": [name for name, enabled in after.flags if enabled]})

        if before.premium_since != after.premium_since:
            await logs.save_event("members", "boost_start" if after.premium_since else "boost_stop", after.guild.id, after.id)

            embed = Embeds.info(f"<@{after.id}> {"started" if after.premium_since else "stopped"} boosting the server.")
            embed.set_footer(text=f"Username: {after.name} | User ID: {after.id}")
            post_log("members", embed, after.guild.id)

        # Only save role changes, as the audit log posts them along with who did it
        if before.roles != after.roles:
            await logs.save_event("members", "roles", after.guild.id, after.id, details={
                "added": [role.id for role in after.roles if role not in before.roles],
                "removed": [role.id for role in before.roles if role not in after.roles]
            })

            # The bot's own roles decide which channels it can read
            if after.id == self.bot.user.id:
                await self._check_access(after.guild)

    # Changes to someone's profile everywhere on Discord
    @commands.Cog.listener()
    async def on_user_update(self, before: discord.User, after: discord.User):
        await self._update_profile(after, activity.get_profile(before, False), activity.get_profile(after, False))

    # ===========================
    # MODERATION & SERVER CHANGES
    # ===========================

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry):
        if not logs.is_logged(entry.guild.id):
            return

        # Invites don't have an ID, and discord.py can fail to work out what some things are
        try:
            target_id = getattr(entry.target, "id", None)
        except Exception:
            target_id = None

        # Someone changing their own nickname is already logged as a profile change
        if entry.action.name == "member_update" and entry.user_id == target_id:
            return

        # The bot reopens its log threads if they're archived
        if entry.action.name == "thread_update" and entry.user_id == self.bot.user.id and target_id in logs.get_log_channels(entry.guild.id).values():
            return

        try:
            changes = get_changes(entry)
        except Exception as e:
            changes = {}
            Logger.warning(f"Failed to read what changed in an audit log entry (ID: {entry.id}). Check log.", str(e) or type(e).__name__)

        # Forget invites that were deleted, or they'd look like they had been used
        if entry.action.name == "invite_delete" and changes.get("code"):
            code = changes.get("code")[0]
            self.invites.get(entry.guild.id, {}).pop(code, None)

        description = describe_moderation(entry, target_id)
        channel = getattr(entry.extra, "channel", None)

        details = {
            "reason": entry.reason,
            "changes": changes,
            "target_id": target_id,
            "channel_id": channel.id if channel else None,
            "count": getattr(entry.extra, "count", None),
            "message_id": getattr(entry.extra, "message_id", None),
            "rule": getattr(entry.extra, "automod_rule_name", None)
        }

        if description:
            is_new = await logs.save_event("moderation", entry.action.name, entry.guild.id, target_id, entry.user_id, details, entry.id)
            embed = create_moderation_embed(entry, description, target_id, changes)
        else:
            is_new = await logs.save_event("server", entry.action.name, entry.guild.id, None, entry.user_id, details, entry.id)
            embed = create_server_embed(entry, target_id, changes)

        if is_new:
            post_log("moderation" if description else "server", embed, entry.guild.id)

    # =====
    # VOICE
    # =====

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
        if not logs.is_logged(member.guild.id):
            return

        now = logs.utc_now()
        is_synced = member.guild.id in self.voice_synced
        old_channel = before.channel
        new_channel = after.channel
        actions = []

        # Discord sometimes says someone left without the bot knowing they were there
        if not old_channel and not new_channel:
            return

        # Work out everything that changed, only posting what isn't None as people mute & deafen themselves constantly
        if not old_channel:
            actions.append(("join", f"joined <#{new_channel.id}>"))
        elif not new_channel:
            actions.append(("leave", f"left <#{old_channel.id}>"))
        else:
            if old_channel != new_channel:
                actions.append(("move", f"moved from <#{old_channel.id}> to <#{new_channel.id}>"))
            if before.self_mute != after.self_mute:
                actions.append(("self_mute" if after.self_mute else "self_unmute", None))
            if before.self_deaf != after.self_deaf:
                actions.append(("self_deafen" if after.self_deaf else "self_undeafen", None))
            if before.suppress != after.suppress:
                actions.append(("suppress" if after.suppress else "unsuppress", None))
            if after.requested_to_speak_at and before.requested_to_speak_at != after.requested_to_speak_at:
                actions.append(("speak_request", f"asked to speak in <#{new_channel.id}>"))
            if before.mute != after.mute:
                actions.append(("server_mute", f"was server muted in <#{new_channel.id}>") if after.mute else ("server_unmute", f"was server unmuted in <#{new_channel.id}>"))
            if before.deaf != after.deaf:
                actions.append(("server_deafen", f"was server deafened in <#{new_channel.id}>") if after.deaf else ("server_undeafen", f"was server undeafened in <#{new_channel.id}>"))
            if before.self_stream != after.self_stream:
                actions.append(("stream_start", f"started streaming in <#{new_channel.id}>") if after.self_stream else ("stream_stop", f"stopped streaming in <#{new_channel.id}>"))
            if before.self_video != after.self_video:
                actions.append(("camera_on", f"turned on their camera in <#{new_channel.id}>") if after.self_video else ("camera_off", f"turned off their camera in <#{new_channel.id}>"))

        async with self.voice_lock:
            for action, description in actions:
                await logs.save_voice(member.guild.id, member.id, (new_channel or old_channel).id, action, now)

                if description:
                    embed = Embeds.info(f"<@{member.id}> {description}.")
                    embed.set_footer(text=f"User ID: {member.id}")
                    post_log("voice", embed, member.guild.id)

            # Moving channel closes the current session & opens a new one. Before they're synced it could be left over from before the bot stopped
            if old_channel != new_channel and is_synced:
                await logs.close_session(member.guild.id, member.id, now)

                if new_channel:
                    await logs.open_session(member.guild.id, member.id, new_channel.id, now)

    # Soundboard sounds, along with the emojis people can send over a voice channel
    @commands.Cog.listener()
    async def on_voice_channel_effect(self, effect: discord.VoiceChannelEffect):
        if not effect.channel or not logs.is_logged(effect.channel.guild.id):
            return

        user_id = effect.user.id if effect.user else None
        details = {
            "channel_id": effect.channel.id,
            "emoji": str(effect.emoji) if effect.emoji else None
        }

        if effect.sound:
            # Discord's own sounds don't belong to a server, so only their ID is known
            sound = effect.channel.guild.get_soundboard_sound(effect.sound.id)
            details["sound_id"] = effect.sound.id
            details["sound"] = sound.name if sound else None
            details["volume"] = effect.sound.volume
            await logs.save_event("voice", "soundboard", effect.channel.guild.id, user_id, details=details)
            description = f"played {f"the sound **{discord.utils.escape_markdown(sound.name)}**" if sound else "one of Discord's sounds"} in <#{effect.channel.id}>"
        else:
            await logs.save_event("voice", "effect", effect.channel.guild.id, user_id, details=details)
            description = f"sent {effect.emoji or "an effect"} in <#{effect.channel.id}>"

        self._post_action("voice", effect.channel.guild.id, user_id, description)

    # =================
    # REACTIONS & POLLS
    # =================

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        if not self._is_logged(payload.guild_id, payload.channel_id):
            return

        # Custom emojis that have since been deleted don't have a name
        name = payload.emoji.name or "unknown"
        await logs.save_reaction(payload.message_id, payload.guild_id, payload.channel_id, payload.user_id, name, payload.emoji.id, payload.burst, "add")

        if payload.emoji.id:
            await media.queue_emoji(payload.emoji.id, name, payload.emoji.animated)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent):
        if self._is_logged(payload.guild_id, payload.channel_id):
            await logs.save_reaction(payload.message_id, payload.guild_id, payload.channel_id, payload.user_id, payload.emoji.name or "unknown", payload.emoji.id, payload.burst, "remove")

    # Every reaction was removed from a message at once, Discord doesn't say who did it
    @commands.Cog.listener()
    async def on_raw_reaction_clear(self, payload: discord.RawReactionClearEvent):
        if self._is_logged(payload.guild_id, payload.channel_id):
            await logs.save_reaction(payload.message_id, payload.guild_id, payload.channel_id, 0, "", None, False, "clear")

    # Every reaction with one emoji was removed from a message at once
    @commands.Cog.listener()
    async def on_raw_reaction_clear_emoji(self, payload: discord.RawReactionClearEmojiEvent):
        if self._is_logged(payload.guild_id, payload.channel_id):
            await logs.save_reaction(payload.message_id, payload.guild_id, payload.channel_id, 0, payload.emoji.name or "unknown", payload.emoji.id, False, "clear_emoji")

    @commands.Cog.listener()
    async def on_raw_poll_vote_add(self, payload: discord.RawPollVoteActionEvent):
        if self._is_logged(payload.guild_id, payload.channel_id):
            await logs.save_vote(payload.message_id, payload.guild_id, payload.channel_id, payload.user_id, payload.answer_id, "add")

    @commands.Cog.listener()
    async def on_raw_poll_vote_remove(self, payload: discord.RawPollVoteActionEvent):
        if self._is_logged(payload.guild_id, payload.channel_id):
            await logs.save_vote(payload.message_id, payload.guild_id, payload.channel_id, payload.user_id, payload.answer_id, "remove")

    # ===================
    # ACTIVITIES & TYPING
    # ===================

    # Someone's status or what they're doing changed
    @commands.Cog.listener()
    async def on_presence_update(self, before: discord.Member, after: discord.Member):
        if not self._is_tracked(after):
            return

        lines = await activity.save_changes(after)

        if not lines:
            return

        for guild in after.mutual_guilds:
            if logs.is_logged(guild.id):
                embed = Embeds.info(f"<@{after.id}>\n{shorten("\n".join(lines), 2000)}")
                embed.set_footer(text=f"User ID: {after.id}")
                post_log("activity", embed, guild.id)

    # The raw event is used, as the normal one only works for people the bot has in memory
    @commands.Cog.listener()
    async def on_raw_typing(self, payload: discord.RawTypingEvent):
        if payload.user and payload.user.bot:
            return

        # Only saved, as there's far too much of it to post
        if self._is_logged(payload.guild_id, payload.channel_id):
            await activity.save_typing(payload.user_id, payload.guild_id, payload.channel_id, payload.timestamp)

    # ================
    # THREADS & EVENTS
    # ================

    # Someone joined a thread
    @commands.Cog.listener()
    async def on_thread_member_join(self, member: discord.ThreadMember):
        if logs.is_logged(member.thread.guild.id) and not logs.is_log_channel(member.thread):
            await logs.save_event("threads", "join", member.thread.guild.id, member.id, details={"thread_id": member.thread_id})
            self._post_action("server", member.thread.guild.id, member.id, f"joined the thread <#{member.thread_id}>")

    # Someone left a thread or was removed from it, Discord doesn't say which
    @commands.Cog.listener()
    async def on_thread_member_remove(self, member: discord.ThreadMember):
        if logs.is_logged(member.thread.guild.id) and not logs.is_log_channel(member.thread):
            await logs.save_event("threads", "leave", member.thread.guild.id, member.id, details={"thread_id": member.thread_id})
            self._post_action("server", member.thread.guild.id, member.id, f"left the thread <#{member.thread_id}>")

    # The audit log only has threads that someone archived, not ones that were archived for being inactive
    @commands.Cog.listener()
    async def on_thread_update(self, before: discord.Thread, after: discord.Thread):
        # This only happens if someone archives it by hand or the bot couldn't stop it in time
        if after.archived and after.id in logs.get_log_channels(after.guild.id).values():
            await self._reopen_log_thread(after)
            return

        if after.archived and not before.archived and logs.is_logged(after.guild.id) and not logs.is_log_channel(after):
            await logs.save_event("threads", "archive", after.guild.id, details={"thread_id": after.id})

            embed = Embeds.info(f"The thread <#{after.id}> was archived.")
            embed.set_footer(text=f"Thread ID: {after.id}")
            post_log("server", embed, after.guild.id)

    # Archived threads aren't kept in memory, so Discord updating one that isn't there means it was reopened
    @commands.Cog.listener()
    async def on_raw_thread_update(self, payload: discord.RawThreadUpdateEvent):
        if payload.thread or (payload.data.get("thread_metadata") or {}).get("archived"):
            return

        # Skip threads in log channels
        if not logs.is_logged(payload.guild_id, payload.thread_id) or not logs.is_logged(payload.guild_id, payload.parent_id):
            return

        await logs.save_event("threads", "unarchive", payload.guild_id, details={"thread_id": payload.thread_id})

        embed = Embeds.info(f"The thread <#{payload.thread_id}> was reopened.")
        embed.set_footer(text=f"Thread ID: {payload.thread_id}")
        post_log("server", embed, payload.guild_id)

    # Someone marked themselves as interested in an event
    @commands.Cog.listener()
    async def on_scheduled_event_user_add(self, event: discord.ScheduledEvent, user: discord.User):
        if logs.is_logged(event.guild_id):
            await logs.save_event("events", "interested", event.guild_id, user.id, details={"event_id": event.id, "name": event.name})
            self._post_action("server", event.guild_id, user.id, f"is interested in the event **{discord.utils.escape_markdown(event.name)}**")

    # Someone is no longer interested in an event
    @commands.Cog.listener()
    async def on_scheduled_event_user_remove(self, event: discord.ScheduledEvent, user: discord.User):
        if logs.is_logged(event.guild_id):
            await logs.save_event("events", "uninterested", event.guild_id, user.id, details={"event_id": event.id, "name": event.name})
            self._post_action("server", event.guild_id, user.id, f"is no longer interested in the event **{discord.utils.escape_markdown(event.name)}**")

    # ========
    # COMMANDS
    # ========

    # Saves commands as soon as they're used, so one that crashes the bot is still logged
    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if not logs.is_logged(interaction.guild_id):
            return

        if interaction.type == discord.InteractionType.application_command:
            interaction.extras["started_at"] = time.monotonic()
            name, options = self._get_command(interaction)
            await logs.save_command(interaction, name, options, "started")

        # Buttons & modals don't say when they finish, so only save that they were used
        elif interaction.type in (discord.InteractionType.component, discord.InteractionType.modal_submit):
            options = {
                "message_id": str(interaction.message.id) if interaction.message else None,
                "values": interaction.data.get("values"),
                "fields": interaction.data.get("components")
            }
            await logs.save_command(interaction, interaction.data.get("custom_id"), options, "used")

    @commands.Cog.listener()
    async def on_app_command_completion(self, interaction: discord.Interaction, command: app_commands.Command | app_commands.ContextMenu):
        await self._log_command_result(interaction, "completed")

    # Sent by the command error handler in index.py
    @commands.Cog.listener()
    async def on_app_command_failure(self, interaction: discord.Interaction, status: str, error: str):
        await self._log_command_result(interaction, status, error)

    # =====
    # TASKS
    # =====

    # Saves events from the local file once the database is back
    @tasks.loop(seconds=10)
    async def unsaved_retry(self):
        try:
            await logs.retry_unsaved()
        except Exception as e:
            Logger.warning("A critical error occurred whilst saving waiting events, but was caught by the global task exception capture to prevent the task stopping.", str(e), task=True)

    # Marks everyone as still doing the same thing, so their sessions can be closed at the right time if the bot crashes
    @tasks.loop(minutes=1)
    async def session_refresher(self):
        try:
            # What the bot remembers is out of date whilst it's disconnected, and there's nothing to go by until the server has loaded
            if self.disconnected_at or self.is_waiting:
                return

            for server_config in config.get("servers") or []:
                guild = self.bot.get_guild(server_config.get("guild_id"))

                if not guild:
                    continue

                # The database might have been down when the bot connected
                if guild.id not in self.voice_synced:
                    await self._sync_sessions(guild)
                else:
                    await logs.refresh_sessions(guild.id, self._get_voice_members(guild))

            await activity.refresh_sessions(self._get_tracked_members())
        except Exception as e:
            Logger.warning("A critical error occurred whilst refreshing voice & activity sessions, but was caught by the global task exception capture to prevent the task stopping.", str(e), task=True)

    # Ensure bot & cache is ready first before task starts
    @session_refresher.before_loop
    async def before_session_refresher(self):
        await self.bot.wait_until_ready()

    # Run every half hour to check for new banners, as Discord doesn't say when they change
    @tasks.loop(minutes=30)
    async def banner_checker(self):
        try:
            for member in self._get_tracked_members():
                # The next check covers everyone again, so there's no need to try every one of them whilst the database is down
                if logs.count_unsaved():
                    return

                # Give up on just this one if it fails
                try:
                    await self._check_banner(member)
                except Exception as e:
                    Logger.warning(f"\"{member.name}\" (ID: {member.id}) could not have their banner checked. Check log.", str(e), task=True)

                # Avoid getting rate limited
                await asyncio.sleep(2)
        except Exception as e:
            Logger.warning("A critical error occurred whilst checking banners, but was caught by the global task exception capture to prevent the task stopping.", str(e), task=True)

    # Ensure bot & cache is ready first before task starts
    @banner_checker.before_loop
    async def before_banner_checker(self):
        await self.bot.wait_until_ready()

    # Run every 10 minutes to stop the log threads from being archived
    @tasks.loop(minutes=10)
    async def thread_keeper(self):
        for server_config in config.get("servers") or []:
            guild = self.bot.get_guild(server_config.get("guild_id"))

            for category, channel_id in logs.get_log_channels(server_config.get("guild_id")).items():
                thread = guild.get_thread(channel_id) if guild and channel_id else None

                # It could be a normal channel, or already archived
                if not thread:
                    continue

                try:
                    await self._refresh_thread(thread, category)
                except Exception as e:
                    Logger.warning(f"Failed to refresh the log thread \"{thread.name}\" (ID: {thread.id}), so it could be archived. Check log.", str(e) or type(e).__name__, task=True)

    # Ensure bot & cache is ready first before task starts
    @thread_keeper.before_loop
    async def before_thread_keeper(self):
        await self.bot.wait_until_ready()

    # Run every half hour to finish counting moderator deletions, as Discord doesn't say when it adds more to one
    @tasks.loop(minutes=30)
    async def deletion_counter(self):
        try:
            # Check everything until it has worked once in case the bot was offline, which is 45 days as that's how long Discord keeps them
            days = 1 if self.deletions_checked else 45
            succeeded = True

            for server_config in config.get("servers") or []:
                guild = self.bot.get_guild(server_config.get("guild_id"))

                if guild and not await logs.update_deletion_counts(guild, days):
                    succeeded = False

            if succeeded:
                self.deletions_checked = True
        except Exception as e:
            Logger.warning("A critical error occurred whilst counting moderator deletions, but was caught by the global task exception capture to prevent the task stopping.", str(e), task=True)

    # Ensure bot & cache is ready first before task starts
    @deletion_counter.before_loop
    async def before_deletion_counter(self):
        await self.bot.wait_until_ready()

    # ================
    # INTERNAL HELPERS
    # ================

    # Warns about log channels that are missing, or can be seen by anyone who isn't a bot admin
    async def _check_log_channels(self, guild: discord.Guild):
        channels = logs.get_log_channels(guild.id)

        for category in ("bot", "messages", "members", "moderation", "server", "voice", "activity"):
            channel_id = channels.get(category)

            if not channel_id:
                Logger.warning(f"The log channel for \"{category}\" is missing from config.json for \"{guild.name}\" (ID: {guild.id}).")
                continue

            # Archived threads have to be fetched, as Discord only sends the active ones
            try:
                channel = guild.get_channel_or_thread(channel_id) or await guild.fetch_channel(channel_id)
            except Exception as e:
                Logger.warning(f"The log channel for \"{category}\" (ID: {channel_id}) could not be found in \"{guild.name}\" (ID: {guild.id}). Check log.", str(e))
                continue

            # It could have been archived whilst the bot was offline
            if isinstance(channel, discord.Thread) and channel.archived:
                await self._reopen_log_thread(channel)

            viewers = [f"\"{member.name}\"" for member in guild.members if member != guild.me and not is_admin(member.id) and channel.permissions_for(member).view_channel]

            if viewers:
                people = "one person who isn't a bot admin" if len(viewers) == 1 else f"{len(viewers)} people who aren't bot admins"
                Logger.warning(f"The log channel for \"{category}\" (ID: {channel_id}) can be seen by {people}: {", ".join(viewers[:5])}{"..." if len(viewers) > 5 else ""}")

    # Posts in a log thread if nothing else has been for 5 days, as that restarts how long Discord waits before archiving it
    async def _refresh_thread(self, thread: discord.Thread, category: str):
        times = [thread.archive_timestamp, self.threads_refreshed_at.get(thread.id)]

        if thread.last_message_id:
            times.append(discord.utils.snowflake_time(thread.last_message_id))

        idle = discord.utils.utcnow() - max(time for time in times if time)

        # Anything set to less than the usual 7 days has to be sooner
        if idle < min(datetime.timedelta(days=5), datetime.timedelta(minutes=thread.auto_archive_duration) * 0.75):
            return

        # Remembered too, as it isn't posted straight away if Discord is having problems
        self.threads_refreshed_at[thread.id] = discord.utils.utcnow()
        post_log(category, Embeds.info("Due to lack of activity, this thread has been refreshed."), thread.guild.id)

    # Opens an archived log thread again, which also restarts how long Discord waits before archiving it
    async def _reopen_log_thread(self, thread: discord.Thread):
        try:
            await thread.edit(archived=False, reason="Log threads are kept open.")
        except Exception as e:
            Logger.warning(f"Failed to reopen the log thread \"{thread.name}\" (ID: {thread.id}). Check log.", str(e))

    # Check if something in a channel should be logged, ignoring threads in the log channels along with the channels themselves
    def _is_logged(self, guild_id: int | None, channel_id: int) -> bool:
        guild = self.bot.get_guild(guild_id) if guild_id else None
        thread = guild.get_thread(channel_id) if guild else None

        return logs.is_logged(guild_id, channel_id) and (not thread or logs.is_logged(guild_id, thread.parent_id))

    # Saves a new message, returning whether it hadn't been saved before. A backlog is anything from before the bot could read the channel
    async def _log_message(self, message: discord.Message, is_backlog: bool = False, is_offline: bool = False) -> bool:
        guild_id = logs.get_guild_id(message)

        if not self._is_logged(guild_id, message.channel.id) or not await logs.save_message(message):
            return False

        await media.queue_message(message, is_backlog, is_offline)

        # Only DMs are posted, as anything in the server can already be seen there
        if guild_id:
            return True

        data = logs.get_message_data(message)

        if message.author.id == self.bot.user.id:
            # Discord doesn't always say who the DM is with
            recipient = getattr(message.channel, "recipient", None)
            embed = Embeds.info(f"Sent a DM to {f"<@{recipient.id}>" if recipient else "someone"}.\n\n{shorten(self._describe_message(data), 3500)}")
        else:
            embed = Embeds.info(f"Received a DM from <@{message.author.id}>.\n\n{shorten(self._describe_message(data), 3500)}")

        embed.set_footer(text=f"User ID: {message.author.id} | Channel ID: {message.channel.id} | Message ID: {message.id}")
        post_log("bot", embed, view=create_media_view("message", message.id) if self._has_media(data) else None)

        return True

    # Saves & posts a reply that only whoever used a command or button can see
    async def _log_private_reply(self, message: discord.Message):
        if message.flags.loading:
            self.loading_replies.add(message.id)

            # Discord allows up to 15 minutes to finish one
            await asyncio.sleep(900)

            # It has finished & been logged since
            if message.id not in self.loading_replies:
                return

        self.loading_replies.discard(message.id)

        user = message.interaction_metadata.user if message.interaction_metadata else None

        if not await logs.save_message(message, is_private=True, private_to=user.id if user else None):
            return

        text = "Discord didn't say what was in it." if message.flags.loading else shorten(self._describe_message(logs.get_private_data(message)), 3500)

        # Any files in it are already saved, as they're either from a log or something that someone else sent
        embed = Embeds.info(f"Sent a private reply to {f"<@{user.id}>" if user else "someone"} in <#{message.channel.id}>.\n\n{text}")
        embed.set_footer(text=f"{f"User ID: {user.id} | " if user else ""}Channel ID: {message.channel.id} | Message ID: {message.id}")
        post_log("bot", embed)

    # Saves & posts an edit if what the message says has changed
    async def _log_edit(self, message: discord.Message, cached_message: discord.Message | None, is_offline: bool):
        guild_id = logs.get_guild_id(message)

        if not self._is_logged(guild_id, message.channel.id):
            return

        # Link previews usually arrive as an edit, anything already saved is ignored
        await media.queue_message(message, is_offline=is_offline)

        old = await self._fetch_message(message.id, cached_message)
        new = logs.get_message_data(message)

        if old:
            old_attachments = [attachment.get("id") for attachment in old.get("extras").get("attachments") or []]
            new_attachments = [attachment.get("id") for attachment in new.get("extras").get("attachments") or []]
            is_edited = old.get("content") != new.get("content") or old_attachments != new_attachments

            # Only bots can edit an embed, for anyone else it's just a link preview
            if message.author.bot and old.get("extras").get("embeds") != new.get("extras").get("embeds"):
                is_edited = True
        else:
            # There is nothing to compare it to, so check if it was only just edited
            is_edited = message.edited_at and (discord.utils.utcnow() - message.edited_at).total_seconds() < 60

        # Pinning a message & link previews also count as an edit to Discord
        if not message.edited_at or not is_edited:
            if old and old.get("extras") != new.get("extras"):
                await logs.save_extras(message)
            return

        await logs.save_message(message, "edit")

        # Bots edit their own messages constantly, so only save those
        if message.author.bot:
            return

        embed = Embeds.info(f"<@{message.author.id}> edited [a message]({message.jump_url}) in {f"<#{message.channel.id}>" if guild_id else "a DM"}.")
        embed.add_field(name="Before", value=shorten(self._describe_message(old), 1024) if old else "Sent before logging started.", inline=False)
        embed.add_field(name="After", value=shorten(self._describe_message(new), 1024), inline=False)
        embed.set_footer(text=f"User ID: {message.author.id} | Message ID: {message.id}")
        post_log("messages" if guild_id else "bot", embed, guild_id, view=await self._create_view(message.id, old or new))

    # Saves & posts that a message was deleted
    async def _post_deletion(self, message_id: int, guild_id: int | None, channel_id: int, cached_message: discord.Message | None, is_missed: bool = False):
        # Discord only gives the ID, so what it said comes from what was saved
        message = await self._log_deletion(message_id, guild_id, channel_id, cached_message, is_missed)
        place = f"<#{channel_id}>" if guild_id else "a DM"
        view = None

        if message:
            embed = Embeds.warning(f"A message from <@{message.get("user_id")}> was deleted in {place}.\n\n{shorten(self._describe_message(message), 3500)}")
            embed.set_footer(text=f"User ID: {message.get("user_id")} | Message ID: {message_id}")

            view = await self._create_view(message_id, message)
        else:
            embed = Embeds.warning(f"A message was deleted in {place}, but it was sent before logging started.")
            embed.set_footer(text=f"Message ID: {message_id}")

        post_log("messages" if guild_id else "bot", embed, guild_id, view=view)

    # Saves that a message was deleted, returning what it said if that's known
    async def _log_deletion(self, message_id: int, guild_id: int | None, channel_id: int, cached_message: discord.Message | None, is_missed: bool = False) -> dict | None:
        message = await self._fetch_message(message_id, cached_message)

        if message:
            await logs.save_deletion(message_id, guild_id, channel_id, message.get("user_id"), message.get("is_bot"), is_missed)
        else:
            await logs.save_deletion(message_id, guild_id, channel_id, 0, False, is_missed)

        return message

    # Fetch the last known version of a message, using the bot's memory if it isn't in the database
    async def _fetch_message(self, message_id: int, cached_message: discord.Message | None) -> dict | None:
        message = await logs.fetch_message(message_id)

        if not message and cached_message:
            return logs.get_message_data(cached_message)

        return message

    # Describes a message in text, including the names of anything attached to it
    def _describe_message(self, message: dict) -> str:
        extras = message.get("extras")
        lines = [message.get("content")] if message.get("content") else []

        for attachment in extras.get("attachments") or []:
            lines.append(f"Attachment: {attachment.get("filename")}")
        for sticker in extras.get("stickers") or []:
            lines.append(f"Sticker: {sticker.get("name")}")
        if extras.get("poll"):
            lines.append(f"Poll: {extras.get("poll").get("question")}")

        # Messages from bots are often nothing but an embed
        if not lines:
            for embed in extras.get("embeds") or []:
                lines.append(embed.get("description") or embed.get("title") or "Embed")

        return "\n".join(lines) or "No text."

    # Creates a button to view the files in a message, or None if it never had any
    async def _create_view(self, message_id: int, message: dict) -> discord.ui.View | None:
        if not media.is_enabled():
            return None

        # They could have been edited out since, but go by what's known about it if the database is down
        try:
            has_media = await media.has_media(message_id)
        except Exception:
            has_media = self._has_media(message)

        return create_media_view("message", message_id) if has_media else None

    # Check if a message has anything that would have been saved to Backblaze
    def _has_media(self, message: dict) -> bool:
        extras = message.get("extras")

        return media.is_enabled() and bool(extras.get("attachments") or extras.get("stickers") or extras.get("embeds"))

    # Logs anything that changed on someone's profile & remembers what it is now
    async def _update_profile(self, user: discord.User | discord.Member, old: dict, new: dict, guild_id: int = None):
        if old == new:
            return

        async with self.profile_lock:
            key = (user.id, guild_id or 0)

            # The check on start-up has already logged this
            if self.profiles.get(key) == new:
                return

            # They haven't been checked yet, so log anything from whilst the bot was offline first
            if key not in self.profiles:
                try:
                    saved, saved_at = await activity.fetch_profile(*key)
                except Exception:
                    saved, saved_at = None, None

                if saved and not self._has_rejoined(user, guild_id, saved_at):
                    await self._log_profile(user, saved, old, guild_id, is_offline=True)

            await self._log_profile(user, old, new, guild_id)
            await self._save_profile(key, new)

    # Check if someone left & came back since their profile was saved, as that resets everything in the server rather than it being a change
    def _has_rejoined(self, user: discord.User | discord.Member, guild_id: int | None, saved_at: datetime.datetime | None) -> bool:
        return bool(guild_id and saved_at and user.joined_at and user.joined_at.replace(tzinfo=None) > saved_at)

    # Remembers what someone's profile is now
    async def _save_profile(self, key: tuple, profile: dict):
        self.profiles[key] = profile
        await activity.save_profile(*key, profile)

    # Logs each thing that's different on someone's profile
    async def _log_profile(self, user: discord.User | discord.Member, old: dict, new: dict, guild_id: int = None, is_offline: bool = False):
        for action, after in new.items():
            before = old.get(action)

            # It wasn't being saved yet if it's missing, so there's nothing to compare it to
            if action not in old or before == after:
                continue

            if action in ("avatar", "server_avatar", "server_banner"):
                await media.queue_avatars(user)

            if action in ("avatar", "server_avatar"):
                await self._log_avatar_change(user, action, before, after, guild_id, is_offline)
            elif action == "server_banner":
                await logs.save_event("profiles", action, guild_id, user.id, details=self._get_profile_details(before, after, is_offline))
                self._post_banner(user, "server banner", user.guild_banner, guild_id, is_offline)
            elif action == "avatar_decoration":
                await self._log_other_change(user, action, before, after, guild_id, is_offline)
            elif action == "badges":
                # Discord gives people badges, so it isn't a change they made
                await self._log_badges(user, before, after, is_offline)
            else:
                await self._log_profile_change(user, action, before, after, guild_id, is_offline)

    # Creates what's saved about a change to someone's profile
    def _get_profile_details(self, before, after, is_offline: bool) -> dict:
        details = { "before": before, "after": after }

        # It could have happened at any point, and there's no telling who did it
        if is_offline:
            details["is_offline"] = True

        return details

    # Compares everyone's profile to what it was before, or saves what it is now if that isn't known yet
    async def _check_profiles(self, guild: discord.Guild):
        # Anything that changes whilst this is running waits for it to finish
        async with self.profile_lock:
            try:
                is_first = not await logs.fetch_state(f"profiles_{guild.id}")
                saved = await activity.fetch_profiles()
            except Exception as e:
                Logger.warning(f"Failed to check if anyone in \"{guild.name}\" (ID: {guild.id}) changed their profile whilst the bot was offline. It will be tried again next time it connects. Check log.", str(e))
                return

            for member in guild.members:
                # Anything that isn't specific to this server goes first
                for guild_id in (0, guild.id):
                    key = (member.id, guild_id)
                    new = activity.get_profile(member, bool(guild_id))
                    old, saved_at = saved.get(key) or (None, None)

                    # This is newer if the database was down
                    old = self.profiles.get(key) or old

                    if self._has_rejoined(member, guild_id, saved_at):
                        old = None

                    if old == new:
                        self.profiles[key] = new
                        continue

                    if old:
                        await self._log_profile(member, old, new, guild_id or None, is_offline=True)

                    await self._save_profile(key, new)

            if is_first:
                self._post_tags(guild)
                await logs.save_state(f"profiles_{guild.id}", "1")

    # Posts everyone's server tag, which is only done the first time as it's just the changes after that
    def _post_tags(self, guild: discord.Guild):
        tagged = [member for member in guild.members if member.primary_guild.tag]
        lines = [f"<@{member.id}>: **{discord.utils.escape_markdown(member.primary_guild.tag)}**" for member in tagged]
        description = f"Started checking profiles for changes made whilst the bot is offline. {len(tagged)} member(s) have a server tag & {len(guild.members) - len(tagged)} don't.\n"

        for line in lines:
            # Carry on in another message if there are too many for one
            if len(description) + len(line) > 4000:
                post_log("members", Embeds.info(description), guild.id)
                description = ""

            description += f"\n{line}"

        post_log("members", Embeds.info(description), guild.id)

    # Logs a change to someone's name, in every server they're in unless it only applies to one
    async def _log_profile_change(self, user: discord.User | discord.Member, action: str, before: str | None, after: str | None, guild_id: int = None, is_offline: bool = False):
        guild_ids = [guild.id for guild in user.mutual_guilds if logs.is_logged(guild.id) and guild_id in (None, guild.id)]

        if not guild_ids:
            return

        await logs.save_event("profiles", action, guild_id, user.id, details=self._get_profile_details(before, after, is_offline))

        # Someone else can change a nickname, and this doesn't say who did
        description = f"<@{user.id}>'s nickname was changed" if action == "nickname" else f"<@{user.id}> changed their {action.replace("_", " ")}"
        description += " whilst the bot was offline." if is_offline else "."

        for mutual_guild_id in guild_ids:
            embed = Embeds.info(description)
            embed.add_field(name="Before", value=discord.utils.escape_markdown(before or "None"))
            embed.add_field(name="After", value=discord.utils.escape_markdown(after or "None"))
            embed.set_footer(text=f"User ID: {user.id}")
            post_log("members", embed, mutual_guild_id)

    # Logs a change to someone's profile that would only be an ID, so there is nothing to show for before & after
    async def _log_other_change(self, user: discord.User | discord.Member, action: str, before, after, guild_id: int = None, is_offline: bool = False):
        guild_ids = [guild.id for guild in user.mutual_guilds if logs.is_logged(guild.id) and guild_id in (None, guild.id)]

        if not guild_ids:
            return

        await logs.save_event("profiles", action, guild_id, user.id, details=self._get_profile_details(before, after, is_offline))

        for mutual_guild_id in guild_ids:
            embed = Embeds.info(f"<@{user.id}> {"changed" if after else "removed"} their {action.replace("_", " ")}{" whilst the bot was offline" if is_offline else ""}.")
            embed.set_footer(text=f"User ID: {user.id}")
            post_log("members", embed, mutual_guild_id)

    # Logs someone being given or losing a badge
    async def _log_badges(self, user: discord.User | discord.Member, old: list, new: list, is_offline: bool = False):
        guild_ids = [guild.id for guild in user.mutual_guilds if logs.is_logged(guild.id)]

        if not guild_ids:
            return

        await logs.save_event("members", "badges", user_id=user.id, details={"badges": new})

        for guild_id in guild_ids:
            embed = Embeds.info(f"<@{user.id}>'s badges changed{" whilst the bot was offline" if is_offline else ""}.")
            embed.add_field(name="Before", value=", ".join(old).replace("_", " ") or "None")
            embed.add_field(name="After", value=", ".join(new).replace("_", " ") or "None")
            embed.set_footer(text=f"User ID: {user.id}")
            post_log("members", embed, guild_id)

    # Turns an invite into what's needed to tell if it has been used
    def _get_invite_data(self, invite: discord.Invite) -> dict:
        return {
            "uses": invite.uses or 0,
            "max_uses": invite.max_uses or 0,
            "inviter_id": invite.inviter.id if invite.inviter else None,
            "expires_at": invite.expires_at
        }

    # Fetch the invite that has been used since this was last checked, or None if that can't be worked out
    async def _find_used_invite(self, guild: discord.Guild) -> dict | None:
        if not logs.is_logged(guild.id):
            return None

        # Only one at a time, or two people joining at once could both get the same one
        async with self.invite_lock:
            try:
                invites = {invite.code: self._get_invite_data(invite) for invite in await guild.invites()}

                # The server's own link isn't included with the rest
                vanity = await guild.vanity_invite() if "VANITY_URL" in guild.features else None

                if vanity:
                    invites[vanity.code] = self._get_invite_data(vanity)
            except Exception as e:
                Logger.warning(f"Failed to fetch invites for \"{guild.name}\" (ID: {guild.id}). Check log.", str(e))
                return None

            previous = self.invites.get(guild.id)
            self.invites[guild.id] = invites

            # There is nothing to compare them to the first time
            if previous is None:
                return None

            used = [code for code, invite in invites.items() if invite.get("uses") > previous.get(code, {}).get("uses", 0)]

            for code, invite in previous.items():
                expires_at = invite.get("expires_at")

                # Skip any that are still there or only disappeared because they expired
                if code in invites or (expires_at and expires_at <= discord.utils.utcnow()):
                    continue

                # Invites disappear once they've been used as many times as they can be
                if invite.get("max_uses") - invite.get("uses") == 1:
                    used.append(code)

            # More than one means someone else joined whilst the bot was checking
            if len(used) != 1:
                return None

            invite = invites.get(used[0]) or previous.get(used[0])

            return {
                "code": used[0],
                "inviter_id": invite.get("inviter_id")
            }

    # Logs a change to someone's profile picture, which is saved by its key as that's what the copy in Backblaze is named after
    async def _log_avatar_change(self, user: discord.User | discord.Member, action: str, before: str | None, after: str | None, guild_id: int = None, is_offline: bool = False):
        guild_ids = [guild.id for guild in user.mutual_guilds if logs.is_logged(guild.id) and guild_id in (None, guild.id)]

        if not guild_ids:
            return

        await logs.save_event("profiles", action, guild_id, user.id, details=self._get_profile_details(before, after, is_offline))

        for mutual_guild_id in guild_ids:
            embed = Embeds.info(f"<@{user.id}> changed their {"server " if guild_id else ""}profile picture{" whilst the bot was offline" if is_offline else ""}.")
            embed.set_thumbnail(url=user.display_avatar.url)
            embed.set_footer(text=f"User ID: {user.id}")
            post_log("members", embed, mutual_guild_id, view=create_media_view("user", user.id) if media.is_enabled() else None)

    # Checks if someone has changed their banner, which isn't included in what the bot remembers about them
    async def _check_banner(self, member: discord.Member):
        user = await self.bot.fetch_user(member.id)

        # Save a copy, as it might disappear when it's changed again
        await media.queue_banner(user)
        changed = await activity.save_banner(user)

        if not changed:
            return

        for guild in member.mutual_guilds:
            if logs.is_logged(guild.id):
                self._post_banner(user, changed, user.banner, guild.id)

    # Posts someone's new banner, which is None if they removed it
    def _post_banner(self, user: discord.User | discord.Member, name: str, banner: discord.Asset | None, guild_id: int, is_offline: bool = False):
        # Having no banner doesn't mean they removed it if only their profile colour changed
        is_removed = not banner and name != "profile colour"

        embed = Embeds.info(f"<@{user.id}> {"removed" if is_removed else "changed"} their {name}{" whilst the bot was offline" if is_offline else ""}.")
        embed.set_footer(text=f"User ID: {user.id}")

        if banner:
            embed.set_image(url=banner.url)

        post_log("members", embed, guild_id, view=create_media_view("user", user.id) if media.is_enabled() else None)

    # Posts something that someone did
    def _post_action(self, category: str, guild_id: int, user_id: int | None, description: str):
        embed = Embeds.info(f"{f"<@{user_id}>" if user_id else "Someone"} {description}.")

        if user_id:
            embed.set_footer(text=f"User ID: {user_id}")
        post_log(category, embed, guild_id)

    # Check if a member's activity should be saved. Discord sends it once for every server they're in, so only use one of them
    def _is_tracked(self, member: discord.Member) -> bool:
        if member.bot:
            return False

        guild_ids = [guild.id for guild in member.mutual_guilds if logs.is_logged(guild.id)]

        return bool(guild_ids) and member.guild.id == min(guild_ids)

    # Fetch everyone whose activity should be saved
    def _get_tracked_members(self) -> list:
        members = []

        for server_config in config.get("servers") or []:
            guild = self.bot.get_guild(server_config.get("guild_id"))

            if guild:
                members += [member for member in guild.members if self._is_tracked(member)]

        return members

    # Fetch the channel everyone in voice is currently in
    def _get_voice_members(self, guild: discord.Guild) -> dict:
        return {user_id: channel.id for channel in [*guild.voice_channels, *guild.stage_channels] for user_id in channel.voice_states}

    # Updates voice sessions to match who is actually in voice, as people could have joined or left whilst the bot was offline
    async def _sync_sessions(self, guild: discord.Guild):
        async with self.voice_lock:
            # The database would be missing some if there are any waiting, so try again in a minute
            if logs.count_unsaved():
                return

            try:
                sessions = await logs.fetch_open_sessions(guild.id)
            except Exception as e:
                Logger.warning(f"Failed to fetch open voice sessions for \"{guild.name}\" (ID: {guild.id}). Check log.", str(e))
                return

            now = logs.utc_now()
            members = self._get_voice_members(guild)

            # Anything from here on comes from Discord as it changes
            self.voice_synced.add(guild.id)

            for user_id, channel_id, last_seen_at in sessions:
                # Carry on with the same session if they're still there & the bot was gone for less than 5 minutes
                if members.get(user_id) == channel_id and now - last_seen_at < datetime.timedelta(minutes=5):
                    members.pop(user_id)
                else:
                    await logs.close_session(guild.id, user_id, last_seen_at)

            for user_id, channel_id in members.items():
                await logs.open_session(guild.id, user_id, channel_id, now)

    # Fetch the full name of a command & what was entered into it, as groups & subcommands are nested inside each other
    def _get_command(self, interaction: discord.Interaction) -> tuple:
        name = interaction.data.get("name")
        options = interaction.data.get("options") or []

        while options and options[0].get("type") in (1, 2):
            name += f" {options[0].get("name")}"
            options = options[0].get("options") or []

        return name, {option.get("name"): option.get("value") for option in options}

    # Saves & posts the result of a command once it has finished
    async def _log_command_result(self, interaction: discord.Interaction, status: str, error: str = None):
        if not logs.is_logged(interaction.guild_id):
            return

        # Work out how long it took from when it was first seen
        name, options = self._get_command(interaction)
        duration = int((time.monotonic() - interaction.extras.get("started_at", time.monotonic())) * 1000)
        await logs.save_command(interaction, name, options, status, error, duration)

        description = f"<@{interaction.user.id}> used `/{name}` in <#{interaction.channel_id}>."

        # Add what they entered
        if options:
            entered = "\n".join(f"**{option}:** {discord.utils.escape_markdown(str(value))}" for option, value in options.items())
            description += f"\n\n{shorten(entered, 2000)}"

        # Colour depends on how it went
        if status == "completed":
            embed = Embeds.success(description)
        elif status == "failed":
            embed = Embeds.error(description)
        else:
            embed = Embeds.warning(description)

        embed.set_footer(text=f"User ID: {interaction.user.id} | Result: {status} | Took: {duration}ms")
        post_log("bot", embed, interaction.guild_id)

    # Saves every message sent since a certain one, used after the bot was offline
    async def _catch_up(self, message_id: int):
        async with self.catch_up_lock:
            # Remember where it's up to, as newer messages will already be saved if it's interrupted
            await logs.save_catch_up_point(message_id)

            # Start from further back if the last time didn't finish
            try:
                message_id = min(message_id, int(await logs.fetch_state("catch_up") or message_id))
            except Exception as e:
                Logger.warning("Failed to check if catching up finished last time. Check log.", str(e))

            # Go back an extra 5 minutes, as messages aren't always saved in the order they were sent
            after = discord.Object(id=discord.utils.time_snowflake(discord.utils.snowflake_time(message_id) - datetime.timedelta(minutes=5)))
            started_at = discord.utils.utcnow()
            count = 0

            try:
                skipped = await logs.fetch_skipped_channels()
                deleted_users = await logs.fetch_deleted_users()
            except Exception as e:
                skipped = {}
                deleted_users = {}
                Logger.warning("Failed to fetch channels that were skipped before. They will be tried again next time the bot connects. Check log.", str(e))

            result = await self._get_channels(after.id, skipped)
            failed = result.get("failed")

            for channel in result.get("channels"):
                seen = set()

                try:
                    async for message in channel.history(limit=None, after=after, oldest_first=True):
                        seen.add(message.id)

                        # Don't bring back anything from before someone's data was deleted
                        if message.id < deleted_users.get(message.author.id, 0):
                            continue

                        # Anything sent since this started is treated as normal
                        if await self._log_message(message, is_offline=message.created_at < started_at):
                            count += 1

                        # Anything from just before the bot went offline is already saved, so check if it has changed since
                        elif message.edited_at:
                            await self._log_edit(message, None, True)

                    # Anything that's saved but wasn't there any more must have been deleted
                    guild_id = channel.guild.id if getattr(channel, "guild", None) else None

                    for missing_id in sorted(await logs.fetch_saved_ids(guild_id, channel.id, after.id, discord.utils.time_snowflake(started_at)) - seen):
                        await self._post_deletion(missing_id, guild_id, channel.id, None, is_missed=True)
                except (discord.Forbidden, discord.NotFound) as e:
                    # Trying again won't help, and would mean starting from the same message forever
                    Logger.warning(f"Skipped catching up on messages in channel (ID: {channel.id}), as the bot can't read it. Check log.", str(e))
                except Exception as e:
                    failed = True
                    Logger.warning(f"Failed to catch up on messages in channel (ID: {channel.id}). It will be tried again next time the bot connects. Check log.", str(e))

            if failed:
                self.catch_up_point = message_id
            else:
                await logs.clear_state("catch_up")

            if count:
                Logger.info(f"Caught up on {count} messages sent whilst offline.")

    # Saves every message sent in a channel & its threads whilst the bot couldn't read it, returning how many were new
    async def _catch_up_skipped(self, channel: discord.abc.GuildChannel, message_id: int) -> int:
        started_at = discord.utils.utcnow()
        deleted_users = await logs.fetch_deleted_users()
        count = 0

        # Forums only have posts, which are the same as threads to Discord
        channels = [] if isinstance(channel, discord.ForumChannel) else [channel]

        if isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
            # The bot isn't always told about these as soon as it's given access, so ask for them
            channels += [thread for thread in await channel.guild.active_threads() if thread.parent_id == channel.id]
            channels += await self._get_archived_threads(channel, message_id)

        for current in channels:
            if not logs.is_logged(channel.guild.id, current.id):
                continue

            try:
                async for message in current.history(limit=None, after=discord.Object(id=message_id), oldest_first=True):
                    # Don't bring back anything from before someone's data was deleted
                    if message.id < deleted_users.get(message.author.id, 0):
                        continue

                    # Anything sent since this started is treated as normal
                    if await self._log_message(message, message.created_at < started_at):
                        count += 1
            except (discord.Forbidden, discord.NotFound) as e:
                # The bot has lost access again if it's the channel itself, so keep where to start from
                if current.id == channel.id:
                    raise

                # Trying again won't help, and would mean starting from the same message forever
                Logger.warning(f"Skipped catching up on messages in channel (ID: {current.id}), as the bot can't read it. Check log.", str(e))

        await logs.clear_state(f"skipped_{channel.id}")
        Logger.info(f"The bot can now read channel (ID: {channel.id}), so it has caught up on {count} messages sent since it was first skipped.")

        return count

    # Remembers when channels are hidden from everyone, so wrapped can still count what was sent before then
    async def _check_hidden(self, guild: discord.Guild, message_id: int = None):
        if not logs.is_logged(guild.id):
            return

        # Go by when the bot was last connected if there is one, as it could have been hidden at any point since
        message_id = message_id or discord.utils.time_snowflake(discord.utils.utcnow())

        async with self.hidden_lock:
            try:
                saved = await logs.fetch_visible_channels()
            except Exception as e:
                Logger.warning(f"Failed to check which channels are hidden in \"{guild.name}\" (ID: {guild.id}). Check log.", str(e))
                return

            visible = get_visible_channels(guild)
            is_first_time = not any(channel.id in saved for channel in guild.channels)

            for channel in guild.channels:
                first_id, last_id = saved.get(channel.id, (None, None))

                # Anything from before a private channel is made visible stays private, besides the first time this runs as there's no way of knowing
                if channel.id in visible and first_id is None:
                    await logs.save_visible_channel(channel.id, 0 if is_first_time else message_id, 0)

                # It was hidden before, but everyone can see it again
                elif channel.id in visible and last_id:
                    await logs.save_visible_channel(channel.id, first_id, 0)

                # It has just been hidden
                elif channel.id not in visible and last_id == 0:
                    await logs.save_visible_channel(channel.id, first_id, message_id)

    # Remembers any channel the bot can't read & which message to start from, and catches up on any that it now can
    async def _check_access(self, guild: discord.Guild, message_id: int = None):
        if not logs.is_logged(guild.id):
            return

        # Only one at a time, or the same messages could be caught up on twice
        async with self.catch_up_lock:
            try:
                skipped = await logs.fetch_skipped_channels()
            except Exception as e:
                Logger.warning(f"Failed to check which channels the bot can read in \"{guild.name}\" (ID: {guild.id}). Check log.", str(e))
                return

            for channel in [*guild.text_channels, *guild.voice_channels, *guild.stage_channels, *guild.forums]:
                # Skip it if nothing has changed
                if not logs.is_logged(guild.id, channel.id) or self._is_readable(channel) == (channel.id not in skipped):
                    continue

                try:
                    # It can be read now, so catch up on it
                    if channel.id in skipped:
                        await self._catch_up_skipped(channel, skipped.get(channel.id))
                    else:
                        await logs.save_skipped_channel(channel.id, message_id or discord.utils.time_snowflake(discord.utils.utcnow()))
                        Logger.warning(f"The bot can't read channel (ID: {channel.id}). It will catch up on what it missed once it can.")
                except Exception as e:
                    Logger.warning(f"Failed to catch up on messages in channel (ID: {channel.id}). It will be tried again next time the bot connects. Check log.", str(e))

    # Check if the bot can read what has been sent in a channel
    def _is_readable(self, channel: discord.abc.GuildChannel | discord.Thread) -> bool:
        # Discord only sends threads that the bot can see
        if isinstance(channel, discord.Thread):
            return True

        permissions = channel.permissions_for(channel.guild.me)

        # Voice channels also have to be joinable to see the messages in them
        if isinstance(channel, (discord.VoiceChannel, discord.StageChannel)) and not permissions.connect:
            return False

        return permissions.view_channel and permissions.read_message_history

    # Fetch every channel that has messages newer than a certain one, besides any that _check_access() deals with
    async def _get_channels(self, message_id: int, skipped: dict) -> dict:
        channels = []
        failed = False

        for server_config in config.get("servers") or []:
            guild = self.bot.get_guild(server_config.get("guild_id"))

            if not guild:
                continue

            for channel in [*guild.text_channels, *guild.voice_channels, *guild.stage_channels, *guild.threads]:
                if not self._is_logged(guild.id, channel.id):
                    continue

                # Threads can be read by anyone who can read the channel they're in
                parent_id = channel.parent_id if isinstance(channel, discord.Thread) else channel.id

                if parent_id in skipped or not self._is_readable(channel):
                    continue

                if channel.last_message_id and channel.last_message_id > message_id:
                    channels.append(channel)

            # Threads could have been archived before the bot came back, and Discord only sends the active ones
            for channel in [*guild.text_channels, *guild.forums]:
                if not logs.is_logged(guild.id, channel.id) or channel.id in skipped or not self._is_readable(channel):
                    continue

                try:
                    channels += [thread for thread in await self._get_archived_threads(channel, message_id) if logs.is_logged(guild.id, thread.id)]
                except discord.Forbidden as e:
                    # Trying again won't help
                    Logger.warning(f"Skipped catching up on archived threads in channel (ID: {channel.id}), as the bot can't read them. Check log.", str(e))
                except Exception as e:
                    failed = True
                    Logger.warning(f"Failed to fetch archived threads to catch up on in channel (ID: {channel.id}). Check log.", str(e))

        try:
            for channel_id in await logs.fetch_dm_channels():
                # Older versions saved private replies as if they were DMs, including in the log channels
                if any(guild.get_channel_or_thread(channel_id) or channel_id in logs.get_log_channels(guild.id).values() for guild in self.bot.guilds):
                    continue

                channels.append(self.bot.get_partial_messageable(channel_id, type=discord.ChannelType.private))
        except Exception as e:
            failed = True
            Logger.warning("Failed to fetch DM channels to catch up on. Check log.", str(e))

        return {
            "channels": channels,
            "failed": failed
        }

    # Fetch every thread in a channel that was archived after a certain message, as nothing can be sent in one that's archived
    async def _get_archived_threads(self, channel: discord.TextChannel | discord.ForumChannel, message_id: int) -> list:
        sources = [channel.archived_threads(limit=None)]
        threads = []

        # Private threads have their own list, which needs Manage Threads
        if isinstance(channel, discord.TextChannel) and not channel.is_news() and channel.permissions_for(channel.guild.me).manage_threads:
            sources.append(channel.archived_threads(private=True, limit=None))

        for source in sources:
            async for thread in source:
                # The most recently archived come first, so the rest are even older
                if thread.archive_timestamp < discord.utils.snowflake_time(message_id):
                    break
                threads.append(thread)

        return threads

async def setup(bot):
    await bot.add_cog(Logs(bot))
