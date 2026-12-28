"""Live cell output, stopping a cell, a busy terminal and the strict build setting."""

import asyncio
from types import SimpleNamespace

import pytest
from test_project import needs_tools
from test_workspace import LocalShell, fresh_tmux  # noqa: F401

from nixstudio.runner import CellKind, RunRequest
from nixstudio.runner.models import Limits
from nixstudio.workspace import LimitError
from nixstudio.workspace.properties import WorkspaceConfig
from nixstudio.workspace.service import CellRunner, DockerSandbox, WorkspaceService


def make(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    return WorkspaceService(DockerSandbox().config, sandbox=LocalShell())


def test_output_arrives_while_the_cell_runs_and_stop_ends_it(monkeypatch, tmp_path):
    workspaces = make(monkeypatch, tmp_path)
    marker = tmp_path / "finished"

    async def story():
        seen, started = [], asyncio.Event()

        def emit(stream, text):
            seen.append((stream, text))
            started.set()

        request = RunRequest(f"echo one; sleep 3; touch {marker}", CellKind.BASH)
        runner = CellRunner(workspaces, "u", "n")
        task = asyncio.create_task(runner.run_live(request, Limits(30, 10_000), emit))
        await asyncio.wait_for(started.wait(), 10)
        assert seen == [("stdout", "one\n")] and not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(3.5)
        assert not marker.exists()  # stopped inside, not only disconnected

    asyncio.run(story())


@needs_tools
def test_nothing_is_typed_into_a_busy_terminal(monkeypatch, tmp_path):
    workspaces = make(monkeypatch, tmp_path)

    async def story():
        await workspaces.type_line("u", "main", "k", "sleep 4")
        await asyncio.sleep(1)
        with pytest.raises(LimitError, match="busy running sleep"):
            await workspaces.type_line("u", "main", "k", "echo no")
        await asyncio.sleep(4)
        await workspaces.type_line("u", "main", "k", "echo yes")
        for sid in list(workspaces.shells):
            await workspaces.close("u", sid)

    asyncio.run(story())


@pytest.mark.parametrize(
    ("runtime", "setting", "strict"),
    [("runsc", True, True), ("runsc", False, False), ("runc", True, False)],
)
def test_sandboxed_builds_need_gvisor_and_the_setting(runtime, setting, strict):
    settings = SimpleNamespace(workspace_runtime=runtime, workspace_build_sandbox=setting)
    args = " ".join(DockerSandbox(WorkspaceConfig(settings)).run_args("u1"))
    assert ("SYS_ADMIN" in args) is strict
    assert ("sandbox-fallback = false" in args) is strict
