"""Per-user Nix sandboxes, shells that outlive the page, and the cell runner."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import pty
import re
import secrets
import sys
import time
from collections.abc import AsyncGenerator, Coroutine
from contextvars import ContextVar
from typing import Any

from arche.core import DeferredLogger, LogTarget
from arche.telemetry import TelemetryProtocol
from nixstudio.runner.models import flake_registry
from nixstudio.workspace.cell_runner import CellRunner, Emit, _capped
from nixstudio.workspace.coordination import InMemoryCoordinationStore
from nixstudio.workspace.docker import DockerSandbox
from nixstudio.workspace.errors import (
    LimitError,
    ServerFullError,
    WorkspaceNotFoundError,
)
from nixstudio.workspace.properties import WorkspaceConfig
from nixstudio.workspace.protocols import CoordinationStore
from nixstudio.workspace.scripts import (
    _BUSY,
    _CELL,
    _FULL,
    _KILL,
    _LIST,
    _LOGIN,
    _PANE,
    _PAST,
    _SESSION,
    _TYPE,
)
from nixstudio.workspace.shell import Shell

__all__ = ["_CELL", "CellRunner", "DockerSandbox", "Emit", "WorkspaceService", "acting_user"]

#: (owner, account kind, notebook id) of the request being served; set where sign-in is resolved.
acting_user: ContextVar[tuple[str, str, str] | None] = ContextVar("acting_user", default=None)

_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,23}")


class WorkspaceService:
    """Orchestrates sandboxes, persistent tmux shells, tickets, disk checks, and cell runs."""

    def __init__(
        self,
        config: WorkspaceConfig,
        sandbox: Any = None,
        *,
        coordinator: CoordinationStore | None = None,
    ) -> None:
        self.config = config
        self.sandbox = sandbox or DockerSandbox(config)
        self._coord: CoordinationStore = coordinator or InMemoryCoordinationStore()
        self._log = DeferredLogger()
        self._events: Any = None
        self.shells: dict[str, Any] = {}
        self.running: dict[tuple[str, str], int] = {}
        self.lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()
        self.used: dict[tuple[str, str], int] = {}
        self.over: dict[tuple[str, str], float] = {}  # since when
        self._guard: asyncio.Task[None] | None = None
        self.recovered: set[str] = set()
        self._recovery = asyncio.Lock()
        self._typing = asyncio.Lock()  # one session per key, however many requests

    def attach_logger(self, logger: LogTarget) -> None:
        self._log.attach(logger)

    def use_coordinator(self, coordinator: CoordinationStore) -> None:
        self._coord = coordinator

    def use_telemetry(self, telemetry: TelemetryProtocol) -> None:
        self._events = telemetry.counter(
            "nixstudio_workspace_events_total",
            "Workspace lifecycle events by action and outcome.",
            ("action", "outcome"),
        )

    def _count(self, action: str, outcome: str = "ok") -> None:
        if self._events is not None:
            self._events.inc(action=action, outcome=outcome)

    def allows(self, kind: str) -> bool:
        return kind in self.config.allow.split(",")

    @property
    def max_session_seconds(self) -> int:
        return int(self.config.max_session_seconds)

    async def _shared(self, name: str, *args: Any, **kwargs: Any) -> Any:
        """Ask the coordination store by its async name when it has one. From a running event
        loop, the sync names of the Redis store only ever reach this process's memory."""
        call = getattr(self._coord, f"{name}_async", None)
        if call is not None:
            return await call(*args, **kwargs)
        return getattr(self._coord, name)(*args, **kwargs)

    async def ticket(self, owner: str) -> str:
        key: str = await self._shared("issue_ticket", owner, ttl=30.0)
        self._log.debug("ticket.issued", owner=owner)
        self._count("ticket_issued")
        return key

    async def redeem(self, key: str) -> str | None:
        owner: str | None = await self._shared("redeem_ticket", key)
        if owner is None:
            self._log.warning("ticket.rejected")
            self._count("ticket_redeemed", "rejected")
        else:
            self._log.debug("ticket.redeemed", owner=owner)
            self._count("ticket_redeemed")
        return owner

    async def acquire_socket(self, owner: str) -> bool:
        allowed: bool = await self._shared("acquire_socket", owner, self.config.max_sockets)
        if not allowed:
            self._log.warning("ws.rejected", owner=owner, reason="socket_limit")
            self._count("ws_connect", "limit")
        return allowed

    async def release_socket(self, owner: str) -> None:
        await self._shared("release_socket", owner)

    def bind(self) -> CellRunner | None:
        who = acting_user.get()
        if who and self.allows(who[1]) and self.sandbox.available():
            return CellRunner(self, who[0], who[2])
        return None

    async def agent(
        self, owner: str, box: str, request: dict[str, Any], timeout: int = 90
    ) -> dict[str, Any] | None:
        """Call ``nixws-agent`` in the sandbox if supported, else return ``None``."""
        fn = getattr(self.sandbox, "agent", None)
        if fn is None:
            return None
        result = await fn(owner, box, request, timeout=timeout)
        return None if result is None else dict(result)

    async def enter(self, owner: str, box: str) -> None:
        async with self.lock:
            key = (owner, box)
            if key not in self.running and len(self.running) >= self.config.max_active:
                self._count("sandbox_start", "full")
                raise ServerFullError("the server is full, try again later")
            started = time.monotonic()
            await self.sandbox.start(owner, box)
            first = key not in self.running
            self.running[key] = self.running.get(key, 0) + 1
            await self._shared("mark_active", owner, box)
            if first:
                self._log.info(
                    "sandbox.start",
                    owner=owner,
                    sandbox=box,
                    duration_ms=round((time.monotonic() - started) * 1000, 1),
                )
                self._count("sandbox_start")

    async def leave(self, owner: str, box: str) -> None:
        async with self.lock:
            key = (owner, box)
            self.running[key] -= 1
            await self._shared("unmark_active", owner, box)
            if not self.running[key]:
                del self.running[key]
                # after a restart there may be sessions we have not reattached to yet
                if not await self._is_busy(owner, box):
                    await self.sandbox.stop(owner, box)  # files and packages persist
                    self._log.info("sandbox.stop", owner=owner, sandbox=box)
                    self._count("sandbox_stop")

    async def _is_busy(self, owner: str, box: str) -> bool:
        res = await self.agent(owner, box, {"op": "tmux-busy"}, timeout=15)
        if res is not None and res.get("ok"):
            return bool((res.get("data") or {}).get("busy"))
        return bool(await self._inside(owner, box, _BUSY))

    async def boxes(self, owner: str) -> list[str]:
        return sorted({"main", *await self.sandbox.boxes(owner)})

    async def create(self, owner: str, box: str, size: str = "standard") -> None:
        if not _NAME.fullmatch(box):
            raise LimitError("use 1-24 lowercase letters, digits or hyphens")
        existing = await self.boxes(owner)
        if box not in existing and len(existing) >= self.config.max_sandboxes:
            raise LimitError(f"you can have {self.config.max_sandboxes} sandboxes")
        await self.sandbox.create(owner, box, size)
        self._log.info("sandbox.create", owner=owner, sandbox=box, size=size)
        self._count("sandbox_create")

    async def delete(self, owner: str, box: str) -> None:
        if box not in await self.boxes(owner):
            raise WorkspaceNotFoundError(f"no such sandbox: {box}")
        for shell in [s for s in self.sessions(owner) if s.box == box]:
            await self.close(owner, shell.id)
        await self.sandbox.remove(owner, box)
        self._log.info("sandbox.delete", owner=owner, sandbox=box)
        self._count("sandbox_delete")

    def sessions(self, owner: str) -> list[Any]:
        return [s for s in self.shells.values() if s.owner == owner]

    def get(self, owner: str, sid: str) -> Any:
        shell = self.shells.get(sid)
        if shell is None or shell.owner != owner:
            raise WorkspaceNotFoundError(f"no such session: {sid}")
        return shell

    async def open(self, owner: str, box: str, nixpkgs: str = "") -> Any:
        await self.recover(owner)
        if box not in await self.boxes(owner):
            raise WorkspaceNotFoundError(f"no such sandbox: {box}")
        if len(self.sessions(owner)) >= self.config.max_sessions:
            raise LimitError(f"you can have {self.config.max_sessions} sessions")
        sid = "nixws-" + secrets.token_hex(8)
        shell = await self._attach(owner, box, sid, nixpkgs)
        self._log.info("session.open", owner=owner, sandbox=box, session=sid, pinned=bool(nixpkgs))
        self._count("session_open")
        return shell

    async def type_line(self, owner: str, box: str, key: str, line: str) -> str:
        """Type a line into the session kept for ``key``, opening it first if need be."""
        sid = "nixws-" + hashlib.sha256(f"{owner}/{box}/{key}".encode()).hexdigest()[:16]
        async with self._typing:
            await self.recover(owner)
            if sid in self.shells:  # never type into an editor or a running build
                running = await self._pane_command(owner, box, sid)
                if running and running not in ("bash", "sh"):
                    raise LimitError(
                        f"the project's terminal is busy running {running}: "
                        "wait for it, or press Ctrl+C there"
                    )
            else:
                if box not in await self.boxes(owner):
                    raise WorkspaceNotFoundError(f"no such sandbox: {box}")
                if len(self.sessions(owner)) >= self.config.max_sessions:
                    raise LimitError(f"you can have {self.config.max_sessions} sessions")
                await self._attach(owner, box, sid)
            typed = await self._send_keys(owner, box, sid, line)
            if not typed:
                raise LimitError("the terminal is still being set up, try again in a minute")
        return sid

    async def _pane_command(self, owner: str, box: str, sid: str) -> str:
        res = await self.agent(owner, box, {"op": "tmux-pane-command", "session": sid}, timeout=15)
        if res is not None and res.get("ok"):
            return str((res.get("data") or {}).get("command", "")).strip()
        return (await self._inside(owner, box, _PANE, sid)).strip()

    async def _send_keys(self, owner: str, box: str, sid: str, line: str) -> bool:
        res = await self.agent(
            owner, box, {"op": "tmux-type", "session": sid, "line": line}, timeout=45
        )
        if res is not None and res.get("ok"):
            return bool((res.get("data") or {}).get("ok"))
        return bool(await self._inside(owner, box, _TYPE, sid, line))

    async def recover(self, owner: str) -> None:
        """Reattach to the shells that outlived a restart of this server."""
        async with self._recovery:
            if owner in self.recovered:
                return
            restored = 0
            for box in await self.boxes(owner):
                sids = await self._list_tmux(owner, box)
                for sid in sids:
                    if sid.startswith("nixws-") and sid not in self.shells:
                        past = await self._capture_tmux(owner, box, sid)
                        shell = await self._attach(owner, box, sid)
                        if past:  # the blank lines keep it above what tmux redraws
                            text = (past + "\n" * 60).replace("\n", "\r\n")
                            shell.history[:0] = text.encode()
                        restored += 1
            if restored:
                self._log.info("session.recover", owner=owner, restored=restored)
            self.recovered.add(owner)

    async def _list_tmux(self, owner: str, box: str) -> list[str]:
        res = await self.agent(owner, box, {"op": "tmux-list"}, timeout=15)
        if res is not None and res.get("ok"):
            return [str(s) for s in (res.get("data") or {}).get("sessions", [])]
        return (await self._inside(owner, box, _LIST)).split()

    async def _capture_tmux(self, owner: str, box: str, sid: str) -> str:
        res = await self.agent(owner, box, {"op": "tmux-capture", "session": sid}, timeout=15)
        if res is not None and res.get("ok"):
            return str((res.get("data") or {}).get("text", ""))
        return await self._inside(owner, box, _PAST, sid)

    async def _inside(self, owner: str, box: str, script: str, *args: str) -> str:
        """Run a script of ours in a sandbox; empty if it is stopped or the script fails."""
        remote_exec = getattr(self.sandbox, "execute", None)
        if remote_exec is not None:
            with contextlib.suppress(LimitError, WorkspaceNotFoundError):
                return str(
                    await remote_exec(owner, box, ["bash", "-c", script, "bash", *args], timeout=30)
                )
            return ""
        argv = [*self.sandbox.exec_argv(owner, box), "bash", "-c", script, "bash", *args]
        process = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        out, _ = await process.communicate()
        return "" if process.returncode else out.decode(errors="replace")

    async def _attach(self, owner: str, box: str, sid: str, nixpkgs: str = "") -> Any:
        """Show a session on a new PTY, creating it if it does not exist."""
        await self.enter(owner, box)
        open_remote = getattr(self.sandbox, "open_shell", None)
        if open_remote is not None:
            try:
                shell = await open_remote(owner, box, sid, nixpkgs, self._drop)
            except BaseException:
                await self.leave(owner, box)
                raise
            self.shells[sid] = shell
            self._watch(shell)
            return shell
        argv = self.sandbox.exec_argv(owner, box, "-it", "-e", "TERM=xterm-256color")
        argv += ["bash", "-c", _SESSION, "bash", sid]
        if nixpkgs:
            argv += [nixpkgs, flake_registry(nixpkgs)]
        master, slave = pty.openpty()
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-c", _LOGIN, *argv, stdin=slave, stdout=slave, stderr=slave
            )
        except BaseException:
            os.close(master)
            await self.leave(owner, box)
            raise
        finally:
            os.close(slave)
        shell = self.shells[sid] = Shell(sid, owner, box, master, process, self._drop)
        self._watch(shell)
        return shell

    async def _drop(self, shell: Any) -> None:
        if self.shells.pop(shell.id, None) is None:
            return
        shell.publish(b"")
        shell.release()
        proc = getattr(shell, "process", None)
        if proc is not None:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
        await self.leave(shell.owner, shell.box)

    async def close(self, owner: str, sid: str) -> None:
        shell = self.get(owner, sid)
        # killing the docker client would leave the session running inside
        close_remote = getattr(self.sandbox, "close_shell", None)
        if close_remote is not None:
            await close_remote(owner, sid)
        else:
            res = await self.agent(owner, shell.box, {"op": "tmux-kill", "session": sid})
            if res is None:
                await self._inside(owner, shell.box, _KILL, sid)
        await self._drop(shell)
        self._log.info("session.close", owner=owner, sandbox=shell.box, session=sid)
        self._count("session_close")

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.get_running_loop().create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _watch(self, shell: Any) -> None:
        """Close a shell that has had no viewer and no output for the idle time."""

        def check() -> None:
            if shell.id not in self.shells:
                return
            if not shell.viewers and time.monotonic() - shell.active >= self.config.idle:
                self._log.info(
                    "session.idle_close", owner=shell.owner, sandbox=shell.box, session=shell.id
                )
                self._spawn(self.close(shell.owner, shell.id))
            else:
                asyncio.get_running_loop().call_later(60, check)

        asyncio.get_running_loop().call_later(60, check)

    async def stats(self, owner: str) -> list[dict[str, str]]:
        rows: list[dict[str, str]] = await self.sandbox.stats(owner)
        for row in rows:
            used = self.used.get((owner, row["sandbox"]))
            gib = "" if used is None else f"{used / 2**30:.1f} / {self.config.disk_gb} GiB"
            row["disk"] = gib
        return rows

    async def execute(
        self, owner: str, box: str, command: list[str], stdin: bytes = b"", timeout: int = 90
    ) -> str:
        """Run one command in a sandbox and return its output, or raise with what it said."""
        if stdin and (owner, box) in self.over:
            raise LimitError(_FULL)
        if box not in await self.boxes(owner):
            raise WorkspaceNotFoundError(f"no such sandbox: {box}")
        await self.enter(owner, box)
        remote_exec = getattr(self.sandbox, "execute", None)
        if remote_exec is not None:
            try:
                return str(await remote_exec(owner, box, command, stdin=stdin, timeout=timeout))
            finally:
                await self.leave(owner, box)
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                *self.sandbox.exec_argv(owner, box, "-i"),
                *("timeout", "-s", "KILL", str(timeout), *command),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            assert process.stdin
            process.stdin.write(stdin)
            process.stdin.close()
            out, err = await asyncio.gather(
                _capped(process.stdout, 4_000_000), _capped(process.stderr, 4_000, ends=True)
            )
            if await process.wait():
                raise LimitError(err[0].strip() or "the command failed or took too long")
            if out[1]:
                raise LimitError("the result is too large")
            return out[0]
        finally:
            if process and process.returncode is None:
                with contextlib.suppress(ProcessLookupError):  # it may have just ended
                    process.kill()
            await self.leave(owner, box)

    async def download(
        self, owner: str, box: str, command: list[str], limit: int
    ) -> AsyncGenerator[bytes]:
        """The bytes a command writes. Going over ``limit`` or failing raises, so that a
        broken transfer is never mistaken for a whole file."""
        await self.enter(owner, box)
        remote_dl = getattr(self.sandbox, "download", None)
        if remote_dl is not None:
            try:
                async for chunk in remote_dl(owner, box, command, limit):
                    yield chunk
            finally:
                await self.leave(owner, box)
            return
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                *self.sandbox.exec_argv(owner, box, "-i"),
                *("timeout", "-s", "KILL", "600", *command),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            assert process.stdout
            sent = 0
            while chunk := await process.stdout.read(65536):
                sent += len(chunk)
                if sent > limit:
                    raise LimitError("the download is too large")
                yield chunk
            if await process.wait():
                raise LimitError("the download failed")
        finally:
            if process and process.returncode is None:
                with contextlib.suppress(ProcessLookupError):  # it may have just ended
                    process.kill()
            await self.leave(owner, box)

    async def purge(self, owner: str) -> int:
        """Delete everything an owner has here: shells, containers and volumes."""
        if not self.sandbox.available():
            return 0
        for shell in self.sessions(owner):
            await self.close(owner, shell.id)
        made = await self.sandbox.boxes(owner)
        for box in {"main", *made}:
            await self.sandbox.remove(owner, box)
        self._log.info("sandbox.purge", owner=owner, removed=len(made))
        return len(made)

    async def check_disk(self) -> None:
        """Warn a sandbox over its limit; close its shells after 5 minutes, or at 150%."""
        limit = self.config.disk_gb * 2**30
        for key in list(self.running):
            used = await self.sandbox.disk(*key)
            if used is None:
                continue
            self.used[key] = used
            if used <= limit:
                self.over.pop(key, None)
                continue
            first = key not in self.over
            since = self.over.setdefault(key, time.monotonic())
            shells = [s for s in self.sessions(key[0]) if s.box == key[1]]
            if first:
                self._log.warning(
                    "sandbox.disk_warning",
                    owner=key[0],
                    sandbox=key[1],
                    used_bytes=used,
                    limit_bytes=limit,
                )
            for shell in shells:
                if used > limit * 1.5 or time.monotonic() - since >= 300:
                    self._log.warning(
                        "sandbox.disk_limit_enforced",
                        owner=key[0],
                        sandbox=key[1],
                        used_bytes=used,
                        limit_bytes=limit,
                    )
                    await self.close(key[0], shell.id)
                elif first:
                    shell.publish(f"\r\n{_FULL} within 5 minutes.\r\n".encode())

    def watch_disk(self) -> None:
        async def loop() -> None:
            while True:
                await asyncio.sleep(30)
                try:
                    await self.check_disk()
                except Exception as exc:
                    self._log.error("sandbox.disk_check_failed", error=repr(exc))

        self._guard = asyncio.get_running_loop().create_task(loop())

    async def shutdown(self) -> None:
        """Let go without ending anything: sandboxes and their sessions keep running."""
        if self._guard:
            self._guard.cancel()
        while self.shells:
            _, shell = self.shells.popitem()
            shell.release()
            proc = getattr(shell, "process", None)
            if proc is not None:
                if proc.returncode is None:
                    proc.kill()
                await proc.wait()
        aclose = getattr(self.sandbox, "aclose", None)
        if aclose is not None:
            await aclose()
