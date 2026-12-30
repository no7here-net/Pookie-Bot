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
# - Checking who is allowed to report
# - Learning from anything that's clearly a scam & passing on the rest

import discord
import time

from collections import deque

from utilities import media
from utilities.antiscam import review_message
from utilities.config import config
from utilities.embeds import Embeds
from utilities.helpers import is_admin
from utilities.interactions import create_media_view, create_report_view
from utilities.output import Logger
from utilities.posts import post_log
from utilities.scams import learn_images

# When everyone last reported something, to limit how often they can
_report_times = {}

# Checks a message that was forwarded to the bot, ignoring anyone who isn't verified
async def handle_report(bot: discord.Client, message: discord.Message):
    user = message.author
    guild = _find_guild(bot, user.id)

    if not guild:
        return

    if _is_limited(user.id):
        embed = Embeds.error("You've sent a lot of reports. Try again in an hour.")
        await message.reply(embed=embed)
        return

    try:
        # Reading the text in images can take a few seconds
        async with message.channel.typing():
            await media.wait_for_message(message, 30)
            result = await review_message(message.id)
            learnt = 0

            # Anyone could send a normal image by accident, so only trust bot admins unless something else says it's a scam
            if result.get("images") and (result.get("is_scam") or is_admin(user.id)):
                learnt = await learn_images(0, 0, message.id, f"reported by {user.name}")
    except Exception as e:
        Logger.warning(f"\"{user.name}\" (ID: {user.id}) reported a message through DMs but it could not be checked (Message ID: {message.id}). Check log.", str(e) or type(e).__name__)
        result = {}
        learnt = 0

    if learnt:
        Logger.info(f"\"{user.name}\" (ID: {user.id}) reported a scam through DMs, and {learnt} image(s) were learnt from it.")
        log_embed = Embeds.info(f"<@{user.id}> reported a scam through DMs. {learnt} new image(s) will be recognised from now on.")
        view = create_media_view("message", message.id)
        embed = Embeds.success("Thanks! I didn't know about that one, and will recognise it from now on.")
    elif result.get("is_scam"):
        # There's nothing new to say about it, so it doesn't need a log
        embed = Embeds.success("Thanks! I already know about that one.")
        await message.reply(embed=embed)
        return
    else:
        Logger.info(f"\"{user.name}\" (ID: {user.id}) reported a message through DMs that doesn't match any known scams.")
        log_embed = Embeds.warning(f"<@{user.id}> reported a message through DMs, but it doesn't match any known scams.")
        view = create_report_view(message.id) if result.get("images") else None
        embed = Embeds.info("Thanks! I'm not sure about that one, so I've passed it on.")

    text = "\n".join(snapshot.content for snapshot in message.message_snapshots if snapshot.content)

    # Shown as code so nothing in it can be clicked
    if text:
        log_embed.add_field(name="Message", value=f"```\n{text[:1000].replace("`", "'")}\n```", inline=False)

    log_embed.set_footer(text=f"Username: {user.name} | User ID: {user.id} | Message ID: {message.id}")
    post_log("moderation", log_embed, guild.id, view=view)
    await message.reply(embed=embed)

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

# Check if someone has already sent 10 reports in the last hour, counting this one if not
def _is_limited(user_id: int) -> bool:
    now = time.monotonic()
    times = _report_times.setdefault(user_id, deque(maxlen=10))

    if len(times) == 10 and now - times[0] < 3600:
        return True

    times.append(now)

    return False
