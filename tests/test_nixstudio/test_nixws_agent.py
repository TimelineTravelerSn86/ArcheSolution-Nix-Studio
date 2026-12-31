"""Direct unit tests for the standalone zero-dependency ``deploy/sandbox/nixws_agent.py``."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

AGENT_PATH = Path(__file__).resolve().parents[2] / "deploy" / "sandbox" / "nixws_agent.py"


def _call_agent(home: Path, payload: dict, *, strict_home: bool = True) -> dict:
    env = {
        **os.environ,
        "HOME": str(home),
        "NIXWS_STRICT_HOME": "1" if strict_home else "0",
    }
    proc = subprocess.run(
        [sys.executable, str(AGENT_PATH)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )
    return json.loads(proc.stdout)


def test_ping_and_file_crud_with_path_traversal_protection(tmp_path):
    ping = _call_agent(tmp_path, {"op": "ping"})
    assert ping["ok"] is True and ping["data"]["home"] == str(tmp_path.resolve())

    wrote = _call_agent(tmp_path, {"op": "file-write", "path": "notes/a.txt", "content": "hello"})
    assert wrote["ok"] is True and wrote["data"]["bytes"] == 5

    listed = _call_agent(tmp_path, {"op": "file-list", "path": "notes"})
    assert listed["ok"] is True and listed["data"]["entries"] == ["a.txt"]

    read = _call_agent(tmp_path, {"op": "file-read", "path": "notes/a.txt"})
    assert read["ok"] is True and read["data"]["content"] == "hello" and not read["data"]["binary"]

    # Refuse overwrite on rename.
    _call_agent(tmp_path, {"op": "file-write", "path": "notes/b.txt", "content": "keep"})
    clash = _call_agent(tmp_path, {"op": "file-rename", "path": "notes/a.txt", "to": "notes/b.txt"})
    assert clash["ok"] is False and clash["code"] == "exists"

    renamed = _call_agent(
        tmp_path, {"op": "file-rename", "path": "notes/a.txt", "to": "notes/c.txt"}
    )
    assert renamed["ok"] is True

    # Refuse directory deletion.
    dir_del = _call_agent(tmp_path, {"op": "file-delete", "path": "notes"})
    assert dir_del["ok"] is False and dir_del["code"] == "invalid"

    # Refuse traversal outside HOME.
    escape = _call_agent(tmp_path, {"op": "file-read", "path": "../../etc/passwd"})
    assert escape["ok"] is False and escape["code"] == "invalid"

    # Binary detection.
    (tmp_path / "bin.dat").write_bytes(b"abc\x00def")
    binary = _call_agent(tmp_path, {"op": "file-read", "path": "bin.dat"})
    assert binary["ok"] is True and binary["data"]["binary"] is True

    deleted = _call_agent(tmp_path, {"op": "file-delete", "path": "notes/c.txt"})
    assert deleted["ok"] is True and not (tmp_path / "notes/c.txt").exists()


def test_project_crud_single_round_trip_and_per_project_result(tmp_path):
    created = _call_agent(
        tmp_path,
        {
            "op": "project-create",
            "name": "alpha",
            "files": [{"path": "flake.nix", "content": "{ }"}],
        },
    )
    assert created["ok"] is True
    assert created["data"]["status"] == "created"
    assert created["data"]["names"] == ["alpha"]

    dup = _call_agent(
        tmp_path,
        {
            "op": "project-create",
            "name": "alpha",
            "files": [{"path": "flake.nix", "content": "{}"}],
        },
    )
    assert dup["ok"] is True and dup["data"]["status"] == "exists"

    _call_agent(
        tmp_path,
        {"op": "project-create", "name": "beta", "files": [{"path": "flake.nix", "content": "{}"}]},
    )

    # Create a build result only inside alpha.
    target = tmp_path / "store-alpha.bin"
    target.write_bytes(b"alpha-artifact")
    (tmp_path / "projects/alpha/result").symlink_to(target)

    info_alpha = _call_agent(tmp_path, {"op": "project-result-info", "name": "alpha"})
    assert info_alpha["ok"] is True and info_alpha["data"]["status"] == "ok"
    assert info_alpha["data"]["kind"] == "file" and info_alpha["data"]["size"] == 14

    info_beta = _call_agent(tmp_path, {"op": "project-result-info", "name": "beta"})
    assert info_beta["ok"] is True and info_beta["data"]["status"] == "missing"

    env = {**os.environ, "HOME": str(tmp_path)}
    arch = subprocess.run(
        [sys.executable, str(AGENT_PATH), "stream", "archive", "alpha"],
        capture_output=True,
        env=env,
        check=True,
    )
    with tarfile.open(fileobj=io.BytesIO(arch.stdout)) as tf:
        names = tf.getnames()
    assert "alpha/flake.nix" in names and "alpha/result" not in names

    res = subprocess.run(
        [sys.executable, str(AGENT_PATH), "stream", "result", "alpha"],
        capture_output=True,
        env=env,
        check=True,
    )
    assert res.stdout == b"alpha-artifact"

    renamed = _call_agent(tmp_path, {"op": "project-rename", "name": "beta", "to": "gamma"})
    assert renamed["ok"] is True and renamed["data"]["status"] == "renamed"
    assert _call_agent(tmp_path, {"op": "project-list"})["data"]["names"] == ["alpha", "gamma"]

    deleted = _call_agent(tmp_path, {"op": "project-delete", "name": "gamma"})
    assert deleted["ok"] is True and deleted["data"]["status"] == "deleted"


def test_run_job_records_exit_code_log_tail_and_store_path(tmp_path):
    _call_agent(
        tmp_path,
        {"op": "project-create", "name": "demo", "files": [{"path": "flake.nix", "content": "{}"}]},
    )
    job_id = "0123456789abcdef01234567"
    cwd = tmp_path / "projects" / "demo"
    env = {**os.environ, "HOME": str(tmp_path)}
    proc = subprocess.run(
        [
            sys.executable,
            str(AGENT_PATH),
            "run-job",
            job_id,
            "demo",
            "build",
            str(cwd),
            "--",
            sys.executable,
            "-c",
            "import pathlib; pathlib.Path('result').write_text('ok'); print('build-output')",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0
    assert "build-output" in proc.stdout

    status = _call_agent(tmp_path, {"op": "job-status", "job_id": job_id})
    assert status["ok"] is True
    data = status["data"]
    assert data["status"] == "succeeded"
    assert data["exit_code"] == 0
    assert "build-output" in data["log_tail"]
    assert data["store_path"].endswith("/projects/demo/result")


@pytest.mark.parametrize("bad", ["../evil", "UPPER", "a" * 50, ""])
def test_agent_rejects_invalid_project_names(tmp_path, bad):
    res = _call_agent(tmp_path, {"op": "project-delete", "name": bad})
    assert res["ok"] is False and res["code"] == "invalid"


def test_agent_imports_cleanly_as_module():
    spec = importlib.util.spec_from_file_location("nixws_agent", AGENT_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert hasattr(mod, "main")
