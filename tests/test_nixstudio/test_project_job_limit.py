"""The limit on running jobs must only ever count jobs that can still end."""

import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from nixstudio.project import ProjectConfig, ProjectService
from nixstudio.project import service as project_service
from nixstudio.project.errors import ProjectJobLimitError
from nixstudio.project.models import Action

AGENT = Path(__file__).resolve().parents[2] / "deploy" / "sandbox" / "nixws_agent.py"


class Terminal:
    """A sandbox without the agent: commands are typed and nothing reports back."""

    async def execute(self, owner, box, command, stdin=b"", timeout=90):
        return "demo\n"

    async def type_line(self, owner, box, key, line):
        return "session"


class Followed(Terminal):
    status = "running"

    async def agent(self, owner, box, request, timeout=90):
        if request["op"] == "ping":
            return {"ok": True}
        if request["op"] == "project-list":
            return {"ok": True, "data": {"names": ["demo"]}}
        return {"ok": True, "data": {"status": self.status, "finished_at": time.time()}}


def build(projects, action=Action.BUILD):
    return asyncio.run(projects.run("u", "main", "demo", action, "default"))


def test_a_sandbox_without_the_agent_is_never_locked_out():
    projects = ProjectService(ProjectConfig(None), Terminal())
    assert [build(projects).job_id for _ in range(6)] == [None] * 6


def test_run_and_open_shell_do_not_take_a_slot():
    projects = ProjectService(ProjectConfig(None), Followed())
    for _ in range(6):
        assert build(projects, Action.DEVELOP).job_id is None


def test_a_finished_job_gives_up_its_place():
    workspaces = Followed()
    projects = ProjectService(ProjectConfig(None), workspaces)
    build(projects), build(projects)
    with pytest.raises(ProjectJobLimitError):
        build(projects)
    workspaces.status = "succeeded"  # nobody listed the jobs; the next run has to ask
    assert build(projects).job_id


def test_a_job_the_sandbox_never_heard_of_is_given_up(monkeypatch):
    workspaces = Followed()
    workspaces.status = "missing"
    projects = ProjectService(ProjectConfig(None), workspaces)
    build(projects), build(projects)
    with pytest.raises(ProjectJobLimitError):
        build(projects)  # it may still be about to start
    monkeypatch.setattr(project_service, "_LOST_AFTER", 0)
    assert build(projects).job_id


def test_ctrl_c_ends_the_command_and_not_only_the_agent(tmp_path):
    job, pid_file = "a" * 24, tmp_path / "pid"
    script = f"echo $$ >{pid_file}; exec sleep 30"
    agent = subprocess.Popen(
        [sys.executable, str(AGENT), "run-job", job, "demo", "check", str(tmp_path)]
        + ["--", "sh", "-c", script],
        env={**os.environ, "HOME": str(tmp_path)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        for _ in range(100):
            if pid_file.exists() and pid_file.read_text().strip():
                break
            time.sleep(0.05)
        command = int(pid_file.read_text())
        os.killpg(agent.pid, signal.SIGINT)  # what a terminal does on Ctrl+C
        assert agent.wait(timeout=15) == 130
        with pytest.raises(ProcessLookupError):
            os.kill(command, 0)
        meta = next(tmp_path.rglob(f"{job}.json"))
        assert json.loads(meta.read_text())["status"] == "cancelled"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(agent.pid, signal.SIGKILL)


def test_search_does_not_use_sqlite_tables_on_another_database():
    from nixstudio.notebooks.store import SqliteNotebookStore

    class Postgres:
        dialect = "postgres"

        def transaction(self):
            raise AssertionError("no SQLite statement may be sent")

    assert SqliteNotebookStore(Postgres()).prepare() is False
