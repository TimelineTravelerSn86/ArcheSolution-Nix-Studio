"""Sandboxes, sessions, files, statistics, and the WebSocket that attaches to a session."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Iterator
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from arche.hosts.fastapi import Provide
from arche.logging.protocols import LoggerProtocol
from nixstudio.api.deps import RUNS_CODE, CurrentUser
from nixstudio.api.limits import rate_limited
from nixstudio.auth import AuthProtocol
from nixstudio.notebooks import CellType, NotebooksProtocol
from nixstudio.scope import ScopeProtocol, Source
from nixstudio.workspace import (
    LimitError,
    WorkspaceError,
    WorkspaceNotFoundError,
    WorkspaceProtocol,
)

router = APIRouter(tags=["workspace"])
Service = Annotated[WorkspaceProtocol, Provide(WorkspaceProtocol)]
Notebooks = Annotated[NotebooksProtocol, Provide(NotebooksProtocol)]
Scope = Annotated[ScopeProtocol, Provide(ScopeProtocol)]

_MAX_WS_MESSAGE_BYTES = 65_536
_WS_TICKET_TIMEOUT_SECONDS = 10.0


def member(principal: CurrentUser, workspaces: Service) -> str:
    if not workspaces.allows(principal.user.kind.value):
        raise HTTPException(403, "sign in with Google or GitHub to use a workspace")
    return principal.owner


Owner = Annotated[str, Depends(member)]


class Target(BaseModel):
    sandbox: str = "main"


class NewSession(Target):
    notebook: str | None = None  # open the shell with the nixpkgs this notebook locks


class NewSandbox(Target):
    size: Literal["small", "standard", "large"] = "standard"


class TicketOut(BaseModel):
    ticket: str


class WorkspaceSessionOut(BaseModel):
    id: str
    sandbox: str
    nixpkgs: str | None = None


class SandboxStatsOut(BaseModel):
    sandbox: str
    cpu: str
    memory: str = ""
    memory_percent: str = ""
    processes: str = ""
    disk: str = ""


class FileBody(Target):
    path: str
    content: str = Field(max_length=1_000_000)


class FileContentOut(BaseModel):
    path: str
    content: str


class Renamed(Target):
    path: str
    to: str


class Installable(Target):
    installable: str = "./result"


class CommandDataOut(BaseModel):
    data: str


@contextlib.contextmanager
def answers() -> Iterator[None]:
    """Translate legacy ``KeyError`` from fakes alongside typed ``WorkspaceError``."""
    try:
        yield
    except KeyError:
        raise WorkspaceNotFoundError("no such sandbox or session") from None


def _ws_logger(ws: WebSocket) -> LoggerProtocol | None:
    engine = getattr(ws.app.state, "arche", None)
    if engine is None:
        return None
    logger = engine.get_optional(LoggerProtocol)
    return logger.child("workspace.ws") if logger is not None else None


@router.post(
    "/workspace/tickets",
    status_code=201,
    response_model=TicketOut,
    summary="Issue a single-use terminal WebSocket ticket",
    openapi_extra=RUNS_CODE,
    dependencies=[rate_limited("workspace")],
)
async def create_ticket(owner: Owner, workspaces: Service) -> TicketOut:
    return TicketOut(ticket=await workspaces.ticket(owner))


@router.get("/workspace/sandboxes", response_model=list[str], summary="List your sandboxes")
async def list_sandboxes(owner: Owner, workspaces: Service) -> list[str]:
    return await workspaces.boxes(owner)


@router.post(
    "/workspace/sandboxes",
    status_code=201,
    response_model=NewSandbox,
    summary="Create or resize a sandbox",
    openapi_extra=RUNS_CODE,
    dependencies=[rate_limited("workspace")],
)
async def create_sandbox(body: NewSandbox, owner: Owner, workspaces: Service) -> NewSandbox:
    with answers():
        await workspaces.create(owner, body.sandbox, body.size)
    return body


@router.delete(
    "/workspace/sandboxes/{name}",
    status_code=204,
    summary="Delete a sandbox and its volumes",
    openapi_extra=RUNS_CODE,
    dependencies=[rate_limited("workspace")],
)
async def delete_sandbox(name: str, owner: Owner, workspaces: Service) -> None:
    with answers():
        await workspaces.delete(owner, name)


@router.get(
    "/workspace/sessions",
    response_model=list[WorkspaceSessionOut],
    summary="List active terminal sessions",
)
async def list_sessions(owner: Owner, workspaces: Service) -> list[WorkspaceSessionOut]:
    await workspaces.recover(owner)
    return [WorkspaceSessionOut(id=s.id, sandbox=s.box) for s in workspaces.sessions(owner)]


@router.post(
    "/workspace/sessions",
    status_code=201,
    response_model=WorkspaceSessionOut,
    response_model_exclude_none=True,
    summary="Open a persistent terminal session",
    openapi_extra=RUNS_CODE,
    dependencies=[rate_limited("workspace")],
)
async def open_session(
    body: NewSession, owner: Owner, workspaces: Service, notebooks: Notebooks, scope: Scope
) -> WorkspaceSessionOut:
    nixpkgs = ""
    if body.notebook is not None:
        notebook = await notebooks.get(owner, body.notebook)  # 404 unless it is the caller's
        cells = enumerate(notebook.cells, start=1)
        nixpkgs = scope.locked([Source(n, c.source) for n, c in cells if c.kind is CellType.NIX])
    with answers():
        shell = await workspaces.open(owner, body.sandbox, nixpkgs)
    return WorkspaceSessionOut(id=shell.id, sandbox=shell.box, nixpkgs=nixpkgs or None)


@router.delete(
    "/workspace/sessions/{sid}",
    status_code=204,
    summary="Close a terminal session",
    openapi_extra=RUNS_CODE,
    dependencies=[rate_limited("workspace")],
)
async def close_session(sid: str, owner: Owner, workspaces: Service) -> None:
    with answers():
        await workspaces.close(owner, sid)


@router.get(
    "/workspace/stats",
    response_model=list[SandboxStatsOut],
    summary="Resource usage for your sandboxes",
)
async def stats(owner: Owner, workspaces: Service) -> list[SandboxStatsOut]:
    return [SandboxStatsOut(**row) for row in await workspaces.stats(owner)]


_SAVE = 'mkdir -p -- "$(dirname -- "$1")" && cat > "$1"'


@router.get(
    "/workspace/files",
    response_model=list[str],
    summary="List files in a sandbox directory",
)
async def list_files(
    owner: Owner, workspaces: Service, path: str = ".", sandbox: str = "main"
) -> list[str]:
    res = await workspaces.agent(owner, sandbox, {"op": "file-list", "path": path})
    if res is not None:
        if not res.get("ok"):
            raise LimitError(str(res.get("error", "could not list files")))
        return [str(e) for e in (res.get("data") or {}).get("entries", [])]
    with answers():
        out = await workspaces.execute(owner, sandbox, ["ls", "-1Ap", "--", path])
    return out.splitlines()


@router.get(
    "/workspace/file",
    response_model=FileContentOut,
    summary="Read a text file from a sandbox",
)
async def read_file(
    owner: Owner, workspaces: Service, path: str, sandbox: str = "main"
) -> FileContentOut:
    res = await workspaces.agent(owner, sandbox, {"op": "file-read", "path": path})
    if res is not None:
        if not res.get("ok"):
            raise LimitError(str(res.get("error", "could not read file")))
        data = res.get("data") or {}
        if data.get("binary"):
            raise HTTPException(409, "this is not a text file")
        return FileContentOut(path=path, content=str(data.get("content", "")))
    with answers():
        out = await workspaces.execute(owner, sandbox, ["cat", "--", path])
    if "\0" in out or "\ufffd" in out:
        raise HTTPException(409, "this is not a text file")
    return FileContentOut(path=path, content=out)


@router.put(
    "/workspace/file",
    status_code=204,
    summary="Write a text file in a sandbox",
    openapi_extra=RUNS_CODE,
    dependencies=[rate_limited("workspace")],
)
async def write_file(body: FileBody, owner: Owner, workspaces: Service) -> None:
    res = await workspaces.agent(
        owner, body.sandbox, {"op": "file-write", "path": body.path, "content": body.content}
    )
    if res is not None:
        if not res.get("ok"):
            raise LimitError(str(res.get("error", "could not write file")))
        return
    command = ["sh", "-c", _SAVE, "sh", body.path]
    with answers():
        await workspaces.execute(owner, body.sandbox, command, body.content.encode())


@router.delete(
    "/workspace/file",
    status_code=204,
    summary="Delete a file in a sandbox",
    openapi_extra=RUNS_CODE,
    dependencies=[rate_limited("workspace")],
)
async def delete_file(owner: Owner, workspaces: Service, path: str, sandbox: str = "main") -> None:
    res = await workspaces.agent(owner, sandbox, {"op": "file-delete", "path": path})
    if res is not None:
        if not res.get("ok"):
            raise LimitError(str(res.get("error", "could not delete file")))
        return
    with answers():
        await workspaces.execute(owner, sandbox, ["rm", "--", path])  # files, never folders


@router.post(
    "/workspace/file/rename",
    status_code=204,
    summary="Rename a file in a sandbox without overwriting",
    openapi_extra=RUNS_CODE,
    dependencies=[rate_limited("workspace")],
)
async def rename_file(body: Renamed, owner: Owner, workspaces: Service) -> None:
    res = await workspaces.agent(
        owner, body.sandbox, {"op": "file-rename", "path": body.path, "to": body.to}
    )
    if res is not None:
        if not res.get("ok"):
            raise LimitError(str(res.get("error", "could not rename file")))
        return
    script = '[ -e "$2" ] && { echo "that name is taken" >&2; exit 1; }; mv -- "$1" "$2"'
    command = ["sh", "-c", script, "sh", body.path, body.to]
    with answers():
        await workspaces.execute(owner, body.sandbox, command)


# POST, so that another site cannot make a signed-in browser evaluate Nix code.
@router.post(
    "/workspace/closure",
    response_model=CommandDataOut,
    summary="Read recursive path-info JSON for an installable",
    openapi_extra=RUNS_CODE,
    dependencies=[rate_limited("run")],
)
async def closure(body: Installable, owner: Owner, workspaces: Service) -> CommandDataOut:
    """``nix path-info`` of a build, as the text the closure analyser accepts."""
    command = ["nix", "path-info", "--json", "--recursive", body.installable]
    with answers():
        return CommandDataOut(data=await workspaces.execute(owner, body.sandbox, command))


@router.post(
    "/workspace/derivation",
    response_model=CommandDataOut,
    summary="Read derivation JSON for an installable",
    openapi_extra=RUNS_CODE,
    dependencies=[rate_limited("run")],
)
async def derivation(body: Installable, owner: Owner, workspaces: Service) -> CommandDataOut:
    """``nix derivation show``, as the text the diff accepts."""
    command = ["nix", "derivation", "show", body.installable]
    with answers():
        return CommandDataOut(data=await workspaces.execute(owner, body.sandbox, command))


@router.websocket("/workspace/terminal")
async def terminal(ws: WebSocket) -> None:
    """Attach to a session. Leaving only detaches: the shell and its commands keep running."""
    workspaces: WorkspaceProtocol = ws.app.state.arche.get(WorkspaceProtocol)
    auth = ws.app.state.arche.get_optional(AuthProtocol)
    log = _ws_logger(ws)
    try:
        if auth is not None:
            auth.check_origin("POST", ws.headers.get("origin"))
        await ws.accept()
        raw_hello = await asyncio.wait_for(ws.receive_text(), _WS_TICKET_TIMEOUT_SECONDS)
        if len(raw_hello) > _MAX_WS_MESSAGE_BYTES:
            await ws.close(1009)
            return
        hello = json.loads(raw_hello)
        if not isinstance(hello, dict) or not isinstance(hello.get("ticket"), str):
            await ws.close(1008)
            return
        owner = await workspaces.redeem(hello["ticket"])
    except TimeoutError, ValueError, KeyError, WebSocketDisconnect, RuntimeError, OSError:
        await ws.close(1008)
        return
    if owner is None:
        await ws.close(1008)
        return
    if not await workspaces.acquire_socket(owner):
        await ws.close(1013)
        return
    if log is not None:
        log.info("ws.connected", owner=owner)
    shell = None
    queue: asyncio.Queue[bytes] = asyncio.Queue(256)
    tasks: list[asyncio.Task[None]] = []
    try:
        try:
            await workspaces.recover(owner)
            mine = workspaces.sessions(owner)
            if hello.get("session"):
                shell = workspaces.get(owner, str(hello["session"]))
            else:
                shell = mine[-1] if mine else await workspaces.open(owner, "main")
        except (KeyError, WorkspaceError, RuntimeError, OSError) as error:
            message = f"Could not open the session: {error}\n".replace("\n", "\r\n")
            await ws.send_bytes(message.encode())
            await ws.close(1011)
            return

        history = bytes(shell.history)
        shell.viewers.add(queue)  # no await since the snapshot: nothing is lost or repeated

        async def output() -> None:
            if history:
                await ws.send_bytes(history)
            while data := await queue.get():
                await ws.send_bytes(data)

        async def keys() -> None:
            while True:
                raw = await ws.receive_text()
                if len(raw) > _MAX_WS_MESSAGE_BYTES:
                    await ws.close(1009)
                    return
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                mtype = msg.get("type")
                if mtype == "input" and "data" in msg:
                    await shell.write(str(msg["data"])[:_MAX_WS_MESSAGE_BYTES].encode())
                elif mtype == "resize" and "rows" in msg and "cols" in msg:
                    with contextlib.suppress(TypeError, ValueError):
                        shell.resize(int(msg["rows"]), int(msg["cols"]))

        tasks = [asyncio.create_task(output()), asyncio.create_task(keys())]
        max_seconds = workspaces.max_session_seconds
        timeout = float(max_seconds) if max_seconds > 0 else None
        await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        if shell is not None:
            shell.viewers.discard(queue)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await workspaces.release_socket(owner)
        if log is not None:
            log.info("ws.disconnected", owner=owner)
        with contextlib.suppress(RuntimeError, WebSocketDisconnect):
            await ws.close()
