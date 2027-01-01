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

# Handles the gatekeeper
# - Verify command
# - Members joining, leaving & being banned
# - Sweeper for pre-verified members, missed joins & anyone who wasn't verified in time

import asyncio
import time
import discord

from typing import Literal
from discord import app_commands
from discord.ext import commands, tasks

from utilities.config import config, get_guild_config
from utilities.embeds import Embeds
from utilities.output import Logger
from utilities.helpers import fetch_username, is_admin
from utilities.invites import ban_user, preverify_logic, preverify_list, verify_member, fetch_join_state, register_pending, get_joins_channel, retire_join_message, update_countdown
from utilities.database import is_quarantined, clear_pending, clear_verification_state, extend_pending, fetch_deadlines, fetch_preverified_users, fetch_expired_pending
from utilities.interactions import VerificationView
from utilities.logs import fetch_state, save_missed_join, save_state

# Check if a use of the verify command counts towards its limit. Listing & removing don't let anyone in, and neither does forgetting to pick a user
def is_verify_limited(interaction: discord.Interaction) -> bool:
    return interaction.namespace.action not in ("list", "remove") and interaction.namespace.user is not None

# Fetch the limit on the verify command, or None if this use doesn't count towards it
def get_verify_cooldown(interaction: discord.Interaction) -> app_commands.Cooldown | None:
    return app_commands.Cooldown(3, 86400) if is_verify_limited(interaction) else None

class Invites(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

        # Members currently going through the gatekeeper, so nobody is put through it twice at once
        self.joining = set()

        # Whether the bot is connected to Discord, as nobody can be verified & nobody who joins is seen until it is
        self.is_connected = True
        self.connection_lock = asyncio.Lock()

        # Servers where the countdowns on join messages are wrong, and the task updating them
        self.outdated_countdowns = set()
        self.countdown_updater = None

        # Starts auto-sweeper when cog starts
        self.verify_sweeper.start()

        # Starts remembering when the bot was last connected when cog starts
        self.connection_checker.start()

    def cog_unload(self):
        self.verify_sweeper.cancel()
        self.connection_checker.cancel()

        if self.countdown_updater:
            self.countdown_updater.cancel()

    @app_commands.checks.dynamic_cooldown(get_verify_cooldown, key=lambda interaction: (interaction.user.id, is_verify_limited(interaction)))
    @app_commands.command(name="verify", description="Manually verify a user or manage automatic member verification on member join.")
    @app_commands.describe(action="Whether to add, remove, or list pre-verified users. Add also manually verifies existing members.", user="User to target. Required for add and remove.")
    async def verify(self, interaction: discord.Interaction, action: Literal["add", "remove", "list"] = "add", user: discord.User = None):
        # Add & remove target a specific user, so one must be provided
        if action in ("add", "remove") and user is None:
            Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) tried to {action.lower()} a verification without providing a user.")
            embed = Embeds.error("You must provide a user for this action.")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True)

        if action == "add":
            state = await is_quarantined(interaction.guild.id, user.id)
            if state is None:
                embed = Embeds.error("Couldn't check quarantine status right now. Try again shortly.")
            if state:
                embed = Embeds.error("This user is currently quarantined and cannot be verified.")
            # Shared send message
            if state is None or state:
                await interaction.followup.send(embed=embed, ephemeral=True)
                return

            member = interaction.guild.get_member(user.id)
            if member:
                server_config = get_guild_config(interaction.guild.id)

                # Already has the role, so there is nothing to do
                verified_role_id = (server_config.get("roles") or {}).get("verified")

                if verified_role_id and any(role.id == verified_role_id for role in member.roles):
                    Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) tried to verify \"{member.name}\" (ID: {member.id}) but they are already verified.")
                    embed = Embeds.error(f"<@{user.id}> is already verified.")
                    await interaction.followup.send(embed=embed, ephemeral=True)
                    return

                # Fetch any pending join message before verify_member() deletes the row
                join_state = await fetch_join_state(interaction.guild.id, user.id)
                old_message_id = join_state.get("pending_message_id")

                # User is in server, manually verify
                if await verify_member(member):
                    embed = Embeds.success(f"<@{user.id}> has been manually verified.")

                    # Retire the gatekeeper message, matching what the verify button does
                    await retire_join_message(interaction.guild, server_config, old_message_id, Embeds.info(f"<@{user.id}> was verified by <@{interaction.user.id}>."))
                else:
                    embed = Embeds.error(f"Failed to verify <@{user.id}>. Check logs.")
                await interaction.followup.send(embed=embed, ephemeral=True)
                return
            else:
                # User is not in server, pre-verify
                result = await preverify_logic(self.bot, action, interaction.guild.id, user.id, interaction.user.id)
                if not result.get("success"):
                    embed = Embeds.error(result.get("error"))
                else:
                    embed = Embeds.success(f"<@{user.id}> will bypass verification when they join.")
                await interaction.followup.send(embed=embed, ephemeral=True)
                return

        elif action == "remove":
            join_state = await fetch_join_state(interaction.guild.id, user.id)

            if not join_state.get("success"):
                embed = Embeds.error("Couldn't check who pre-verified this user right now. Try again shortly.")
                await interaction.followup.send(embed=embed, ephemeral=True)
                return

            preverified_by_id = join_state.get("preverified_by_id")

            # Require bot admin / user ban perms to undo someone else's pre-verification
            if preverified_by_id and preverified_by_id != interaction.user.id and not (interaction.user.guild_permissions.ban_members or is_admin(interaction.user.id)):
                Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) tried to remove pre-verification for \"{user.name}\" (ID: {user.id}) but was blocked as someone else added it.")
                embed = Embeds.error("You can only remove users you pre-verified yourself.")
                await interaction.followup.send(embed=embed, ephemeral=True)
                return

            # Just remove from pre_verified list
            result = await preverify_logic(self.bot, action, interaction.guild.id, user.id, interaction.user.id)
            if not result.get("success"):
                embed = Embeds.error(result.get("error"))
            else:
                embed = Embeds.success(f"<@{user.id}> will no longer bypass verification when they join.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        elif action == "list":
            # Fetch all entries for this server
            result = await preverify_list(interaction.guild.id)

            if not result.get("success"):
                embed = Embeds.error(result.get("error"))
                await interaction.followup.send(embed=embed, ephemeral=True)
                return

            entries = result.get("entries") or ()

            if not entries:
                embed = Embeds.info("No users are currently pre-verified.")
                await interaction.followup.send(embed=embed, ephemeral=True)
                return

            # Cap the output so huge lists cannot overflow the embed description limit
            lines = [f"<@{user_id}> - added by <@{added_by_id}> <t:{int(added_at)}:R>" for user_id, added_by_id, added_at in entries[:25]]

            if len(entries) > 25:
                lines.append(f"...and {len(entries) - 25} more.")

            embed = Embeds.info("\n".join(lines))
            await interaction.followup.send(embed=embed, ephemeral=True)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        # Prevents bots being put through this automated system - they go through a different permission flow via oauth limited to admins, they don't need checking
        if member.bot:
            Logger.info(f"\"{member.name}#{member.discriminator}\" (ID: {member.id}) joined \"{member.guild.name}\" (ID: {member.guild.id}) as a bot, skipping gatekeeper.")
            return

        key = (member.guild.id, member.id)

        # The sweeper could have found them at the same moment they joined
        if key in self.joining:
            return

        self.joining.add(key)

        try:
            await self._process_join(member)
        finally:
            self.joining.discard(key)

    # Retires the gatekeeper message when a pending member leaves, so its buttons don't linger on someone who isn't here
    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        # Match server in config
        server_config = get_guild_config(member.guild.id)

        if not server_config:
            return

        # They could leave before the message about them joining has been sent
        if (member.guild.id, member.id) in self.joining:
            for _ in range(60):
                if (member.guild.id, member.id) not in self.joining:
                    break
                await asyncio.sleep(0.5)

            # They're already back, so it's the right message to leave up
            if member.guild.get_member(member.id):
                return

        # Only members still pending have anything to update
        join_state = await fetch_join_state(member.guild.id, member.id)
        message_id = join_state.get("pending_message_id")

        # There might not be a message if it couldn't be sent, so check when they joined instead
        if not join_state.get("pending_join_time"):
            return

        # A ban raises this event too, and on_member_ban() deals with those
        try:
            await member.guild.fetch_ban(discord.Object(id=member.id))
            return
        except discord.NotFound:
            pass
        except Exception:
            Logger.warning(f"\"{member.name}\" (ID: {member.id}) left whilst pending but the ban list could not be checked. Updating their join message anyway.")

        # They were verified by hand or the database failed when they were, so there is nothing left to wait for
        verified_role_id = (server_config.get("roles") or {}).get("verified")

        if any(role.id == verified_role_id for role in member.roles):
            try:
                await clear_pending(member.guild.id, member.id)
            except Exception as e:
                Logger.error(f"\"{member.name}\" (ID: {member.id}) left after being verified but could not be removed from pending verifications, so they will be banned. Manual correction required. Check log.", str(e))
                return

            await retire_join_message(member.guild, server_config, message_id, Embeds.info(f"<@{member.id}> was verified, but has since left the server."))
            Logger.info(f"\"{member.name}\" (ID: {member.id}) left \"{member.guild.name}\" (ID: {member.guild.id}) after being verified, so they were removed from pending verifications.")
            return

        # Match the live countdown used on the original join message
        deadline = f"<t:{int(join_state.get("pending_join_time") + 86400)}:R>"

        embed = Embeds.warning(f"<@{member.id}> left before verifying. They will still be banned {deadline} unless they rejoin and are verified.")

        # The pending row is deliberately left in place so the gatekeeper timer keeps running whilst they are away

        await retire_join_message(member.guild, server_config, message_id, embed)

        Logger.info(f"\"{member.name}\" (ID: {member.id}) left \"{member.guild.name}\" (ID: {member.guild.id}) whilst pending verification. The gatekeeper timer still applies.")

    # Stops waiting for a pending member once they're given the verified role by hand, or they'd still be banned if they left
    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        server_config = get_guild_config(after.guild.id)
        role = after.guild.get_role(((server_config or {}).get("roles") or {}).get("verified"))

        if not role or role in before.roles or role not in after.roles:
            return

        # The bot removes anyone it verifies itself & writes its own message, so give it a moment to do that first
        await asyncio.sleep(5)
        member = after.guild.get_member(after.id)

        # They might have left or lost the role again since
        if not member or role not in member.roles:
            return

        join_state = await fetch_join_state(member.guild.id, member.id)

        if not join_state.get("pending_join_time"):
            return

        try:
            await clear_verification_state(member.guild.id, member.id)
        except Exception as e:
            Logger.warning(f"\"{member.name}\" (ID: {member.id}) was verified by hand but could not be removed from pending verifications. It will be tried again within the hour. Check log.", str(e))
            return

        await retire_join_message(member.guild, server_config, join_state.get("pending_message_id"), Embeds.info(f"<@{member.id}> was verified by hand."))
        Logger.info(f"\"{member.name}\" (ID: {member.id}) was verified by hand in \"{member.guild.name}\" (ID: {member.guild.id}).")

    # Stops waiting for a pending member once they're banned, whoever it was done by
    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.User | discord.Member):
        server_config = get_guild_config(guild.id)

        if not server_config:
            return

        # The bot removes anyone it bans itself & writes its own message, so give it a moment to do that first
        await asyncio.sleep(5)
        await self._clear_banned(guild, server_config, user.id, user.name)

    @commands.Cog.listener()
    async def on_disconnect(self):
        self.is_connected = False

    @commands.Cog.listener()
    async def on_ready(self):
        self.is_connected = True

    @commands.Cog.listener()
    async def on_resumed(self):
        self.is_connected = True

    # Run every minute to remember when the bot was last connected
    @tasks.loop(minutes=1)
    async def connection_checker(self):
        if not self.is_connected:
            return

        for server_config in config.get("servers") or []:
            guild = self.bot.get_guild(server_config.get("guild_id"))

            if not guild or guild.unavailable:
                continue

            try:
                await self._extend_timers(guild)
            except Exception:
                # The database is down, so this is counted as being offline & they're given more time once it's back
                pass

    # Ensure bot & cache is ready first before task starts
    @connection_checker.before_loop
    async def before_connection_checker(self):
        await self.bot.wait_until_ready()

    # Run every hour to catch users who didn't get verified in 24h
    @tasks.loop(hours=1)
    async def verify_sweeper(self):
        # Everything the bot remembers is out of date, so try again next time
        if not self.is_connected:
            return

        try:
            # Servers where nobody should be banned this time
            failed_guilds = set()

            # =============================
            # PHASE 1: PRE-VERIFY CATCH-UP
            # =============================

            for server_config in config.get("servers") or []:
                guild_id = server_config.get("guild_id")
                guild = self.bot.get_guild(guild_id) if guild_id else None

                # Discord can take longer to send the server if it's having problems
                if not guild or guild.unavailable:
                    continue

                # Make sure the member cache is complete, otherwise present members could be missed this run
                if not guild.chunked:
                    try:
                        # Timeout if Discord never answers, or this would be stuck forever
                        await asyncio.wait_for(guild.chunk(), timeout=60)
                    except Exception:
                        Logger.warning(f"Failed to fetch the full member list for \"{guild.name}\" (ID: {guild.id}). Pre-verification catch-up may be incomplete this run.", task=True)

                try:
                    preverified_users = await fetch_preverified_users(guild_id)
                except Exception:
                    Logger.warning("Verification sweeper failed to fetch the pre-verified list from the database.", task=True)
                    preverified_users = ()

                for user_id, added_by_id in preverified_users:
                    member = guild.get_member(user_id)

                    # Not in the server yet - on_member_join() will verify them when they arrive
                    if not member:
                        continue

                    # Fetch any pending join message before the row is deleted
                    join_state = await fetch_join_state(guild_id, user_id)
                    old_message_id = join_state.get("pending_message_id")
                    verified_role_id = (server_config.get("roles") or {}).get("verified")

                    # They were given the role by hand, so there's nothing left to do
                    if any(role.id == verified_role_id for role in member.roles):
                        try:
                            await clear_verification_state(guild_id, user_id)
                        except Exception as e:
                            Logger.warning(f"\"{member.name}\" (ID: {member.id}) was already verified but their pre-verification could not be removed. It will be tried again next time. Check log.", str(e), task=True)
                            continue

                        await retire_join_message(guild, server_config, old_message_id, Embeds.info(f"<@{member.id}> was verified by hand."), task=True)
                        Logger.info(f"\"{member.name}\" (ID: {member.id}) was already verified, so their pre-verification was removed.", task=True)
                        continue

                    if await verify_member(member, task=True):
                        Logger.info(f"\"{member.name}\" (ID: {member.id}) was caught by the pre-verification sweep and verified.", task=True)

                        channel = await get_joins_channel(guild, server_config)
                        await self._announce_preverify(channel, member.id, added_by_id, old_message_id, task=True)

                # =====================
                # PHASE 2: MISSED JOINS
                # =====================

                # Both have to be before the ban sweep, as they give people more time
                try:
                    await self._extend_timers(guild)
                    await self._catch_up_joins(guild, server_config)
                except Exception as e:
                    # Some of them could be owed more time
                    failed_guilds.add(guild.id)
                    Logger.warning(f"Failed to check for anyone who joined \"{guild.name}\" (ID: {guild.id}) whilst the bot was offline. It will be tried again next time. Check log.", str(e) or type(e).__name__, task=True)

            # ==================
            # PHASE 3: BAN SWEEP
            # ==================

            # Fetch everyone whose join_time was more than 24 hours ago, excluding anyone in pre-verified table
            expired_users = await fetch_expired_pending()

            # Loop through all the expired users and ban
            for entry in expired_users:
                user_id, guild_id, message_id = entry

                # Anyone quarantined is ignored, even if the database doesn't know about it yet. They're left for next time if it can't be checked
                if guild_id in failed_guilds or await is_quarantined(guild_id, user_id) is not False:
                    continue

                # Fetch username once for ban_user & logging / embeds
                username = await fetch_username(self.bot, user_id)

                guild = self.bot.get_guild(guild_id)

                # Everyone would look like they've left if Discord hasn't sent the server yet, so try again next time
                if guild and guild.unavailable:
                    continue

                # Safely navigate the nested dictionaries
                server_config = get_guild_config(guild_id)

                if guild:
                    # Handle manual verification
                    try:
                        # Find member in guild using API, not cache
                        member = await guild.fetch_member(user_id)

                        # Fetch verified role ID from config
                        verified_role_id = (server_config.get("roles") or {}).get("verified")

                        # Fetch the actual role object from the guild
                        role = guild.get_role(verified_role_id) if verified_role_id else None

                        if not role:
                            Logger.warning(f"\"{username}\" (ID: {user_id}) will not be automatically verified or removed, as verified role cannot be found in \"{guild.name}\" (ID: {guild.id}).", task=True)
                            continue
                        if any(r.id == role.id for r in member.roles):
                            # Enable Task log mode via True
                            Logger.info(f"\"{username}\" (ID: {user_id}) was manually verified, ignoring & removing.", task=True)
                            await clear_pending(guild_id, user_id)
                            await retire_join_message(guild, server_config, message_id, Embeds.info(f"<@{user_id}> was verified by hand."), task=True)
                            continue
                    except discord.NotFound:
                        # This means they've likely left the server, so will proceed with standard logic unless they were banned whilst the bot was offline
                        try:
                            await guild.fetch_ban(discord.Object(id=user_id))
                            await self._clear_banned(guild, server_config, user_id, username, task=True)
                            continue
                        except discord.NotFound:
                            pass
                        except Exception:
                            Logger.warning(f"\"{username}\" (ID: {user_id}) could not be checked against the ban list during sweep.", task=True)
                            continue
                    except Exception:
                        Logger.warning(f"\"{username}\" (ID: {user_id}) could not be fetched during sweep.", task=True)
                        continue

                    # Calls ban function
                    success = await ban_user(self.bot, guild, user_id, username, reason="Gatekeeper timeout: Failed to verify within 24 hours.", task=True)

                    if success:
                        Logger.info(f"\"{username}\" (ID: {user_id}) was banned for verification timeout.", task=True)

                        try:
                            # Use "or {}" to force a dictionary even if the key is explicitly None
                            channels_cfg = server_config.get("channels") or {}
                            channel_id = channels_cfg.get("joins")

                            # Only attempt to get the channel if we have a valid integer ID
                            try:
                                channel = await guild.fetch_channel(channel_id) if channel_id else None
                            except Exception:
                                Logger.warning(f"\"{username}\" (ID: {user_id}) was auto-banned but failed to update their join message as the channel could not be fetched.", task=True)
                                continue

                            # There isn't a message if it couldn't be sent when they joined
                            if channel and message_id:
                                # Find initial join message
                                message = await channel.fetch_message(message_id)

                                # Update message & remove buttons
                                embed = Embeds.info(f"<@{user_id}> wasn't verified within 24 hours and was auto-banned.")

                                await message.edit(embed=embed, view=None)
                        except Exception:
                            Logger.warning(f"\"{username}\" (ID: {user_id}) was auto-banned but failed to update their join message.", task=True)
                    else:
                        Logger.warning(f"\"{username}\" (ID: {user_id}) could not be banned for verification timeout.", task=True)
                else:
                    # Clear the orphaned entries where bot is no longer in guild
                    Logger.info(f"\"{username}\" (ID: {user_id}) was removed from database as bot is no longer in server (ID: {guild_id}).", task=True)
                    await clear_pending(guild_id, user_id)
        except Exception as e:
            Logger.warning("A critical error occurred whilst running the verification sweeper task, but was caught by the global task exception capture to prevent the task stopping.", str(e), task=True)

    # Ensure bot & cache is ready first before task starts
    @verify_sweeper.before_loop
    async def before_verify_sweeper(self):
        await self.bot.wait_until_ready()

    # ================
    # INTERNAL HELPERS
    # ================

    # Puts a new member through the gatekeeper, or straight into the server if they're pre-verified
    async def _process_join(self, member: discord.Member):
        # Match server in config
        server_config = get_guild_config(member.guild.id)

        if not server_config:
            Logger.warning(f"\"{member.name}\" (ID: {member.id}) joined \"{member.guild.name}\" (ID: {member.guild.id}) but the server is not in config.json, skipping gatekeeper.")
            return

        # Find the joins channel
        channel = await get_joins_channel(member.guild, server_config)

        # Fetch quarantine state
        quarantine = await is_quarantined(member.guild.id, member.id)

        embed = None

        if quarantine is None:
            Logger.warning(f"\"{member.name}\" (ID: {member.id}) could not be checked against the quarantined list due to a database exception. Falling back to standard verification.")
            embed = Embeds.warning(f"<@{member.id}> has joined the server but could not be checked against the quarantine list. If they are not quarantined, they require manual verification.")
        elif quarantine:
            Logger.info(f"\"{member.name}\" (ID: {member.id}) joined while quarantined. Ignoring verification flow.")
            embed = Embeds.warning(f"Quarantined account <@{member.id}> has joined the server. They will remain unverified and ignored by the gatekeeper system.")

        if embed and channel:
            try:
                await channel.send(embed=embed)
            except Exception:
                Logger.warning(f"Failed to send quarantine join warning for \"{member.name}\" (ID: {member.id}) in channel (ID: {channel.id}).")

        # Only a confirmed quarantine halts the gatekeeper
        if quarantine:
            return

        # Fetch pre-verification state & any leftover pending message from a previous join
        join_state = await fetch_join_state(member.guild.id, member.id)

        if not join_state.get("success"):
            # Fail towards the gatekeeper: treat them as a normal joiner rather than letting them through
            Logger.warning(f"\"{member.name}\" (ID: {member.id}) could not be checked against the pre-verified list due to a database exception. Falling back to standard verification.")

        old_message_id = join_state.get("pending_message_id")

        if not channel:
            Logger.error(f"\"{member.name}\" (ID: {member.id}) joined \"{member.guild.name}\" (ID: {member.guild.id}) but the joins channel could not be found. The gatekeeper timer still applies, so they must be verified manually via role grant.")

        # Pre-verified members skip the gate entirely
        if join_state.get("preverified_by_id"):
            # verify_member() handles role granting, database cleanup and its own logging
            if await verify_member(member):
                await self._announce_preverify(channel, member.id, join_state.get("preverified_by_id"), old_message_id)
                return

            # If granting the role fails, fall through to the standard flow so they are at least visible & pending
            Logger.warning(f"\"{member.name}\" (ID: {member.id}) is pre-verified but could not be verified on join. Falling back to standard verification.")

        # Standard flow: post the gatekeeper message with verification buttons
        message_id = 0
        message = None

        if channel:
            embed = Embeds.info(f"<@{member.id}> joined and is awaiting verification. Their account was created <t:{int(member.created_at.timestamp())}:R>. They will be banned <t:{int(time.time() + 86400)}:R> unless verified.\n\n**Only verify users if you know who they are.**")

            try:
                message = await channel.send(embed=embed, view=VerificationView())
                message_id = message.id
            except Exception:
                Logger.warning(f"\"{member.name}\" (ID: {member.id}) joined but the verification message could not be sent to the joins channel (ID: {channel.id}).")

        # Track them even if no message could be sent, so the 24 hour timer still applies. As message_id of 0 can never match a real message, so the buttons & sweeper edit safely don't
        if not await register_pending(member.guild.id, member.id, message_id):
            Logger.error(f"\"{member.name}\" (ID: {member.id}) joined but could not be added to pending verifications. The gatekeeper cannot track them. Manual verification or removal required.")

            # Disarm the buttons, as they cannot work without a database entry
            if message:
                try:
                    embed = Embeds.error(f"<@{member.id}> joined but couldn't be tracked due to a database error. Manual verification or removal required.")
                    await message.edit(embed=embed, view=None)
                except Exception:
                    Logger.warning(f"\"{member.name}\" (ID: {member.id})'s join message could not be updated to reflect the tracking failure (Message ID: {message_id}).")
            return

        # Retire the previous join message if they rejoined whilst still pending, so only the newest buttons are live
        if old_message_id and channel:
            try:
                old_message = await channel.fetch_message(old_message_id)

                # Link straight to the live message so it can be found without scrolling
                if message:
                    embed = Embeds.info(f"<@{member.id}> rejoined before being verified. Verification moved to [a newer message]({message.jump_url}).")
                else:
                    embed = Embeds.info(f"<@{member.id}> rejoined before being verified, but a new verification message could not be posted. Manual verification or removal required.")

                await old_message.edit(embed=embed, view=None)
            except Exception:
                Logger.warning(f"\"{member.name}\" (ID: {member.id}) rejoined but their previous join message could not be updated (Message ID: {old_message_id}).")

        Logger.info(f"\"{member.name}\" (ID: {member.id}) joined \"{member.guild.name}\" (ID: {member.guild.id}) and is pending verification.")

    # Gives everyone who is waiting to be verified more time if the bot was offline, as nobody could have verified them
    async def _extend_timers(self, guild: discord.Guild):
        state_name = f"connected_{guild.id}"
        count = 0

        # Only one at a time, or they could be given it twice
        async with self.connection_lock:
            checked_at = int(time.time())
            last_connected_at = int(await fetch_state(state_name) or checked_at)
            seconds = checked_at - last_connected_at

            # This normally runs every minute, so any longer means it was offline
            if seconds > 180:
                count = await extend_pending(guild.id, seconds)

                if count:
                    Logger.info(f"The bot was offline, so {count} member(s) waiting to be verified in \"{guild.name}\" (ID: {guild.id}) were given more time.", task=True)

            # Anything that checks again before this is saved would give them more time twice
            await save_state(state_name, str(checked_at), is_urgent=True)

        # Their join messages still say the old time. This doesn't wait for them, as it could take long enough to look like the bot was offline again
        if count:
            self.outdated_countdowns.add(guild.id)

            if not self.countdown_updater or self.countdown_updater.done():
                self.countdown_updater = asyncio.create_task(self._update_countdowns())

    # Updates the join message of everyone waiting to be verified, starting again if they're given more time in the meantime
    async def _update_countdowns(self):
        while self.outdated_countdowns:
            guild_id = self.outdated_countdowns.pop()
            guild = self.bot.get_guild(guild_id)

            if not guild:
                continue

            try:
                deadlines = await fetch_deadlines(guild_id)
            except Exception as e:
                Logger.warning(f"Failed to update the countdowns on join messages in \"{guild.name}\" (ID: {guild_id}). Check log.", str(e), task=True)
                continue

            for message_id, deadline in deadlines:
                # They're already wrong again, so start from the beginning
                if guild_id in self.outdated_countdowns:
                    break

                await update_countdown(guild, get_guild_config(guild_id), message_id, int(deadline))

    # Puts anyone who joined whilst the bot was offline through the gatekeeper, as Discord only says who joined whilst it's connected
    async def _catch_up_joins(self, guild: discord.Guild, server_config: dict):
        role = guild.get_role((server_config.get("roles") or {}).get("verified"))

        # Nobody is banned without this either
        if not role:
            return

        # There's no way of telling who has been missed, so nobody can be banned until there is
        if not guild.chunked:
            raise RuntimeError("Discord hasn't sent the full member list.")

        state_name = f"gatekeeper_{guild.id}"
        started_at = int(time.time())
        last_checked_at = await fetch_state(state_name)

        # The first time this runs there's nothing to compare to, so leave everyone who is already here alone
        for member in list(guild.members) if last_checked_at else []:
            # Go back an extra minute, as Discord's clock could be slightly different
            if member.bot or role in member.roles or not member.joined_at or member.joined_at.timestamp() < int(last_checked_at) - 60:
                continue

            # They're joining right now
            if (guild.id, member.id) in self.joining:
                continue

            quarantine = await is_quarantined(guild.id, member.id)
            join_state = await fetch_join_state(guild.id, member.id)

            # Try again next time, rather than risk missing someone or asking about them twice
            if quarantine is None or not join_state.get("success"):
                raise RuntimeError("The database couldn't be checked.")

            join_time = join_state.get("pending_join_time")
            message_id = join_state.get("pending_message_id")

            # That moves forward after the bot was offline, so go by when their join message was posted if there is one
            if join_time and message_id:
                join_time = discord.utils.snowflake_time(message_id).timestamp()

            # An entry from before they joined is left over from last time, so it doesn't count
            if quarantine or (join_time and join_time >= member.joined_at.timestamp() - 60):
                continue

            try:
                # The cache can be slightly behind, so check they weren't only just verified
                member = await guild.fetch_member(member.id)
            except discord.NotFound:
                continue

            if role in member.roles:
                continue

            Logger.info(f"\"{member.name}\" (ID: {member.id}) was found to have joined whilst the bot was offline.", task=True)

            if (config.get("modules") or {}).get("logs"):
                await save_missed_join(member)

            await self.on_member_join(member)

        await save_state(state_name, str(started_at))

    # Removes someone who was banned by something other than the bot from both verification tables, along with the buttons on their join message
    async def _clear_banned(self, guild: discord.Guild, server_config: dict, user_id: int, username: str, task: bool = False):
        join_state = await fetch_join_state(guild.id, user_id)

        # The bot has already dealt with it, or they weren't waiting for anything
        if not join_state.get("pending_join_time") and not join_state.get("preverified_by_id"):
            return

        try:
            await clear_verification_state(guild.id, user_id)
        except Exception as e:
            Logger.warning(f"\"{username}\" (ID: {user_id}) was banned but could not be removed from pending verifications. It will be tried again once their 24 hours are up. Check log.", str(e), task=task)
            return

        await retire_join_message(guild, server_config, join_state.get("pending_message_id"), Embeds.info(f"<@{user_id}> was banned."), task=task)
        Logger.info(f"\"{username}\" (ID: {user_id}) was banned, so they were removed from pending verifications.", task=task)

    # Announces a pre-verification in the joins channel. Retires the user's old join message if one exists so stale buttons never linger.
    async def _announce_preverify(self, channel, user_id: int, added_by_id: int, old_message_id: int = None, task: bool = False):
        if not channel:
            return

        embed = Embeds.info(f"<@{user_id}> joined and was pre-verified by <@{added_by_id}>.")

        try:
            if old_message_id:
                old_message = await channel.fetch_message(old_message_id)
                await old_message.edit(embed=embed, view=None)
            else:
                await channel.send(embed=embed)
        except Exception:
            Logger.warning(f"Pre-verification for user (ID: {user_id}) could not be announced in the joins channel (ID: {channel.id}).", task=task)

async def setup(bot):
    await bot.add_cog(Invites(bot))
