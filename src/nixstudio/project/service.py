"""Flake projects in a person's sandbox: create, import, inspect and run them.

A project is a folder of ``~/projects`` with a ``flake.nix``. Anything that takes long is typed
into a terminal session of the project, so its output is live, Ctrl+C stops it, and it keeps
running when the page is closed.
"""

from __future__ import annotations

import json
import re
import shlex
from typing import Any
from urllib.parse import urlsplit

from nixstudio.project.errors import (
    InvalidProjectError,
    ProjectExistsError,
    ProjectInspectError,
    ProjectNotFoundError,
)
from nixstudio.project.models import Action, Details, Input, Output, Started, Template
from nixstudio.project.properties import ProjectConfig
from nixstudio.project.templates import TEMPLATES
from nixstudio.workspace.errors import LimitError, ServerFullError
from nixstudio.workspace.protocols import WorkspaceProtocol

_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
# Output names are typed into a terminal, so nothing outside this is offered or accepted.
_OUTPUT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_+'-]{0,79}")
_KINDS = ("packages", "devShells", "apps", "checks")
_BRANCH = re.compile(r"[A-Za-z0-9._-]{1,80}")

_NAMES = """cd "$HOME/projects" 2>/dev/null || exit 0
for f in */flake.nix; do [ -f "$f" ] && printf '%s\\n' "${f%/flake.nix}"; done
true"""
# $1 is the folder, then pairs of path and content.
_CREATE = """d="$HOME/projects/$1"; shift
mkdir -p "$HOME/projects"
mkdir "$d" 2>/dev/null || { echo exists; exit 0; }
while [ $# -gt 1 ]; do printf %s "$2" >"$d/$1"; shift 2; done"""
# Prints three records separated by RS: the system, the outputs, the metadata.
_INSPECT = """[ -f "$HOME/projects/$1/flake.nix" ] || { echo missing; exit 0; }
cd "$HOME/projects/$1" || exit 1
nix eval --impure --raw --expr builtins.currentSystem || exit 1
printf '\\036'
nix flake show --json . || exit 1
printf '\\036'
nix flake metadata --json . || exit 1"""


class ProjectService:
    def __init__(self, config: ProjectConfig, workspaces: WorkspaceProtocol | None = None) -> None:
        self._config = config
        self._workspaces = workspaces

    def use_workspaces(self, workspaces: WorkspaceProtocol) -> None:
        self._workspaces = workspaces

    @property
    def _boxes(self) -> WorkspaceProtocol:
        if self._workspaces is None:
            raise ProjectNotFoundError("workspaces are not available here")
        return self._workspaces

    def templates(self) -> tuple[Template, ...]:
        return TEMPLATES

    async def _script(self, owner: str, box: str, script: str, *args: str) -> str:
        try:
            return await self._boxes.execute(owner, box, ["bash", "-c", script, "bash", *args])
        except KeyError:
            raise ProjectNotFoundError("no such sandbox") from None

    async def names(self, owner: str, box: str) -> list[str]:
        out = await self._script(owner, box, _NAMES)
        return sorted(n for n in out.splitlines() if _NAME.fullmatch(n))

    async def create(self, owner: str, box: str, name: str, template: str) -> None:
        _check_name(name)
        chosen = next((t for t in TEMPLATES if t.id == template), None)
        if chosen is None:
            raise InvalidProjectError("no such template")
        branch = self._config.nixpkgs
        if not _BRANCH.fullmatch(branch):
            raise InvalidProjectError("project_nixpkgs is not a branch name")
        files = [
            part
            for path, content in chosen.files
            for part in (path, content.replace("@nixpkgs@", branch))
        ]
        if (await self._script(owner, box, _CREATE, name, *files)).strip() == "exists":
            raise ProjectExistsError(f"a project called {name} already exists")

    async def clone(self, owner: str, box: str, name: str, url: str) -> Started:
        _check_name(name)
        _check_url(url)
        command = f"mkdir -p ~/projects && git clone -- {shlex.quote(url)} ~/projects/{name}"
        return await self._type(owner, box, name, command)

    async def inspect(self, owner: str, box: str, name: str) -> Details:
        _check_name(name)
        try:
            out = await self._script(owner, box, _INSPECT, name)
        except ServerFullError:
            raise
        except LimitError as error:
            raise ProjectInspectError(str(error)) from error
        if out.strip() == "missing":
            raise ProjectNotFoundError(f"there is no flake.nix in ~/projects/{name}")
        try:
            system, show, metadata = out.split("\x1e")
            return _details(name, system.strip(), json.loads(show), json.loads(metadata))
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise ProjectInspectError("Nix answered in a form that was not understood") from error

    async def run(self, owner: str, box: str, name: str, action: Action, output: str) -> Started:
        _check_name(name)
        if not _OUTPUT.fullmatch(output):
            raise InvalidProjectError("that output name is not supported")
        if name not in await self.names(owner, box):
            raise ProjectNotFoundError(f"there is no flake.nix in ~/projects/{name}")
        ref = shlex.quote(f".#{output}")
        command = {
            Action.BUILD: f'nix build -L {ref} -o "$HOME/result"',
            Action.RUN: f"nix run -L {ref}",
            Action.DEVELOP: f"nix develop {ref}",
            Action.CHECK: "nix flake check -L",
            Action.SHOW: "nix flake show",
            Action.UPDATE: "nix flake update",
            Action.FORMAT: "nix fmt",
        }[action]
        return await self._type(owner, box, name, f"cd ~/projects/{name} && {command}")

    async def _type(self, owner: str, box: str, name: str, command: str) -> Started:
        try:
            session = await self._boxes.type_line(owner, box, f"project-{name}", command)
        except KeyError:
            raise ProjectNotFoundError("no such sandbox") from None
        return Started(session, command)


def _check_name(name: str) -> None:
    if not _NAME.fullmatch(name):
        raise InvalidProjectError("use 1-40 lowercase letters, digits or hyphens")


def _check_url(url: str) -> None:
    parts = urlsplit(url)
    plain = url.isascii() and url.isprintable() and " " not in url and len(url) <= 300
    # no user or password: the command stays in the shell's history
    if not plain or parts.scheme != "https" or not parts.hostname or "@" in parts.netloc:
        raise InvalidProjectError("give an https:// address without a user name or password")


def _details(name: str, system: str, show: Any, metadata: Any) -> Details:
    outputs = tuple(
        Output(kind, key, str(value.get("name", "")))
        for kind in _KINDS
        for key, value in show.get(kind, {}).get(system, {}).items()
        if value.get("type") and _OUTPUT.fullmatch(key)
    )
    locks = metadata.get("locks", {})
    nodes = locks.get("nodes", {})
    direct = nodes.get(locks.get("root", "root"), {}).get("inputs", {})
    inputs = []
    for label, key in direct.items():
        if not isinstance(key, str):  # "follows" another input: nothing of its own to show
            continue
        node = nodes.get(key, {})
        locked, original = node.get("locked", {}), node.get("original", {})
        if "owner" in original:
            source = f"{original.get('type')}:{original['owner']}/{original.get('repo')}"
            source += f"/{original['ref']}" if "ref" in original else ""
        else:
            source = str(original.get("url") or original.get("path") or original.get("id", ""))
        modified = int(locked.get("lastModified", 0))
        inputs.append(Input(label, source, str(locked.get("rev", "")), modified))
    return Details(
        name,
        f"/root/projects/{name}",
        str(metadata.get("description", "")),
        system,
        outputs,
        tuple(inputs),
        bool(show.get("formatter", {}).get(system, {}).get("type")),
    )
