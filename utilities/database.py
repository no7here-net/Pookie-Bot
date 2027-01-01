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

# Database handling script
# Checks / creates database
# Creates tables (if missing)
# Creates global variable accessible to other files for cursor access
# Handles shared queries used across modules:
# - Quarantine check
# - Moderation logging
# - Verification state cleanup
# - Sweeper lookups
# - General queries for anything without a function of its own
# Event log tables store every timestamp as UTC in DATETIME columns, so nothing is lost or repeated when the clocks change

import aiomysql
import json
import warnings
import uuid
import os
import re

from utilities.config import config
from utilities.output import Logger

# Global connection pool so other modules can access it
conn_pool = None

# Who was quarantined whilst the database was down & what was taken away from them, kept in a local file so that restarting doesn't lose it
_unsaved = None

# Connects to the database, creating it & any missing tables
async def init_db():
    global conn_pool

    # Fetch database info from config
    auth = config.get("auth") or {}
    database = auth.get("database") or {}

    db_name = database.get("name", "pookie_bot")
    db_host = database.get("host", "localhost")
    db_username = database.get("username", "root")

    # Verify database name integrity to prevent SQL injection
    if not db_name or not isinstance(db_name, str) or not re.match(r"^[a-zA-Z0-9_]+$", db_name):
        Logger.error("Invalid database name in config.json.")
        raise SystemExit(1)

    # Fetch the actual password from the environment
    env_key = ((config.get("auth") or {}).get("database") or {}).get("password")

    # Connect to mariadb to check if database exists
    try:
        # Connect without specifying a database
        setup_conn = await aiomysql.connect(
            host=db_host,
            user=db_username,
            autocommit=True,
            # Add password attribute if it is set
            **({"password": os.environ.get(env_key)} if (env_key and os.environ.get(env_key)) else {})
        )

        # Create a massive warning in the terminal if passwordless login was successful
        try:
            if not env_key or not os.environ.get(env_key):
                no_password_warning()
        except Exception:
            no_password_warning()

        try:
            # It nearly always exists already, so don't warn about it
            with warnings.catch_warnings():
                warnings.filterwarnings("ignore", message=".*database exists.*")

                async with setup_conn.cursor() as cur:
                    await cur.execute(f"CREATE DATABASE IF NOT EXISTS {db_name} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        except aiomysql.OperationalError as e:
            # The bot might not be allowed to create databases, which only matters if it doesn't exist. Connecting to it below fails if so
            Logger.warning("Failed to create the MariaDB database. Trying to use it anyway, in case it already exists. Check log.", str(e))
        finally:
            setup_conn.close()
    except Exception as e:
        Logger.error("Failed to create/verify the MariaDB database. Check log.", str(e))
        return

    # Connect to specific database
    try:
        conn_pool = await aiomysql.create_pool(
            host=db_host,
            user=db_username,
            db=db_name,
            autocommit=True,
            pool_recycle=3600,
            # Add password attribute if it is set
            **({"password": os.environ.get(env_key)} if (env_key and os.environ.get(env_key)) else {})
        )
        Logger.info("Connected to MariaDB database.")
    except Exception as e:
        Logger.error("Failed to pool connections to database. Check log.", str(e))
        return

    # Verify database is not missing any tables
    try:
        # Silence warnings from already exists, expected here
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message=".*already exists.*")
            warnings.filterwarnings("ignore", message=".*Duplicate key name.*")
            warnings.filterwarnings("ignore", message=".*Duplicate column name.*")

            async with conn_pool.acquire() as conn:
                async with conn.cursor() as cur:
                    # 1. Pre-Verified Users
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS pre_verified (
                            user_id BIGINT NOT NULL,
                            guild_id BIGINT NOT NULL,
                            added_by_id BIGINT NOT NULL,
                            added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                            PRIMARY KEY (user_id, guild_id)
                        )
                    """)

                    # 2. Pending Verifications
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS pending_verifications (
                            user_id BIGINT NOT NULL,
                            guild_id BIGINT NOT NULL,
                            message_id BIGINT NOT NULL,
                            join_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                            PRIMARY KEY (user_id, guild_id)
                        )
                    """)

                    # 3. Minecraft Accounts Linking
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS mc_accounts (
                            user_id BIGINT PRIMARY KEY,
                            mc_uuid VARCHAR(36) NOT NULL UNIQUE,
                            linked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                        )
                    """)

                    # 4. Minecraft Bans
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS mc_bans (
                            mc_uuid VARCHAR(36) PRIMARY KEY,
                            user_id BIGINT,
                            added_by_id BIGINT NOT NULL,
                            reason TEXT,
                            banned_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                        )
                    """)

                    # 5. Discord Moderation Logs
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS mod_logs (
                            event_uuid VARCHAR(36) PRIMARY KEY,
                            guild_id BIGINT NOT NULL,
                            user_id BIGINT NOT NULL,
                            added_by_id BIGINT NOT NULL,
                            action VARCHAR(50) NOT NULL,
                            reason TEXT,
                            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                        )
                    """)

                    # 6. Message Logs (Year in Review)
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS message_logs (
                            event_id BIGINT AUTO_INCREMENT PRIMARY KEY,
                            message_id BIGINT NOT NULL,
                            user_id BIGINT NOT NULL,
                            guild_id BIGINT NOT NULL,
                            channel_id BIGINT NOT NULL,
                            content TEXT NOT NULL,
                            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                        )
                    """)

                    # 7. Voice Channel Logs (Year in Review)
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS vc_logs (
                            event_id BIGINT AUTO_INCREMENT PRIMARY KEY,
                            user_id BIGINT NOT NULL,
                            guild_id BIGINT NOT NULL,
                            channel_id BIGINT NOT NULL,
                            action VARCHAR(10) NOT NULL,
                            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                        )
                    """)

                    # 8. Media Logs (Uploads from Discord CDN)
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS media_history (
                            event_uuid VARCHAR(36) PRIMARY KEY,
                            user_id BIGINT NOT NULL,
                            context VARCHAR(50) NOT NULL,
                            reference_id BIGINT,
                            original_filename VARCHAR(255) NOT NULL,
                            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                        )
                    """)

                    # 9. Quarantines (Rather than checking mod logs)
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS quarantine (
                            user_id BIGINT NOT NULL,
                            guild_id BIGINT NOT NULL,
                            added_by_id BIGINT NOT NULL,
                            reason TEXT,
                            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                            PRIMARY KEY (user_id, guild_id)
                        )
                    """)

                    # 10. Voice Sessions (one row per stay in a channel, last_seen_at lets a session be closed accurately after a crash)
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS vc_sessions (
                            session_id BIGINT AUTO_INCREMENT PRIMARY KEY,
                            user_id BIGINT NOT NULL,
                            guild_id BIGINT NOT NULL,
                            channel_id BIGINT NOT NULL,
                            started_at DATETIME(3) NOT NULL,
                            last_seen_at DATETIME(3) NOT NULL,
                            ended_at DATETIME(3),
                            UNIQUE KEY unique_session (guild_id, user_id, channel_id, started_at),
                            KEY open_sessions (ended_at, guild_id)
                        )
                    """)

                    # 11. Reaction Logs - emoji uses a binary collation, as unicode_ci treats most emojis as being the same character
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS reaction_logs (
                            event_id BIGINT AUTO_INCREMENT PRIMARY KEY,
                            message_id BIGINT NOT NULL,
                            user_id BIGINT NOT NULL,
                            guild_id BIGINT,
                            channel_id BIGINT NOT NULL,
                            emoji VARCHAR(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
                            emoji_id BIGINT,
                            is_super BOOLEAN NOT NULL DEFAULT FALSE,
                            action VARCHAR(20) NOT NULL,
                            timestamp DATETIME(3) NOT NULL,
                            UNIQUE KEY unique_event (message_id, user_id, emoji, action, timestamp),
                            KEY user_events (guild_id, user_id, timestamp)
                        )
                    """)

                    # 12. Poll Votes
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS poll_logs (
                            event_id BIGINT AUTO_INCREMENT PRIMARY KEY,
                            message_id BIGINT NOT NULL,
                            user_id BIGINT NOT NULL,
                            guild_id BIGINT,
                            channel_id BIGINT NOT NULL,
                            answer_id INT NOT NULL,
                            action VARCHAR(20) NOT NULL,
                            timestamp DATETIME(3) NOT NULL,
                            UNIQUE KEY unique_event (message_id, user_id, answer_id, action, timestamp),
                            KEY user_events (guild_id, user_id, timestamp)
                        )
                    """)

                    # 13. Command Logs (slash commands, buttons & modals)
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS command_logs (
                            interaction_id BIGINT PRIMARY KEY,
                            user_id BIGINT NOT NULL,
                            guild_id BIGINT,
                            channel_id BIGINT,
                            type VARCHAR(20) NOT NULL,
                            command VARCHAR(100) NOT NULL,
                            options MEDIUMTEXT,
                            status VARCHAR(20) NOT NULL,
                            error TEXT,
                            duration_ms INT,
                            timestamp DATETIME(3) NOT NULL,
                            KEY user_events (guild_id, user_id, timestamp)
                        )
                    """)

                    # 14. Event Logs (members, profiles, moderation & anything else without a table of its own)
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS event_logs (
                            event_uuid VARCHAR(36) PRIMARY KEY,
                            guild_id BIGINT,
                            user_id BIGINT,
                            actor_id BIGINT,
                            category VARCHAR(20) NOT NULL,
                            action VARCHAR(50) NOT NULL,
                            details MEDIUMTEXT,
                            timestamp DATETIME(3) NOT NULL,
                            KEY user_events (guild_id, user_id, timestamp),
                            KEY category_events (category, action, timestamp)
                        )
                    """)

                    # 15. Media Files (one row per unique file, named by its SHA-256 hash both on disk & in Backblaze)
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS media_files (
                            file_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
                            size BIGINT NOT NULL,
                            content_type VARCHAR(100) NOT NULL,
                            status VARCHAR(20) NOT NULL,
                            stored_at DATETIME(3) NOT NULL,
                            KEY file_status (status, stored_at)
                        )
                    """)

                    # 16. Log State (small values that must survive a restart)
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS log_state (
                            name VARCHAR(50) PRIMARY KEY,
                            value VARCHAR(255) NOT NULL
                        )
                    """)

                    # 17. Image Scans (what every scanned image looks like, both are empty if it couldn't be opened)
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS image_scans (
                            file_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
                            phash BIGINT UNSIGNED,
                            dhash BIGINT UNSIGNED,
                            scanned_at DATETIME(3) NOT NULL
                        )
                    """)

                    # 18. Scam Images (user_id is who sent it so it can be forgotten if it was a mistake, both IDs are 0 for ones that came with the bot)
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS scam_images (
                            file_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
                            guild_id BIGINT NOT NULL,
                            user_id BIGINT NOT NULL,
                            phash BIGINT UNSIGNED NOT NULL,
                            dhash BIGINT UNSIGNED NOT NULL,
                            name VARCHAR(100) NOT NULL,
                            added_at DATETIME(3) NOT NULL,
                            PRIMARY KEY (file_hash, guild_id, user_id)
                        )
                    """)

                    # 19. Scam Phrases (points are how much each one counts towards text being a scam)
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS scam_phrases (
                            phrase VARCHAR(200) PRIMARY KEY,
                            points INT NOT NULL,
                            added_at DATETIME(3) NOT NULL
                        )
                    """)

                    # 20. AI Checks (what Gemini said about the images in a message, named by the hash of all of their hashes so the same ones are only ever checked once)
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS ai_checks (
                            check_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
                            decision TEXT NOT NULL,
                            thinking TEXT,
                            checked_at DATETIME(3) NOT NULL
                        )
                    """)

                    # 21. Status Sessions (one row for as long as someone has the same status on the same devices)
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS status_sessions (
                            session_id BIGINT AUTO_INCREMENT PRIMARY KEY,
                            user_id BIGINT NOT NULL,
                            status VARCHAR(20) NOT NULL,
                            desktop VARCHAR(20) NOT NULL,
                            mobile VARCHAR(20) NOT NULL,
                            web VARCHAR(20) NOT NULL,
                            started_at DATETIME(3) NOT NULL,
                            last_seen_at DATETIME(3) NOT NULL,
                            ended_at DATETIME(3),
                            UNIQUE KEY unique_session (user_id, started_at),
                            KEY open_sessions (ended_at, user_id)
                        )
                    """)

                    # 22. Activity Sessions (one row for as long as someone does the same thing, activity_key is what tells them apart)
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS activity_sessions (
                            session_id BIGINT AUTO_INCREMENT PRIMARY KEY,
                            user_id BIGINT NOT NULL,
                            activity_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
                            type VARCHAR(20) NOT NULL,
                            name VARCHAR(255) NOT NULL,
                            details MEDIUMTEXT NOT NULL,
                            started_at DATETIME(3) NOT NULL,
                            last_seen_at DATETIME(3) NOT NULL,
                            ended_at DATETIME(3),
                            UNIQUE KEY unique_session (user_id, activity_key, started_at),
                            KEY open_sessions (ended_at, user_id),
                            KEY activity_type (type, started_at)
                        )
                    """)

                    # 23. Typing Logs
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS typing_logs (
                            event_id BIGINT AUTO_INCREMENT PRIMARY KEY,
                            user_id BIGINT NOT NULL,
                            guild_id BIGINT,
                            channel_id BIGINT NOT NULL,
                            timestamp DATETIME(3) NOT NULL,
                            UNIQUE KEY unique_event (user_id, channel_id, timestamp),
                            KEY user_events (guild_id, user_id, timestamp)
                        )
                    """)

                    # 24. Waiting Scams (images from compromised accounts that are remembered once Gemini can check them)
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS waiting_scams (
                            file_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
                            guild_id BIGINT NOT NULL,
                            user_id BIGINT NOT NULL,
                            name VARCHAR(100) NOT NULL,
                            added_at DATETIME(3) NOT NULL,
                            PRIMARY KEY (file_hash, guild_id, user_id)
                        )
                    """)

                    # 25. Profiles (what everyone's profile was last seen as, guild_id is 0 for anything that isn't specific to a server)
                    await cur.execute("""
                        CREATE TABLE IF NOT EXISTS profiles (
                            user_id BIGINT NOT NULL,
                            guild_id BIGINT NOT NULL,
                            details MEDIUMTEXT NOT NULL,
                            saved_at DATETIME(3) NOT NULL,
                            PRIMARY KEY (user_id, guild_id)
                        )
                    """)

                    await _upgrade_tables(cur)
    except Exception as e:
        Logger.error("Failed to create tables in the database. Check log.", str(e))
        raise SystemExit(1) from None

    Logger.info("Database tables verified.")

# Brings tables created by older versions up to date, as creating them again does nothing if they already exist. Everything here is skipped if it has already been done
async def _upgrade_tables(cur):
    # Old TIMESTAMP values are converted using the session time zone, so switch it to UTC first
    await cur.execute("SET time_zone = '+00:00'")

    try:
        # Messages - guild_id is empty for DMs, and each edit or deletion is its own row
        await cur.execute("""
            ALTER TABLE message_logs
                MODIFY guild_id BIGINT NULL,
                MODIFY content MEDIUMTEXT NOT NULL,
                MODIFY timestamp DATETIME(3) NOT NULL,
                ADD COLUMN IF NOT EXISTS action VARCHAR(20) NOT NULL DEFAULT 'create' AFTER channel_id,
                ADD COLUMN IF NOT EXISTS extras MEDIUMTEXT AFTER content,
                ADD COLUMN IF NOT EXISTS message_type SMALLINT NOT NULL DEFAULT 0 AFTER extras,
                ADD COLUMN IF NOT EXISTS reply_to_id BIGINT AFTER message_type,
                ADD COLUMN IF NOT EXISTS is_forward BOOLEAN NOT NULL DEFAULT FALSE AFTER reply_to_id,
                ADD COLUMN IF NOT EXISTS is_bot BOOLEAN NOT NULL DEFAULT FALSE AFTER is_forward,
                ADD UNIQUE KEY IF NOT EXISTS unique_event (message_id, action, timestamp),
                ADD KEY IF NOT EXISTS user_events (guild_id, user_id, timestamp),
                ADD KEY IF NOT EXISTS channel_events (channel_id, timestamp)
        """)

        # Voice
        await cur.execute("""
            ALTER TABLE vc_logs
                MODIFY action VARCHAR(20) NOT NULL,
                MODIFY timestamp DATETIME(3) NOT NULL,
                ADD UNIQUE KEY IF NOT EXISTS unique_event (guild_id, user_id, action, timestamp),
                ADD KEY IF NOT EXISTS user_events (guild_id, user_id, timestamp)
        """)

        # Media - each row is one use of a file, with source_key identifying where it came from so the same GIF is only ever downloaded once
        await cur.execute("""
            ALTER TABLE media_history
                MODIFY original_filename VARCHAR(255) NOT NULL,
                MODIFY timestamp DATETIME(3) NOT NULL,
                ADD COLUMN IF NOT EXISTS guild_id BIGINT AFTER user_id,
                ADD COLUMN IF NOT EXISTS channel_id BIGINT AFTER guild_id,
                ADD COLUMN IF NOT EXISTS source_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '' AFTER reference_id,
                ADD COLUMN IF NOT EXISTS source_id BIGINT AFTER source_key,
                ADD COLUMN IF NOT EXISTS source_url TEXT AFTER source_id,
                ADD COLUMN IF NOT EXISTS size BIGINT AFTER original_filename,
                ADD COLUMN IF NOT EXISTS content_type VARCHAR(100) AFTER size,
                ADD COLUMN IF NOT EXISTS file_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin AFTER content_type,
                ADD COLUMN IF NOT EXISTS status VARCHAR(20) NOT NULL DEFAULT 'pending' AFTER file_hash,
                ADD COLUMN IF NOT EXISTS attempts INT NOT NULL DEFAULT 0 AFTER status,
                ADD COLUMN IF NOT EXISTS next_attempt_at DATETIME(3) AFTER attempts,
                ADD COLUMN IF NOT EXISTS error TEXT AFTER next_attempt_at,
                ADD COLUMN IF NOT EXISTS scan_status VARCHAR(20) NOT NULL DEFAULT 'none' AFTER error,
                ADD COLUMN IF NOT EXISTS is_review BOOLEAN NOT NULL DEFAULT FALSE AFTER scan_status,
                ADD COLUMN IF NOT EXISTS is_backlog BOOLEAN NOT NULL DEFAULT FALSE AFTER is_review,
                ADD COLUMN IF NOT EXISTS is_offline BOOLEAN NOT NULL DEFAULT FALSE AFTER is_backlog,
                ADD UNIQUE KEY IF NOT EXISTS unique_use (reference_id, context, source_key),
                ADD KEY IF NOT EXISTS queue (status, next_attempt_at),
                ADD KEY IF NOT EXISTS scan_queue (scan_status, timestamp),
                ADD KEY IF NOT EXISTS source_lookup (source_key),
                ADD KEY IF NOT EXISTS file_lookup (file_hash),
                ADD KEY IF NOT EXISTS user_media (user_id)
        """)

        # Quarantines - the roles that were taken away, so they can be given back
        await cur.execute("ALTER TABLE quarantine ADD COLUMN IF NOT EXISTS roles TEXT AFTER reason")

        # Quarantines - what a bot's own role allowed, as that can't be taken away
        await cur.execute("ALTER TABLE quarantine ADD COLUMN IF NOT EXISTS permissions BIGINT UNSIGNED AFTER roles")

        # Statuses - any other clients someone is on, such as a console
        await cur.execute("ALTER TABLE status_sessions ADD COLUMN IF NOT EXISTS others VARCHAR(100) NOT NULL DEFAULT '' AFTER web")

        # Images - text is only kept if there's something suspicious in it
        await cur.execute("""
            ALTER TABLE image_scans
                ADD COLUMN IF NOT EXISTS text MEDIUMTEXT CHARACTER SET utf8mb4 AFTER dhash,
                ADD COLUMN IF NOT EXISTS is_read BOOLEAN NOT NULL DEFAULT FALSE AFTER text
        """)

        # Images - why one couldn't be opened, so it can be logged each time it's sent
        await cur.execute("ALTER TABLE image_scans ADD COLUMN IF NOT EXISTS error VARCHAR(200) CHARACTER SET utf8mb4 AFTER dhash")

        # Images - which version of the check said that it isn't a scam, so Gemini isn't asked about it again
        await cur.execute("ALTER TABLE image_scans ADD COLUMN IF NOT EXISTS cleared_check CHAR(64) CHARACTER SET ascii COLLATE ascii_bin AFTER error")

        # Scam images - forgotten ones are kept, or anything from known_scams.json would be added again
        await cur.execute("ALTER TABLE scam_images ADD COLUMN IF NOT EXISTS is_forgotten BOOLEAN NOT NULL DEFAULT FALSE")
    finally:
        # Restored as this connection goes back into the pool, and the other tables rely on the server's own time zone
        # Whatever went wrong above is more useful than this failing because of it
        try:
            await cur.execute("SET time_zone = @@GLOBAL.time_zone")
        except Exception:
            pass

# Fetch every row for a query, leaving the caller to handle failures
async def fetch_rows(query: str, params: tuple = ()) -> tuple:
    async with conn_pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(query, params)
            return await cur.fetchall()

# Run a query that changes something, returning the number of rows it affected & leaving the caller to handle failures
async def run_query(query: str, params: tuple = ()) -> int:
    async with conn_pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(query, params)
            return cur.rowcount

# Fetch what was taken away from someone who couldn't be saved as quarantined
def fetch_unsaved(guild_id: int, user_id: int) -> dict:
    return {} if is_released(guild_id, user_id) else _load_unsaved().get(f"{guild_id}-{user_id}") or {}

# Check if someone was released whilst the database was down, so it could still say that they're quarantined
def is_released(guild_id: int, user_id: int) -> bool:
    return bool((_load_unsaved().get(f"{guild_id}-{user_id}") or {}).get("is_released"))

# Fetch the guild & user ID of everyone who couldn't be saved as quarantined or released
def list_unsaved() -> list:
    return [tuple(map(int, key.split("-"))) for key in _load_unsaved()]

# Remembers what was taken away from someone, or forgets it if there's nothing to remember
def set_unsaved(guild_id: int, user_id: int, details: dict | None):
    unsaved = _load_unsaved()
    key = f"{guild_id}-{user_id}"

    if details:
        unsaved[key] = details
    elif not unsaved.pop(key, None):
        # Nothing to forget, which is nearly always the case
        return

    try:
        # Use a different name until it has finished, so half a file is never used
        with open("logs/unsaved_roles.json.tmp", "w", encoding="utf-8") as f:
            json.dump(unsaved, f)
            f.flush()
            os.fsync(f.fileno())

        os.replace("logs/unsaved_roles.json.tmp", "logs/unsaved_roles.json")
    except Exception as e:
        Logger.warning("Failed to update who is waiting to be saved as quarantined, so it won't be right after restarting. Check log.", str(e))

# Reads the local file the first time it's needed
def _load_unsaved() -> dict:
    global _unsaved

    if _unsaved is None:
        _unsaved = {}

        try:
            if os.path.exists("logs/unsaved_roles.json"):
                with open("logs/unsaved_roles.json", encoding="utf-8") as f:
                    _unsaved = json.load(f)
        except Exception as e:
            Logger.warning("Failed to read who is waiting to be saved as quarantined, so their roles might have to be given back by hand. Check log.", str(e))

    return _unsaved

# Check if a user is currently quarantined
async def is_quarantined(guild_id: int, user_id: int) -> bool | None:
    # The database was down when it happened, so it doesn't know yet
    if fetch_unsaved(guild_id, user_id):
        return True
    if is_released(guild_id, user_id):
        return False

    try:
        async with conn_pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT 1 FROM quarantine WHERE user_id = %s AND guild_id = %s LIMIT 1", (user_id, guild_id,))
                return await cur.fetchone() is not None
    except Exception as e:
        # Fail close
        Logger.warning(f"Failed to check quarantine status for user (ID: {user_id}) in server (ID: {guild_id}). Check log.", str(e))
        return None

# Logs a moderation action to the database - takes optional cursor to join caller's transaction
async def log_action(guild_id: int, user_id: int, added_by_id: int, action: str, reason: str, cur=None) -> bool:
    query = "INSERT INTO mod_logs (event_uuid, guild_id, user_id, added_by_id, action, reason) VALUES (%s, %s, %s, %s, %s, %s)"
    params = (str(uuid.uuid4()), guild_id, user_id, added_by_id, action, reason,)

    # Join the caller's transaction, so a rolled back action cannot leave its log behind
    if cur is not None:
        await cur.execute(query, params)
        return True

    try:
        async with conn_pool.acquire() as conn:
            async with conn.cursor() as own_cur:
                await own_cur.execute(query, params)
        return True
    except Exception as e:
        Logger.error(f"Failed to record the moderation action \"{action}\" for user (ID: {user_id}) in server (ID: {guild_id}). Check log.", str(e))
        return False

# Removes a user's pending verification entry, returning the number of rows cleared - takes optional cursor to join caller's transaction
async def clear_pending(guild_id: int, user_id: int, cur=None) -> int:
    query = "DELETE FROM pending_verifications WHERE user_id = %s AND guild_id = %s"
    params = (user_id, guild_id,)

    if cur is not None:
        await cur.execute(query, params)
        return cur.rowcount

    async with conn_pool.acquire() as conn:
        async with conn.cursor() as own_cur:
            await own_cur.execute(query, params)
            return own_cur.rowcount

# Removes a user's pre-verification entry, returning the number of rows cleared - a count of 0 means there was nothing to remove
async def clear_preverified(guild_id: int, user_id: int, cur=None) -> int:
    query = "DELETE FROM pre_verified WHERE user_id = %s AND guild_id = %s"
    params = (user_id, guild_id,)

    if cur is not None:
        await cur.execute(query, params)
        return cur.rowcount

    async with conn_pool.acquire() as conn:
        async with conn.cursor() as own_cur:
            await own_cur.execute(query, params)
            return own_cur.rowcount

# Clears both verification tables for a user, used once they are verified or banned and neither entry applies any more
async def clear_verification_state(guild_id: int, user_id: int, cur=None):
    if cur is not None:
        await clear_pending(guild_id, user_id, cur)
        await clear_preverified(guild_id, user_id, cur)
        return

    # Both deletes share one connection so the caller only borrows from the pool once
    async with conn_pool.acquire() as conn:
        async with conn.cursor() as own_cur:
            await clear_pending(guild_id, user_id, own_cur)
            await clear_preverified(guild_id, user_id, own_cur)

# Resolves the user behind a verification message, or None if the message is no longer pending
async def fetch_pending_by_message(message_id: int) -> int | None:
    async with conn_pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT user_id FROM pending_verifications WHERE message_id = %s", (message_id,))
            result = await cur.fetchone()

    return result[0] if result else None

# Fetch every pre-verified user in a guild, for the verification sweeper
async def fetch_preverified_users(guild_id: int) -> tuple:
    async with conn_pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT user_id, added_by_id FROM pre_verified WHERE guild_id = %s", (guild_id,))
            return await cur.fetchall()

# Fetch everyone whose join_time was more than 24 hours ago, excluding anyone in the pre-verified table. Compared in seconds so it's still 24 hours when the clocks change
async def fetch_expired_pending() -> tuple:
    async with conn_pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                SELECT pv.user_id, pv.guild_id, pv.message_id
                FROM pending_verifications pv
                LEFT JOIN pre_verified p ON p.user_id = pv.user_id AND p.guild_id = pv.guild_id
                WHERE UNIX_TIMESTAMP(pv.join_time) < UNIX_TIMESTAMP() - 86400 AND p.user_id IS NULL
            """)
            return await cur.fetchall()

# Moves back when everyone in a guild has to be verified by, returning how many there were. Can't be any longer than 24 hours from now
async def extend_pending(guild_id: int, seconds: int) -> int:
    async with conn_pool.acquire() as conn:
        async with conn.cursor() as cur:
            # An hour happens twice when the clocks go back, so work it out in UTC
            await cur.execute("SET time_zone = '+00:00'")

            try:
                await cur.execute("UPDATE pending_verifications SET join_time = LEAST(join_time + INTERVAL %s SECOND, NOW()) WHERE guild_id = %s", (seconds, guild_id,))
                return cur.rowcount
            finally:
                # Restored as this connection goes back into the pool. Whatever went wrong above is more useful than this failing because of it
                try:
                    await cur.execute("SET time_zone = @@GLOBAL.time_zone")
                except Exception:
                    pass

# Fetch the join message of everyone waiting to be verified in a guild & when they have to be verified by
async def fetch_deadlines(guild_id: int) -> tuple:
    return await fetch_rows("SELECT message_id, UNIX_TIMESTAMP(join_time) + 86400 FROM pending_verifications WHERE guild_id = %s AND message_id != 0", (guild_id,))

# Fetch every Discord account with a linked Minecraft account, for the whitelist sweeper
async def fetch_linked_users() -> tuple:
    async with conn_pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT user_id FROM mc_accounts")
            return await cur.fetchall()

# Said massive warning
def no_password_warning():
    Logger.warning("############################################################################################")
    Logger.warning("#                                                                                          #")
    Logger.warning("#                 YOUR DATABASE IS NOT SECURE! Do NOT ignore this message.                 #")
    Logger.warning("#                                                                                          #")
    Logger.warning("#   Your password was detected as missing and successfully logged in without a password!   #")
    Logger.warning("#            The bot will continue for now, but this is a MAJOR security issue!            #")
    Logger.warning("#                                                                                          #")
    Logger.warning("############################################################################################")
