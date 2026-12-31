"""Notebook cell runner executing Nix and Bash cells inside a user's main sandbox."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import hashlib
import secrets
import time
from collections.abc import AsyncIterator, Callable
from typing import TYPE_CHECKING, Any

from nixstudio.runner.errors import RunnerBusyError, RunnerUnavailableError
from nixstudio.runner.models import (
    CellKind,
    EvalMode,
    Execution,
    KeptOutput,
    RunRequest,
    expression_argv,
    flake_registry,
    own_error,
    summarised,
)
from nixstudio.workspace.errors import LimitError, ServerFullError
from nixstudio.workspace.scripts import _CELL, _FULL, _RETIRE, _STOP, _TRACKED

if TYPE_CHECKING:
    from nixstudio.workspace.service import WorkspaceService

Emit = Callable[[str, str], None]  # (stream, text), as output arrives


async def _capped(
    stream: asyncio.StreamReader | None,
    limit: int,
    *,
    ends: bool = False,
    emit: Emit | None = None,
    name: str = "",
) -> tuple[str, bool]:
    """Read a stream within ``limit``; with ``emit``, report it as it arrives."""
    kept = KeptOutput(limit, ends=ends)
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    while stream and (chunk := await stream.read(65536)):
        first = kept.add(chunk)
        if emit and (text := decoder.decode(first)):
            emit(name, text)
    if emit and (text := decoder.decode(kept.rest(), final=True)):
        emit(name, text)
    return kept.text(), kept.truncated


class CellRunner:
    """A ``Runner`` that executes a notebook cell in its owner's main sandbox."""

    name = "workspace"

    def __init__(self, service: WorkspaceService, owner: str, notebook: str = "") -> None:
        self.service, self.owner = service, owner
        self.state = hashlib.sha256(notebook.encode()).hexdigest()[:16]

    def available(self, kind: CellKind) -> bool:
        return True

    async def _enter(self) -> None:
        """Start the sandbox, refusing in the runner's own words (and so with a clear answer)."""
        try:
            await self.service.enter(self.owner, "main")
        except ServerFullError as exc:
            raise RunnerBusyError(str(exc)) from exc
        except LimitError as exc:
            raise RunnerUnavailableError(f"the sandbox could not be started: {exc}") from exc

    async def retire(self, used: str, keep: int) -> None:
        res = await self.service.agent(
            self.owner, "main", {"op": "pin-retire", "used": used, "keep": keep}
        )
        if res is None:
            await self.service._inside(self.owner, "main", _RETIRE, used, str(keep))

    @contextlib.asynccontextmanager
    async def held(self) -> AsyncIterator[None]:
        """Keep the sandbox running between runs; it is stopped when the last one leaves."""
        await self._enter()
        try:
            yield
        finally:
            await self.service.leave(self.owner, "main")

    async def run(self, request: RunRequest, limits: Any) -> Execution:
        return await self._run(request, limits, None)

    async def run_live(self, request: RunRequest, limits: Any, emit: Emit) -> Execution:
        return await self._run(request, limits, emit)

    async def _run(self, request: RunRequest, limits: Any, emit: Emit | None) -> Execution:
        if request.kind is CellKind.BASH:
            command = ["bash", "-lc", _CELL, "bash", self.state, request.code]
            if request.nixpkgs:
                command += [request.nixpkgs, flake_registry(request.nixpkgs)]
            label = "bash -lc"
        else:
            flags = ["--eval", "--strict"] if request.mode is EvalMode.EVAL else []
            flags += ["--json"] if request.json_output and flags else []
            flags += ["-I", f"nixpkgs={request.nixpkgs}"] if request.nixpkgs else []
            command = ["nix-instantiate", *flags, *expression_argv(request, "-E")]
            label = " ".join(["nix-instantiate", *flags, "-E"])
        if (self.owner, "main") in self.service.over:
            if emit:
                emit("stderr", _FULL)
            return Execution(self.name, "", "", _FULL, 1, 0.0, False, False)
        await self._enter()
        process: Any = None
        started = time.monotonic()
        run_id = secrets.token_hex(8)
        brief = summarised(request)  # its errors are tidied up, so they are sent at the end
        self.service._log.info(
            "cell.start",
            owner=self.owner,
            sandbox="main",
            kind=request.kind.value,
            run_id=run_id,
        )
        cancelled = False
        try:
            argv = ["bash", "-c", _TRACKED, "bash", run_id]
            argv += ["timeout", "-s", "KILL", str(limits.timeout), *command]
            spawn = getattr(self.service.sandbox, "spawn", None)
            if spawn is not None:  # the sandbox is on a worker: there is no local process
                process = await spawn(self.owner, "main", argv)
            else:
                process = await asyncio.create_subprocess_exec(
                    *self.service.sandbox.exec_argv(self.owner, "main", "-i"),
                    *argv,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            out, err = await asyncio.gather(
                _capped(process.stdout, limits.max_output_bytes, emit=emit, name="stdout"),
                _capped(
                    process.stderr,
                    limits.max_output_bytes,
                    ends=True,
                    emit=None if brief else emit,
                    name="stderr",
                ),
            )
            code = await process.wait()
            spent = time.monotonic() - started
            timed_out = code in (137, -9) and spent >= limits.timeout
            stderr = own_error(err[0]) if brief else err[0]
            if brief and emit and stderr:
                emit("stderr", stderr)
            self.service._log.info(
                "cell.finish",
                owner=self.owner,
                sandbox="main",
                kind=request.kind.value,
                run_id=run_id,
                exit_code=code,
                timed_out=timed_out,
                duration_ms=round(spent * 1000, 1),
            )
            return Execution(
                *(self.name, label, out[0], stderr, code),
                *(spent * 1000, timed_out, out[1] or err[1]),
            )
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            if process and process.returncode is None:  # stopped: end it inside the sandbox too
                res = await self.service.agent(
                    self.owner, "main", {"op": "cell-stop", "run_id": run_id}
                )
                if res is None:
                    await self.service._inside(self.owner, "main", _STOP, run_id)
                with contextlib.suppress(ProcessLookupError):  # it may have just ended
                    process.kill()
                if cancelled:
                    self.service._log.info(
                        "cell.cancel",
                        owner=self.owner,
                        sandbox="main",
                        kind=request.kind.value,
                        run_id=run_id,
                        duration_ms=round((time.monotonic() - started) * 1000, 1),
                    )
            await self.service.leave(self.owner, "main")
