"""Notebook cells when the sandbox is on a worker: the same output, errors and stop."""

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
import uvicorn
from test_workspace import LocalShell

from nixstudio.runner import CellKind, RunRequest
from nixstudio.runner.models import Limits
from nixstudio.worker import WorkerConfig, WorkerService, create_worker_app
from nixstudio.workspace.adapters.worker import RemoteWorkerSandbox
from nixstudio.workspace.cell_runner import CellRunner
from nixstudio.workspace.errors import LimitError
from nixstudio.workspace.properties import WorkspaceConfig
from nixstudio.workspace.service import WorkspaceService


@pytest.fixture
def worker_url(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    settings = SimpleNamespace(worker_token="secret")
    app = create_worker_app(WorkerService(WorkerConfig(settings), sandbox=LocalShell()))
    server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.01)
    yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    server.should_exit = True
    thread.join(timeout=10)


def runner(url):
    config = WorkspaceConfig(
        SimpleNamespace(workspace_worker_url=url, workspace_worker_token="secret")
    )
    return CellRunner(WorkspaceService(config, sandbox=RemoteWorkerSandbox(config)), "u", "n")


def test_output_errors_and_exit_code_come_back(worker_url):
    request = RunRequest("echo out; echo err >&2; exit 3", CellKind.BASH)
    done = asyncio.run(runner(worker_url).run(request, Limits(30, 10_000)))
    assert (done.stdout, done.exit_code) == ("out\n", 3), done.stderr
    assert "err" in done.stderr


def test_output_is_live_and_stop_reaches_the_worker(worker_url, tmp_path):
    marker = tmp_path / "finished"

    async def story():
        seen, started = [], asyncio.Event()

        def emit(stream, text):
            seen.append((stream, text))
            started.set()

        request = RunRequest(f"echo one; sleep 3; touch {marker}", CellKind.BASH)
        task = asyncio.create_task(runner(worker_url).run_live(request, Limits(30, 10_000), emit))
        await asyncio.wait_for(started.wait(), 10)
        assert seen == [("stdout", "one\n")] and not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(3.5)
        assert not marker.exists()

    asyncio.run(story())


def test_a_failing_command_is_the_same_error_as_a_local_one(worker_url):
    """A stopped tmux server is a failed command, which callers tolerate as ``LimitError``."""
    config = WorkspaceConfig(
        SimpleNamespace(workspace_worker_url=worker_url, workspace_worker_token="secret")
    )
    remote = RemoteWorkerSandbox(config)
    with pytest.raises(LimitError, match="nothing here"):
        asyncio.run(remote.execute("u", "main", ["bash", "-c", "echo nothing here >&2; exit 1"]))
