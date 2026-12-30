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

# Handles protecting the server from compromised accounts
# - Checking messages as they are sent, along with any images in them
# - AutoMod rules that count as a scam

import discord

from discord.ext import commands

from utilities.antiscam import check_message, respond, start, stop
from utilities.config import config, get_guild_config
from utilities.helpers import fetch_username
from utilities.output import Logger

class AntiScam(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        await start(self.bot)

    async def cog_unload(self):
        await stop()

    @commands.Cog.listener()
    async def on_ready(self):
        for server_config in config.get("servers") or []:
            guild = self.bot.get_guild(server_config.get("guild_id"))

            if guild:
                self._check_permissions(guild)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        # Bots & webhooks aren't anyone's account, and DMs can't be moderated
        if message.author.bot or message.webhook_id or not message.guild or not get_guild_config(message.guild.id):
            return

        reason = check_message(message)

        if reason:
            await respond(message.guild, message.author.id, message.author.name, reason)

    # Runs once for everything a rule does, so blocking a message & timing someone out are two separate events
    @commands.Cog.listener()
    async def on_automod_action(self, execution: discord.AutoModAction):
        rules = (config.get("antiscam") or {}).get("automod_rules") or []

        if execution.rule_id not in rules or not get_guild_config(execution.guild_id):
            return

        username = execution.member.name if execution.member else await fetch_username(self.bot, execution.user_id)
        await respond(execution.guild, execution.user_id, username, f"Triggered an AutoMod rule (ID: {execution.rule_id}).")

    # ================
    # INTERNAL HELPERS
    # ================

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
    await bot.add_cog(AntiScam(bot))
