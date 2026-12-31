"""Authenticated FastAPI server exposing ``WorkerProtocol`` over HTTP."""

from __future__ import annotations

import base64
import contextlib
import json
import os
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from nixstudio.worker.properties import WorkerConfig
from nixstudio.worker.protocols import WorkerProtocol
from nixstudio.workspace.errors import LimitError, WorkspaceNotFoundError
from nixstudio.workspace.properties import WorkspaceConfig


class SandboxCreateIn(BaseModel):
    owner: str
    box: str
    size: str = "standard"


class SandboxRefIn(BaseModel):
    owner: str
    box: str


class AgentIn(SandboxRefIn):
    request: dict[str, Any]
    timeout: int = 90


class ExecuteIn(SandboxRefIn):
    command: list[str]
    stdin_b64: str = ""
    timeout: int = 90


class DownloadIn(SandboxRefIn):
    command: list[str]
    limit: int


class SpawnIn(SandboxRefIn):
    command: list[str]


class SessionOpenIn(SandboxRefIn):
    session: str
    nixpkgs: str = ""


class SessionInputIn(BaseModel):
    owner: str
    data_b64: str


class SessionResizeIn(BaseModel):
    owner: str
    rows: int
    cols: int


def _worker_from_env() -> WorkerProtocol:
    from types import SimpleNamespace

    from nixstudio.worker.service import WorkerService

    env = SimpleNamespace(
        worker_token=os.environ.get("ARCHE_WORKER_TOKEN", ""),
        worker_allow_insecure=os.environ.get("ARCHE_WORKER_ALLOW_INSECURE", "false"),
        workspace_image=os.environ.get("ARCHE_WORKSPACE_IMAGE", "nixos/nix:latest"),
        workspace_runtime=os.environ.get("ARCHE_WORKSPACE_RUNTIME", "runsc"),
        workspace_network=os.environ.get("ARCHE_WORKSPACE_NETWORK", "nixws"),
        workspace_egress_policy=os.environ.get("ARCHE_WORKSPACE_EGRESS_POLICY", "public"),
        workspace_storage_opt=os.environ.get("ARCHE_WORKSPACE_STORAGE_OPT", ""),
        workspace_dns=os.environ.get("ARCHE_WORKSPACE_DNS", "1.1.1.1"),
        workspace_memory=os.environ.get("ARCHE_WORKSPACE_MEMORY", "2g"),
        workspace_cpus=os.environ.get("ARCHE_WORKSPACE_CPUS", "1"),
        workspace_use_agent=os.environ.get("ARCHE_WORKSPACE_USE_AGENT", "auto"),
        workspace_build_sandbox=os.environ.get("ARCHE_WORKSPACE_BUILD_SANDBOX", "false"),
    )
    return WorkerService(WorkerConfig(env), workspace_config=WorkspaceConfig(env))


def create_worker_app(service: WorkerProtocol | None = None) -> FastAPI:
    """Build the authenticated sandbox worker ASGI app."""
    worker = service or _worker_from_env()

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await worker.shutdown()

    app = FastAPI(title="Nix Studio Sandbox Worker", version="0.1.0", lifespan=lifespan)

    def require_auth(request: Request) -> None:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        presented = token.strip() if scheme.lower() == "bearer" else ""
        if not worker.verify_token(presented):
            raise HTTPException(401, "invalid or missing worker token")

    @app.get("/health/live")
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    v1 = APIRouter(prefix="/v1", dependencies=[Depends(require_auth)])

    @v1.get("/sandboxes")
    async def list_boxes(owner: str) -> dict[str, list[str]]:
        return {"boxes": await worker.boxes(owner)}

    @v1.post("/sandboxes", status_code=201)
    async def create_box(body: SandboxCreateIn) -> dict[str, str]:
        try:
            await worker.create(body.owner, body.box, body.size)
        except LimitError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"status": "created"}

    @v1.post("/sandboxes/start")
    async def start_box(body: SandboxRefIn) -> dict[str, str]:
        try:
            await worker.start(body.owner, body.box)
        except LimitError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"status": "started"}

    @v1.post("/sandboxes/stop")
    async def stop_box(body: SandboxRefIn) -> dict[str, str]:
        await worker.stop(body.owner, body.box)
        return {"status": "stopped"}

    @v1.delete("/sandboxes", status_code=204)
    async def remove_box(owner: str, box: str) -> None:
        await worker.remove(owner, box)

    @v1.get("/sandboxes/disk")
    async def disk(owner: str, box: str) -> dict[str, int | None]:
        return {"bytes": await worker.disk(owner, box)}

    @v1.get("/sandboxes/stats")
    async def stats(owner: str) -> dict[str, list[dict[str, str]]]:
        return {"stats": await worker.stats(owner)}

    @v1.get("/sandboxes/agent-status")
    async def agent_status(owner: str, box: str) -> dict[str, bool]:
        return {"available": await worker.has_agent(owner, box)}

    @v1.post("/sandboxes/agent")
    async def run_agent(body: AgentIn) -> dict[str, Any]:
        try:
            return await worker.agent(body.owner, body.box, body.request, timeout=body.timeout)
        except LimitError as exc:
            raise HTTPException(409, str(exc)) from exc

    @v1.post("/sandboxes/execute")
    async def execute(body: ExecuteIn) -> dict[str, str]:
        try:
            raw = base64.b64decode(body.stdin_b64) if body.stdin_b64 else b""
            out = await worker.execute(
                body.owner, body.box, body.command, stdin=raw, timeout=body.timeout
            )
            return {"stdout": out}
        except LimitError as exc:
            raise HTTPException(409, str(exc)) from exc
        except WorkspaceNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @v1.post("/sandboxes/download")
    async def download(body: DownloadIn) -> StreamingResponse:
        stream = worker.download(body.owner, body.box, body.command, body.limit)
        try:
            first = await anext(stream, b"")
        except LimitError as exc:
            raise HTTPException(409, str(exc)) from exc

        async def chunks() -> AsyncIterator[bytes]:
            try:
                if first:
                    yield first
                async for chunk in stream:
                    yield chunk
            finally:
                await stream.aclose()

        return StreamingResponse(chunks(), media_type="application/octet-stream")

    @v1.post("/sandboxes/spawn")
    async def spawn(body: SpawnIn) -> StreamingResponse:
        events = worker.spawn(body.owner, body.box, body.command)
        try:
            await anext(events)  # "started": a sandbox that cannot start is answered as an error
        except LimitError as exc:
            raise HTTPException(409, str(exc)) from exc
        except WorkspaceNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

        async def lines() -> AsyncIterator[str]:
            try:
                async for name, data in events:
                    if name == "exit":
                        yield json.dumps({"exit": int(data)}) + "\n"
                    else:
                        yield json.dumps({"s": name, "d": base64.b64encode(data).decode()}) + "\n"
            finally:
                await events.aclose()

        return StreamingResponse(lines(), media_type="application/x-ndjson")

    @v1.post("/sessions", status_code=201)
    async def open_session(body: SessionOpenIn) -> dict[str, str]:
        try:
            sid = await worker.open_session(body.owner, body.box, body.session, body.nixpkgs)
            return {"session": sid}
        except WorkspaceNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except LimitError as exc:
            raise HTTPException(409, str(exc)) from exc

    @v1.get("/sessions/{sid}/stream")
    async def stream_session(sid: str, owner: str) -> StreamingResponse:
        try:
            stream = worker.stream_session(owner, sid)
            first = await anext(stream, b"")
        except WorkspaceNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

        async def chunks() -> AsyncIterator[bytes]:
            try:
                if first:
                    yield first
                async for chunk in stream:
                    yield chunk
            finally:
                await stream.aclose()

        return StreamingResponse(chunks(), media_type="application/octet-stream")

    @v1.post("/sessions/{sid}/input", status_code=204)
    async def write_session(sid: str, body: SessionInputIn) -> None:
        try:
            raw = base64.b64decode(body.data_b64) if body.data_b64 else b""
            await worker.write_session(body.owner, sid, raw)
        except WorkspaceNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @v1.post("/sessions/{sid}/resize", status_code=204)
    async def resize_session(sid: str, body: SessionResizeIn) -> None:
        try:
            worker.resize_session(body.owner, sid, body.rows, body.cols)
        except WorkspaceNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @v1.delete("/sessions/{sid}", status_code=204)
    async def close_session(sid: str, owner: str) -> None:
        try:
            await worker.close_session(owner, sid)
        except WorkspaceNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    app.include_router(v1)
    return app
