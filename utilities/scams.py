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

# Handles recognising scams that have been seen before
# - Adding the ones in known_scams.json to the database
# - Comparing images to them
# - Learning new ones & forgetting any that were a mistake

import asyncio
import json
import os

from utilities.config import config
from utilities.database import fetch_rows, run_query
from utilities.logs import utc_now
from utilities.output import Logger

# Every known scam image, along with what it looks like
_images = []

# Adds any scams from known_scams.json that aren't in the database yet, so the file isn't needed after the first time
async def import_scams():
    try:
        for file_hash, phash, dhash, name in await asyncio.to_thread(_read_known_scams):
            await run_query("INSERT IGNORE INTO scam_images (file_hash, guild_id, user_id, phash, dhash, name, added_at) VALUES (%s, 0, 0, %s, %s, %s, %s)", (file_hash, phash, dhash, name, utc_now(),))
    except Exception as e:
        Logger.warning("Failed to add the scams from known_scams.json to the database. Check log.", str(e) or type(e).__name__)

    await load_scams()

# Loads every known scam from the database, keeping what was already loaded if that isn't possible
async def load_scams():
    try:
        _images[:] = await fetch_rows("SELECT DISTINCT file_hash, phash, dhash, name FROM scam_images")
    except Exception as e:
        Logger.warning("Failed to load known scams from the database. Check log.", str(e))

# Checks if an image is a known scam by its file or what it looks like, returning which one or None if it isn't
def find_scam_image(file_hash: str, phash: int = None, dhash: int = None) -> str | None:
    limit = (config.get("antiscam") or {}).get("image_distance") or 13

    for known_file_hash, known_phash, known_dhash, name in _images:
        if file_hash == known_file_hash:
            return name

        # Counts how many of the 64 bits are different. Both have to be close, as one by itself could be a coincidence
        if phash is not None and dhash is not None and (phash ^ known_phash).bit_count() <= limit and (dhash ^ known_dhash).bit_count() <= limit:
            return name

    return None

# Remembers the images in a message as scams once they've been scanned, returning how many were new
async def learn_images(guild_id: int, user_id: int, message_id: int) -> int:
    # They're usually already done by now
    for _ in range(20):
        if not await fetch_rows("SELECT 1 FROM media_history WHERE reference_id = %s AND scan_status = 'pending' AND status IN ('pending', 'done') LIMIT 1", (message_id,)):
            break
        await asyncio.sleep(0.25)

    rows = await fetch_rows("""
        SELECT DISTINCT s.file_hash, s.phash, s.dhash
        FROM media_history h
        JOIN image_scans s ON s.file_hash = h.file_hash
        WHERE h.reference_id = %s AND h.scan_status = 'done' AND s.phash IS NOT NULL
    """, (message_id,))
    count = 0

    for file_hash, phash, dhash in rows:
        # Plain images all look the same as each other, so learning one would match every other one
        if dhash.bit_count() < 8 or find_scam_image(file_hash, phash, dhash):
            continue

        count += await run_query("INSERT IGNORE INTO scam_images (file_hash, guild_id, user_id, phash, dhash, name, added_at) VALUES (%s, %s, %s, %s, %s, 'learnt from another compromised account', %s)", (file_hash, guild_id, user_id, phash, dhash, utc_now(),))

    if count:
        await load_scams()

    return count

# Forgets every image learnt from someone, returning how many there were
async def forget_images(guild_id: int, user_id: int) -> int:
    count = await run_query("DELETE FROM scam_images WHERE guild_id = %s AND user_id = %s", (guild_id, user_id,))

    if count:
        await load_scams()

    return count

# ================
# INTERNAL HELPERS
# ================

def _read_known_scams() -> list:
    if not os.path.exists("known_scams.json"):
        return []

    with open("known_scams.json") as f:
        images = json.load(f).get("images") or []

    return [(image["file_hash"], int(image["phash"], 16), int(image["dhash"], 16), image["name"]) for image in images]
