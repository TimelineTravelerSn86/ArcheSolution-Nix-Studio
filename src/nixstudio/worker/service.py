"""Dedicated sandbox worker daemon encapsulating Docker access behind a narrow RPC.

Only this service holds ``docker`` CLI / socket privileges in split deployments; the public
Nix Studio API talks to it over authenticated HTTP via ``RemoteWorkerSandbox``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import os
import pty
import sys
from collections.abc import AsyncGenerator
from typing import Any

from arche.core import DeferredLogger, LogTarget
from nixstudio.runner.models import flake_registry
from nixstudio.worker.adapters.docker import (
    KILL_TMUX,
    LOGIN_PY,
    SESSION_SCRIPT,
    WorkerDockerSandbox,
    WorkerShell,
)
from nixstudio.worker.properties import WorkerConfig
from nixstudio.workspace.errors import (
    LimitError,
    WorkspaceNotFoundError,
)
from nixstudio.workspace.properties import WorkspaceConfig


class WorkerService:
    """Implements ``WorkerProtocol`` around a local sandbox backend."""

    def __init__(
        self,
        config: WorkerConfig,
        workspace_config: WorkspaceConfig | None = None,
        sandbox: Any = None,
    ) -> None:
        self.config = config
        self.sandbox = sandbox or WorkerDockerSandbox(workspace_config or WorkspaceConfig(None))
        self.shells: dict[str, WorkerShell] = {}
        self._log = DeferredLogger()

    def attach_logger(self, logger: LogTarget) -> None:
        self._log.attach(logger)

    def verify_token(self, presented: str) -> bool:
        expected = self.config.token
        if not expected:
            return self.config.allow_insecure
        return hmac.compare_digest(presented, expected)

    async def boxes(self, owner: str) -> list[str]:
        return list(await self.sandbox.boxes(owner))

    async def create(self, owner: str, box: str, size: str) -> None:
        await self.sandbox.create(owner, box, size)
        self._log.info("worker.sandbox.create", owner=owner, sandbox=box, size=size)

    async def start(self, owner: str, box: str) -> None:
        await self.sandbox.start(owner, box)
        self._log.info("worker.sandbox.start", owner=owner, sandbox=box)

    async def stop(self, owner: str, box: str) -> None:
        await self.sandbox.stop(owner, box)
        self._log.info("worker.sandbox.stop", owner=owner, sandbox=box)

    async def remove(self, owner: str, box: str) -> None:
        for sid in [s.id for s in self.shells.values() if s.owner == owner and s.box == box]:
            await self.close_session(owner, sid)
        await self.sandbox.remove(owner, box)
        self._log.info("worker.sandbox.remove", owner=owner, sandbox=box)

    async def disk(self, owner: str, box: str) -> int | None:
        result = await self.sandbox.disk(owner, box)
        return int(result) if result is not None else None

    async def stats(self, owner: str) -> list[dict[str, str]]:
        return list(await self.sandbox.stats(owner))

    async def has_agent(self, owner: str, box: str) -> bool:
        fn = getattr(self.sandbox, "has_agent", None)
        if fn is None:
            return False
        return bool(await fn(owner, box))

    async def agent(
        self, owner: str, box: str, request: dict[str, Any], timeout: int = 90
    ) -> dict[str, Any]:
        fn = getattr(self.sandbox, "agent", None)
        if fn is None:
            return {"available": False, "ok": False}
        res = await fn(owner, box, request, timeout=timeout)
        if res is None:
            return {"available": False, "ok": False}
        return {"available": True, **dict(res)}

    async def execute(
        self, owner: str, box: str, command: list[str], stdin: bytes = b"", timeout: int = 90
    ) -> str:
        await self.sandbox.start(owner, box)
        process = await asyncio.create_subprocess_exec(
            *self.sandbox.exec_argv(owner, box, "-i"),
            *("timeout", "-s", "KILL", str(timeout), *command),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert process.stdin and process.stdout and process.stderr
        process.stdin.write(stdin)
        process.stdin.close()
        out_b, err_b = await process.communicate()
        if process.returncode:
            msg = err_b.decode("utf-8", errors="replace").strip()
            raise LimitError(msg or "the command failed or took too long")
        if len(out_b) > 4_000_000:
            raise LimitError("the result is too large")
        return out_b.decode("utf-8", errors="replace")

    async def download(
        self, owner: str, box: str, command: list[str], limit: int
    ) -> AsyncGenerator[bytes]:
        await self.sandbox.start(owner, box)
        process = await asyncio.create_subprocess_exec(
            *self.sandbox.exec_argv(owner, box, "-i"),
            *("timeout", "-s", "KILL", "600", *command),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        assert process.stdout
        sent = 0
        try:
            while chunk := await process.stdout.read(65536):
                sent += len(chunk)
                if sent > limit:
                    raise LimitError("the download is too large")
                yield chunk
            if await process.wait():
                raise LimitError("the download failed")
        finally:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()

    async def spawn(
        self, owner: str, box: str, command: list[str]
    ) -> AsyncGenerator[tuple[str, bytes]]:
        """A command's output as it arrives: ``stdout`` and ``stderr`` chunks, then ``exit``
        with the code in ASCII. ``started`` comes first. Closing the generator kills it."""
        await self.sandbox.start(owner, box)
        process = await asyncio.create_subprocess_exec(
            *self.sandbox.exec_argv(owner, box, "-i"),
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        queue: asyncio.Queue[tuple[str, bytes]] = asyncio.Queue(maxsize=64)

        async def pump(name: str, stream: asyncio.StreamReader) -> None:
            while chunk := await stream.read(65536):
                await queue.put((name, chunk))
            await queue.put((name, b""))

        assert process.stdout and process.stderr
        pumps = [
            asyncio.create_task(pump("stdout", process.stdout)),
            asyncio.create_task(pump("stderr", process.stderr)),
        ]
        try:
            yield "started", b""
            reading = len(pumps)
            while reading:
                name, chunk = await queue.get()
                if chunk:
                    yield name, chunk
                else:
                    reading -= 1
            yield "exit", str(await process.wait()).encode()
        finally:
            for task in pumps:
                task.cancel()
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()

    async def open_session(self, owner: str, box: str, sid: str, nixpkgs: str = "") -> str:
        existing = self.shells.get(sid)
        if existing is not None:
            if existing.owner != owner:
                raise WorkspaceNotFoundError(f"no such session: {sid}")
            return sid
        await self.sandbox.start(owner, box)
        argv = self.sandbox.exec_argv(owner, box, "-it", "-e", "TERM=xterm-256color")
        argv += ["bash", "-c", SESSION_SCRIPT, "bash", sid]
        if nixpkgs:
            argv += [nixpkgs, flake_registry(nixpkgs)]
        master, slave = pty.openpty()
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-c", LOGIN_PY, *argv, stdin=slave, stdout=slave, stderr=slave
            )
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        self.shells[sid] = WorkerShell(sid, owner, box, master, process, self._drop)
        self._log.info("worker.session.open", owner=owner, sandbox=box, session=sid)
        return sid

    def _get_shell(self, owner: str, sid: str) -> WorkerShell:
        shell = self.shells.get(sid)
        if shell is None or shell.owner != owner:
            raise WorkspaceNotFoundError(f"no such session: {sid}")
        return shell

    async def stream_session(self, owner: str, sid: str) -> AsyncGenerator[bytes]:
        shell = self._get_shell(owner, sid)
        queue: asyncio.Queue[bytes] = asyncio.Queue(256)
        history = bytes(shell.history)
        shell.viewers.add(queue)
        try:
            if history:
                yield history
            while data := await queue.get():
                yield data
        finally:
            shell.viewers.discard(queue)

    async def write_session(self, owner: str, sid: str, data: bytes) -> None:
        shell = self._get_shell(owner, sid)
        await shell.write(data)

    def resize_session(self, owner: str, sid: str, rows: int, cols: int) -> None:
        shell = self._get_shell(owner, sid)
        shell.resize(rows, cols)

    async def close_session(self, owner: str, sid: str) -> None:
        shell = self._get_shell(owner, sid)
        argv = [*self.sandbox.exec_argv(owner, shell.box), "bash", "-c", KILL_TMUX, "bash", sid]
        with contextlib.suppress(OSError):
            proc = await asyncio.create_subprocess_exec(
                *argv, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
            )
            await proc.wait()
        await self._drop(shell)

    async def _drop(self, shell: WorkerShell) -> None:
        if self.shells.pop(shell.id, None) is None:
            return
        shell.publish(b"")
        shell.release()
        if shell.process.returncode is None:
            shell.process.kill()
        await shell.process.wait()

    async def shutdown(self) -> None:
        while self.shells:
            _, shell = self.shells.popitem()
            shell.release()
            if shell.process.returncode is None:
                shell.process.kill()
            await shell.process.wait()
