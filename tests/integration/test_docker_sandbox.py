"""End-to-end smoke tests against a real Docker container (``runsc`` or ``runc``).

Run in CI (job ``docker-sandbox``) or locally after building the sandbox image:

    docker build -t nixstudio-sandbox:latest -f deploy/sandbox/Dockerfile deploy/sandbox
    NIXWS_TEST_IMAGE=nixstudio-sandbox:latest NIXWS_TEST_RUNTIME=runc \\
        uv run pytest tests/integration/test_docker_sandbox.py -m docker -v
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from nixstudio.app import build_engine, create_app
from nixstudio.runner import CellKind, RunRequest
from nixstudio.runner.models import Limits
from nixstudio.workspace import DockerSandbox, WorkspaceApi
from nixstudio.workspace.properties import WorkspaceConfig
from nixstudio.workspace.service import CellRunner


def _ready() -> bool:
    """A daemon that answers, and the sandbox image: naming one in NIXWS_TEST_IMAGE demands it."""
    if shutil.which("docker") is None:
        return False
    checks = [["docker", "info"]]
    if "NIXWS_TEST_IMAGE" not in os.environ:
        checks.append(["docker", "image", "inspect", "nixstudio-sandbox:latest"])
    try:
        return all(
            subprocess.run(c, capture_output=True, timeout=10).returncode == 0 for c in checks
        )
    except OSError, subprocess.TimeoutExpired:
        return False


pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(not _ready(), reason="needs docker and a built sandbox image"),
]


def _sandbox_config() -> WorkspaceConfig:
    settings = SimpleNamespace(
        workspace_image=os.environ.get("NIXWS_TEST_IMAGE", "nixstudio-sandbox:latest"),
        workspace_runtime=os.environ.get("NIXWS_TEST_RUNTIME", "runsc"),
        workspace_network=os.environ.get("NIXWS_TEST_NETWORK", "nixws"),
        workspace_use_agent="auto",
        workspace_build_sandbox=False,
    )
    return WorkspaceConfig(settings)


def test_real_docker_sandbox_full_smoke(monkeypatch):
    owner = f"ci-{secrets.token_hex(6)}"
    cfg = _sandbox_config()
    sandbox = DockerSandbox(cfg)
    ws_api = WorkspaceApi(settings=SimpleNamespace(workspace_allow="builtin"), sandbox=sandbox)
    monkeypatch.setenv("ARCHE_AUTH_MODE", "open")
    monkeypatch.setenv("ARCHE_WORKSPACE_ALLOW", "builtin")
    monkeypatch.setenv("ARCHE_DB_PATH", ":memory:")

    # Ensure container & volumes are always cleaned up.
    async def cleanup():
        await ws_api.service.purge(owner)

    @contextlib.asynccontextmanager
    async def awake():
        """An idle sandbox is stopped as soon as a command ends: hold it up for direct checks."""
        await ws_api.service.enter(owner, "main")
        try:
            yield
        finally:
            await ws_api.service.leave(owner, "main")

    try:
        # 1. Start container, confirm HOME=/root and nixws-agent availability.
        async def first_contact():
            async with awake():
                home = await ws_api.service.execute(owner, "main", ["printenv", "HOME"])
                assert home.strip() == "/root"
                assert await sandbox.has_agent(owner, "main") is True
                ping = await ws_api.service.agent(owner, "main", {"op": "ping"})
                assert ping and ping["ok"] is True
                for tool in ("tmux", "jq", "statix", "deadnix"):
                    assert ping["data"][tool] is True, tool

        asyncio.run(first_contact())

        # 2. Cold Bash cell persistence across stop/start.
        runner = CellRunner(ws_api.service, owner, "persist-nb")
        r1 = asyncio.run(
            runner.run(
                RunRequest("export FOO=bar_persist; echo $FOO", CellKind.BASH), Limits(30, 10000)
            )
        )
        assert r1.exit_code == 0 and r1.stdout.strip() == "bar_persist"
        asyncio.run(sandbox.stop(owner, "main"))
        r2 = asyncio.run(runner.run(RunRequest("echo $FOO", CellKind.BASH), Limits(30, 10000)))
        assert r2.exit_code == 0 and r2.stdout.strip() == "bar_persist"

        # 3. Live cell abort kills the in-container process group.
        async def abort_check():
            # held up throughout, or stopping the idle container would end the cell by itself
            async with awake():
                seen = []
                started = asyncio.Event()

                def emit(stream, text):
                    seen.append((stream, text))
                    started.set()

                req = RunRequest("echo live; sleep 5; touch /root/should-not-exist", CellKind.BASH)
                task = asyncio.create_task(runner.run_live(req, Limits(30, 10000), emit))
                await asyncio.wait_for(started.wait(), 15)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                await asyncio.sleep(5.5)
                check = await sandbox.agent(
                    owner, "main", {"op": "file-read", "path": "should-not-exist"}
                )
                assert check and check["ok"] is False

        asyncio.run(abort_check())

        # 4. Project create, per-project result isolation, problems, and jobs via API.
        app = create_app(build_engine(workspace=ws_api))
        with TestClient(app, backend_options={"use_uvloop": True}) as api:
            assert (
                api.post("/api/projects", json={"name": "p1", "template": "tool"}).status_code
                == 201
            )
            assert (
                api.post("/api/projects", json={"name": "p2", "template": "shell"}).status_code
                == 201
            )
            # No cross-project leakage before build.
            assert (
                api.get("/api/projects/p1/download", params={"what": "result"}).status_code == 404
            )
            assert (
                api.get("/api/projects/p2/download", params={"what": "result"}).status_code == 404
            )

            # Write a broken file and verify problems detection.
            bad = api.put(
                "/api/workspace/file",
                json={"path": "projects/p2/broken.nix", "content": "{ a = ; }"},
            )
            assert bad.status_code == 204
            problems = api.post("/api/projects/p2/problems", json={}).json()
            assert any(p["file"] == "broken.nix" for p in problems)

            # Run a real project build if network is available or check job lifecycle.
            started = api.post("/api/projects/p1/run", json={"action": "show"})
            assert started.status_code == 202
            job_id = started.json()["job_id"]
            assert job_id
            # Give the terminal a moment and verify job polling returns structured state.
            deadline = time.monotonic() + 30
            status = "running"
            while time.monotonic() < deadline:
                j = api.get(f"/api/projects/p1/jobs/{job_id}").json()
                status = j["status"]
                if status != "running":
                    break
                time.sleep(0.5)
            assert status in ("succeeded", "failed", "running")
    finally:
        asyncio.run(cleanup())
