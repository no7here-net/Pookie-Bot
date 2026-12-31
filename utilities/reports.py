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

# Handles scams reported by forwarding them to the bot's DMs
# - Asking if something was meant to be a report
# - Learning from anything that's clearly a scam & asking bot admins about the rest

import discord
import time

from collections import deque

from utilities import antiscam, interactions
from utilities.config import config
from utilities.embeds import Embeds
from utilities.helpers import is_admin
from utilities.output import Logger
from utilities.posts import post_log
from utilities.scams import learn_images

# When everyone last reported something, to limit how often they can
_report_times = {}

# Asks someone if they meant to report what they forwarded to the bot, ignoring anyone who isn't verified
async def ask_report(bot: discord.Client, message: discord.Message):
    if not _find_guild(bot, message.author.id):
        return

    embed = Embeds.info("Are you reporting this as a scam?")
    await message.reply(embed=embed, view=interactions.create_report_view(message.id))

# Checks a message that someone reported & logs it, returning what to tell them
async def check_report(bot: discord.Client, user: discord.User, message: discord.Message) -> discord.Embed:
    guild = _find_guild(bot, user.id)

    # They might have been quarantined since they forwarded it
    if not guild:
        return Embeds.error("You don't have permission to do that.")

    retry_after = _get_retry_after(user.id)

    if retry_after:
        return Embeds.error(f"You've been rate limited. Try again <t:{int(time.time() + retry_after)}:R>.")

    learnt = 0

    try:
        result = await antiscam.review_message(message.id)

        # Anyone could report a normal image along with a scam, and learning it would quarantine the next person to send it. Only bot admins are trusted with new ones
        if result.get("images") and is_admin(user.id):
            learnt = await learn_images(0, 0, message.id, f"reported by {user.name}", by_admin=True)
    except Exception as e:
        Logger.warning(f"\"{user.name}\" (ID: {user.id}) reported a message through DMs but it could not be checked (Message ID: {message.id}). Check log.", str(e) or type(e).__name__)
        result = {}

    view = interactions.create_media_view("message", message.id) if result.get("images") else None

    if learnt:
        log_embed = Embeds.info(f"<@{user.id}> reported a scam through DMs. {learnt} new image(s) will be recognised from now on.")
        embed = Embeds.success("Your report has been logged. This scam will be recognised from now on.")
    elif result.get("images") and result.get("known") == result.get("images"):
        log_embed = Embeds.info(f"<@{user.id}> reported a scam through DMs that was already known.")
        embed = Embeds.success("Your report has been logged. This scam is already recognised.")
    elif result.get("images") and is_admin(user.id):
        # There's no reason to ask bot admins about their own report
        log_embed = Embeds.info(f"<@{user.id}> reported a scam through DMs, but the images are too plain to recognise.")
        embed = Embeds.warning("Your report has been logged. The images in it are too plain to recognise, as they'd match others by accident.")
    elif result.get("is_scam"):
        log_embed = Embeds.warning(f"<@{user.id}> reported what looks like a scam through DMs, but some of the images haven't been seen before. Are all of them part of it?")
        view = interactions.create_review_view(message.id)
        embed = Embeds.success("Your report has been logged. It looks like a scam, but it needs to be checked by a bot admin before the new images are recognised.")
    elif result.get("images"):
        log_embed = Embeds.warning(f"<@{user.id}> reported a message through DMs, but it doesn't match any known scams. Is it a scam?")
        view = interactions.create_review_view(message.id)
        embed = Embeds.success("Your report has been logged. It doesn't match any known scams, so it needs to be checked by a bot admin.")
    else:
        # There's nothing to learn from it, so there's nothing to ask
        log_embed = Embeds.warning(f"<@{user.id}> reported a message through DMs, but there aren't any images in it that could be checked.")
        embed = Embeds.success("Your report has been logged. There aren't any images in it that could be checked.")

    text = "\n".join(snapshot.content for snapshot in message.message_snapshots if snapshot.content)

    # Shown as code so nothing in it can be clicked
    if text:
        log_embed.add_field(name="Message", value=f"```\n{text[:1000].replace("`", "'")}\n```", inline=False)

    log_embed.set_footer(text=f"Username: {user.name} | User ID: {user.id} | Message ID: {message.id}")
    post_log("bot", log_embed, guild.id, view=view)

    return embed

# ================
# INTERNAL HELPERS
# ================

# Fetch a server that someone is verified in, or None if there isn't one
def _find_guild(bot: discord.Client, user_id: int) -> discord.Guild | None:
    for server_config in config.get("servers") or []:
        guild = bot.get_guild(server_config.get("guild_id"))
        member = guild.get_member(user_id) if guild else None

        if member and member.get_role((server_config.get("roles") or {}).get("verified")):
            return guild

    return None

# Fetch how many seconds until someone can report something else if they've already sent 10 in the last hour, or 0 if they can now
def _get_retry_after(user_id: int) -> float:
    now = time.monotonic()
    times = _report_times.setdefault(user_id, deque(maxlen=10))

    if len(times) == 10 and now - times[0] < 3600:
        return 3600 - (now - times[0])

    times.append(now)

    return 0
