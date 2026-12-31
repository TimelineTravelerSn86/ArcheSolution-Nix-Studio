"""Unit tests for the standalone sandbox worker daemon and ``RemoteWorkerSandbox`` adapter."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
from fastapi.testclient import TestClient

from nixstudio.worker import WorkerConfig, WorkerService, create_worker_app
from nixstudio.workspace.adapters.worker import RemoteWorkerSandbox
from nixstudio.workspace.properties import WorkspaceConfig


class _FakeSandbox:
    def __init__(self) -> None:
        self.made: set[str] = set()

    def available(self) -> bool:
        return True

    def exec_argv(self, owner: str, box: str, *flags: str) -> list[str]:
        return ["env"]

    async def disk(self, owner: str, box: str) -> int:
        return 4096

    async def create(self, owner: str, box: str, size: str) -> None:
        self.made.add(box)

    async def start(self, owner: str, box: str) -> None:
        self.made.add(box)

    async def stop(self, owner: str, box: str) -> None:
        pass

    async def remove(self, owner: str, box: str) -> None:
        self.made.discard(box)

    async def boxes(self, owner: str) -> list[str]:
        return sorted(self.made)

    async def stats(self, owner: str) -> list[dict[str, str]]:
        return [{"sandbox": "main", "cpu": "1%"}]

    async def has_agent(self, owner: str, box: str) -> bool:
        return True

    async def agent(self, owner: str, box: str, request: dict, timeout: int = 90) -> dict:
        return {"ok": True, "data": {"echo": request.get("op")}}


def test_worker_requires_valid_bearer_token():
    settings = SimpleNamespace(worker_token="secret-123", worker_allow_insecure=False)
    app = create_worker_app(WorkerService(WorkerConfig(settings), sandbox=_FakeSandbox()))
    with TestClient(app) as client:
        assert client.get("/health/live").status_code == 200
        assert client.get("/v1/sandboxes", params={"owner": "u1"}).status_code == 401
        bad = {"Authorization": "Bearer wrong"}
        assert client.get("/v1/sandboxes", params={"owner": "u1"}, headers=bad).status_code == 401
        good = {"Authorization": "Bearer secret-123"}
        resp = client.get("/v1/sandboxes", params={"owner": "u1"}, headers=good)
        assert resp.status_code == 200 and resp.json() == {"boxes": []}


def test_remote_worker_sandbox_talks_to_worker_app():
    settings = SimpleNamespace(
        worker_token="tok-xyz",
        worker_allow_insecure=False,
        workspace_worker_url="http://worker.internal",
        workspace_worker_token="tok-xyz",
    )
    app = create_worker_app(WorkerService(WorkerConfig(settings), sandbox=_FakeSandbox()))
    transport = httpx.ASGITransport(app=app)
    remote = RemoteWorkerSandbox(WorkspaceConfig(settings), transport=transport)

    async def story():
        try:
            assert remote.available() is True
            await remote.create("u1", "lab", "standard")
            await remote.start("u1", "lab")
            assert await remote.boxes("u1") == ["lab"]
            assert await remote.disk("u1", "lab") == 4096
            assert await remote.stats("u1") == [{"sandbox": "main", "cpu": "1%"}]
            assert await remote.has_agent("u1", "lab") is True
            res = await remote.agent("u1", "lab", {"op": "ping"})
            assert res["ok"] is True and res["data"]["echo"] == "ping"
            out = await remote.execute("u1", "lab", ["echo", "hi-worker"])
            assert out.strip() == "hi-worker"
            await remote.stop("u1", "lab")
            await remote.remove("u1", "lab")
            assert await remote.boxes("u1") == []
        finally:
            await remote.aclose()

    asyncio.run(story())
