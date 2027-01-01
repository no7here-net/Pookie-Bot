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

# Handles the image scanner
# - Builds it from scanner/ when the code changes
# - Downloads the models it needs for reading text
# - Starts it & sends images to it

# It's a separate program so opening an image that anyone could have sent doesn't happen next to the bot's tokens

import aiohttp
import asyncio
import hashlib
import json
import os
import re
import shutil
import signal
import time

from utilities.config import config
from utilities.helpers import format_duration
from utilities.output import Logger

# Prevents two images being sent at the same time, as the scanner can only do one at once
_scanner_lock = asyncio.Lock()

# The scanner that's currently running
_process = None

# Last few errors from the scanner & the task reading them
_errors = []
_error_task = None

# Whether images can be scanned
_enabled = False

# Whether it couldn't be started, as it also isn't enabled before that has been tried
_has_failed = False

# Paths to the models for reading text, empty if they couldn't be downloaded
_models = []

# Check if images can be scanned, or will be once it's built
def is_enabled() -> bool:
    return _enabled

# Check if the scanner tried to start but couldn't
def has_failed() -> bool:
    return _has_failed

# Check if the scanner can read text too
def can_read() -> bool:
    return _enabled and bool(_models)

# Check if an image is small enough to scan. Has to match the limit in scanner/src/main.rs
def can_scan(size: int) -> bool:
    return size <= 50 * 1024 * 1024

# Builds & starts the scanner
async def start() -> bool:
    global _enabled, _has_failed, _models

    # Set before building as it can take a few minutes, so images are kept until it's ready
    _enabled = True

    try:
        result = await _build()

        if result.get("success"):
            _models = await _download_models()

            async with _scanner_lock:
                result = await _launch()
    except Exception as e:
        result = {
            "success": False,
            "error": str(e) or type(e).__name__
        }

    if not result.get("success"):
        _enabled = False
        _has_failed = True
        Logger.warning("The image scanner failed to start. Images won't be scanned. Check log.", result.get("error"))

    return _enabled

# Stops the scanner when the bot shuts down
async def stop():
    global _enabled

    _enabled = False
    await _kill()

# Finds out what an image looks like. Both hashes are empty if it can't be opened
async def scan(path: str) -> dict:
    # "l" means look
    result = await _send_image(b"l", path, 15)

    if not result.get("success"):
        return result

    reply = result.get("reply")

    # The scanner is working, there's just something wrong with the image
    if reply.get("error"):
        return {
            "success": True,
            "phash": None,
            "dhash": None,
            "error": str(reply.get("error"))[:200]
        }

    phash = str(reply.get("phash"))
    dhash = str(reply.get("dhash"))

    # Both should always be 16 HEX characters
    if not re.fullmatch(r"[0-9a-f]{16}", phash) or not re.fullmatch(r"[0-9a-f]{16}", dhash):
        return {
            "success": False,
            "error": "The scanner's reply didn't make sense."
        }

    return {
        "success": True,
        "phash": int(phash, 16),
        "dhash": int(dhash, 16)
    }

# Reads the text in an image. Text is empty if there isn't any or it can't be opened
async def read_text(path: str) -> dict:
    # "t" means text, this usually takes about a second but can be a lot slower on a busy server
    result = await _send_image(b"t", path, 60)

    if not result.get("success"):
        return result

    return {
        "success": True,
        "text": str(result.get("reply").get("text") or "")
    }

# Turns an image into a JPEG that's no larger than a certain number of bytes, using the first frame if it's animated
async def shrink(path: str, max_size: int) -> dict:
    # "s" means shrink, which also needs to know how small it has to be
    result = await _send_image(b"s", path, 30, max_size.to_bytes(4, "big"))

    if not result.get("success"):
        return result

    reply = result.get("reply")

    if not reply.get("jpeg"):
        return {
            "success": False,
            "error": str(reply.get("error"))
        }

    return {
        "success": True,
        "image": bytes.fromhex(reply.get("jpeg"))
    }

# ================
# INTERNAL HELPERS
# ================

# Fetch the path to the scanner once it's built
def _get_scanner_path() -> str:
    return os.path.abspath("scanner/target/release/scanner")

# Fetch the path to Rust's build tool, or None if it isn't installed
def _get_cargo_path() -> str | None:
    # Services don't check the folder that Rust is usually installed in, so check it too
    return shutil.which("cargo") or shutil.which(os.path.expanduser("~/.cargo/bin/cargo"))

# Builds the scanner, which is almost instant if nothing has changed
async def _build() -> dict:
    built = os.access(_get_scanner_path(), os.X_OK)
    cargo = _get_cargo_path()

    if not cargo:
        # It might have been built on another machine
        if built:
            return { "success": True }

        return {
            "success": False,
            "error": "Rust isn't installed, so the scanner can't be built."
        }

    if not built:
        Logger.info("Building the image scanner for the first time. This can take a few minutes.")

    start_time = time.monotonic()

    # Only pass on what it needs, so the packages it's built with can't see the bot's tokens
    env = {key: os.environ.get(key) for key in ("PATH", "HOME", "CARGO_HOME", "RUSTUP_HOME") if os.environ.get(key)}

    process = None

    try:
        # Run with nice so it doesn't slow down everything else on the server
        process = await asyncio.create_subprocess_exec(
            "nice", cargo, "build", "--locked", "--release",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            cwd="scanner",
            env=env,
            start_new_session=True
        )

        # Timeout if it takes longer than 30 minutes
        _, output = await asyncio.wait_for(process.communicate(), timeout=1800)
        success = process.returncode == 0
        output = output.decode(errors="replace")
    except Exception as e:
        success = False
        output = str(e) or type(e).__name__
    finally:
        # Still running if it timed out or the bot is shutting down
        if process and process.returncode is None:
            # Cargo starts other programs, so stop all of them
            os.killpg(process.pid, signal.SIGKILL)
            await process.wait()

    if not success:
        if not built:
            return {
                "success": False,
                "error": output
            }

        Logger.warning("Failed to build the image scanner. The last working version will be used instead. Check log.", output)

    # Only worth logging if it actually had to build something
    elif time.monotonic() - start_time > 5:
        Logger.success(f"Built the image scanner in {format_duration(time.monotonic() - start_time)}.")

    return { "success": True }

# Downloads the models for reading text, returning the path to each one
async def _download_models() -> list:
    models_url = (config.get("antiscam") or {}).get("models_url")
    folder = f"{os.getcwd()}/scanner/target/models"
    paths = []

    # SHA-256 hash of each model, so nothing else can be used instead. The scanner needs them in this order
    models = {
        "text-detection.onnx": "a917b23dbd9524b465df7e922641b3ff2981623df4ded5a0234004ef2fee7cfe",
        "text-recognition.onnx": "86c145c2edb96c8caed5b1ebb8f44d706408922211451c309c625157dd6061c5"
    }

    try:
        os.makedirs(folder, exist_ok=True)

        for name, expected_hash in models.items():
            path = f"{folder}/{name}"

            # Skip it if it's already downloaded
            if not await asyncio.to_thread(_sync_check_hash, path, expected_hash):
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=600)) as session:
                    async with session.get(f"{models_url}/{name}") as response:
                        if response.status != 200:
                            Logger.warning(f"Failed to download \"{name}\" as response was not \"OK\" (Status: {response.status}). Text in images won't be read.")
                            return []

                        await asyncio.to_thread(_sync_write_file, path, await response.read())

                # Check it again, as this could be anything
                if not await asyncio.to_thread(_sync_check_hash, path, expected_hash):
                    Logger.warning(f"Downloaded \"{name}\" but it wasn't the right file. Text in images won't be read.")
                    os.remove(path)
                    return []

            paths.append(path)
    except Exception as e:
        Logger.warning("Failed to download the models for the image scanner. Text in images won't be read. Check log.", str(e) or type(e).__name__)
        return []

    return paths

# Starts the scanner & waits for it to be ready
async def _launch() -> dict:
    global _process, _error_task

    # Environment is almost empty, as the bot's tokens are in there. Threads are limited as each one reading text needs its own memory
    _process = await asyncio.create_subprocess_exec(
        "nice", _get_scanner_path(), *_models,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd="/",
        env={"RTEN_NUM_THREADS": "2", "RAYON_NUM_THREADS": "4"},
        limit=128 * 1024 * 1024
    )
    _error_task = asyncio.create_task(_read_errors(_process))

    # It says when it's ready, after blocking its own access to everything
    result = await _read_reply(15)

    if result.get("success") and not result.get("reply").get("ready"):
        await _kill()

        return {
            "success": False,
            "error": "The scanner didn't say it was ready."
        }

    return result

# Sends an image to the scanner & returns its reply
async def _send_image(action: bytes, path: str, timeout_seconds: int, options: bytes = b"") -> dict:
    try:
        image = options + await asyncio.to_thread(_sync_read_file, path)
    except Exception as e:
        return {
            "success": False,
            "error": f"Failed to read the image ({str(e) or type(e).__name__})."
        }

    async with _scanner_lock:
        try:
            # Start it again if it has stopped since the last image
            if not _process or _process.returncode is not None:
                result = await _launch()

                if not result.get("success"):
                    return result

            # The scanner expects what to do, the size of the image & then the image itself
            _process.stdin.write(action + len(image).to_bytes(4, "big") + image)

            return await _read_reply(timeout_seconds)
        except asyncio.CancelledError:
            # It would still be busy with this image, so the next reply would be the wrong one
            await _kill()
            raise

# Reads a reply from the scanner, stopping it if anything goes wrong so the next image gets a new one
async def _read_reply(timeout_seconds: int) -> dict:
    try:
        # Each reply is one line of JSON
        line = await asyncio.wait_for(_process.stdout.readline(), timeout=timeout_seconds)
        reply = json.loads(line) if line else None
    except TimeoutError:
        await _kill()

        return {
            "success": False,
            "error": "The scanner took too long to reply."
        }
    except Exception:
        reply = None

    if isinstance(reply, dict):
        return {
            "success": True,
            "reply": reply
        }

    # Give it a second to finish saying what went wrong
    if _error_task:
        await asyncio.wait([_error_task], timeout=1)

    error = f"The scanner stopped or its reply didn't make sense. {"".join(_errors)}".strip()
    await _kill()

    return {
        "success": False,
        "error": error
    }

# Keeps the last few errors from the scanner. Has to run even if they aren't used, as the scanner freezes once there are too many unread
async def _read_errors(process):
    while True:
        error = await process.stderr.read(1000)

        # Nothing is returned once the scanner has stopped
        if not error:
            break

        _errors.append(error.decode(errors="replace"))
        del _errors[:-5]

# Stops the scanner if it's running
async def _kill():
    global _process, _error_task

    process = _process
    error_task = _error_task
    _process = None
    _error_task = None

    if process:
        try:
            process.kill()
        except ProcessLookupError:
            # Already stopped by itself
            pass

        # Prevent Linux kernel keeping zombie process open
        await process.wait()

    if error_task:
        error_task.cancel()
        await asyncio.gather(error_task, return_exceptions=True)

    _errors.clear()

# These are run in a thread to avoid freezing the bot

# Reads a file
def _sync_read_file(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()

# Writes a file, replacing it if it's already there
def _sync_write_file(path: str, file: bytes):
    with open(path, "wb") as f:
        f.write(file)

# Check if a file is there & is the right one
def _sync_check_hash(path: str, expected_hash: str) -> bool:
    return os.path.exists(path) and hashlib.sha256(_sync_read_file(path)).hexdigest() == expected_hash
