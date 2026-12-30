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

import discord

from typing import Literal
from discord import app_commands
from discord.ext import commands

from utilities.embeds import Embeds
from utilities.output import Logger
from utilities.config import get_colour
from utilities.helpers import is_admin
from utilities.quarantine import quarantine_list, quarantine_user, release_user
from utilities.database import is_quarantined
from utilities.posts import shorten

class Moderation(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="echo", description="Echoes a message as Pookie Bot.")
    @app_commands.describe(message="What message you want Pookie Bot to send.", channel="Which channel you want Pookie Bot to send it in.", enable_embed="Whether you want Pookie Bot to place it in an embed.")
    @app_commands.rename(enable_embed="embed")
    async def echo(self, interaction: discord.Interaction, message: str, channel: discord.TextChannel, enable_embed: bool = True):
        # Require bot admin / server admin perms to run echo command
        if not (interaction.user.guild_permissions.administrator or is_admin(interaction.user.id)):
            Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) tried to send an echo but was blocked as they do not have permission.")
            embed = Embeds.error("You don't have permission to do that.")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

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
        except Exception:
            try:
                Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) tried to send an echo but an exception occurred whilst processing.")
                embed = Embeds.error(f"Failed to send message to <#{channel.id}>.")
                await interaction.followup.send(embed=embed, ephemeral=True)
            except Exception:
                Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) tried to send an echo but an exception occurred whilst processing and failed to respond.")
        return

    @app_commands.command(name="quarantine", description="Lock a compromised account out of the server or let it back in.")
    @app_commands.describe(action="Whether to add, remove or list quarantined users. Remove also verifies them again.", user="User to target. Required for add and remove.", reason="Why they are being quarantined.", mistake="Whether removing a false alarm, which also forgets any scam images learnt from them.")
    async def quarantine(self, interaction: discord.Interaction, action: Literal["add", "remove", "list"] = "add", user: discord.User = None, reason: app_commands.Range[str, 1, 400] = "No reason given.", mistake: bool = False):
        # Require bot admin / server admin perms to manage quarantines
        if not (interaction.user.guild_permissions.administrator or is_admin(interaction.user.id)):
            Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) tried to {action} a quarantine but was blocked as they do not have permission.")
            embed = Embeds.error("You don't have permission to do that.")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        # Add & remove target a specific user, so one must be provided
        if action in ("add", "remove") and user is None:
            embed = Embeds.error("You must provide a user for this action.")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True)

        if action == "add":
            if user.bot:
                embed = Embeds.error("Bots can't be quarantined.")
                await interaction.followup.send(embed=embed, ephemeral=True)
                return

            if await is_quarantined(interaction.guild.id, user.id):
                embed = Embeds.error(f"<@{user.id}> is already quarantined.")
                await interaction.followup.send(embed=embed, ephemeral=True)
                return

            result = await quarantine_user(interaction.guild, user.id, user.name, interaction.user.id, reason)
            Logger.info(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) quarantined \"{user.name}\" (ID: {user.id}).")

            if result.get("success"):
                embed = Embeds.success(f"<@{user.id}> has been quarantined.")
            else:
                embed = Embeds.warning(f"<@{user.id}> was only partly quarantined. Couldn't {" or ".join(result.get("failed"))}.")
            await interaction.followup.send(embed=embed, ephemeral=True)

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

            Logger.info(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) released \"{user.name}\" (ID: {user.id}) from quarantine{" as it was a mistake" if mistake else ""}.")

            if result.get("failed"):
                embed = Embeds.warning(f"<@{user.id}> has been released from quarantine. Couldn't {" or ".join(result.get("failed"))}.")
            else:
                embed = Embeds.success(f"<@{user.id}> has been released from quarantine.")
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
            lines = [f"<@{user_id}> - added by <@{added_by_id}> <t:{int(added_at.timestamp())}:R>: {shorten(discord.utils.escape_markdown(reason or "No reason given."), 75)}" for user_id, added_by_id, reason, added_at in entries[:25]]

            if len(entries) > 25:
                lines.append(f"...and {len(entries) - 25} more.")

            embed = Embeds.info("\n".join(lines))
            await interaction.followup.send(embed=embed, ephemeral=True)

async def setup(bot):
    await bot.add_cog(Moderation(bot))
