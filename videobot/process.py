"""Run media tools off the event loop. Never pass the bot token to a child."""

import asyncio
import os
import signal
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

TEMP_LIMIT = 850_000_000


class MediaError(Exception):
    """A short message suitable for a chat."""


class ToolError(Exception):
    """Private diagnostics. Do not forward service responses or URLs to chat."""


async def _watch_folder(folder: Path) -> None:
    while True:
        await asyncio.sleep(1)
        total = 0
        for entry in folder.iterdir():
            with suppress(FileNotFoundError):
                total += entry.stat().st_size
        if total > TEMP_LIMIT:
            raise MediaError("Для обработки нужно слишком много места. Выберите качество ниже.")


async def _kill(proc: asyncio.subprocess.Process) -> None:
    with suppress(ProcessLookupError, PermissionError):
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            if os.name == "nt":
                with suppress(OSError):
                    killer = await asyncio.create_subprocess_exec(
                        "taskkill",
                        "/F",
                        "/T",
                        "/PID",
                        str(proc.pid),
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await killer.wait()
            if proc.returncode is None:
                proc.kill()
    await proc.wait()


async def run(
    args: list[str], folder: Path, timeout: int, *, on_line: Callable[[bytes], None] | None = None
) -> bytes:
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper()
        not in {
            "BOT_TOKEN",
            "ALLOWED_USER_IDS",
            "ADMIN_IDS",
            "BOT_API_BASE",
            "TELEGRAM_API_ID",
            "TELEGRAM_API_HASH",
        }
    }
    env["PYTHONIOENCODING"] = "utf-8"
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=folder,
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=os.name == "posix",
    )

    async def read_output():
        if on_line is None:
            return await proc.stdout.read()
        async for line in proc.stdout:
            on_line(line)
        return b""

    # Drain both pipes concurrently. A slow Telegram request never runs in this loop.
    io = asyncio.gather(read_output(), proc.stderr.read(), proc.wait())
    watchdog = asyncio.create_task(_watch_folder(folder))
    try:
        done, _ = await asyncio.wait(
            (io, watchdog), timeout=timeout, return_when=asyncio.FIRST_COMPLETED
        )
        if not done:
            raise MediaError("Время ожидания истекло. Попробуйте ещё раз или выберите ролик короче.")
        if watchdog in done:
            watchdog.result()
        stdout, stderr, _ = io.result()
        if proc.returncode:
            raise ToolError(stderr[-4000:].decode("utf-8", errors="replace"))
        return stdout
    finally:
        watchdog.cancel()
        if not io.done() or proc.returncode is None:
            await _kill(proc)
        await asyncio.gather(io, watchdog, return_exceptions=True)
