"""Security hardening, route rate limits, coordination, logging, and project job tracking."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fastapi.testclient import TestClient
from test_workspace import LocalShell, fresh_tmux, socket  # noqa: F401

from arche.logging import MemorySink
from arche.logging.api import LogApi
from arche.logging.logger import Logger
from nixstudio.api import project_routes, workspace_routes
from nixstudio.api.errors import http_error_for
from nixstudio.api.schemas import ExecutionOut, TerminalStatusOut
from nixstudio.app import build_engine, create_app
from nixstudio.project import JobStatus, ProjectApi, ProjectJobLimitError
from nixstudio.workspace import (
    InvalidWorkspaceRequestError,
    SocketLimitError,
    WorkerUnavailableError,
    WorkspaceApi,
    WorkspaceConflictError,
    WorkspaceNotFoundError,
)
from nixstudio.workspace.adapters.redis_store import RedisCoordinationStore
from nixstudio.workspace.coordination import InMemoryCoordinationStore


def test_no_stdlib_logging_in_workspace_or_project():
    root = Path(__file__).resolve().parents[2] / "src" / "nixstudio"
    for pkg in ("workspace", "project"):
        for py in (root / pkg).rglob("*.py"):
            text = py.read_text(encoding="utf-8")
            assert "import logging" not in text, f"stdlib logging found in {py}"
            assert "getLogger(" not in text, f"getLogger found in {py}"


def test_every_mutating_or_expensive_workspace_and_project_route_is_rate_limited():
    for module in (workspace_routes, project_routes):
        for route in module.router.routes:
            extra = getattr(route, "openapi_extra", None) or {}
            if extra.get("x-scope") == "run":
                deps = getattr(route, "dependencies", ())
                assert deps, f"{route.path} runs code without rate_limited"
    # Specifically verify project_problems is rate limited.
    problems = next(
        r for r in project_routes.router.routes if r.path == "/projects/{name}/problems"
    )
    assert problems.dependencies


def test_workspace_and_project_error_mappings():
    assert http_error_for(WorkspaceNotFoundError("gone"))[0] == 404
    assert http_error_for(InvalidWorkspaceRequestError("bad"))[0] == 422
    assert http_error_for(WorkspaceConflictError("busy"))[0] == 409
    assert http_error_for(WorkerUnavailableError("down"))[0] == 503
    status, _, headers = http_error_for(SocketLimitError("too many"))
    assert status == 429 and headers.get("Retry-After") == "1"
    status, _, headers = http_error_for(ProjectJobLimitError("full"))
    assert status == 429 and headers.get("Retry-After") == "1"


def test_schemas_document_workspace_runner_and_simulated_terminal():
    assert "workspace" in ExecutionOut.model_fields["runner"].description
    status = TerminalStatusOut(
        sessions=0, max_sessions=5, commands=10, packages=20, eval_available=False
    )
    assert status.simulated is True
    assert "Sandbox" in status.note


def test_in_memory_coordination_store_semantics():
    store = InMemoryCoordinationStore()
    ticket = store.issue_ticket("u1", ttl=30.0)
    assert store.redeem_ticket(ticket) == "u1"
    assert store.redeem_ticket(ticket) is None  # single-use
    assert store.acquire_socket("u1", 1) is True
    assert store.acquire_socket("u1", 1) is False
    store.release_socket("u1")
    assert store.acquire_socket("u1", 1) is True
    store.set_cancelled("job-1", ttl=60.0)
    assert store.is_cancelled("job-1") is True
    store.clear_cancelled("job-1")
    assert store.is_cancelled("job-1") is False
    assert store.mark_active("u1", "main") == 1
    assert store.active_count() == 1
    assert store.unmark_active("u1", "main") == 0
    assert store.active_count() == 0


class _FakeRedisClient:
    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.hashes: dict[str, dict[str, int]] = {}

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.kv[key] = value
        return True

    async def getdel(self, key: str) -> str | None:
        return self.kv.pop(key, None)

    async def incr(self, key: str) -> int:
        val = int(self.kv.get(key, "0")) + 1
        self.kv[key] = str(val)
        return val

    async def decr(self, key: str) -> int:
        val = int(self.kv.get(key, "0")) - 1
        self.kv[key] = str(val)
        return val

    async def expire(self, key: str, ttl: int) -> bool:
        return True

    async def delete(self, key: str) -> int:
        return 1 if self.kv.pop(key, None) is not None else 0

    async def exists(self, key: str) -> int:
        return 1 if key in self.kv else 0

    async def hincrby(self, key: str, field: str, delta: int) -> int:
        bucket = self.hashes.setdefault(key, {})
        bucket[field] = bucket.get(field, 0) + delta
        return bucket[field]

    async def hdel(self, key: str, field: str) -> int:
        return 1 if self.hashes.get(key, {}).pop(field, None) is not None else 0

    async def hlen(self, key: str) -> int:
        return len(self.hashes.get(key, {}))


class _FakeRedis:
    def __init__(self, client: _FakeRedisClient) -> None:
        self.client = client


def test_redis_coordination_store_single_use_tickets_and_counters():
    async def go():
        store = RedisCoordinationStore(_FakeRedis(_FakeRedisClient()))
        ticket = await store.issue_ticket_async("alice", ttl=30.0)
        assert await store.redeem_ticket_async(ticket) == "alice"
        assert await store.redeem_ticket_async(ticket) is None
        assert await store.acquire_socket_async("alice", 1) is True
        assert await store.acquire_socket_async("alice", 1) is False
        await store.release_socket_async("alice")
        assert await store.acquire_socket_async("alice", 1) is True
        await store.set_cancelled_async("tok-1")
        assert await store.is_cancelled_async("tok-1") is True
        await store.clear_cancelled_async("tok-1")
        assert await store.is_cancelled_async("tok-1") is False
        assert await store.mark_active_async("alice", "main") == 1
        assert await store.active_count_async() == 1
        assert await store.unmark_active_async("alice", "main") == 0
        assert await store.active_count_async() == 0

    asyncio.run(go())


def test_websocket_single_use_ticket_and_socket_limit(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ARCHE_AUTH_MODE", "open")
    monkeypatch.setenv("ARCHE_WORKSPACE_ALLOW", "builtin")
    monkeypatch.setenv("ARCHE_WORKSPACE_MAX_SOCKETS", "1")
    app = create_app(build_engine(workspace=WorkspaceApi(sandbox=LocalShell())))
    with TestClient(app, backend_options={"use_uvloop": True}) as api:
        ticket = api.post("/api/workspace/tickets").json()["ticket"]
        with socket(api) as ws1:
            ws1.send_json({"ticket": ticket})
            # Reusing the same ticket must be refused (1008).
            with socket(api) as ws_reuse:
                ws_reuse.send_json({"ticket": ticket})
                closed = ws_reuse.receive()
                assert closed["type"] == "websocket.close" and closed["code"] == 1008
            # Second concurrent socket with a fresh ticket hits max_sockets=1 (1013).
            ticket2 = api.post("/api/workspace/tickets").json()["ticket"]
            with socket(api) as ws2:
                ws2.send_json({"ticket": ticket2})
                closed = ws2.receive()
                assert closed["type"] == "websocket.close" and closed["code"] == 1013


def test_project_jobs_persistence_concurrency_limit_and_structured_logging(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ARCHE_AUTH_MODE", "open")
    monkeypatch.setenv("ARCHE_WORKSPACE_ALLOW", "builtin")
    monkeypatch.setenv("ARCHE_DB_PATH", ":memory:")
    monkeypatch.setenv("ARCHE_PROJECT_MAX_CONCURRENT_JOBS", "1")
    (tmp_path / ".bash_profile").write_text("nix() { :; }\n")

    sink = MemorySink()
    ws_api = WorkspaceApi(sandbox=LocalShell())
    proj_api = ProjectApi()
    engine = build_engine(workspace=ws_api, project=proj_api)

    # Stub type_line so this test runs deterministically without requiring local tmux.
    async def fake_type_line(owner: str, box: str, key: str, line: str) -> str:
        return f"nixws-fake-{key}"

    ws_api.service.type_line = fake_type_line  # type: ignore[method-assign]

    async def has_agent(owner: str, box: str) -> bool:  # jobs are followed only with the agent
        return True

    proj_api._service._has_agent = has_agent  # type: ignore[method-assign]
    # Attach memory sink to root logger to verify structured events.
    root_log = Logger("test", sinks=[sink])
    app = create_app(engine)
    ws_api.service.attach_logger(root_log.child("workspace"))
    proj_api._service.attach_logger(root_log.child("project"))

    with TestClient(app, backend_options={"use_uvloop": True}) as api:
        made = api.post("/api/projects", json={"name": "jobdemo", "template": "shell"})
        assert made.status_code == 201

        first = api.post("/api/projects/jobdemo/run", json={"action": "update"})
        assert first.status_code == 202
        job_id = first.json()["job_id"]
        assert job_id

        # Second concurrent job is refused with 429 while first is still running.
        blocked = api.post("/api/projects/jobdemo/run", json={"action": "check"})
        assert blocked.status_code == 429

        jobs = api.get("/api/projects/jobdemo/jobs").json()
        assert len(jobs) == 1 and jobs[0]["id"] == job_id and jobs[0]["status"] == "running"

        one = api.get(f"/api/projects/jobdemo/jobs/{job_id}").json()
        assert one["action"] == "update"

        cancelled = api.post(f"/api/projects/jobdemo/jobs/{job_id}/cancel", json={})
        assert (
            cancelled.status_code == 200 and cancelled.json()["status"] == JobStatus.CANCELLED.value
        )

        # Now another job is permitted.
        allowed = api.post("/api/projects/jobdemo/run", json={"action": "show"})
        assert allowed.status_code == 202

        messages = [r.message for r in sink.records]
        assert "project.create" in messages
        assert "project.job.start" in messages
        assert "project.job.cancel" in messages
        assert "sandbox.start" in messages
    assert json.dumps(one)  # response is cleanly JSON-serializable
    assert LogApi is not None
