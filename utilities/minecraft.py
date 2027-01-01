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

# Minecraft functions
# Handles RCON check, whitelist and blacklist

import discord
import asyncio
import aiohttp
import socket
import ssl
import os
import re

from mcrcon import MCRcon
from typing import Literal
from urllib.parse import urlparse

import utilities.database as db

from utilities.config import config
from utilities.output import Logger
from utilities.helpers import fetch_username
from utilities.database import log_action

# Prevents race conditions when processing two MC commands at the same time
_mc_state_lock = asyncio.Lock()

# Shared HTTP session for all Mojang API / avatar lookups
_http_session = None

# List of hosts that have already been detected as having issues
_rcon_failure_logged = set()

# List of servers already warned about for bad config, cleared when their config validates again
_rcon_config_logged = set()

# MCRcon variant that is safe to use off the main thread
class ThreadSafeMCRcon(MCRcon):
    def __init__(self, host: str, password: str, port: int = 25575, tlsmode: int = 0, timeout: int = 5):
        self.host = host
        self.password = password
        self.port = port
        self.tlsmode = tlsmode
        self.socket_timeout = timeout

        # 0 disables the signal.alarm() calls in the inherited _read()
        self.timeout = 0

    # Connects & logs in, with a timeout that also works off the main thread
    def connect(self):
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)

        try:
            # Applied before connecting so it covers the TCP connect, the auth handshake and every read
            self.socket.settimeout(self.socket_timeout)

            if self.tlsmode > 0:
                ctx = ssl.create_default_context()

                if self.tlsmode > 1:
                    ctx.check_hostname = False
                    ctx.verify_mode = ssl.CERT_NONE

                self.socket = ctx.wrap_socket(self.socket, server_hostname=self.host)

            self.socket.connect((self.host, self.port))
            self._send(3, self.password)
        except BaseException:
            # Python only closes it by itself if this works
            self.socket.close()
            raise

    # Reading from a closed connection returns nothing straight away, so mcrcon's own version would never stop trying
    def _read(self, length: int) -> bytes:
        data = b""

        while len(data) < length:
            received = self.socket.recv(length - len(data))

            if not received:
                raise ConnectionError("The server closed the connection.")
            data += received

        return data

# Check Minecraft host(s)
async def check_rcon(task: bool = False) -> dict:
    # Fetch Minecraft server list from config
    mc_servers = (config.get("minecraft") or {}).get("servers") or {}

    # If there are no servers, return nothing
    if not mc_servers:
        return {}

    # Create list of server names
    server_names = []

    # Create list of tasks
    rcon_tasks = []

    # Iterates through all servers in config
    for name, info in mc_servers.items():
        # Fetch non-sensitive key name
        env_key = info.get("rcon_password")

        # Collect any problem so it can be logged once rather than on every poll
        config_error = None

        # If the config is missing the key, or the environment is missing the password
        if not env_key or not os.environ.get(env_key):
            config_error = f"Failed to fetch RCON password for \"{name}\" from config.json / environment variables."
        else:
            # Check config data is not missing
            missing_keys = []

            if not info.get("address"):
                missing_keys.append("address")

            if not info.get("rcon_port"):
                missing_keys.append("rcon_port")

            if missing_keys:
                # Joins the list with " and ", so it handles 1 or 2 items perfectly
                config_error = f"Failed to fetch \"{"\" and \"".join(missing_keys)}\" for \"{name}\" from config.json."

        if config_error:
            # Only log the first time, as a broken config persists until somebody fixes it
            if name not in _rcon_config_logged:
                _rcon_config_logged.add(name)
                Logger.warning(config_error, task=task)

            continue

        # Config validates again, so a future problem is worth logging
        _rcon_config_logged.discard(name)

        # Append server name if checks pass
        server_names.append(name)

        # Queue a background task using internal rcon function
        rcon_tasks.append(asyncio.to_thread(_sync_check_rcon, info.get("address"), info.get("rcon_port"), os.environ.get(env_key), command=info.get("health_command"), timeout=info.get("health_timeout") or 5, task=task))

    # Run RCON connections simultaneously
    results = await asyncio.gather(*rcon_tasks)

    # Return a KV dictionary
    return dict(zip(server_names, results, strict=True))

# Fetches and either links or unlinks a Minecraft and Discord account
async def whitelist_logic(client: discord.Client, action: Literal["add", "remove"], user_id: int, mc_username: str) -> dict:
    # Fetch Discord username from ID provided in attributes. Safe to do here as its value is guarded by the functions that trigger this one.
    username = await fetch_username(client, user_id)

    # Validate Minecraft username
    mc_uuid, error_response = await _validate_and_fetch_uuid("whitelist", mc_username, username, user_id)

    if error_response: return error_response

    async with _mc_state_lock:
        # Perform global Minecraft security checks on database
        db_state = await _fetch_database_state(mc_uuid, user_id)

        # If an error occurs when checking the database, abort
        if not db_state.get("success"):
            Logger.warning(f"\"{username}\" (ID: {user_id}) was blocked from modifying the whitelist due to a database exception.")

            return {
                "success": False,
                "error": "Failed to connect to database to perform checks."
            }

        # Check if the result from DB check indicated it is a banned MC account
        if db_state.get("mc_ban_reason"):
            Logger.warning(f"\"{username}\" (ID: {user_id}) was blocked from modifying the whitelist as the Minecraft account \"{mc_username}\" (UUID: {mc_uuid}) is banned.")

            return {
                "success": False,
                "error": "This Minecraft account is banned."
            }

        # Check if the result from DB check indicated their Discord account is tied to a banned MC account
        if db_state.get("discord_ban_reason"):
            Logger.warning(f"\"{username}\" (ID: {user_id}) was blocked from modifying the whitelist as the Minecraft account \"{mc_username}\" (UUID: {mc_uuid}) is banned from linking accounts.")

            return {
                "success": False,
                "error": "This Discord account is linked to a banned Minecraft account."
            }

        if action == "add":
            # Check if the Discord account is already connected to an MC account
            if db_state.get("discord_linked_uuid"):
                linked_mc_uuid = db_state.get("discord_linked_uuid")
                linked_mc_username = await _fetch_mc_username(linked_mc_uuid)

                # Catch broken username lookups
                if not linked_mc_username:
                    return {
                        "success": False,
                        "error": "Failed to reach Mojang's API for account information."
                    }

                Logger.warning(f"\"{username}\" (ID: {user_id}) was blocked from whitelisting the account \"{mc_username}\" (UUID: {mc_uuid}) as their Discord account is already linked to \"{linked_mc_username}\" (UUID: {linked_mc_uuid}).")

                return {
                    "success": False,
                    "error": "Your Discord account is already linked to a Minecraft account."
                }

            # Check if the MC account is connected to another Discord account
            if db_state.get("mc_linked_user_id"):
                linked_user_id = db_state.get("mc_linked_user_id")
                linked_username = await fetch_username(client, linked_user_id)

                Logger.warning(f"\"{username}\" (ID: {user_id}) was blocked from whitelisting the Minecraft account \"{mc_username}\" (UUID: {mc_uuid}) as it is already connected to another user \"{linked_username}\" (ID: {linked_user_id}).")

                return {
                    "success": False,
                    "error": "This Minecraft account is already linked to another Discord account."
                }

        if action == "remove":
            # Check if the Discord account isn't connected to an MC account
            if not db_state.get("discord_linked_uuid"):
                Logger.warning(f"\"{username}\" (ID: {user_id}) was blocked from unwhitelisting the Minecraft account \"{mc_username}\" (UUID: {mc_uuid}) as it is not linked to any Minecraft account.")

                return {
                    "success": False,
                    "error": "Your Discord account is not linked to a Minecraft account."
                }

            # Check if the MC account is connected to another Discord account
            if db_state.get("mc_linked_user_id") != user_id:
                Logger.warning(f"\"{username}\" (ID: {user_id}) was blocked from unwhitelisting \"{mc_username}\" (UUID: {mc_uuid}) as it is not linked to them.")

                return {
                    "success": False,
                    "error": "Your Discord account is not linked to this Minecraft account."
                }

        # Checks passed, so update the database and send command to server
        try:
            async with db.conn_pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await conn.begin()

                    if action == "add":
                        await cur.execute("INSERT INTO mc_accounts (user_id, mc_uuid) VALUES (%s, %s)", (user_id, mc_uuid,))
                    elif action == "remove":
                        await cur.execute("DELETE FROM mc_accounts WHERE user_id = %s AND mc_uuid = %s", (user_id, mc_uuid,))

                    # Queries successful, send RCON command
                    if not await _execute_list_command("whitelist", action, mc_username):
                        Logger.warning(f"\"{username}\" (ID: {user_id}) failed to execute whitelist {action} command for the Minecraft account \"{mc_username}\" (UUID: {mc_uuid}).")
                        await conn.rollback()

                        return {
                            "success": False,
                            "error": "Failed to execute whitelist command on the server."
                        }

                    # RCON successful, commit DB
                    try:
                        await conn.commit()
                    except Exception:
                        await conn.rollback()

                        # Very rare: RCON succeeded, but DB failed to commit. Attempt reverse RCON.
                        reverse_action = "remove" if action == "add" else "add"
                        await _execute_list_command("whitelist", reverse_action, mc_username)

                        Logger.error(f"\"{username}\" (ID: {user_id}) passed whitelist logic and RCON command succeeded, but the database failed to commit. A rollback RCON command was sent.")
                        return {
                            "success": False,
                            "error": "An internal database error occurred while saving. Please try again."
                        }

        except Exception as e:
            # Database query (execute) failed
            Logger.warning(f"\"{username}\" (ID: {user_id}) was blocked from modifying the whitelist due to a database error: {e}")

            return {
                "success": False,
                "error": "An internal database error occurred while modifying the whitelist."
            }

    # Fetch the avatar associated with the username
    mc_avatar = await _fetch_mc_avatar(mc_username, mc_uuid)

    # Return success for either add or remove
    Logger.info(f"\"{username}\" (ID: {user_id}) successfully {"whitelisted" if action == "add" else "unlinked"} \"{mc_username}\" (UUID: {mc_uuid}).")

    return {
        "success": True,
        "uuid": mc_uuid,
        "avatar": mc_avatar,
    }

# Fetch and ban Minecraft (and Discord if linked) account
async def blacklist_logic(client: discord.Client, action: Literal["add", "remove"], guild_id: int, added_by_id: int, mc_username: str, reason: str) -> dict:
    # Fetch Discord username from ID provided in attributes. Safe to do here as its value is guarded by the functions that trigger this one.
    added_by_username = await fetch_username(client, added_by_id)

    # Validate Minecraft username
    mc_uuid, error_response = await _validate_and_fetch_uuid("blacklist", mc_username, added_by_username, added_by_id)

    if error_response: return error_response

    # Defined early outside of if block so it can be referenced in rest of logic
    user_id = None
    username = None
    existing_added_by_id = None

    # Tracks whether this run was successful, so later steps know to restore instead of leaving in a half-state
    removed_from_whitelist = False

    # Prevent race condition issues if a second command is triggered at the same time
    async with _mc_state_lock:
        # Perform global Minecraft security checks on database
        db_state = await _fetch_database_state(mc_uuid)

        # If an error occurs when checking the database, abort
        if not db_state.get("success"):
            Logger.warning(f"\"{added_by_username}\" (ID: {added_by_id}) was blocked from modifying the blacklist due to a database exception.")

            return {
                "success": False,
                "error": "Failed to connect to database to perform checks."
            }

        if db_state.get("mc_ban_reason") and action == "add":
            Logger.warning(f"\"{added_by_username}\" (ID: {added_by_id}) was blocked from blacklisting the Minecraft account \"{mc_username}\" (UUID: {mc_uuid}) as it is already blacklisted (Reason: {db_state.get("mc_ban_reason")}).")

            return {
                "success": False,
                "error": "This Minecraft account is already blacklisted."
            }

        if db_state.get("mc_linked_user_id"):
            if action == "remove":
                Logger.warning(f"\"{added_by_username}\" (ID: {added_by_id}) was blocked from unblacklisting the Minecraft account \"{mc_username}\" (UUID: {mc_uuid}) as it is already whitelisted.")

                return {
                    "success": False,
                    "error": "The Minecraft account is currently whitelisted."
                }
            else:
                user_id = db_state.get("mc_linked_user_id")
                username = await fetch_username(client, user_id)
                # Remove from the whitelist via RCON after the blacklist succeeds
                removed_from_whitelist = True

        if not db_state.get("mc_ban_reason") and action == "remove":
            Logger.warning(f"\"{added_by_username}\" (ID: {added_by_id}) was blocked from unblacklisting the Minecraft account \"{mc_username}\" (UUID: {mc_uuid}) as it is not currently blacklisted.")

            return {
                "success": False,
                "error": "This Minecraft account is not blacklisted."
            }

        try:
            async with db.conn_pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await conn.begin()

                    if action == "add":
                        if user_id:
                            # Delete existing connected account from database
                            await cur.execute("DELETE FROM mc_accounts WHERE user_id = %s AND mc_uuid = %s", (user_id, mc_uuid,))

                            # Add MC account to ban database and link with its Discord account
                            await cur.execute("INSERT INTO mc_bans (mc_uuid, user_id, added_by_id, reason) VALUES (%s, %s, %s, %s)", (mc_uuid, user_id, added_by_id, reason,))

                            # Add to mod log
                            await log_action(guild_id, user_id, added_by_id, "mc_ban", reason, cur)
                        else:
                            Logger.info(f"\"{added_by_username}\" (ID: {added_by_id}) is blacklisting the Minecraft account \"{mc_username}\" (UUID: {mc_uuid}), which is not connected to a Discord account.")

                            # Add MC account to ban database but leave Discord ID blank
                            await cur.execute("INSERT INTO mc_bans (mc_uuid, added_by_id, reason) VALUES (%s, %s, %s)", (mc_uuid, added_by_id, reason,))

                    elif action == "remove":
                        user_id = db_state.get("mc_ban_user_id")
                        existing_added_by_id = db_state.get("mc_ban_added_by_id")

                        # Used for the logs
                        username = await fetch_username(client, user_id) if user_id else None

                        # Remove ban
                        await cur.execute("DELETE FROM mc_bans WHERE mc_uuid = %s", (mc_uuid,))

                        if user_id:
                            await log_action(guild_id, user_id, added_by_id, "mc_unban", reason, cur)

                    # Queries successful, send RCON command
                    if not await _execute_list_command("blacklist", action, mc_username):
                        Logger.warning(f"\"{added_by_username}\" (ID: {added_by_id}) failed to execute blacklist {action.lower()} command for the Minecraft account \"{mc_username}\" (UUID: {mc_uuid}).")
                        await conn.rollback()

                        return {
                            "success": False,
                            "error": "Failed to execute blacklist command on the server."
                        }

                    # RCON successful, commit DB
                    try:
                        await conn.commit()
                    except Exception:
                        await conn.rollback()

                        # Very rare: RCON succeeded, but DB failed to commit. Attempt reverse RCON.
                        reverse_action = "remove" if action == "add" else "add"
                        await _execute_list_command("blacklist", reverse_action, mc_username)

                        Logger.error(f"\"{added_by_username}\" (ID: {added_by_id}) passed blacklist logic and RCON command succeeded, but the database failed to commit. A rollback RCON command was sent.")
                        return {
                            "success": False,
                            "error": "An internal database error occurred while saving. Please try again."
                        }

                    # After successful commit, optionally run whitelist cleanup if needed
                    if action == "add" and removed_from_whitelist:
                        if not await _execute_list_command("whitelist", "remove", mc_username, allow_missing=True):
                            Logger.info(f"\"{mc_username}\" (UUID: {mc_uuid}) was successfully blacklisted, but the subsequent optional whitelist removal failed. This is not fatal as the blacklist takes priority.")

        except Exception as e:
            # Database query (execute) failed
            Logger.warning(f"\"{added_by_username}\" (ID: {added_by_id}) was blocked from modifying the blacklist due to a database error: {e}")

            return {
                "success": False,
                "error": "An internal database error occurred while modifying the blacklist."
            }

    # Fetch MC avatar from skin
    mc_avatar = await _fetch_mc_avatar(mc_username, mc_uuid)

    Logger.info(f"\"{added_by_username}\" (ID: {added_by_id}) successfully {"un" if action == "remove" else ""}blacklisted \"{mc_username}\" (UUID: {mc_uuid}){f" and its associated Discord account \"{username}\" (ID: {user_id})" if user_id else ""}.")

    # Return info
    return {
        "success": True,
        "uuid": mc_uuid,
        "avatar": mc_avatar,
        **({"added_by_id": existing_added_by_id} if existing_added_by_id else {}),
        **({"user_id": user_id} if user_id else {})
    }

# Called when a member leaves / is removed from the server
async def unwhitelist_user(client: discord.Client, user_id: int, context: str, task: bool = False) -> bool:
    # Fetch Discord username from ID for logging
    username = await fetch_username(client, user_id)

    # Check if the user actually has a linked account
    async with _mc_state_lock:
        try:
            async with db.conn_pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT mc_uuid FROM mc_accounts WHERE user_id = %s LIMIT 1", (user_id,))
                    result = await cur.fetchone()
        except Exception:
            Logger.warning(f"\"{username}\" (ID: {user_id}) could not be checked for a linked Minecraft account ({context}) due to a database exception.", task=task)
            return False

        # No linked account means there is nothing to clean up
        if not result:
            return True

        mc_uuid = result[0]

        # Prefer removing by the current username so it works in both of the plugin's identify modes, but fallback to UUID if Mojang API unavailable
        mc_username = await _fetch_mc_username(mc_uuid)
        target = mc_username if mc_username else mc_uuid

        # Guard against malformed database values reaching the RCON command
        if not re.match(r"^[a-zA-Z0-9_]{2,16}$|^[0-9a-fA-F]{32}$", target):
            Logger.warning(f"\"{username}\" (ID: {user_id}) has a malformed linked Minecraft entry \"{target}\" and was skipped during whitelist cleanup ({context}). Manual correction required.", task=task)
            return False

        try:
            async with db.conn_pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await conn.begin()

                    # Remove the link from the database
                    await cur.execute("DELETE FROM mc_accounts WHERE user_id = %s", (user_id,))

                    # allow_missing tolerates the account already being gone server-side, as the goal state is "not whitelisted". Without a username there's no way of telling if it was found
                    if not await _execute_list_command("whitelist", "remove", target, allow_missing=bool(mc_username)):
                        Logger.warning(f"\"{username}\" (ID: {user_id}) could not have their Minecraft account \"{mc_username or "unknown"}\" (UUID: {mc_uuid}) removed from the whitelist ({context}). Manual correction required.", task=task)
                        await conn.rollback()
                        return False

                    try:
                        await conn.commit()
                    except Exception:
                        await conn.rollback()
                        await _execute_list_command("whitelist", "add", target)
                        Logger.error(f"\"{username}\" (ID: {user_id}) was removed from the whitelist ({context}), but the database failed to commit. A rollback RCON command was sent.", task=task)
                        return False

        except Exception as e:
            Logger.warning(f"\"{username}\" (ID: {user_id}) was blocked from being unwhitelisted ({context}) due to a database error: {e}", task=task)
            return False

    Logger.info(f"\"{username}\" (ID: {user_id}) was unlinked from \"{mc_username or "unknown"}\" (UUID: {mc_uuid}) and removed from the whitelist ({context}).", task=task)
    return True

# ================
# INTERNAL HELPERS
# ================

# Sends whitelist / blacklist command to Velocity and validates the response.
async def _execute_list_command(list_name: Literal["whitelist", "blacklist"], action: Literal["add", "remove"], mc_username: str, allow_missing: bool = False) -> bool:
    response = await _send_velocity_command(f"{list_name} {action.lower()} {mc_username}")
    response = response.lower()

    if action == "add":
        return "added player" in response

    if "removed player" in response:
        return True

    # Plugin responds with "Player X is not in the Whitelist/Blacklist" when the entry doesn't exist
    return allow_missing and f"is not in the {list_name}" in response

# Fetches / creates shared HTTP session.
async def _get_http_session() -> aiohttp.ClientSession:
    global _http_session

    if _http_session is None or _http_session.closed:
        # Timeout lives on the session now, so individual requests don't need to repeat it
        _http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2))

    return _http_session

# Closes the shared HTTP session. Called by the bot's close() on shutdown.
async def close_http_session():
    if _http_session is not None and not _http_session.closed:
        await _http_session.close()

# Fetches the entire database state for an MC UUID and a Discord User ID
async def _fetch_database_state(mc_uuid: str, user_id: int = None) -> dict:
    try:
        async with db.conn_pool.acquire() as conn:
            async with conn.cursor() as cur:
                # Build a single query to fetch all states simultaneously
                query = """
                    SELECT
                        (SELECT reason FROM mc_bans WHERE mc_uuid = %s LIMIT 1),
                        (SELECT user_id FROM mc_accounts WHERE mc_uuid = %s LIMIT 1),
                        (SELECT user_id FROM mc_bans WHERE mc_uuid = %s LIMIT 1),
                        (SELECT added_by_id FROM mc_bans WHERE mc_uuid = %s LIMIT 1)
                """
                params = [mc_uuid, mc_uuid, mc_uuid, mc_uuid]

                # Append Discord checks if an ID was provided
                if user_id:
                    query += """,
                        (SELECT reason FROM mc_bans WHERE user_id = %s LIMIT 1),
                        (SELECT mc_uuid FROM mc_accounts WHERE user_id = %s LIMIT 1)
                    """
                    params.extend([user_id, user_id])

                # Execute one round-trip to the database
                await cur.execute(query, tuple(params))

                # Limit 1 prevents any possible issues of multiple results being returned and using fetchone()
                result = await cur.fetchone()

                return {
                    "success": True,
                    "mc_ban_reason": result[0],
                    "mc_linked_user_id": result[1],
                    "mc_ban_user_id": result[2],
                    "mc_ban_added_by_id": result[3],
                    "discord_ban_reason": result[4] if user_id else None,
                    "discord_linked_uuid": result[5] if user_id else None
                }
    except Exception:
        return { "success": False }

# Validates, fetches, and handles all error logging for a Minecraft UUID
async def _validate_and_fetch_uuid(action: str, mc_username: str, username: str, user_id: int) -> tuple[str | None, dict | None]:
    mc_uuid = await _fetch_mc_uuid(mc_username)

    # Error key containing both logger & embed messages
    uuid_errors = {
        "invalid": (
            "due to invalid characters in the Minecraft username",
            "Invalid Minecraft username. Usernames can only contain letters, numbers, and underscores."
        ),
        "failed": (
            "as communication with Mojang servers failed",
            "Failed to communicate with Mojang servers to find the account."
        ),
        "unknown": (
            "as their UUID could not be found",
            "Failed to find Minecraft account."
        )
    }

    if mc_uuid in uuid_errors:
        log_reason, embed_msg = uuid_errors[mc_uuid]

        # Pass action_context dynamically so the log makes sense for both whitelist and blacklist
        Logger.warning(f"\"{username}\" (ID: {user_id}) was blocked from modifying the {action} for the Minecraft account \"{mc_username}\" {log_reason}.")

        # Return None for the UUID, and the error dictionary to pass back to Discord
        return None, {
            "success": False,
            "error": embed_msg
        }
    # If successful, return the UUID and None for the error
    return mc_uuid, None

# Fetches UUID from username using official API
async def _fetch_mc_uuid(mc_username: str) -> str:
    if not re.match(r"^[a-zA-Z0-9_]{2,16}$", mc_username):
        # Logging handled at function call end
        return "invalid"

    # Use shared HTTP session
    session = await _get_http_session()

    try:
        async with session.get(f"https://api.mojang.com/users/profiles/minecraft/{mc_username}") as response:
            if response.status == 200:
                data = await response.json()
                # Would be extremely weird for ID to be missing, but it is caught here anyway.
                return data.get("id", "unknown")
            # Mojang API uses 404 for unfound player names
            elif response.status == 404:
                return "unknown"
            Logger.warning(f"Failed to fetch UUID for Minecraft username \"{mc_username}\" as response was not \"OK\" or \"Not Found\" (Status: {response.status}).")
            return "failed"
    except Exception:
        Logger.warning(f"Failed to fetch UUID for Minecraft username \"{mc_username}\".")
        return "failed"

# Fetches username from UUID using official API
async def _fetch_mc_username(mc_uuid: str) -> str | None:
    # Use shared HTTP session
    session = await _get_http_session()

    try:
        async with session.get(f"https://sessionserver.mojang.com/session/minecraft/profile/{mc_uuid}") as response:
            if response.status == 200:
                data = await response.json()
                return data.get("name")
            Logger.warning(f"Failed to fetch username for Minecraft UUID \"{mc_uuid}\" as response was not \"OK\" (Status: {response.status}).")
            return None
    except Exception:
        Logger.warning(f"Failed to fetch username for Minecraft UUID \"{mc_uuid}\".")
        return None

# Fetches avatar by trying multiple 3rd party services
async def _fetch_mc_avatar(mc_username: str, mc_uuid: str) -> str:
    # APIs in order of preference
    apis = [
        f"https://minotar.net/avatar/{mc_uuid}",
        f"https://mc-heads.net/avatar/{mc_uuid}"
    ]

    # Use shared HTTP session
    session = await _get_http_session()

    for url in apis:
        try:
            async with session.get(url) as response:
                if response.status == 200:
                    return url
        except Exception:
            Logger.warning(f"Failed to fetch avatar using API \"{urlparse(url).netloc}\" for \"{mc_username}\" (UUID: {mc_uuid}).")
    Logger.warning(f"Failed to fetch avatar via any API for \"{mc_username}\" (UUID: {mc_uuid}).")
    return ""

# Send a command to Velocity
async def _send_velocity_command(command: str, task: bool = False) -> str:
    # Find velocity info from config
    velocity = ((config.get("minecraft") or {}).get("servers") or {}).get("velocity")

    # If there isn't a velocity entry in the config, return nothing
    if not velocity:
        Logger.warning("Velocity proxy not found in config.json.", task=task)
        return "ERROR"

    # Fetch non-sensitive key name
    env_key = velocity.get("rcon_password")

    # If the config is missing the key, or the environment is missing the password
    if not env_key or not os.environ.get(env_key):
        Logger.warning("Failed to fetch RCON password for \"velocity\" from config.json / environment variables.", task=task)
        return "ERROR"

    # Return direct result from _rcon_send function
    return await asyncio.to_thread(_sync_send_rcon, velocity.get("address"), velocity.get("rcon_port"), os.environ.get(env_key), command, task=task)

# Internal RCON broadcast helpers
def _sync_send_rcon(host: str, port: int, password: str, command: str, task: bool = False) -> str:
    try:
        with ThreadSafeMCRcon(host, password, port=port) as mcr:
            response = mcr.command(command)
            return response
    except Exception as e:
        Logger.warning(f"Failed to broadcast command \"{command}\" to \"{host}:{port}\".", str(e), task=task)
        return "ERROR"

# Internal RCON helper function
def _sync_check_rcon(host: str, port: int, password: str, command: str = None, timeout: int = 5, task: bool = False) -> bool:
    target = f"{host}:{port}"
    try:
        # Prevent a somewhat alive server causing the bot to hang by setting a timeout limit
        with ThreadSafeMCRcon(host, password, port=port, timeout=timeout) as mcr:
            # If there is no command, a successful auth is the check
            if command:
                # Reply is deliberately not parsed, any response proves it is working
                mcr.command(command)
            _rcon_failure_logged.discard(target)
            return True
    except Exception as e:
        if target not in _rcon_failure_logged:
            # Add server to list of failed servers
            _rcon_failure_logged.add(target)

            # Send a warning to the log file / terminal
            Logger.warning(f"RCON check failed for \"{target}\". Check log.", str(e) or type(e).__name__, task=task)
        return False
