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

# Handles quarantining compromised accounts
# - Quarantining & releasing
# - Listing everyone who is quarantined

import datetime
import discord

from utilities.config import config, get_guild_config
from utilities.database import clear_verification_state, fetch_rows, log_action, run_query
from utilities.invites import verify_member
from utilities.output import Logger
from utilities.scams import forget_images

# Locks an account out of the server until it's released, returning anything that couldn't be done & whether they weren't already quarantined
async def quarantine_user(guild: discord.Guild, user_id: int, username: str, added_by_id: int, reason: str) -> dict:
    member = guild.get_member(user_id)
    failed = []
    is_new = True

    # Every step is tried even if the one before it failed, starting with whatever stops them the fastest
    if member:
        try:
            # Discord doesn't allow any longer than 28 days
            days = min((config.get("quarantine") or {}).get("timeout_days") or 7, 28)
            await member.timeout(datetime.timedelta(days=days), reason=reason)
        except Exception as e:
            failed.append("time them out")
            Logger.warning(f"\"{username}\" (ID: {user_id}) could not be timed out whilst being quarantined. Check log.", str(e))

        try:
            role = _get_verified_role(guild)

            if not role:
                raise LookupError("The verified role cannot be found.")
            if role in member.roles:
                await member.remove_roles(role, reason=reason)
        except Exception as e:
            failed.append("remove the verified role")
            Logger.warning(f"\"{username}\" (ID: {user_id}) could not have the verified role removed whilst being quarantined. Check log.", str(e))

    try:
        # A rowcount of 0 means they were already in there
        is_new = await run_query("INSERT INTO quarantine (user_id, guild_id, added_by_id, reason) VALUES (%s, %s, %s, %s) ON DUPLICATE KEY UPDATE user_id = user_id", (user_id, guild.id, added_by_id, reason,)) > 0
        await log_action(guild.id, user_id, added_by_id, "quarantine", reason)

        # The gatekeeper ignores anyone who is quarantined, so stop it from verifying or banning them
        await clear_verification_state(guild.id, user_id)
    except Exception as e:
        failed.append("save it to the database")
        Logger.error(f"\"{username}\" (ID: {user_id}) could not be saved as quarantined, so they could be verified again. Check log.", str(e))

    return {
        "success": not failed,
        "failed": failed,
        "is_new": is_new
    }

# Lets an account back into the server, which includes verifying it as that's what quarantining took away
async def release_user(guild: discord.Guild, user_id: int, username: str, released_by_id: int, is_mistake: bool = False) -> dict:
    try:
        # A rowcount of 0 means there was nothing to delete
        if await run_query("DELETE FROM quarantine WHERE user_id = %s AND guild_id = %s", (user_id, guild.id,)) == 0:
            Logger.warning(f"\"{username}\" (ID: {user_id}) could not be released as they are not in the quarantine table.")

            return {
                "success": False,
                "error": "This user is not quarantined."
            }
    except Exception as e:
        Logger.error(f"\"{username}\" (ID: {user_id}) could not be released from quarantine due to database failure. Check log.", str(e))

        return {
            "success": False,
            "error": "Unknown error occurred whilst interacting with the database."
        }

    await log_action(guild.id, user_id, released_by_id, "unquarantine", "Quarantined by mistake." if is_mistake else "Released from quarantine.")

    member = guild.get_member(user_id)
    failed = []

    if member:
        try:
            if member.is_timed_out():
                await member.timeout(None, reason="Released from quarantine.")
        except Exception as e:
            failed.append("remove their timeout")
            Logger.warning(f"\"{username}\" (ID: {user_id}) was released from quarantine but their timeout could not be removed. Check log.", str(e))

        # Bots don't go through verification, so they never had the role to begin with
        if not member.bot and _get_verified_role(guild) not in member.roles and not await verify_member(member):
            failed.append("verify them")

    # What they sent is still a scam if they've just got their account back, so only forget it if there never was one
    try:
        if is_mistake:
            await forget_images(guild.id, user_id)
    except Exception as e:
        failed.append("forget the images learnt from them")
        Logger.warning(f"\"{username}\" (ID: {user_id}) was released from quarantine but the scam images learnt from them could not be removed. Check log.", str(e))

    return {
        "success": True,
        "error": None,
        "failed": failed
    }

# Fetch everyone who is quarantined in a guild, oldest first
async def quarantine_list(guild_id: int) -> dict:
    try:
        entries = await fetch_rows("SELECT user_id, added_by_id, reason, timestamp FROM quarantine WHERE guild_id = %s ORDER BY timestamp ASC", (guild_id,))

        return {
            "success": True,
            "entries": entries
        }
    except Exception as e:
        Logger.error(f"Failed to fetch the quarantine list for server (ID: {guild_id}). Check log.", str(e))

        return {
            "success": False,
            "error": "Unknown error occurred whilst interacting with the database."
        }

# ================
# INTERNAL HELPERS
# ================

# Fetch the verified role, or None if it's missing from the config or server
def _get_verified_role(guild: discord.Guild) -> discord.Role | None:
    return guild.get_role((get_guild_config(guild.id).get("roles") or {}).get("verified"))
