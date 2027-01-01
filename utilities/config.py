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

# Handles loading & reading config.json
# - Config loader & reloader
# - Guild config finder
# - Emoji finder
# - HEX converter (for embed colours)
# - Checks that numeric values, emojis, colours & the time zone are valid

# Imports nothing from the project except the logger, to avoid circular import issues.

import difflib
import json
import os
import re

from zoneinfo import ZoneInfo

from utilities.output import Logger

# Load static config
def load_config():
    path = os.environ.get("POOKIE_CONFIG", "config.json")
    with open(path, encoding="utf-8") as f:
        return json.load(f)

config = load_config()

# Every setting in each section of config.json, where "*" can have any name. Anything that isn't here stops the bot from starting, so new settings have to be added too
def _get_settings() -> dict:
    return {
        "": ["auth", "modules", "minecraft", "logs", "media", "quarantine", "antiscam", "wrapped", "customisation", "servers", "admins"],
        "auth": ["discord_token", "database", "backblaze", "gemini", "ssh"],
        "auth.database": ["name", "host", "username", "password"],
        "auth.backblaze": ["bucket", "key_id", "application_key"],
        "auth.ssh": ["host", "username", "key"],
        "modules": ["admin", "general", "invites", "logs", "minecraft", "moderation", "stats"],
        "minecraft": ["offline_threshold", "servers"],
        "minecraft.servers.*": ["address", "game_port", "rcon_port", "rcon_password", "health_command", "health_timeout"],
        "logs": ["activity_minutes"],
        "media": ["cache_limit_mb", "min_free_disk_mb", "large_file_mb"],
        "quarantine": ["timeout_days"],
        "antiscam": ["burst_channels", "burst_ms", "duplicate_channels", "duplicate_seconds", "forward_channels", "forward_seconds", "clean_up_minutes", "automod_rules", "image_distance", "text_score", "models_url", "ai"],
        "antiscam.ai": ["enabled", "url", "decision_model", "thinking_model", "scam_confidence", "unsure_confidence", "joke_confidence", "thinking_confidence", "max_size_mb"],
        "wrapped": ["timezone", "first_year", "cache_minutes", "include"],
        "wrapped.include": ["messages", "channels", "words", "emojis", "gifs", "files", "people", "reactions", "voice", "commands", "active_times", "deleted_messages", "edited_messages", "profile_changes", "members"],
        "customisation": ["colours", "emojis"],
        "customisation.colours": ["error", "warning", "success", "info"],
        "customisation.emojis": ["error", "warning", "success", "info", "online", "idle", "dnd", "offline"],
        "servers": ["guild_id", "roles", "channels"],
        "servers.roles": ["verified"],
        "servers.channels": ["mc_status", "mc_chat", "mc_logs", "joins", "general", "logs"],
        "servers.channels.logs": ["activity", "bot", "messages", "members", "moderation", "server", "voice"]
    }

# Finds every section at a path, as there can be more than one server
def _find_sections(new_config: dict, path: str) -> list:
    sections = [new_config]

    for name in path.split(".") if path else []:
        found = []

        for section in sections:
            values = list(section.values()) if name == "*" else [section.get(name)]

            for value in values:
                found += value if isinstance(value, list) else [value]

        # Anything that should be a section but isn't has its own error
        sections = [section for section in found if isinstance(section, dict)]

    return sections

# Checks every name, as a misspelt one would use the default without saying so
def _validate_names(new_config: dict) -> str | None:
    for path, names in _get_settings().items():
        for section in _find_sections(new_config, path):
            for name in section:
                if name in names:
                    continue

                closest = difflib.get_close_matches(name, names, n=1)
                place = f" in \"{path}\"" if path else ""
                hint = f" (did you mean \"{closest[0]}\"?)" if closest else ""
                return f"\"{name}\" isn't a setting{place}{hint}"

    return None

# Checks the numeric values that reach a comparison or a socket timeout at runtime, so a typo is rejected here rather than taking down a task on the next poll
def _validate_numeric(new_config: dict) -> str | None:
    minecraft = new_config.get("minecraft") or {}

    # Every value is optional, as each consumer carries its own default
    checks = [("offline_threshold", minecraft.get("offline_threshold"))]

    media = new_config.get("media") or {}

    for key in ("cache_limit_mb", "min_free_disk_mb", "large_file_mb"):
        checks.append((f"media.{key}", media.get(key)))

    logs = new_config.get("logs") or {}
    checks.append(("logs.activity_minutes", logs.get("activity_minutes")))

    quarantine = new_config.get("quarantine") or {}
    checks.append(("quarantine.timeout_days", quarantine.get("timeout_days")))

    antiscam = new_config.get("antiscam") or {}

    for key in ("burst_channels", "burst_ms", "duplicate_channels", "duplicate_seconds", "forward_channels", "forward_seconds", "clean_up_minutes", "image_distance", "text_score"):
        checks.append((f"antiscam.{key}", antiscam.get(key)))

    ai = antiscam.get("ai") or {}

    for key in ("scam_confidence", "unsure_confidence", "joke_confidence", "thinking_confidence", "max_size_mb"):
        checks.append((f"antiscam.ai.{key}", ai.get(key)))

    wrapped = new_config.get("wrapped") or {}

    for key in ("first_year", "cache_minutes"):
        checks.append((f"wrapped.{key}", wrapped.get(key)))

    for name, server in (minecraft.get("servers") or {}).items():
        for key in ("health_timeout", "game_port", "rcon_port"):
            checks.append((f"{name}.{key}", (server or {}).get(key)))

    for key, value in checks:
        if value is None:
            continue

        # bool is a subclass of int, so it has to be excluded explicitly
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            return f"\"{key}\" must be a whole number of at least 1, but was {value!r}"

    # Everyone would be quarantined for their first message if these were 1
    for key in ("burst_channels", "duplicate_channels", "forward_channels"):
        if antiscam.get(key) == 1:
            return f"\"antiscam.{key}\" must be at least 2, but was 1"

    return None

# Checks every ID, as one in quotes never matches anything & looks fine until something needs it
def _validate_ids(new_config: dict) -> str | None:
    checks = [("admins", user_id) for user_id in new_config.get("admins") or []]
    checks += [("antiscam.automod_rules", rule_id) for rule_id in (new_config.get("antiscam") or {}).get("automod_rules") or []]

    for server in new_config.get("servers") or []:
        if not isinstance(server, dict):
            return f"everything in \"servers\" must be an object, but one was {server!r}"

        roles = server.get("roles") or {}
        channels = server.get("channels") or {}

        if not isinstance(roles, dict) or not isinstance(channels, dict):
            return "\"roles\" & \"channels\" must be objects"

        # Nobody could be verified or use commands without it
        if not roles.get("verified"):
            return f"\"roles.verified\" is missing from the server with ID {server.get("guild_id")}"

        log_channels = channels.get("logs") or {}

        # This used to be a single channel
        if not isinstance(log_channels, dict):
            return f"\"channels.logs\" must have a channel for each type of log, but was {log_channels!r}"

        checks.append(("guild_id", server.get("guild_id") or 0))

        for name, role_id in roles.items():
            checks.append((f"roles.{name}", role_id))

        for name, channel_id in channels.items():
            if name == "logs":
                continue

            checks.append((f"channels.{name}", channel_id))

            # Nothing in a log channel is logged or checked for scams
            if channel_id and channel_id in log_channels.values():
                return f"\"channels.{name}\" can't be the same as a log channel"

        for name, channel_id in log_channels.items():
            checks.append((f"channels.logs.{name}", channel_id))

        # Each type needs its own, or they'd all be mixed together
        channel_ids = [channel_id for channel_id in log_channels.values() if channel_id]

        if len(set(channel_ids)) != len(channel_ids):
            return "two types of log in \"channels.logs\" have the same channel"

    for key, value in checks:
        # Anything besides the server can be left empty
        if value is None:
            continue

        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            return f"\"{key}\" must be an ID without quotes, but was {value!r}"

    return None

# Checks everything that would otherwise only fail once something tried to use it, returning what's wrong or None if it's fine
def _validate(new_config: dict) -> str | None:
    if not isinstance(new_config, dict):
        return "config.json has to be an object"

    error = _validate_names(new_config)

    if error:
        return error

    # Find every section, including the ones inside others
    customisation = new_config.get("customisation") or {}
    sections = {key: new_config.get(key) for key in ("auth", "modules", "minecraft", "logs", "media", "quarantine", "antiscam", "wrapped", "customisation")}

    if isinstance(new_config.get("wrapped"), dict):
        sections["wrapped.include"] = new_config.get("wrapped").get("include")

    if isinstance(customisation, dict):
        sections.update({key: customisation.get(key) for key in ("emojis", "colours")})
    if isinstance(new_config.get("auth"), dict):
        sections.update({f"auth.{key}": new_config.get("auth").get(key) for key in ("database", "backblaze")})
    if isinstance(new_config.get("antiscam"), dict):
        sections["antiscam.ai"] = new_config.get("antiscam").get("ai")
    if isinstance(new_config.get("minecraft"), dict):
        servers = new_config.get("minecraft").get("servers")
        sections["minecraft.servers"] = servers

        if isinstance(servers, dict):
            sections.update({f"minecraft.servers.{name}": server for name, server in servers.items()})

    # Missing sections are fine, but anything else has to be an object
    for key, value in sections.items():
        if value is not None and not isinstance(value, dict):
            return f"\"{key}\" must be an object, but was {value!r}"

    antiscam = new_config.get("antiscam") or {}
    ai = antiscam.get("ai") or {}

    # Missing lists are fine too
    lists = {
        "servers": new_config.get("servers"),
        "admins": new_config.get("admins"),
        "antiscam.automod_rules": antiscam.get("automod_rules")
    }

    for key, value in lists.items():
        if value is not None and not isinstance(value, list):
            return f"\"{key}\" must be a list, but was {value!r}"

    error = _validate_ids(new_config)

    if error:
        return error

    error = _validate_numeric(new_config)

    if error:
        return error

    # These are percentages
    for key in ("scam_confidence", "unsure_confidence", "joke_confidence", "thinking_confidence"):
        if (ai.get(key) or 0) > 100:
            return f"\"antiscam.ai.{key}\" can't be more than 100, but was {ai.get(key)!r}"

    # This is out of 64, and anything higher would match normal images
    if (antiscam.get("image_distance") or 8) > 12:
        return f"\"antiscam.image_distance\" can't be more than 12, but was {antiscam.get("image_distance")!r}"

    # Dates only go up to the year 9999, and it needs to know when the next one starts
    if ((new_config.get("wrapped") or {}).get("first_year") or 2027) > 9998:
        return f"\"wrapped.first_year\" can't be more than 9998, but was {new_config.get("wrapped").get("first_year")!r}"

    # These all have to be text
    texts = {f"auth.database.{key}": value for key, value in ((new_config.get("auth") or {}).get("database") or {}).items()}
    texts["antiscam.models_url"] = antiscam.get("models_url")

    for key, value in texts.items():
        if value is not None and not isinstance(value, str):
            return f"\"{key}\" must be text, but was {value!r}"

    # Nothing would ever be sent to the thinking model
    if (ai.get("unsure_confidence") or 35) > (ai.get("scam_confidence") or 85):
        return "\"antiscam.ai.unsure_confidence\" can't be higher than \"scam_confidence\""

    gemini_key = (new_config.get("auth") or {}).get("gemini")

    # This is the name of an environment variable
    if gemini_key is not None and not isinstance(gemini_key, str):
        return f"\"auth.gemini\" must be text, but was {gemini_key!r}"

    # These are only needed if Gemini is turned on
    for key in ("url", "decision_model", "thinking_model"):
        if ai.get("enabled") and (not ai.get(key) or not isinstance(ai.get(key), str)):
            return f"\"antiscam.ai.{key}\" must be text, but was {ai.get(key)!r}"

    # Every embed uses one of these
    for name in ("success", "warning", "error", "info"):
        emoji = (customisation.get("emojis") or {}).get(name)

        if not emoji or not isinstance(emoji, str):
            return f"emoji \"{name}\" must be text, but was {emoji!r}"

        colour = (customisation.get("colours") or {}).get(name)

        # Colours are optional, as there's a default
        if colour and not (isinstance(colour, str) and re.fullmatch(r"[0-9a-fA-F]{6}", colour)):
            return f"colour \"{name}\" must be 6 HEX characters in quotes, but was {colour!r}"

    # The ones for each status are optional
    for name in ("online", "idle", "dnd", "offline"):
        emoji = (customisation.get("emojis") or {}).get(name)

        if emoji is not None and not isinstance(emoji, str):
            return f"emoji \"{name}\" must be text, but was {emoji!r}"

    # Find everything that can be turned on or off
    switches = {"antiscam.ai.enabled": ai.get("enabled", False)}

    for name, value in (new_config.get("modules") or {}).items():
        switches[f"modules.{name}"] = value

    for name, value in ((new_config.get("wrapped") or {}).get("include") or {}).items():
        switches[f"wrapped.include.{name}"] = value

    # Text such as "false" would otherwise count as being turned on
    for key, value in switches.items():
        if not isinstance(value, bool):
            return f"\"{key}\" must be true or false, but was {value!r}"

    timezone = (new_config.get("wrapped") or {}).get("timezone")

    try:
        ZoneInfo(timezone or "Europe/London")
    except Exception:
        return f"\"wrapped.timezone\" must be a time zone such as \"Europe/London\", but was {timezone!r}"

    return None

# Add a function to reload config
def reload_config():
    try:
        # Load the new config into a temporary variable first
        new_config = load_config()

        # Check if the new config is empty (e.g., if the file was totally blank)
        if not new_config:
            Logger.warning("Config reload aborted: config.json is empty.")
            return False

        # Reject bad values, keeping the previous config rather than letting a typo reach whatever uses it
        error = _validate(new_config)

        if error:
            Logger.warning(f"Config reload aborted: {error}.")
            return False

        # Update config after passing check. Anything removed goes last, as other threads could be reading it & it should never be empty
        config.update(new_config)

        for key in set(config) - set(new_config):
            del config[key]

        return True

    except (OSError, ValueError) as e:
        # Catch files that are missing or can't be read & broken JSON formatting, keeping the old config safe
        Logger.error("Failed to reload config.json. The previous config has been kept until reboot. Check log.", str(e))
        return False

# Fetch server configs
def get_guild_config(guild_id: int) -> dict:
    return next((s for s in config.get("servers") or [] if s.get("guild_id") == guild_id), {}) or {}

# Fetch emoji ID by name
def get_emoji(name: str) -> str:
    customisation = config.get("customisation") or {}
    emojis = customisation.get("emojis") or {}
    return emojis.get(name)

# Fetch HEX colours and convert to integers for discord.py
def get_colour(name: str) -> int:
    customisation = config.get("customisation") or {}
    colours = customisation.get("colours") or {}
    value = colours.get(name)
    return int(value if value else "2fbffd", 16)

# Reject bad values on start-up too, as there is no previous config to keep
error = _validate(config)

if error:
    Logger.error(f"Invalid value in config.json: {error}.")
    raise SystemExit(1)
