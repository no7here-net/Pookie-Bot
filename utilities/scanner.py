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
# - Starting it, along with again if it ever stops
# - Passing images to it & checking what comes back

# The scanner is a separate program, as opening an image that anyone could have sent shouldn't happen next to the bot's tokens. Its code is in scanner/

import asyncio
import json
import os
import re
import shutil
import signal
import time

from utilities.helpers import format_duration
from utilities.output import Logger

# The largest file the scanner accepts
MAX_FILE_SIZE = 20 * 1024 * 1024

# Where it ends up once it's built
_PROGRAM = os.path.abspath("scanner/target/release/scanner")

_process = None
_is_enabled = False

# The scanner does one image at a time
_lock = asyncio.Lock()

# Raised when the scanner stops, takes too long or replies with something that doesn't make sense
class ScannerError(Exception):
    pass

# Check if images can be scanned, or will be once it's ready
def is_enabled() -> bool:
    return _is_enabled

# Builds & starts the scanner, returning whether it worked. Images are kept for it in the meantime, as building it can take a few minutes
async def start() -> bool:
    global _is_enabled

    _is_enabled = True

    try:
        await _build()

        async with _lock:
            await _launch()
    except Exception as e:
        _is_enabled = False
        Logger.warning("The image scanner failed to start. Images won't be scanned. Check log.", str(e) or type(e).__name__)

    return _is_enabled

async def stop():
    global _is_enabled

    _is_enabled = False
    await _kill()

# Scans an image, returning what it looks like or why it couldn't be opened
async def scan(path: str) -> dict:
    async with _lock:
        try:
            if not _process or _process.returncode is not None:
                await _launch()

            file = await asyncio.to_thread(_read, path)

            async with asyncio.timeout(15):
                _process.stdin.write(len(file).to_bytes(4, "big") + file)
                await _process.stdin.drain()
                reply = await _read_reply()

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
        except BaseException as e:
            # It could be stuck or halfway through a reply, so start again with a new one next time
            await _kill()

            if isinstance(e, TimeoutError):
                raise ScannerError("The scanner took too long.") from None
            if isinstance(e, OSError):
                raise ScannerError(f"The scanner stopped unexpectedly ({e or type(e).__name__}).") from None
            raise

# ================
# INTERNAL HELPERS
# ================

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

# Starts the scanner & waits until it has locked itself down
async def _launch():
    global _process

    # Everything the bot has access to is in its environment, so don't pass any of it on
    _process = await asyncio.create_subprocess_exec(
        _PROGRAM,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        cwd="/",
        env={}
    )

    try:
        async with asyncio.timeout(15):
            if not (await _read_reply()).get("ready"):
                raise ScannerError("The scanner didn't say it was ready.")
    except BaseException:
        await _kill()
        raise

async def _kill():
    global _process

    process = _process
    _process = None

    if process and process.returncode is None:
        process.kill()
        await process.wait()

def _read(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()

async def _read_reply() -> dict:
    line = await _process.stdout.readline()

    if not line:
        raise ScannerError("The scanner stopped unexpectedly.")

    try:
        reply = json.loads(line)
    except ValueError:
        reply = None

    if not isinstance(reply, dict):
        raise ScannerError("The scanner's reply couldn't be read.")

    return reply

def _parse_hash(value: str) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{16}", value):
        raise ScannerError("The scanner's reply couldn't be read.")

    return int(value, 16)
