"""One live PTY shell kept alive with bounded scrollback while nobody is attached."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import os
import struct
import termios
import time
from collections.abc import Awaitable, Callable


def _write(fd: int, data: bytes) -> None:
    while data:
        data = data[os.write(fd, data) :]


class Shell:
    """One PTY, kept alive with its recent output while nobody is watching."""

    KEEP = 200_000

    def __init__(
        self,
        sid: str,
        owner: str,
        box: str,
        fd: int,
        process: asyncio.subprocess.Process,
        on_exit: Callable[[Shell], Awaitable[None]],
    ) -> None:
        self.id, self.owner, self.box, self.fd, self.process = sid, owner, box, fd, process
        self.history = bytearray()
        self.viewers: set[asyncio.Queue[bytes]] = set()
        self.active = time.monotonic()
        self._on_exit = on_exit
        self._exit: asyncio.Future[None] | None = None
        asyncio.get_running_loop().add_reader(fd, self._read)

    def publish(self, data: bytes) -> None:
        for queue in self.viewers:
            if queue.full():  # a slow viewer loses old output rather than filling memory
                queue.get_nowait()
            queue.put_nowait(data)

    def _read(self) -> None:
        try:
            data = os.read(self.fd, 65536)
        except OSError:
            data = b""
        if data:
            self.active = time.monotonic()
            self.history += data
            del self.history[: -self.KEEP]
            self.publish(data)
        else:
            asyncio.get_running_loop().remove_reader(self.fd)
            self._exit = asyncio.ensure_future(self._on_exit(self))

    async def write(self, data: bytes) -> None:
        await asyncio.to_thread(_write, self.fd, data)

    def resize(self, rows: int, cols: int) -> None:
        size = struct.pack("HHHH", max(1, min(rows, 500)), max(1, min(cols, 500)), 0, 0)
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, size)

    def release(self) -> None:
        asyncio.get_running_loop().remove_reader(self.fd)
        with contextlib.suppress(OSError):
            os.close(self.fd)
