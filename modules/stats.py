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

import datetime
import discord

from typing import Literal
from discord import app_commands
from discord.ext import commands

from utilities.embeds import Embeds
from utilities.stats import get_current_year, get_first_year, get_timezone, get_year_start
from utilities.interactions import WrappedButton, MyWrappedButton, send_wrapped

class Stats(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        # Keeps the buttons on old messages working after a restart
        self.bot.add_dynamic_items(WrappedButton, MyWrappedButton)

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

async def setup(bot):
    await bot.add_cog(Stats(bot))
