"""Flake projects: templates, what Nix says about a flake, and commands typed into a terminal."""

import shutil
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_workspace import LocalShell, attach, fresh_tmux, read_until, socket  # noqa: F401

from arche.audit import audit_source
from arche.core import conformance
from arche.engine import Engine
from nixstudio import project
from nixstudio.app import build_engine, create_app
from nixstudio.project import ProjectApi, ProjectProtocol
from nixstudio.project.service import _details
from nixstudio.workspace import WorkspaceApi

needs_tools = pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux")


def client(monkeypatch, tmp_path, allow="builtin"):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ARCHE_AUTH_MODE", "open")
    monkeypatch.setenv("ARCHE_WORKSPACE_ALLOW", allow)
    app = create_app(build_engine(workspace=WorkspaceApi(sandbox=LocalShell())))
    return TestClient(app, backend_options={"use_uvloop": True})


def test_the_module_honours_its_contract_and_anatomy():
    engine = Engine(contracts="enforce").use(ProjectApi())
    engine.wire()
    assert conformance(ProjectProtocol, engine.get(ProjectProtocol)) == ()
    assert audit_source(Path(project.__file__).parent).passes(strict=True)


def test_create_and_list(monkeypatch, tmp_path):
    with client(monkeypatch, tmp_path) as api:
        ids = [t["id"] for t in api.get("/api/projects/templates").json()]
        assert ids == ["shell", "tool", "python", "nixos", "image"]
        assert api.get("/api/projects").json() == []
        made = api.post("/api/projects", json={"name": "demo", "template": "tool"})
        assert made.status_code == 201 and made.json() == ["demo"], made.text
        flake = (tmp_path / "projects/demo/flake.nix").read_text()
        assert "NixOS/nixpkgs/nixos-26.11" in flake and "@nixpkgs@" not in flake
        assert (tmp_path / "projects/demo/hello.sh").read_text().startswith("echo")
        again = api.post("/api/projects", json={"name": "demo", "template": "tool"})
        assert again.status_code == 409


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("", {"name": "../x", "template": "tool"}),
        ("", {"name": "ok", "template": "nothing"}),
        ("/import", {"name": "ok", "url": "file:///etc"}),
        ("/import", {"name": "ok", "url": "https://user:secret@example.com/r"}),
        ("/import", {"name": "ok", "url": "https://example.com/r\nrm -rf ~"}),
        ("/demo/run", {"action": "build", "output": "x\x15rm"}),
        ("/demo/run", {"action": "build", "output": "a b"}),
    ],
)
def test_nothing_unsafe_is_accepted(monkeypatch, tmp_path, path, body):
    with client(monkeypatch, tmp_path) as api:
        assert api.post(f"/api/projects{path}", json=body).status_code == 422


def test_missing_things_and_accounts_without_a_workspace(monkeypatch, tmp_path):
    with client(monkeypatch, tmp_path) as api:
        assert api.post("/api/projects/none/inspect", json={}).status_code == 404
        assert api.post("/api/projects/none/run", json={"action": "check"}).status_code == 404
    with client(monkeypatch, tmp_path, allow="github") as api:
        assert api.get("/api/projects").status_code == 403


@needs_tools
def test_an_action_is_typed_into_the_project_terminal(monkeypatch, tmp_path):
    # a stand-in for nix, so this is about typing and not about the network
    (tmp_path / ".bash_profile").write_text("nix() { :; }\n")
    with client(monkeypatch, tmp_path) as api:
        api.post("/api/projects", json={"name": "demo", "template": "shell"})
        first = api.post("/api/projects/demo/run", json={"action": "update"})
        assert first.status_code == 202, first.text
        assert first.json()["command"] == "cd ~/projects/demo && nix flake update"
        time.sleep(1)  # let the shell finish the first one
        again = api.post("/api/projects/demo/run", json={"action": "build"}).json()
        assert again["session"] == first.json()["session"]  # one terminal per project
        assert len(api.get("/api/workspace/sessions").json()) == 1
        with socket(api) as ws:
            attach(api, ws, session=again["session"])
            read_until(ws, b"nix flake update")


def test_outputs_and_inputs_are_read_from_what_nix_says():
    show = {
        "packages": {"x86_64-linux": {"default": {"type": "derivation", "name": "a-1"}}},
        "devShells": {
            "aarch64-linux": {"default": {}},
            "x86_64-linux": {"bad name": {"type": "x"}},
        },
        "formatter": {"x86_64-linux": {"type": "derivation"}},
    }
    metadata = {
        "description": "d",
        "locks": {
            "root": "root",
            "nodes": {
                "root": {"inputs": {"nixpkgs": "nixpkgs", "same": ["nixpkgs"]}},
                "nixpkgs": {
                    "locked": {"rev": "abc", "lastModified": 7},
                    "original": {"type": "github", "owner": "NixOS", "repo": "nixpkgs"},
                },
            },
        },
    }
    details = _details("demo", "x86_64-linux", show, metadata)
    assert [(o.kind, o.name, o.title) for o in details.outputs] == [("packages", "default", "a-1")]
    assert [(i.name, i.source, i.revision) for i in details.inputs] == [
        ("nixpkgs", "github:NixOS/nixpkgs", "abc")
    ]
    assert details.formatter
