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

# Starts & stops the bot
# - Loads every module that's enabled in config.json
# - Syncs commands & handles their errors
# - Shuts everything down in the right order

import discord
import traceback
import signal
import time
import os

from discord.ext import commands
from discord import app_commands

from utilities.antiscam import finish_responding
from utilities.config import config
from utilities.embeds import Embeds
from utilities.output import Logger
from utilities.helpers import is_verified, format_duration
from utilities.interactions import VerificationView
from utilities.minecraft import close_http_session
from utilities.logs import finish_saving
from utilities.posts import stop_posting

import utilities.database as db

class PookieBot(commands.Bot):
    def __init__(self):
        # Prefix doesn't do anything, however prevents performance issues with analysis on every message (which would happen if left blank)
        # Debug events pass on exactly what Discord sent, as discord.py leaves out some of the clients that people are on
        super().__init__(command_prefix="//", intents=discord.Intents.all(), help_command=None, enable_debug_events=True)
        self._login_logged = False # Guard flag to prevent multiple on_ready messages

    async def setup_hook(self):
        await db.init_db()

        # Check database actually initialised and is usable
        if db.conn_pool is None:
            Logger.error("Failed to initialise database.")
            raise SystemExit(1)

        # Hook slash command errors directly to command tree
        self.tree.on_error = self.on_app_command_error

        # Global permission check
        self.tree.interaction_check = is_verified

        # Add persistent views for interactions
        self.add_view(VerificationView())

        # Fetch all modules and their state from the config
        module_config = config.get("modules") or {}

        # If the module is enabled, load it
        for module_name, module_state in module_config.items():
            if module_state:
                try:
                    await self.load_extension(f"modules.{module_name}")
                    Logger.success(f"Loaded \"{module_name}\".")
                except Exception as e:
                    Logger.error(f"Failed to load \"{module_name}\". Check log.", str(e))

        # Register every command as guild only so they don't show up in DMs
        for command in self.tree.walk_commands():
            command.guild_only = True

        # Sync bot commands to Discord
        try:
            synced = await self.tree.sync()
            Logger.info(f"Synced {len(synced)} commands.")
        except Exception as e:
            Logger.error("Failed to sync commands. Check log.", str(e))

    # Gracefully release shared resources when the bot shuts down
    async def close(self):
        # Finish dealing with any compromised accounts, as only half of it could've been done
        try:
            await finish_responding()
        except Exception as e:
            Logger.warning("Failed to finish dealing with compromised accounts cleanly.", str(e))

        # Send any logs still waiting to be posted, as this needs the connection to Discord
        Logger.info("Bot is disconnecting from Discord.")

        try:
            await stop_posting()
        except Exception as e:
            Logger.warning("Failed to post the remaining logs cleanly.", str(e))

        # Disconnect from Discord before the database closes, as the modules still need it whilst they're stopping
        await super().close()

        # Close the shared HTTP session used for Mojang / avatar lookups
        try:
            await close_http_session()
        except Exception as e:
            Logger.warning("Failed to close the shared HTTP session cleanly.", str(e))

        # Let any events that are still being saved finish first
        try:
            await finish_saving()
        except Exception as e:
            Logger.warning("Failed to finish saving events cleanly.", str(e))

        # Close the database connection pool
        try:
            if db.conn_pool is not None:
                db.conn_pool.close()
                await db.conn_pool.wait_closed()
        except Exception as e:
            Logger.warning("Failed to close the database connection pool cleanly.", str(e))

    # Event listener error handler - discord.py reports these through the logging module, which is disabled, so they would otherwise vanish
    async def on_error(self, event_method: str, *args, **kwargs):
        Logger.error(f"An unexpected error occurred whilst handling the event \"{event_method}\". Check log.", traceback.format_exc())

    # Legacy command error handler
    async def on_command_error(self, ctx, error):
        if isinstance(error, commands.CheckFailure):
            return
        if ctx.command is None:
            return
        Logger.error(f"\"{ctx.author.name}\" (ID: {ctx.author.id}) triggered an unexpected error in the command \"{ctx.command}\". Check log.", "".join(traceback.format_exception(error)))

    # Shared responder for command errors
    async def _send_error_embed(self, interaction: discord.Interaction, description: str):
        embed = Embeds.error(description)

        try:
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)
        except Exception as e:
            Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) could not be told about an error with a command. Check log.", str(e) or type(e).__name__)

    # Slash command error handler
    async def on_app_command_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        # They haven't run anything yet, and Discord doesn't let suggestions have an error
        if interaction.type == discord.InteractionType.autocomplete:
            return

        cmd_name = interaction.command.name if interaction.command else "unknown"

        # Pass the result on to the logs module. Order matters, as the specific errors are types of CheckFailure too
        if isinstance(error, app_commands.CommandOnCooldown):
            status = "cooldown"
        elif isinstance(error, app_commands.BotMissingPermissions):
            status = "failed"
        elif isinstance(error, app_commands.CheckFailure):
            status = "denied"
        else:
            status = "failed"

        self.dispatch("app_command_failure", interaction, status, str(error) or type(error).__name__)

        # If user is missing permissions
        if isinstance(error, app_commands.MissingPermissions):
            Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) was blocked from executing \"{cmd_name}\" as they were missing command-specific permissions.")
            await self._send_error_embed(interaction, "You don't have permission to do that.")

        # If bot is missing permissions
        elif isinstance(error, app_commands.BotMissingPermissions):
            Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) attempted to run \"{cmd_name}\" but the bot was missing permissions.")
            await self._send_error_embed(interaction, "I don't have permission to do that.")

        # If user is executing commands too fast
        elif isinstance(error, app_commands.CommandOnCooldown):
            Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) was ratelimited from executing the command \"{cmd_name}\" for {format_duration(error.retry_after)}.")
            await self._send_error_embed(interaction, f"You've been rate limited. Try again <t:{int(time.time() + error.retry_after)}:R>.")

        # If user fails global permission checks
        elif isinstance(error, app_commands.CheckFailure):
            Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) was blocked from executing \"{cmd_name}\" as they were missing required global permissions.")
            await self._send_error_embed(interaction, "You don't have permission to do that.")

        # Handle generic error messages
        else:
            Logger.error(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) triggered an unexpected error in the command \"{cmd_name}\". Check log.", "".join(traceback.format_exception(error)))
            await self._send_error_embed(interaction, "An unexpected error occurred.")

    # Log the first connection, as this can run several times
    async def on_ready(self):
        if not self._login_logged:
            self._login_logged = True
            Logger.info(f"Connected to Discord as \"{self.user.name}#{self.user.discriminator}\" (ID: {self.user.id}).")

bot = PookieBot()

if __name__ == "__main__":
    # Fetch non-sensitive environment key name
    env_key = (config.get("auth") or {}).get("discord_token")
    # Check if the key exists and if the environment has a value for it
    if not env_key or not os.environ.get(env_key):
        Logger.error("Bot failed to login. Missing token key in config or environment.")
        raise SystemExit(1)
    # Shut down gracefully when stopped by the system too, as only CTRL + C does by default
    signal.signal(signal.SIGTERM, lambda *_: signal.raise_signal(signal.SIGINT))

    try:
        # Pass the token inline
        bot.run(os.environ.get(env_key), log_handler=None)
    except Exception as e:
        Logger.error("Bot failed to login. Check log.", str(e))
        raise SystemExit(1) from None
