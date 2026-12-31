"""Search, problems, rename, delete and downloads of flake projects."""

import asyncio
import io
import json
import tarfile

import pytest
from test_project import client
from test_workspace import fresh_tmux  # noqa: F401

from nixstudio.project import (
    InvalidProjectError,
    ProjectConfig,
    ProjectNotFoundError,
    ProjectService,
)


class Answers:
    """A workspace that only records what it is asked and answers as told."""

    def __init__(self, answer):
        self.answer, self.asked = answer, []

    async def execute(self, owner, box, command, stdin=b"", timeout=90):
        self.asked.append(command)
        return self.answer


def service(answer=""):
    workspaces = Answers(answer)
    return ProjectService(ProjectConfig(None), workspaces), workspaces


def test_package_search_names_the_set_and_the_word():
    found = json.dumps([{"name": "rich", "version": "14", "description": " text "}])
    projects, workspaces = service(found)
    matches = asyncio.run(projects.search("u", "main", "demo", "packages", "python3Packages.Rich"))
    assert [(m.name, m.version, m.description) for m in matches] == [
        ("python3Packages.rich", "14", "text")
    ]
    function = workspaces.asked[0][-1]
    assert 'term = "rich"' in function and "base = pkgs.python3Packages or { };" in function
    assert "@" not in function


@pytest.mark.parametrize(
    ("kind", "term"),
    [
        ("packages", 'a"; x'),
        ("packages", "${abort}"),
        ("packages", "a b.git"),
        ("packages", "g"),
        ("options", 'x"+'),
        ("files", "git"),
    ],
)
def test_search_terms_cannot_carry_code(kind, term):
    projects, workspaces = service()
    with pytest.raises(InvalidProjectError):
        asyncio.run(projects.search("u", "main", "demo", kind, term))
    assert workspaces.asked == []


def test_problems_are_read_from_what_nix_says():
    said = "error: syntax error, unexpected '}'\n\n       at /root/projects/demo/a.nix:4:1:\n"
    projects, _ = service(f"a.nix\x1e{said}\x1f")
    (problem,) = asyncio.run(projects.problems("u", "main", "demo"))
    assert (problem.file, problem.line, problem.column) == ("a.nix", 4, 1)
    assert problem.message == "syntax error, unexpected '}'"
    missing, _ = service("missing\n")
    with pytest.raises(ProjectNotFoundError):
        asyncio.run(missing.problems("u", "main", "demo"))


def test_rename_and_delete(monkeypatch, tmp_path):
    with client(monkeypatch, tmp_path) as api:
        for name in ("one", "two"):
            api.post("/api/projects", json={"name": name, "template": "shell"})
        taken = api.post("/api/projects/one/rename", json={"to": "two"})
        assert taken.status_code == 409
        assert api.post("/api/projects/one/rename", json={"to": "three"}).status_code == 204
        assert api.delete("/api/projects/two").status_code == 204
        assert api.get("/api/projects").json() == ["three"]
        assert api.delete("/api/projects/two").status_code == 404


def test_files_can_be_renamed_and_deleted_but_not_overwritten(monkeypatch, tmp_path):
    with client(monkeypatch, tmp_path) as api:
        (tmp_path / "a.nix").write_text("a")
        (tmp_path / "b.nix").write_text("b")
        taken = {"path": str(tmp_path / "a.nix"), "to": str(tmp_path / "b.nix")}
        assert api.post("/api/workspace/file/rename", json=taken).status_code == 409
        free = {"path": str(tmp_path / "a.nix"), "to": str(tmp_path / "c.nix")}
        assert api.post("/api/workspace/file/rename", json=free).status_code == 204
        gone = api.delete("/api/workspace/file", params={"path": str(tmp_path / "c.nix")})
        assert gone.status_code == 204 and not (tmp_path / "c.nix").exists()
        assert (tmp_path / "b.nix").read_text() == "b"


def test_download_the_source_and_the_result(monkeypatch, tmp_path):
    with client(monkeypatch, tmp_path) as api:
        api.post("/api/projects", json={"name": "demo", "template": "tool"})
        (tmp_path / "projects/demo/result").write_text("a build link")
        source = api.get("/api/projects/demo/download")
        assert source.headers["content-disposition"] == 'attachment; filename="demo.tar.gz"'
        with tarfile.open(fileobj=io.BytesIO(source.content)) as archive:
            names = archive.getnames()
        assert "demo/flake.nix" in names and "demo/result" not in names

        none = api.get("/api/projects/demo/download", params={"what": "result"})
        assert none.status_code == 200 and none.content == b"a build link"
        out = tmp_path / ("0" * 32 + "-image.tar.gz")
        out.write_bytes(b"\x1f\x8b\x00\xff" * 1000)
        (tmp_path / "projects/demo/result").unlink()
        assert api.get("/api/projects/demo/download", params={"what": "result"}).status_code == 404
        (tmp_path / "projects/demo/result").symlink_to(out)
        # Another project's result must not leak when downloading demo's result.
        api.post("/api/projects", json={"name": "other", "template": "shell"})
        assert api.get("/api/projects/other/download", params={"what": "result"}).status_code == 404
        got = api.get("/api/projects/demo/download", params={"what": "result"})
        assert got.content == out.read_bytes()
        assert got.headers["content-disposition"] == 'attachment; filename="image.tar.gz"'


def test_a_download_over_the_limit_fails_instead_of_arriving_short(monkeypatch, tmp_path):
    monkeypatch.setenv("ARCHE_PROJECT_DOWNLOAD_MB", "1")
    with client(monkeypatch, tmp_path) as api:
        api.post("/api/projects", json={"name": "demo", "template": "shell"})
        (tmp_path / "projects/demo/result").write_bytes(bytes(3 * 2**20))
        big = api.get("/api/projects/demo/download", params={"what": "result"})
        assert big.status_code == 409 and "3 MiB" in big.json()["detail"]
