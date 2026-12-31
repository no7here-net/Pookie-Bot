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

# Handles running the image scanner
# - Building it whenever its code has changed
# - Downloading what it needs for reading text
# - Starting it, along with again if it ever stops
# - Passing images to it & checking what comes back

# The scanner is a separate program, as opening an image that anyone could have sent shouldn't happen next to the bot's tokens. Its code is in scanner/

import aiohttp
import asyncio
import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import time

from collections import deque

from utilities.config import config
from utilities.helpers import format_duration
from utilities.output import Logger

# The largest file the scanner accepts, which has to match the one in scanner/src/main.rs
MAX_FILE_SIZE = 20 * 1024 * 1024

# Where it ends up once it's built
_PROGRAM = os.path.abspath("scanner/target/release/scanner")

# Where the models for reading text are saved
_MODELS_FOLDER = os.path.abspath("scanner/target/models")

# Models for reading text, along with the SHA-256 hash of each one so nothing else can be used in their place
_MODELS = {
    "text-detection.onnx": "a917b23dbd9524b465df7e922641b3ff2981623df4ded5a0234004ef2fee7cfe",
    "text-recognition.onnx": "86c145c2edb96c8caed5b1ebb8f44d706408922211451c309c625157dd6061c5"
}

# Scanner that's currently running
_process = None

# Last few things the scanner said went wrong
_errors = deque(maxlen=5)

# Task reading what the scanner says went wrong
_error_reader = None

# Whether images can be scanned
_is_enabled = False

# Whether the scanner has what it needs for reading text
_can_read = False

# The scanner does one image at a time
_lock = asyncio.Lock()

# Raised when the scanner stops, takes too long or replies with something that doesn't make sense
class ScannerError(Exception):
    pass

# Check if images can be scanned, or will be once it's ready
def is_enabled() -> bool:
    return _is_enabled

# Check if it can also read the text in images
def can_read() -> bool:
    return _is_enabled and _can_read

# Builds & starts the scanner, returning whether it worked. Images are kept for it in the meantime, as building it can take a few minutes
async def start() -> bool:
    global _is_enabled, _can_read

    _is_enabled = True

    try:
        await _build()
        _can_read = await _download_models()

        async with _lock:
            await _launch()
    except Exception as e:
        _is_enabled = False
        Logger.warning("The image scanner failed to start. Images won't be scanned. Check log.", str(e) or type(e).__name__)

    return _is_enabled

# Stops the scanner for good
async def stop():
    global _is_enabled

    _is_enabled = False
    await _kill()

# Scans an image, returning what it looks like or why it couldn't be opened
async def scan(path: str) -> dict:
    reply = await _request(b"l", path)

    if reply.get("error"):
        return {
            "success": False,
            "error": str(reply.get("error"))[:200]
        }

    return {
        "success": True,
        "phash": _parse_hash(reply.get("phash")),
        "dhash": _parse_hash(reply.get("dhash"))
    }

# Reads the text in an image, which is empty if there isn't any or it couldn't be opened
async def read_text(path: str) -> str:
    return str((await _request(b"t", path)).get("text") or "")

# ================
# INTERNAL HELPERS
# ================

# Sends an image to the scanner along with what to do with it, returning its reply
async def _request(action: bytes, path: str) -> dict:
    # Nothing is wrong with the scanner if this fails, so there's no reason to start a new one
    file = await asyncio.to_thread(_read, path)

    async with _lock:
        try:
            if not _process or _process.returncode is not None:
                await _launch()

            # Reading text usually takes about a second, but it could be a lot longer on a busy server
            async with asyncio.timeout(60 if action == b"t" else 15):
                _process.stdin.write(action + len(file).to_bytes(4, "big") + file)
                await _process.stdin.drain()
                return await _read_reply()
        except BaseException as e:
            # It might have said why it stopped
            error = await _read_error() if isinstance(e, OSError) and not isinstance(e, TimeoutError) else ""

            # It could be stuck or halfway through a reply, so start again with a new one next time
            await _kill()

            if isinstance(e, TimeoutError):
                raise ScannerError("The scanner took too long.") from None
            if isinstance(e, OSError):
                raise ScannerError(f"The scanner stopped unexpectedly ({str(e) or type(e).__name__}). {error}".strip()) from None
            raise

# Builds the scanner, which is nearly instant if nothing has changed
async def _build():
    cargo = _find_cargo()
    is_built = os.access(_PROGRAM, os.X_OK)

    if not cargo:
        # It could have been built somewhere else
        if is_built:
            return
        raise ScannerError("Rust isn't installed, so the scanner can't be built.")

    if not is_built:
        Logger.info("Building the image scanner for the first time. This can take a few minutes.")

    started_at = time.monotonic()

    # Building runs code from the packages it uses, so only pass on what it needs. It also has to give way to everything else on the server
    process = await asyncio.create_subprocess_exec(
        "nice", cargo, "build", "--locked", "--release",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
        cwd="scanner",
        env={key: os.environ[key] for key in ("PATH", "HOME", "CARGO_HOME", "RUSTUP_HOME") if key in os.environ},
        start_new_session=True
    )

    try:
        async with asyncio.timeout(1800):
            output = (await process.communicate())[1].decode(errors="replace")
    except BaseException:
        # Cargo starts several other programs, so stop all of them
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()
        raise

    if process.returncode != 0:
        if not is_built:
            raise ScannerError(output)

        Logger.warning("Failed to build the image scanner. The last version that worked will be used instead. Check log.", output)
        return

    duration = time.monotonic() - started_at

    if duration > 5:
        Logger.success(f"Built the image scanner in {format_duration(duration)}.")

# Fetch the path to Rust's build tool. Services don't look in the folder that rustup installs it to
def _find_cargo() -> str | None:
    return shutil.which("cargo") or shutil.which(os.path.expanduser("~/.cargo/bin/cargo"))

# Downloads anything that's missing for reading text, returning whether it's all there. Images can still be recognised without it
async def _download_models() -> bool:
    models_url = (config.get("antiscam") or {}).get("models_url")

    try:
        for name, file_hash in _MODELS.items():
            if await asyncio.to_thread(_is_model, name, file_hash):
                continue

            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=600)) as session, session.get(f"{models_url}/{name}") as response:
                response.raise_for_status()
                file = await response.read()

            if not await asyncio.to_thread(_save_model, name, file_hash, file):
                raise ScannerError(f"{name} isn't the file it should be.")

        return True
    except Exception as e:
        Logger.warning("Failed to download what the image scanner needs for reading text. Images will still be compared to known scams. Check log.", str(e) or type(e).__name__)

        return False

# Check if a model is already downloaded & is the right file
def _is_model(name: str, file_hash: str) -> bool:
    path = f"{_MODELS_FOLDER}/{name}"

    return os.path.exists(path) and hashlib.sha256(_read(path)).hexdigest() == file_hash

# Saves a model, returning False if it isn't the right file
def _save_model(name: str, file_hash: str, file: bytes) -> bool:
    if hashlib.sha256(file).hexdigest() != file_hash:
        return False

    os.makedirs(_MODELS_FOLDER, exist_ok=True)

    with open(f"{_MODELS_FOLDER}/{name}", "wb") as f:
        f.write(file)

    return True

# Starts the scanner & waits until it has locked itself down
async def _launch():
    global _process, _error_reader

    # Everything the bot has access to is in its environment, so don't pass any of it on. Reading text would otherwise use the entire CPU
    _process = await asyncio.create_subprocess_exec(
        "nice", _PROGRAM, *([f"{_MODELS_FOLDER}/{name}" for name in _MODELS] if _can_read else []),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd="/",
        env={"RTEN_NUM_THREADS": "4", "RAYON_NUM_THREADS": "4"},
        limit=1024 * 1024
    )
    _errors.clear()
    _error_reader = asyncio.create_task(_collect_errors(_process))

    try:
        async with asyncio.timeout(15):
            if not (await _read_reply()).get("ready"):
                raise ScannerError("The scanner didn't say it was ready.")
    except BaseException:
        await _kill()
        raise

# Stops the scanner if it's running, a new one is started next time it's needed
async def _kill():
    global _process, _error_reader

    process = _process
    error_reader = _error_reader
    _process = None
    _error_reader = None

    if process and process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()

    # Nothing it said applies to the next one
    if error_reader:
        error_reader.cancel()
        await asyncio.gather(error_reader, return_exceptions=True)
    _errors.clear()

# Reads a file, run in a thread to avoid freezing the bot
def _read(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()

# Fetch the scanner's reply, which is one line of JSON
async def _read_reply() -> dict:
    line = await _process.stdout.readline()

    if not line:
        raise ScannerError(f"The scanner stopped unexpectedly. {await _read_error()}".strip())

    try:
        reply = json.loads(line)
    except ValueError:
        reply = None

    if not isinstance(reply, dict):
        raise ScannerError("The scanner's reply couldn't be read.")

    return reply

# Keeps the last few things the scanner said went wrong. They have to be read even if nothing needs them, as it would get stuck once there's no room for more
async def _collect_errors(process):
    while text := await process.stderr.read(1000):
        _errors.append(text.decode(errors="replace"))

# Fetch why the scanner stopped, which is empty if it didn't say
async def _read_error() -> str:
    # It's still being read if the scanner only just stopped
    if _error_reader:
        await asyncio.wait({_error_reader}, timeout=1)

    return "".join(_errors).strip()

# Converts a hash from the scanner into a number, making sure it is one first
def _parse_hash(value: str) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{16}", value):
        raise ScannerError("The scanner's reply couldn't be read.")

    return int(value, 16)
