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

# Handles moderation
# - Echo command
# - Quarantine command
# - Commands for managing known scams
# - Anti-scam, which checks messages as they are sent & edited, AutoMod rules that count as a scam & reports through DMs

import datetime
import time
import discord

from typing import Literal
from discord import app_commands
from discord.ext import commands, tasks

from utilities.antiscam import check_edit, check_message, forget_recent, quarantine_by_hand, respond, review_message, start, stop
from utilities.embeds import Embeds
from utilities.output import Logger
from utilities.config import config, get_colour, get_guild_config
from utilities.helpers import fetch_username, get_message_id, is_admin, is_server_admin, parse_time
from utilities.interactions import DeleteView, OfflineButton, ReportButton, ReviewButton, VerificationView
from utilities.invites import get_joins_channel, register_pending
from utilities.logs import fetch_original, fetch_sent_messages, get_guild_id, get_message_data, is_log_channel
from utilities.quarantine import quarantine_list, release_user, save_quarantined
from utilities.scams import count_phrases, fetch_scams, forget_message, learn_images
from utilities.stats import get_timezone
from utilities.reports import ask_report
from utilities.posts import shorten

# Require bot admin for commands that change what counts as a scam
def is_bot_admin(interaction: discord.Interaction) -> bool:
    return is_admin(interaction.user.id)

# Require bot admin / server admin perms for echo & quarantine
def is_any_admin(interaction: discord.Interaction) -> bool:
    return is_server_admin(interaction.user)

class Moderation(commands.Cog):
    scam_group = app_commands.Group(name="scam", description="Manage the scams Pookie Bot recognises.")

    def __init__(self, bot):
        self.bot = bot

    # Starts scanning images when cog starts
    async def cog_load(self):
        # Keeps the buttons on old reports working after a restart
        self.bot.add_dynamic_items(ReportButton, ReviewButton, OfflineButton)
        await start(self.bot)
        self.quarantine_saver.start()

    async def cog_unload(self):
        self.quarantine_saver.cancel()
        await stop()

    # Run every 30 seconds to save anyone who was quarantined whilst the database was down
    @tasks.loop(seconds=30)
    async def quarantine_saver(self):
        try:
            await save_quarantined(self.bot)
        except Exception as e:
            Logger.error("An unexpected error occurred whilst saving who is quarantined. It will be tried again. Check log.", str(e) or type(e).__name__, task=True)

    # Ensure bot & cache is ready first before task starts
    @quarantine_saver.before_loop
    async def before_quarantine_saver(self):
        await self.bot.wait_until_ready()

    @app_commands.command(name="echo", description="Echoes a message as Pookie Bot.")
    @app_commands.describe(message="What message you want Pookie Bot to send.", channel="Which channel you want Pookie Bot to send it in.", enable_embed="Whether you want Pookie Bot to place it in an embed.")
    @app_commands.rename(enable_embed="embed")
    @app_commands.check(is_any_admin)
    async def echo(self, interaction: discord.Interaction, message: str, channel: discord.TextChannel, enable_embed: bool = True):
        # Defer response so Discord gives us more time to respond
        await interaction.response.defer(ephemeral=True)

        # Allow new lines to be inserted via \n in a message field
        message = message.replace("\\n", "\n")

        try:
            if enable_embed:
                embed = discord.Embed(description=message, color=get_colour("info"))
                await channel.send(embed=embed)
            else:
                await channel.send(message)
            Logger.info(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) sent an echo to \"{channel.name}\" (ID: {channel.id}).")
            embed = Embeds.success(f"Message sent to <#{channel.id}>.")
            await interaction.followup.send(embed=embed, ephemeral=True)
        except Exception as e:
            try:
                Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) tried to send an echo but an exception occurred whilst processing. Check log.", str(e))
                embed = Embeds.error(f"Failed to send message to <#{channel.id}>.")
                await interaction.followup.send(embed=embed, ephemeral=True)
            except Exception as error:
                Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) tried to send an echo but an exception occurred whilst processing and failed to respond. Check log.", str(error))
        return

    @app_commands.command(name="quarantine", description="Lock a compromised account out of the server or let it back in.")
    @app_commands.describe(action="Whether to add, remove or list quarantined users. Remove also gives their roles back.", user="User to target. Required for add and remove.", reason="Why they are being quarantined. Only they & moderators can see this.", tell_everyone="Whether to tell everyone in general, without the reason. On by default.", send_dm="Whether to send them a DM with the reason & what to do next. On by default.", delete_from="Delete what they sent since then, such as 2h, 14:30 or 31/12/2026 14:30. Asks you first.", delete_until="When to stop deleting, if it isn't now. Needs delete_from as well.", mistake="Whether removing a false alarm, which also stops the images that caused it from counting.")
    @app_commands.check(is_any_admin)
    async def quarantine(self, interaction: discord.Interaction, action: Literal["add", "remove", "list"] = "add", user: discord.User = None, reason: app_commands.Range[str, 1, 400] = None, tell_everyone: bool = True, send_dm: bool = True, delete_from: str = None, delete_until: str = None, mistake: bool = False):
        # Add & remove target a specific user, so one must be provided
        if action in ("add", "remove") and user is None:
            embed = Embeds.error("You must provide a user for this action.")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True)

        if action == "add":
            if user.id == self.bot.user.id:
                embed = Embeds.error("I can't quarantine myself.")
                await interaction.followup.send(embed=embed, ephemeral=True)
                return

            # Anything that failed or was given back by hand is tried again if they already are
            result = await quarantine_by_hand(interaction.guild, user.id, user.name, interaction.user.id, reason, send_dm, tell_everyone)
            Logger.info(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) quarantined \"{user.name}\" (ID: {user.id}).")

            if not result.get("is_locked_out"):
                description = f"<@{user.id}> was only partly quarantined."
            elif result.get("is_new"):
                description = f"<@{user.id}> has been quarantined."
            else:
                description = f"<@{user.id}> was already quarantined, so everything was checked again."

            if result.get("failed"):
                embed = Embeds.warning(f"{description} Couldn't {" or ".join(result.get("failed"))}.")
            else:
                embed = Embeds.success(description)
            await interaction.followup.send(embed=embed, ephemeral=True)

            # They're already locked out by now, so getting this wrong doesn't hold anything up
            if delete_from or delete_until:
                await self._ask_to_delete(interaction, user.id, delete_from, delete_until)

        elif action == "remove":
            # Whoever has control of a compromised account could otherwise undo its quarantine
            if user.id == interaction.user.id:
                Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) tried to release themselves from quarantine.")
                embed = Embeds.error("You can't release yourself from quarantine.")
                await interaction.followup.send(embed=embed, ephemeral=True)
                return

            result = await release_user(interaction.guild, user.id, user.name, interaction.user.id, mistake)

            if not result.get("success"):
                embed = Embeds.error(result.get("error"))
                await interaction.followup.send(embed=embed, ephemeral=True)
                return

            forget_recent(interaction.guild.id, user.id)
            Logger.info(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) released \"{user.name}\" (ID: {user.id}) from quarantine{" as it was a mistake" if mistake else ""}.")

            description = f"<@{user.id}> has been released from quarantine."

            if result.get("is_waiting"):
                if await self._put_back_in_waiting(interaction.guild, user.id, interaction.user.id):
                    description += " They weren't verified before, so they're waiting to be verified again."
                else:
                    result.get("failed").append("set up verifying them again, so check the bot log")

            if mistake:
                description += f" {result.get("forgotten")} image(s) won't be counted as a scam again."

            if result.get("failed"):
                embed = Embeds.warning(f"{description} Couldn't {" or ".join(result.get("failed"))}.")
            else:
                embed = Embeds.success(description)
            await interaction.followup.send(embed=embed, ephemeral=True)

        else:
            result = await quarantine_list(interaction.guild.id)

            if not result.get("success"):
                embed = Embeds.error(result.get("error"))
                await interaction.followup.send(embed=embed, ephemeral=True)
                return

            entries = result.get("entries") or ()

            if not entries:
                embed = Embeds.info("No users are currently quarantined.")
                await interaction.followup.send(embed=embed, ephemeral=True)
                return

            # Cap the output so huge lists cannot overflow the embed description limit
            lines = [f"<@{user_id}> - added by <@{added_by_id}> <t:{int(added_at)}:R>: {shorten(discord.utils.escape_markdown(reason or "No reason given."), 75)}" for user_id, added_by_id, reason, added_at in entries[:25]]

            if len(entries) > 25:
                lines.append(f"...and {len(entries) - 25} more.")

            embed = Embeds.info("\n".join(lines))
            await interaction.followup.send(embed=embed, ephemeral=True)

    @scam_group.command(name="learn", description="Remember the images in a message as scams, even if it has been deleted.")
    @app_commands.describe(message="Link to or ID of the message.")
    @app_commands.check(is_bot_admin)
    async def learn_scam(self, interaction: discord.Interaction, message: str):
        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True)

        result = await self._review_images(interaction, message)

        if not result:
            return

        learnt = await learn_images(0, 0, result.get("message_id"), f"added by {interaction.user.name}", by_admin=True)

        if learnt:
            Logger.info(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) added {learnt} scam image(s) from a message (Message ID: {result.get("message_id")}).")
            embed = Embeds.success(f"{learnt} image(s) will be recognised as scams from now on. Whoever sent the message hasn't been quarantined.")
        elif result.get("known"):
            embed = Embeds.info("The images in that message are already known scams.")
        else:
            embed = Embeds.error("The images in that message are too plain to recognise, as they'd match others by accident.")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @scam_group.command(name="forget", description="Stop recognising the images in a message as scams.")
    @app_commands.describe(message="Link to or ID of any message with the images in it.")
    @app_commands.check(is_bot_admin)
    async def forget_scam(self, interaction: discord.Interaction, message: str):
        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True)

        result = await self._review_images(interaction, message)

        if not result:
            return

        forgotten = await forget_message(result.get("message_id"))

        if forgotten:
            Logger.info(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) stopped {forgotten} image(s) from counting as a scam using a message (Message ID: {result.get("message_id")}).")
            embed = Embeds.success(f"{forgotten} image(s) won't be counted as a scam from now on. Anyone who was quarantined for sending them still has to be released.")
        else:
            embed = Embeds.error("None of the images in that message could be opened.")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @scam_group.command(name="list", description="Show the scams that Pookie Bot recognises.")
    @app_commands.check(is_bot_admin)
    async def list_scams(self, interaction: discord.Interaction):
        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True)

        try:
            entries = await fetch_scams()
        except Exception as e:
            Logger.error("Failed to fetch known scams. Check log.", str(e))
            embed = Embeds.error("Unknown error occurred whilst interacting with the database.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        # These are stored in UTC, and 0 means it didn't come from a compromised account
        lines = [f"**{discord.utils.escape_markdown(name)}**{f" (<@{user_id}>)" if user_id else ""} - {count} image(s), last added {discord.utils.format_dt(added_at.replace(tzinfo=datetime.UTC), "R")}" for name, user_id, count, added_at in entries[:25]]

        if len(entries) > 25:
            lines.append(f"...and {len(entries) - 25} more.")

        lines.append(f"\n{sum(entry[2] for entry in entries)} image(s) and {count_phrases()} phrase(s) in total.")
        embed = Embeds.info("\n".join(lines))
        await interaction.followup.send(embed=embed, ephemeral=True)

    # =========
    # ANTI-SCAM
    # =========

    @commands.Cog.listener()
    async def on_ready(self):
        for server_config in config.get("servers") or []:
            guild = self.bot.get_guild(server_config.get("guild_id"))

            # Discord can take longer to send the server if it's having problems
            if guild and not guild.unavailable:
                self._check_permissions(guild)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        # There's no reason for the bot to check itself
        if message.author.id == self.bot.user.id:
            return

        # Forwarding something to the bot might be a report, anything else in DMs is ignored
        if not get_guild_id(message):
            if message.message_snapshots:
                await ask_report(self.bot, message)
            return

        if not message.guild or not get_guild_config(message.guild.id) or is_log_channel(message.channel):
            return

        await self._respond_to_message(message, check_message(message))

    # Checks edits too, as scams can be hidden by sending something harmless first
    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent):
        message = payload.message
        cached = payload.cached_message

        # Bots edit their own messages constantly, often in several channels at once. Images added to them are still scanned
        if message.author.bot or not message.guild or not get_guild_config(message.guild.id) or is_log_channel(message.channel):
            return

        # Pinning a message & link previews also count as an edit to Discord
        if not message.edited_at or (discord.utils.utcnow() - message.edited_at).total_seconds() > 60:
            return
        if cached and cached.content == message.content and [attachment.id for attachment in cached.attachments] == [attachment.id for attachment in message.attachments]:
            return

        try:
            original = await fetch_original(message.id)
        except Exception as e:
            original = None
            Logger.warning(f"Failed to fetch what an edited message used to say (Message ID: {message.id}). Check log.", str(e))

        await self._respond_to_message(message, check_edit(message, original or (get_message_data(cached) if cached else None)))

    # Runs once for everything a rule does, so blocking a message & timing someone out are two separate events
    @commands.Cog.listener()
    async def on_automod_action(self, execution: discord.AutoModAction):
        rules = (config.get("antiscam") or {}).get("automod_rules") or []

        if execution.rule_id not in rules or not get_guild_config(execution.guild_id):
            return

        if execution.user_id == self.bot.user.id or (execution.channel and is_log_channel(execution.channel)):
            return

        username = execution.member.name if execution.member else await fetch_username(self.bot, execution.user_id)
        await respond(execution.guild, execution.user_id, username, {"reason": f"Triggered an AutoMod rule (ID: {execution.rule_id}).", "channel_id": execution.channel_id})

    # ================
    # INTERNAL HELPERS
    # ================

    # Puts someone back through the gatekeeper with a new join message & another 24 hours, returning whether it worked
    async def _put_back_in_waiting(self, guild: discord.Guild, user_id: int, released_by_id: int) -> bool:
        channel = await get_joins_channel(guild, get_guild_config(guild.id))
        message_id = 0

        if channel:
            embed = Embeds.info(f"<@{user_id}> was released from quarantine by <@{released_by_id}> and is awaiting verification, as they weren't verified before. They will be banned <t:{int(time.time() + 86400)}:R> unless verified.\n\n**Only verify users if you know who they are.**")

            try:
                message = await channel.send(embed=embed, view=VerificationView())
                message_id = message.id
            except Exception as e:
                Logger.warning(f"Failed to post that someone is waiting to be verified again (ID: {user_id}). Check log.", str(e) or type(e).__name__)

        # They're still tracked without a message, as the 24 hours applies either way
        is_registered = await register_pending(guild.id, user_id, message_id)

        if is_registered:
            Logger.info(f"A released user (ID: {user_id}) was put back to waiting to be verified.")

        return is_registered and bool(message_id)

    # Finds what someone sent between two times & asks before deleting any of it
    async def _ask_to_delete(self, interaction: discord.Interaction, user_id: int, delete_from: str | None, delete_until: str | None):
        period = self._read_period(delete_from, delete_until)

        if not period.get("success"):
            embed = Embeds.error(f"Nothing was deleted. {period.get("error")}")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        start = period.get("start")
        end = period.get("end")

        try:
            messages = dict(await fetch_sent_messages(interaction.guild.id, user_id, start, end))
        except Exception as e:
            Logger.warning(f"Failed to fetch what a quarantined user sent (ID: {user_id}). Check log.", str(e) or type(e).__name__)
            embed = Embeds.error("Nothing was deleted, as the database couldn't be reached. Try again shortly.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        # Discord shows these in the time zone of whoever is looking at them
        times = f"<t:{int(start.timestamp())}:f> to <t:{int(end.timestamp())}:f>"

        if not messages:
            embed = Embeds.info(f"<@{user_id}> hasn't sent anything from {times}, so there's nothing to delete.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        message_id, channel_id = next(iter(messages.items()))
        link = f"https://discord.com/channels/{interaction.guild.id}/{channel_id}/{message_id}"

        embed = Embeds.warning(f"Delete **{len(messages):,}** message(s) from <@{user_id}>, sent from {times}?\n\nThe first one is [this message]({link}) in <#{channel_id}>.")
        view = DeleteView(user_id, messages)
        view.message = await interaction.followup.send(embed=embed, view=view, ephemeral=True, wait=True)

    # Works out which times to delete messages between, or what's wrong with them
    def _read_period(self, delete_from: str | None, delete_until: str | None) -> dict:
        if not delete_from:
            return {
                "success": False,
                "error": "`delete_from` is needed as well, to know where to start."
            }

        now = discord.utils.utcnow()
        start = parse_time(delete_from, get_timezone())
        end = parse_time(delete_until, get_timezone(), is_end=True) if delete_until else now
        error = None

        if not start or not end:
            error = f"I don't know when \"{discord.utils.escape_markdown(delete_until if start else delete_from)}\" is. Try something such as `2h`, `14:30` or `31/12/2026 14:30`."
        elif start >= now:
            error = "That hasn't happened yet."
        elif start < now - datetime.timedelta(days=14, minutes=1):
            error = "Discord only lets me delete messages from the last 14 days."
        elif end <= start:
            error = "`delete_until` has to be after `delete_from`."

        if error:
            return {
                "success": False,
                "error": error
            }

        # Anything right on the limit would be too old by the time it's confirmed
        return {
            "success": True,
            "start": max(start, now - datetime.timedelta(days=13, hours=23)),
            "end": min(end, now)
        }

    # Deals with whoever sent a message if it looks like a scam
    async def _respond_to_message(self, message: discord.Message, scam: dict | None):
        if not scam:
            return

        # Webhooks & some apps aren't in the server
        can_quarantine = not message.author.bot or bool(message.guild.get_member(message.author.id))
        await respond(message.guild, message.author.id, message.author.name, scam, can_quarantine)

    # Scans the images in a message someone entered, or tells them why that isn't possible & returns None
    async def _review_images(self, interaction: discord.Interaction, message: str) -> dict | None:
        message_id = get_message_id(message)

        if not message_id:
            embed = Embeds.error("That isn't a valid message link or ID.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return None

        try:
            result = await review_message(message_id)
        except Exception as e:
            Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) tried to check the images in a message (Message ID: {message_id}) but it failed. Check log.", str(e))
            embed = Embeds.error("Couldn't check the images in that message right now. Try again shortly.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return None

        # Only images from messages that were logged can be checked
        if not result.get("images"):
            embed = Embeds.error("There are no saved images for that message.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return None

        return {**result, "message_id": message_id}

    # Warns about anything that would stop the bot from dealing with a compromised account, as it would be too late to find out then
    def _check_permissions(self, guild: discord.Guild):
        permissions = guild.me.guild_permissions
        needed = {
            "Time Out Members": permissions.moderate_members,
            "Manage Roles": permissions.manage_roles,
            "Manage Messages": permissions.manage_messages
        }

        # Discord only sends AutoMod events to bots that can manage the server
        if (config.get("antiscam") or {}).get("automod_rules"):
            needed["Manage Server"] = permissions.manage_guild

        missing = [name for name, allowed in needed.items() if not allowed]

        if missing:
            Logger.warning(f"Anti-scam is missing permissions in \"{guild.name}\" (ID: {guild.id}): {", ".join(missing)}.")

        role = guild.get_role((get_guild_config(guild.id).get("roles") or {}).get("verified"))

        if not role:
            Logger.warning(f"Anti-scam could not find the verified role in \"{guild.name}\" (ID: {guild.id}).")
        elif role >= guild.me.top_role:
            Logger.warning(f"Anti-scam can't remove the verified role in \"{guild.name}\" (ID: {guild.id}), as it's above the bot's own role.")

async def setup(bot):
    await bot.add_cog(Moderation(bot))
