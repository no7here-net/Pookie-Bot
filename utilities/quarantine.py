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

import asyncio
import datetime
import json
import time
import discord

from utilities.config import config, get_guild_config
from utilities.database import clear_verification_state, fetch_rows, fetch_unsaved, is_released, list_unsaved, log_action, run_query, set_unsaved
from utilities.embeds import Embeds
from utilities.invites import fetch_join_state, retire_join_message, verify_member
from utilities.output import Logger
from utilities.scams import forget_images, forget_message

# Only one change to who's saved as quarantined at a time, or someone could be saved & released in the wrong order
_save_lock = asyncio.Lock()

# Who couldn't be saved for some other reason than the database being down, so it's only logged once
_failed_saves = set()

# Locks an account out of the server until it's released, returning anything that couldn't be done & whether they weren't already quarantined
async def quarantine_user(guild: discord.Guild, user_id: int, username: str, added_by_id: int, reason: str) -> dict:
    member = guild.get_member(user_id)
    failed = []
    message_id = None
    is_saved = False

    # Roles from boosting & other apps can't be removed by anyone
    roles = [role for role in member.roles if role.is_assignable()] if member else []

    # That includes the one Discord makes for each bot, so its permissions are taken away instead
    own_role = _get_own_role(member) if member else None
    permissions = own_role.permissions.value if own_role else None

    # These are already gone if the database was down the last time. A bot's permissions aren't given back along with its roles, so those always count
    unsaved = fetch_unsaved(guild.id, user_id)
    permissions = permissions or unsaved.get("permissions")

    if await _is_released_by_hand(guild, member, unsaved):
        unsaved = {}

    role_ids = {role.id for role in roles} | set(unsaved.get("roles") or [])
    is_new = not unsaved

    # They would still have the verified role if it's above the bot's own, so having it later doesn't mean anything
    verified_role = _get_verified_role(guild)
    keeps_verified = bool(member) and verified_role in member.roles and verified_role not in roles

    # Every step is tried even if the one before it failed, starting with whatever stops them the fastest
    is_timed_out = await _time_out(member, reason) if member else True

    try:
        # Saved before they're removed, or there would be no way of knowing what to give back
        async with _save_lock:
            is_new = await _save(guild.id, user_id, added_by_id, reason, role_ids, permissions, unsaved.get("quarantined_at")) and is_new
            set_unsaved(guild.id, user_id, None)

        is_saved = True
        await log_action(guild.id, user_id, added_by_id, "quarantine", reason)

        # Fetch their join message before it's forgotten, it's updated once they're locked out
        join_state = await fetch_join_state(guild.id, user_id)
        message_id = join_state.get("pending_message_id")

        # The gatekeeper ignores anyone who is quarantined, so stop it from verifying or banning them
        await clear_verification_state(guild.id, user_id)
    except Exception as e:
        # They're quarantined either way, so this only needs to be tried again if that's what failed
        if is_saved:
            failed.append("stop waiting for them to be verified")
            Logger.error(f"\"{username}\" (ID: {user_id}) was quarantined, but something went wrong whilst saving the rest. They could still be waiting to be verified. Check log.", str(e))
        else:
            failed.append("save it to the database")
            set_unsaved(guild.id, user_id, {
                "roles": sorted(role_ids),
                "permissions": permissions,
                "added_by_id": added_by_id,
                "reason": reason,
                "locked_at": None,
                "quarantined_at": unsaved.get("quarantined_at") or int(discord.utils.utcnow().timestamp())
            })
            Logger.error(f"\"{username}\" (ID: {user_id}) could not be saved to the database as quarantined. They're still treated as if they are, and it will be tried again (Role IDs: {", ".join(str(role_id) for role_id in sorted(role_ids)) or "none"}). Check log.", str(e))

    if roles:
        try:
            # Removes all of them at once, rather than one at a time
            await member.remove_roles(*roles, reason=reason, atomic=False)
        except Exception as e:
            failed.append("remove their roles")
            Logger.warning(f"\"{username}\" (ID: {user_id}) could not have their roles removed whilst being quarantined. Check log.", str(e))

    # If they have the verified role after this, someone must have let them back in by hand
    waiting = fetch_unsaved(guild.id, user_id)

    if waiting and "remove their roles" not in failed and not keeps_verified:
        set_unsaved(guild.id, user_id, {**waiting, "locked_at": int(time.time())})

    if own_role and own_role.permissions.value:
        try:
            await own_role.edit(permissions=discord.Permissions.none(), reason=reason)
            Logger.info(f"\"{username}\" (ID: {user_id}) had the permissions on its own role taken away: {_list_permissions(permissions)}.")
        except Exception as e:
            failed.append("take away the permissions on its own role")
            Logger.warning(f"\"{username}\" (ID: {user_id}) could not have the permissions on its own role taken away whilst being quarantined. Check log.", str(e))

    # Discord doesn't let the bot change anyone's roles that are above its own
    if member and any(not role.is_default() and not role.managed and not role.is_assignable() for role in member.roles):
        failed.append("remove any roles above my own")

    # Admins can only be timed out once whatever makes them one is gone
    if not is_timed_out and not await _time_out(member, reason):
        failed.append("time them out")

    # Their join message would otherwise still have buttons on it
    if message_id:
        await retire_join_message(guild, get_guild_config(guild.id), message_id, Embeds.info(f"<@{user_id}> was quarantined."))

    return {
        "success": not failed,
        "failed": failed,
        "is_new": is_new
    }

# Saves anyone who was quarantined whilst the database was down, or forgets them if they've been let back in by hand since
async def save_quarantined(bot: discord.Client):
    # This works even if the database is still down, so it can't wait for everyone to be saved
    await _release_by_hand(bot)

    for guild_id, user_id in list_unsaved():
        guild = bot.get_guild(guild_id)

        if not guild or guild.unavailable:
            continue

        async with _save_lock:
            unsaved = fetch_unsaved(guild_id, user_id)

            # They were released whilst waiting, but could have already been quarantined before the database went down
            if not unsaved:
                if is_released(guild_id, user_id):
                    await _finish_release(guild_id, user_id)
                continue

            # They could have just been let back in by hand, which can't be told for sure yet. They're still treated as quarantined until then
            member = guild.get_member(user_id)

            if member and unsaved.get("locked_at") and _get_verified_role(guild) in member.roles:
                continue

            added_by_id = unsaved.get("added_by_id") or guild.me.id
            reason = unsaved.get("reason") or "Quarantined whilst the database was down."

            try:
                await _save(guild_id, user_id, added_by_id, reason, set(unsaved.get("roles") or []), unsaved.get("permissions"), unsaved.get("quarantined_at"))
            except Exception as e:
                # If it's still down, that has already been logged
                try:
                    await fetch_rows("SELECT 1")
                except Exception:
                    return

                # There's something wrong with just this one, so it shouldn't hold up anyone else
                if (guild_id, user_id) not in _failed_saves:
                    _failed_saves.add((guild_id, user_id))
                    Logger.error(f"A user (ID: {user_id}) who was quarantined whilst the database was down still can't be saved. They're still treated as quarantined, and it will be tried again. Check log.", str(e), task=True)
                continue

            set_unsaved(guild_id, user_id, None)
            await log_action(guild_id, user_id, added_by_id, "quarantine", reason)

        Logger.info(f"A user (ID: {user_id}) who was quarantined whilst the database was down has now been saved.", task=True)

        # Their join message would otherwise still have buttons on it
        try:
            join_state = await fetch_join_state(guild_id, user_id)
            await clear_verification_state(guild_id, user_id)
            await retire_join_message(guild, get_guild_config(guild_id), join_state.get("pending_message_id"), Embeds.info(f"<@{user_id}> was quarantined."), task=True)
        except Exception as e:
            Logger.warning(f"Failed to stop waiting for a quarantined user (ID: {user_id}) to be verified. Check log.", str(e), task=True)

# Lets an account back into the server, which includes giving back every role that quarantining took away. Says if they still have to be verified, as they weren't before
async def release_user(guild: discord.Guild, user_id: int, username: str, released_by_id: int, is_mistake: bool = False) -> dict:
    await _save_lock.acquire()

    try:
        rows = await fetch_rows("SELECT roles, UNIX_TIMESTAMP(timestamp), permissions FROM quarantine WHERE user_id = %s AND guild_id = %s", (user_id, guild.id,))
        role_ids = json.loads(rows[0][0] or "[]") if rows else []
        permissions = rows[0][2] if rows else None
        quarantined_at = int(rows[0][1]) if rows else None

        # Older versions didn't save roles, so there's no way of knowing if they were verified
        is_known = not rows or rows[0][0] is not None

        # Some or all of it could be in the local file instead, if the database was down at the time
        unsaved = fetch_unsaved(guild.id, user_id)
        quarantined_at = quarantined_at or unsaved.get("quarantined_at")
        member = guild.get_member(user_id)

        permissions = permissions or unsaved.get("permissions")

        # Anyone who was let back in by hand already has the roles they should, so only what's in the database still counts
        if unsaved and not await _is_released_by_hand(guild, member, unsaved):
            role_ids = sorted({*role_ids, *unsaved.get("roles")})

        quarantined_at = datetime.datetime.fromtimestamp(quarantined_at, datetime.UTC).replace(tzinfo=None) if quarantined_at else None

        # A rowcount of 0 means there was nothing to delete
        if await run_query("DELETE FROM quarantine WHERE user_id = %s AND guild_id = %s", (user_id, guild.id,)) == 0 and not unsaved:
            Logger.warning(f"\"{username}\" (ID: {user_id}) could not be released as they are not in the quarantine table.")

            return {
                "success": False,
                "error": "This user is not quarantined."
            }

        set_unsaved(guild.id, user_id, None)
    except Exception as e:
        Logger.error(f"\"{username}\" (ID: {user_id}) could not be released from quarantine due to database failure. Check log.", str(e))

        return {
            "success": False,
            "error": "Unknown error occurred whilst interacting with the database."
        }
    finally:
        _save_lock.release()

    await log_action(guild.id, user_id, released_by_id, "unquarantine", "Quarantined by mistake." if is_mistake else "Released from quarantine.")

    failed = []
    is_waiting = False

    if member:
        try:
            if member.is_timed_out():
                await member.timeout(None, reason="Released from quarantine.")
        except Exception as e:
            failed.append("remove their timeout")
            Logger.warning(f"\"{username}\" (ID: {user_id}) was released from quarantine but their timeout could not be removed. Check log.", str(e))

        if not await _restore_roles(member, role_ids):
            failed.append("give all of their roles back")

        if permissions and not await _restore_permissions(member, permissions):
            failed.append("give its own role's permissions back")

        verified_role = _get_verified_role(guild)

        # Bots don't go through verification, so they've already been given the role back if they had it
        if not member.bot and verified_role not in member.roles:
            # Skipping the gatekeeper would let in someone who nobody has checked
            if is_known and verified_role and verified_role.id not in role_ids:
                is_waiting = True
            elif not await verify_member(member):
                failed.append("verify them")
    elif role_ids:
        failed.append("give their roles back, as they aren't in the server")
        Logger.warning(f"\"{username}\" (ID: {user_id}) was released from quarantine but isn't in the server, so their roles will have to be given back by hand (IDs: {", ".join(str(role_id) for role_id in role_ids)}).")

    forgotten = 0

    # What they sent is still a scam if they've just got their account back, so only forget it if there never was one
    try:
        if is_mistake:
            forgotten = await forget_images(guild.id, user_id, quarantined_at)

            # Wrapped leaves out anything that was deleted as a scam
            await run_query("""
                UPDATE event_logs SET details = JSON_SET(details, '$.is_mistake', 1)
                WHERE guild_id = %s AND user_id = %s AND category = 'moderation' AND action = 'scam' AND timestamp >= %s
            """, (guild.id, user_id, quarantined_at,))

            # The image that caused it could have been learnt from someone else, or not at all
            rows = await fetch_rows("SELECT JSON_VALUE(details, '$.message_id') FROM event_logs WHERE guild_id = %s AND user_id = %s AND category = 'moderation' AND action = 'scam' AND timestamp >= %s", (guild.id, user_id, quarantined_at,))
            message_ids = {int(row[0]) for row in rows if row[0]}

            for message_id in message_ids:
                forgotten = max(forgotten, await forget_message(message_id))
    except Exception as e:
        failed.append("forget the images learnt from them")
        Logger.warning(f"\"{username}\" (ID: {user_id}) was released from quarantine but the scam images learnt from them could not be removed. Check log.", str(e))

    return {
        "success": True,
        "error": None,
        "failed": failed,
        "forgotten": forgotten,
        "is_waiting": is_waiting
    }

# Fetch everyone who is quarantined in a guild, oldest first
async def quarantine_list(guild_id: int) -> dict:
    try:
        entries = await fetch_rows("SELECT user_id, added_by_id, reason, UNIX_TIMESTAMP(timestamp) FROM quarantine WHERE guild_id = %s ORDER BY timestamp ASC", (guild_id,))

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

# Saves someone as quarantined along with what was taken away from them, returning whether they weren't already. Leaves the caller to handle failures
async def _save(guild_id: int, user_id: int, added_by_id: int, reason: str, role_ids: set, permissions: int | None, quarantined_at: int | None) -> bool:
    rows = await fetch_rows("SELECT roles, permissions FROM quarantine WHERE user_id = %s AND guild_id = %s", (user_id, guild_id,))

    # They could've been given more since they were first quarantined, so keep both
    role_ids |= set(json.loads(rows[0][0] or "[]") if rows else [])

    # They've already been taken away if they were saved before, so keep what they were to begin with
    if rows and rows[0][1]:
        permissions = rows[0][1]

    await run_query("""
        INSERT INTO quarantine (user_id, guild_id, added_by_id, reason, roles, permissions, timestamp)
        VALUES (%s, %s, %s, %s, %s, %s, COALESCE(FROM_UNIXTIME(%s), CURRENT_TIMESTAMP))
        ON DUPLICATE KEY UPDATE roles = VALUES(roles), permissions = VALUES(permissions)
    """, (user_id, guild_id, added_by_id, reason, json.dumps(sorted(role_ids)), permissions, quarantined_at,))

    return not rows

# Removes someone who was released whilst the database was down from it, or leaves them for next time if it still is
async def _finish_release(guild_id: int, user_id: int):
    try:
        await run_query("DELETE FROM quarantine WHERE user_id = %s AND guild_id = %s", (user_id, guild_id,))
    except Exception:
        return

    set_unsaved(guild_id, user_id, None)

# Releases anyone who has been given the verified role since they couldn't be saved
async def _release_by_hand(bot: discord.Client):
    for guild_id, user_id in list_unsaved():
        guild = bot.get_guild(guild_id)

        if not guild or guild.unavailable:
            continue

        async with _save_lock:
            unsaved = fetch_unsaved(guild_id, user_id)
            member = guild.get_member(user_id)

            if not await _is_released_by_hand(guild, member, unsaved):
                continue

            if unsaved.get("permissions"):
                await _restore_permissions(member, unsaved.get("permissions"))

            # They could have already been quarantined before the database went down. Quarantining them again replaces this, so it can't undo that
            set_unsaved(guild_id, user_id, {"is_released": True})
            await _finish_release(guild_id, user_id)
            Logger.info(f"\"{member.name}\" (ID: {user_id}) was verified by hand whilst the database was down, so they're no longer quarantined.", task=True)

# Check if someone who couldn't be saved has been given the verified role since, as nobody can be released properly whilst the database is down
async def _is_released_by_hand(guild: discord.Guild, member: discord.Member | None, unsaved: dict) -> bool:
    if not _looks_released(guild, member, unsaved):
        return False

    # The bot's memory could be out of date if it has lost connection, so make sure
    try:
        member = await guild.fetch_member(member.id)
    except Exception:
        return False

    return _get_verified_role(guild) in member.roles

# Check if someone who couldn't be saved seems to have the verified role again, going by what the bot remembers
def _looks_released(guild: discord.Guild, member: discord.Member | None, unsaved: dict) -> bool:
    # Older versions didn't save when it was, and it's empty if their roles couldn't be taken away
    locked_at = unsaved.get("locked_at", 0)

    # Discord can take a moment to say that the role is gone, which would look the same as having it back
    if not member or not unsaved or locked_at is None or time.time() - locked_at < 60:
        return False

    return _get_verified_role(guild) in member.roles

# Times someone out, returning whether it worked
async def _time_out(member: discord.Member, reason: str) -> bool:
    try:
        # Discord doesn't allow any longer than 28 days
        days = min((config.get("quarantine") or {}).get("timeout_days") or 7, 28)
        await member.timeout(datetime.timedelta(days=days), reason=reason)
        return True
    except Exception as e:
        Logger.warning(f"Failed to time out \"{member.name}\" (ID: {member.id}). Check log.", str(e))
        return False

# Gives back the roles that were taken away from someone, returning whether they got all of them
async def _restore_roles(member: discord.Member, role_ids: list) -> bool:
    verified_role = _get_verified_role(member.guild)

    # Leave the verified role for verify_member() to deal with, unless it's a bot as they don't go through that
    missing = [role_id for role_id in role_ids if member.bot or not verified_role or role_id != verified_role.id]
    roles = [role for role in map(member.guild.get_role, missing) if role and role.is_assignable()]

    try:
        if roles:
            await member.add_roles(*roles, reason="Released from quarantine.", atomic=False)
            missing = [role_id for role_id in missing if role_id not in [role.id for role in roles]]
    except Exception as e:
        Logger.warning(f"Failed to give roles back to \"{member.name}\" (ID: {member.id}). Check log.", str(e))

    # They could've been deleted or moved above the bot since then
    if missing:
        Logger.warning(f"\"{member.name}\" (ID: {member.id}) was released from quarantine without all of their roles, so the rest will have to be given back by hand (IDs: {", ".join(str(role_id) for role_id in missing)}).")

    return not missing

# Gives back the permissions that were taken away from a bot's own role, returning whether it worked
async def _restore_permissions(member: discord.Member, permissions: int) -> bool:
    own_role = _get_own_role(member)

    # Someone has already changed them or it was added to the server again, so leave them how they are
    if not own_role or own_role.permissions.value:
        return True

    allowed = member.guild.me.guild_permissions
    missing = 0

    # Discord doesn't let the bot give anyone permissions that it doesn't have itself, and would refuse all of them
    if not allowed.administrator:
        missing = permissions & ~allowed.value

    error = None

    try:
        await own_role.edit(permissions=discord.Permissions(permissions & ~missing), reason="Released from quarantine.")
    except Exception as e:
        missing = permissions
        error = str(e)

    if missing:
        Logger.warning(f"\"{member.name}\" (ID: {member.id}) was released from quarantine but these permissions on its own role will have to be given back by hand: {_list_permissions(missing)}.", error)

    return not missing

# Fetch the role that Discord made for a bot when it was added, or None if it isn't a bot or doesn't have one
def _get_own_role(member: discord.Member) -> discord.Role | None:
    for role in member.roles:
        if role.is_bot_managed() and role.tags.bot_id == member.id:
            return role

    return None

# Lists the names of permissions, so they can be given back by hand if needed
def _list_permissions(permissions: int) -> str:
    return ", ".join(name for name, allowed in discord.Permissions(permissions) if allowed)

# Fetch the verified role, or None if it's missing from the config or server
def _get_verified_role(guild: discord.Guild) -> discord.Role | None:
    return guild.get_role((get_guild_config(guild.id).get("roles") or {}).get("verified"))
