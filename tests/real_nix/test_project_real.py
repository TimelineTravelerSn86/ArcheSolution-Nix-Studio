"""A flake project against a real Nix: inspect it, then build it in its terminal.

The flake has no inputs, so nothing is downloaded.
"""

import os
import shutil
import subprocess
import time

import pytest
from fastapi.testclient import TestClient

from nixstudio.app import build_engine, create_app
from nixstudio.workspace import WorkspaceApi

pytestmark = [
    pytest.mark.real_nix,
    pytest.mark.skipif(
        shutil.which("nix") is None or shutil.which("tmux") is None, reason="needs nix and tmux"
    ),
]


class LocalShell:
    """The sandbox as plain local processes: everything but Docker is real."""

    def available(self):
        return True

    def exec_argv(self, owner, box, *flags):
        return ["env", "TERM=xterm-256color"]

    async def start(self, owner, box):
        pass

    async def stop(self, owner, box):
        pass

    async def boxes(self, owner):
        return []


def kill_tmux():
    subprocess.run(["tmux", "-L", "nixws", "kill-server"], capture_output=True)


FLAKE = """{
  description = "demo";
  outputs = { self }:
    let system = builtins.currentSystem or "x86_64-linux"; in {
      packages.x86_64-linux.default = derivation {
        name = "demo";
        system = "x86_64-linux";
        builder = "/bin/sh";
        args = [ "-c" "echo built-here > $out" ];
      };
    };
}
"""


def test_inspect_and_build(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ARCHE_AUTH_MODE", "open")
    monkeypatch.setenv("ARCHE_WORKSPACE_ALLOW", "builtin")
    extra = "\nexperimental-features = nix-command flakes\nsandbox = false"
    monkeypatch.setenv("NIX_CONFIG", os.environ.get("NIX_CONFIG", "") + extra)
    (tmp_path / "projects/demo").mkdir(parents=True)
    (tmp_path / "projects/demo/flake.nix").write_text(FLAKE)
    kill_tmux()
    app = create_app(build_engine(workspace=WorkspaceApi(sandbox=LocalShell())))
    try:
        with TestClient(app, backend_options={"use_uvloop": True}) as api:
            found = api.post("/api/projects/demo/inspect", json={})
            assert found.status_code == 200, found.text
            assert found.json()["description"] == "demo"
            assert [o["name"] for o in found.json()["outputs"]] == ["default"]
            assert api.post("/api/projects/demo/run", json={"action": "build"}).status_code == 202
            result = tmp_path / "projects/demo/result"
            for _ in range(100):
                if result.exists():
                    break
                time.sleep(0.2)
            assert result.read_text() == "built-here\n"
            broken = tmp_path / "projects/demo/flake.nix"
            broken.write_text("{ outputs = _: { packages = missingName; }; }")
            failed = api.post("/api/projects/demo/inspect", json={})
            assert failed.status_code == 422 and "missingName" in failed.json()["detail"]
    finally:
        kill_tmux()
