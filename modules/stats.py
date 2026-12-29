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

# Handles wrapped
# - Wrapped command
# - Posting the server's wrapped in general at the start of each year

import asyncio
import datetime
import discord

from typing import Literal
from discord import app_commands
from discord.ext import commands, tasks

from utilities.embeds import Embeds
from utilities.output import Logger
from utilities.config import config
from utilities.logs import save
from utilities.stats import clear_cache, get_current_year, get_first_year, get_timezone, get_year_start
from utilities.wrapped import build_page
from utilities.database import fetch_rows
from utilities.interactions import WrappedButton, MyWrappedButton, create_wrapped_view, send_wrapped

class Stats(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

        # Last year posted in each server, to avoid checking the database every time
        self.posted_years = {}

        # Starts wrapped poster when cog starts
        self.wrapped_poster.start()

    async def cog_load(self):
        # Keeps the buttons on old messages working after a restart
        self.bot.add_dynamic_items(WrappedButton, MyWrappedButton)

    def cog_unload(self):
        self.wrapped_poster.cancel()

    @app_commands.checks.cooldown(5, 60)
    @app_commands.command(name="wrapped", description="See your year in review, someone else's or the whole server's.")
    @app_commands.describe(scope="Whether to show one person or the whole server.", user="Whose stats to show. Defaults to you.", year="Which year to show. Defaults to this year, or last year during January.", share="Whether to post it for everyone to see. Defaults to only you.")
    async def wrapped(self, interaction: discord.Interaction, scope: Literal["user", "server"] = "user", user: discord.User = None, year: int = None, share: bool = False):
        current_year = get_current_year()
        first_year = get_first_year()

        # Nothing counts yet
        if current_year < first_year:
            embed = Embeds.info(f"Wrapped starts counting <t:{int(get_year_start(first_year).timestamp())}:R>.")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        # The new year is nearly empty during January, so show the last one instead if it exists
        if year is None:
            is_january = datetime.datetime.now(get_timezone()).month == 1
            year = max(current_year - 1 if is_january else current_year, first_year)

        if year < first_year or year > current_year:
            embed = Embeds.error(f"There are no stats for {year}.")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        if scope == "server" and user:
            embed = Embeds.error("You can't pick a user when showing the server's stats.")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        if user and user.bot:
            embed = Embeds.error("Bots don't have stats.")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=not share)

        if scope == "server":
            await send_wrapped(interaction, year, 0, "overview")
        else:
            await send_wrapped(interaction, year, (user or interaction.user).id, "overview")

    # Runs at midnight to post the server's wrapped, and every 15 minutes after that in case the bot was offline or it failed
    @tasks.loop(time=[datetime.time(hour, minute, tzinfo=get_timezone()) for hour in range(24) for minute in (0, 15, 30, 45)])
    async def wrapped_poster(self):
        try:
            # Give anything sent right before midnight a moment to be saved
            await asyncio.sleep(5)

            now = datetime.datetime.now(get_timezone())
            year = now.year - 1

            # Only the first week of January is worth posting in
            if year < get_first_year() or now.month != 1 or now.day > 7:
                return

            for server_config in config.get("servers") or []:
                guild_id = server_config.get("guild_id")
                guild = self.bot.get_guild(guild_id) if guild_id else None
                channel_id = (server_config.get("channels") or {}).get("general")

                if not guild or not channel_id:
                    continue

                # Check the database after a restart, so it's never posted twice
                if guild_id not in self.posted_years:
                    rows = await fetch_rows("SELECT value FROM log_state WHERE name = %s", (f"wrapped_{guild_id}",))
                    self.posted_years[guild_id] = int(rows[0][0]) if rows else 0

                if self.posted_years[guild_id] >= year:
                    continue

                # Someone might have looked at it right before midnight, so work it out again
                clear_cache()
                embed = await build_page(self.bot, guild, year, 0, "overview")

                if embed:
                    embed.description += f"\n\n{year} is over. Use the button below to see your own."
                    channel = guild.get_channel_or_thread(channel_id) or await guild.fetch_channel(channel_id)
                    await channel.send(embed=embed, view=create_wrapped_view(year, 0, "overview"), allowed_mentions=discord.AllowedMentions.none())
                    Logger.info(f"Posted {year} wrapped in \"{guild.name}\" (ID: {guild.id}).", task=True)

                self.posted_years[guild_id] = year
                await save("state", (f"wrapped_{guild_id}", str(year)))
        except Exception as e:
            Logger.warning("A critical error occurred whilst posting wrapped, but was caught by the global task exception capture to prevent the task stopping.", str(e) or type(e).__name__, task=True)

    # Ensure bot & cache is ready first before task starts
    @wrapped_poster.before_loop
    async def before_wrapped_poster(self):
        await self.bot.wait_until_ready()

async def setup(bot):
    await bot.add_cog(Stats(bot))
