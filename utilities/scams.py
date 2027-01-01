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
# - Scoring text by the phrases in it
# - Learning new ones & forgetting any that were a mistake

import asyncio
import datetime
import json
import os
import re
import unicodedata

from rapidfuzz import fuzz

from utilities import gemini, media
from utilities.config import config
from utilities.database import fetch_rows, run_query
from utilities.logs import utc_now
from utilities.output import Logger

# Every known scam image, along with what it looks like
_images = []

# Images that were a mistake, so nothing else counts them as a scam either
_forgotten = []

# Phrases that scams use, along with how many points each one is worth
_phrases = []

# Adds any scams from known_scams.json that aren't in the database yet, so the file isn't needed after the first time
async def import_scams():
    try:
        images, phrases = await asyncio.to_thread(_read_known_scams)

        for file_hash, phash, dhash, name in images:
            await run_query("INSERT IGNORE INTO scam_images (file_hash, guild_id, user_id, phash, dhash, name, added_at) VALUES (%s, 0, 0, %s, %s, %s, %s)", (file_hash, phash, dhash, name, utc_now(),))

        # Unlike images, what a phrase is worth might be changed later
        for phrase, points in phrases:
            await run_query("INSERT INTO scam_phrases (phrase, points, added_at) VALUES (%s, %s, %s) ON DUPLICATE KEY UPDATE points = VALUES(points)", (phrase, points, utc_now(),))
    except Exception as e:
        Logger.warning("Failed to add the scams from known_scams.json to the database. Check log.", str(e) or type(e).__name__)

    await load_scams()

# Loads every known scam from the database, keeping what was already loaded if that isn't possible
async def load_scams():
    try:
        _images[:] = await fetch_rows("SELECT DISTINCT file_hash, phash, dhash, name FROM scam_images WHERE is_forgotten = FALSE")
        _forgotten[:] = await fetch_rows("SELECT DISTINCT file_hash, phash, dhash FROM scam_images WHERE is_forgotten = TRUE")
        _phrases[:] = await fetch_rows("SELECT phrase, points FROM scam_phrases ORDER BY points DESC, phrase")
    except Exception as e:
        Logger.warning("Failed to load known scams from the database. Check log.", str(e))

# Checks if an image is a known scam by its file or what it looks like, returning which one or None if it isn't
def find_scam_image(file_hash: str, phash: int = None, dhash: int = None) -> str | None:
    closest = None
    closest_name = None

    for known_file_hash, known_phash, known_dhash, name in _images:
        if not _is_match(file_hash, phash, dhash, known_file_hash, known_phash, known_dhash):
            continue

        distance = _get_distance(file_hash, phash, dhash, known_file_hash, known_phash, known_dhash)

        if closest is None or distance < closest:
            closest = distance
            closest_name = name

    # A normal image can look a bit like a scam, so go by whichever it's closest to
    forgotten = _find_forgotten(file_hash, phash, dhash)

    if closest is not None and forgotten is not None and forgotten < closest:
        return None

    return closest_name

# Check if an image was forgotten, unless it's closer to a known scam
def is_forgotten(file_hash: str, phash: int = None, dhash: int = None) -> bool:
    return not find_scam_image(file_hash, phash, dhash) and _find_forgotten(file_hash, phash, dhash) is not None

# Works out how close an image is to a known scam as a percentage, which is 100 for the exact same file & 70 if it only just counts
def get_image_confidence(file_hash: str, phash: int = None, dhash: int = None) -> int:
    limit = (config.get("antiscam") or {}).get("image_distance") or 8
    confidence = 0

    for known_file_hash, known_phash, known_dhash, _ in _images:
        if file_hash == known_file_hash:
            return 100

        if _is_match(file_hash, phash, dhash, known_file_hash, known_phash, known_dhash):
            distance = _get_distance(file_hash, phash, dhash, known_file_hash, known_phash, known_dhash)
            confidence = max(confidence, round(99 - 29 * distance / limit))

    return confidence

# Fetch how many points text needs to count as a scam
def get_text_limit() -> int:
    return (config.get("antiscam") or {}).get("text_score") or 8

# Adds up the points for every scam phrase in some text, returning the total & which ones they were
def score_text(text: str) -> tuple:
    text = _simplify(text)
    found = []

    for phrase, points in _phrases:
        simple_phrase = _simplify(phrase)

        # Allows for a few letters being misread. Anything shorter than the phrase would match part of it instead
        if simple_phrase and len(simple_phrase) <= len(text) and fuzz.partial_ratio(simple_phrase, text) >= 88:
            found.append((phrase, points))

    return sum(points for _, points in found), [phrase for phrase, _ in found]

# Remembers the images in a message as scams once they've been scanned, returning how many were new. Both IDs are 0 if they didn't come from a compromised account
async def learn_images(guild_id: int, user_id: int, message_id: int, name: str = "learnt from another compromised account", by_admin: bool = False) -> int:
    # They're usually already done by now, but the text in someone else's image might have to be read first
    for _ in range(60):
        if not await fetch_rows("SELECT 1 FROM media_history WHERE reference_id = %s AND scan_status IN ('pending', 'reading', 'checking') AND status IN ('pending', 'done') LIMIT 1", (message_id,)):
            break
        await asyncio.sleep(0.25)

    rows = await fetch_rows("""
        SELECT DISTINCT s.file_hash, s.phash, s.dhash, s.text
        FROM media_history h
        JOIN image_scans s ON s.file_hash = h.file_hash
        WHERE h.reference_id = %s AND h.scan_status IN ('reading', 'checking', 'held', 'done') AND s.phash IS NOT NULL
    """, (message_id,))
    new = []

    for file_hash, phash, dhash, text in rows:
        # Plain images all look the same as each other, so learning one would match every other one
        if _is_plain(dhash) or find_scam_image(file_hash, phash, dhash):
            continue

        # It was a mistake last time, so only a bot admin can bring it back
        if not by_admin and is_forgotten(file_hash, phash, dhash):
            continue

        new.append((file_hash, phash, dhash, text))

    # Normal images can be sent along with a scam, such as the picture from a link. Bot admins have already looked at theirs
    if not by_admin:
        results = await asyncio.gather(*[_is_scam(file_hash, text) for file_hash, _, _, text in new])

        for image, is_scam in zip(new, results, strict=True):
            # Nobody knows until Gemini is back
            if is_scam is None:
                await run_query("INSERT IGNORE INTO waiting_scams (file_hash, guild_id, user_id, name, added_at) VALUES (%s, %s, %s, %s, %s)", (image[0], guild_id, user_id, name, utc_now(),))

        new = [image for image, is_scam in zip(new, results, strict=True) if is_scam]

    return await _save_scams(guild_id, user_id, new, name, by_admin)

# Learns any images that were waiting for Gemini, returning how many were scams
async def learn_waiting() -> int:
    rows = await fetch_rows("SELECT w.file_hash, w.guild_id, w.user_id, w.name, s.phash, s.dhash, s.text FROM waiting_scams w JOIN image_scans s ON s.file_hash = w.file_hash ORDER BY w.added_at")
    learnt = 0

    for file_hash, guild_id, user_id, name, phash, dhash, text in rows:
        is_known = find_scam_image(file_hash, phash, dhash) or is_forgotten(file_hash, phash, dhash)
        is_scam = False if is_known else await _is_scam(file_hash, text)

        if is_scam is None:
            # The rest would fail too
            if gemini.is_down():
                break

            # Only this one couldn't be downloaded, so it stays where it is
            continue

        # They could have been released by mistake whilst it was being checked
        is_removed = await run_query("DELETE FROM waiting_scams WHERE file_hash = %s AND guild_id = %s AND user_id = %s", (file_hash, guild_id, user_id,))

        if is_scam and is_removed:
            learnt += await _save_scams(guild_id, user_id, [(file_hash, phash, dhash, text)], name)

    return learnt

# Forgets every image learnt from someone since they were quarantined, returning how many there were
async def forget_images(guild_id: int, user_id: int, quarantined_at: datetime.datetime) -> int:
    await run_query("DELETE FROM waiting_scams WHERE guild_id = %s AND user_id = %s", (guild_id, user_id,))
    count = await run_query("UPDATE scam_images SET is_forgotten = TRUE WHERE guild_id = %s AND user_id = %s AND added_at >= %s", (guild_id, user_id, quarantined_at,))

    if count:
        await load_scams()

    return count

# Forgets every image in a message, returning how many there were. Can also leave out any that are known scams
async def forget_message(message_id: int, keep_known: bool = False) -> int:
    rows = await fetch_rows("SELECT DISTINCT h.file_hash, s.phash, s.dhash FROM media_history h LEFT JOIN image_scans s ON s.file_hash = h.file_hash WHERE h.reference_id = %s AND h.file_hash IS NOT NULL", (message_id,))
    count = 0

    for file_hash, phash, dhash in rows:
        is_known = bool(find_scam_image(file_hash, phash, dhash))

        # Skip anything that isn't an image
        if (phash is None and not is_known) or (is_known and keep_known):
            continue

        # Another scam could be learnt whilst this is waiting for the database
        for known_file_hash, known_phash, known_dhash, _ in list(_images):
            if not _is_match(file_hash, phash, dhash, known_file_hash, known_phash, known_dhash):
                continue

            # Only forget the known scam if it's the same picture. Anything further away could be a real one that this happens to look like
            if _get_distance(file_hash, phash, dhash, known_file_hash, known_phash, known_dhash) <= 4:
                # Keep the entry, or anything from known_scams.json would come back the next time the bot starts
                await run_query("UPDATE scam_images SET is_forgotten = TRUE WHERE file_hash = %s", (known_file_hash,))

        # It might not have been learnt to begin with, but its text or Gemini could still count it as a scam
        if phash is not None:
            await run_query("""
                INSERT INTO scam_images (file_hash, guild_id, user_id, phash, dhash, name, added_at, is_forgotten)
                VALUES (%s, 0, 0, %s, %s, 'forgotten', %s, TRUE)
                ON DUPLICATE KEY UPDATE is_forgotten = TRUE
            """, (file_hash, phash, dhash, utc_now(),))

        count += 1

    if count:
        await load_scams()

    return count

# Fetch what every known scam image is & where it came from, newest first
async def fetch_scams() -> tuple:
    return await fetch_rows("SELECT name, user_id, COUNT(*), MAX(added_at) FROM scam_images WHERE is_forgotten = FALSE GROUP BY name, user_id ORDER BY MAX(added_at) DESC")

# Fetch how many phrases count towards text being a scam
def count_phrases() -> int:
    return len(_phrases)

# ================
# INTERNAL HELPERS
# ================

# Saves images as scams, returning how many were new
async def _save_scams(guild_id: int, user_id: int, images: list, name: str, by_admin: bool = False) -> int:
    count = 0

    for file_hash, phash, dhash, _ in images:
        # It could be another copy of the one before it
        if find_scam_image(file_hash, phash, dhash):
            continue

        # Bring back any other copies that were forgotten, or some would still be closer to those than this one
        if by_admin:
            await _remember_copies(file_hash, phash, dhash, name)

        await run_query("""
            INSERT INTO scam_images (file_hash, guild_id, user_id, phash, dhash, name, added_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE name = VALUES(name), added_at = VALUES(added_at), is_forgotten = FALSE
        """, (file_hash, guild_id, user_id, phash, dhash, name, utc_now(),))
        _images.append((file_hash, phash, dhash, name))
        count += 1

    if count:
        await load_scams()

    return count

# Stops an image from being forgotten, along with any that are the same picture. Ones that were never learnt don't have a name yet
async def _remember_copies(file_hash: str, phash: int, dhash: int, name: str):
    # Another scam could be learnt whilst this is waiting for the database
    for forgotten_file_hash, forgotten_phash, forgotten_dhash in list(_forgotten):
        if _get_distance(file_hash, phash, dhash, forgotten_file_hash, forgotten_phash, forgotten_dhash) <= 4:
            await run_query("UPDATE scam_images SET is_forgotten = FALSE, name = IF(name = 'forgotten', %s, name) WHERE file_hash = %s", (name, forgotten_file_hash,))

# Check if an image is a scam by itself, going by its text if Gemini is turned off. Returns None if Gemini is down
async def _is_scam(file_hash: str, text: str | None) -> bool | None:
    score, _ = score_text(text or "")
    has_scam_text = score >= get_text_limit()

    try:
        # The log about whoever sent it is waiting for this
        result = await asyncio.wait_for(gemini.check_images([file_hash], has_scam_text), timeout=30)
    except TimeoutError:
        result = { "is_down": True }

    # It might have had to be downloaded again
    await media.release_file(file_hash)

    if result and result.get("is_down"):
        return None

    return result.get("is_scam") if result and result.get("success") else has_scam_text

# Fetch how close an image is to the nearest one that was forgotten, or None if it doesn't match any
def _find_forgotten(file_hash: str, phash: int | None, dhash: int | None) -> int | None:
    closest = None

    for forgotten_file_hash, forgotten_phash, forgotten_dhash in _forgotten:
        # Plain images all look the same as each other, so those have to be the exact same file
        if _is_plain(forgotten_dhash) and file_hash != forgotten_file_hash:
            continue

        if not _is_match(file_hash, phash, dhash, forgotten_file_hash, forgotten_phash, forgotten_dhash):
            continue

        distance = _get_distance(file_hash, phash, dhash, forgotten_file_hash, forgotten_phash, forgotten_dhash)

        if closest is None or distance < closest:
            closest = distance

    return closest

# Fetch how many of the 64 bits are different between two images that match, which is 0 for the same file
def _get_distance(file_hash: str, phash: int | None, dhash: int | None, known_file_hash: str, known_phash: int, known_dhash: int) -> int:
    if file_hash == known_file_hash:
        return 0

    return max((phash ^ known_phash).bit_count(), (dhash ^ known_dhash).bit_count())

# Check if there's hardly anything in an image. The hash is nearly all 0s or all 1s depending on which way it fades
def _is_plain(dhash: int) -> bool:
    return min(dhash.bit_count(), 64 - dhash.bit_count()) < 8

# Check if an image is the same file as a known scam, or looks like it
def _is_match(file_hash: str, phash: int | None, dhash: int | None, known_file_hash: str, known_phash: int, known_dhash: int) -> bool:
    if file_hash == known_file_hash:
        return True

    if phash is None or dhash is None:
        return False

    # Counts how many of the 64 bits are different. Both have to be close, as one by itself could be a coincidence
    limit = (config.get("antiscam") or {}).get("image_distance") or 8

    return (phash ^ known_phash).bit_count() <= limit and (dhash ^ known_dhash).bit_count() <= limit

# Reads the images & phrases in known_scams.json, or nothing if there isn't one
def _read_known_scams() -> tuple:
    if not os.path.exists("known_scams.json"):
        return [], []

    with open("known_scams.json", encoding="utf-8") as f:
        known_scams = json.load(f)

    images = [(image["file_hash"], int(image["phash"], 16), int(image["dhash"], 16), image["name"]) for image in known_scams.get("images") or []]
    phrases = [(phrase, int(points)) for phrase, points in (known_scams.get("phrases") or {}).items()]

    return images, phrases

# Leaves only letters & numbers, as spaces & punctuation are the first thing to be misread
def _simplify(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKC", text).lower())
