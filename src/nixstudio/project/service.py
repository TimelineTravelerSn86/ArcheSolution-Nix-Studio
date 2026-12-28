"""Flake projects in a person's sandbox: create, import, inspect and run them.

A project is a folder of ``~/projects`` with a ``flake.nix``. Anything that takes long is typed
into a terminal session of the project, so its output is live, Ctrl+C stops it, and it keeps
running when the page is closed.
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import AsyncGenerator
from typing import Any
from urllib.parse import urlsplit

from nixstudio.project.errors import (
    InvalidProjectError,
    ProjectExistsError,
    ProjectInspectError,
    ProjectNotFoundError,
)
from nixstudio.project.models import (
    Action,
    Details,
    Input,
    Match,
    Output,
    Problem,
    Started,
    Template,
)
from nixstudio.project.properties import ProjectConfig
from nixstudio.project.search import OPTIONS, PACKAGES
from nixstudio.project.templates import TEMPLATES
from nixstudio.workspace.errors import LimitError, ServerFullError
from nixstudio.workspace.protocols import WorkspaceProtocol

_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
# Output names are typed into a terminal, so nothing outside this is offered or accepted.
_OUTPUT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_+'-]{0,79}")
_KINDS = ("packages", "devShells", "apps", "checks")
_BRANCH = re.compile(r"[A-Za-z0-9._-]{1,80}")
_SET = re.compile(r"([A-Za-z_][A-Za-z0-9_]{0,39})?")  # a package set, e.g. python3Packages
_WORD = re.compile(r"[a-z0-9_+-]{2,40}")
_OPTION = re.compile(r"[a-z0-9_.-]{2,60}")
_AT = re.compile(r"\bat [^\n]*?:(\d+):(\d+):")
_SLOW = 280  # seconds: enough for the first download of nixpkgs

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
_REMOVE = """[ -d "$HOME/projects/$1" ] || { echo missing; exit 0; }
rm -rf -- "$HOME/projects/$1"
"""
_RENAME = """cd "$HOME/projects" 2>/dev/null && [ -d "$1" ] || { echo missing; exit 0; }
[ -e "$2" ] && { echo exists; exit 0; }
mv -- "$1" "$2"
"""
# For each file that does not parse: its path, RS, what Nix said, US.
_PARSE = """cd "$HOME/projects/$1" 2>/dev/null || { echo missing; exit 0; }
find . -name '*.nix' -type f -not -path './.git/*' | head -n 100 | while IFS= read -r f; do
    said=$(nix-instantiate --parse "$f" 2>&1 >/dev/null) ||
        printf '%s\\036%s\\037' "${f#./}" "$said"
done"""
# $2 is a function of the package set; "nixpkgs" is the one this project locks.
_SEARCH = """cd "$HOME/projects/$1" 2>/dev/null || { echo missing; exit 0; }
system=$(nix eval --impure --raw --expr builtins.currentSystem) || exit 1
nix eval --json --inputs-from . "nixpkgs#legacyPackages.$system" --apply "$2"
"""
_ARCHIVE = 'tar -C "$HOME/projects" --exclude=result -czf - -- "$1"'
_RESULT = """[ -e "$HOME/result" ] || { echo missing; exit 0; }
t=$(readlink -f "$HOME/result")
size=$(du -sLb "$t" 2>/dev/null | cut -f1)
if [ -d "$t" ]; then echo "dir $size ${t##*/}"; else echo "file $size ${t##*/}"; fi"""
_SEND = """r="$HOME/result"
if [ -d "$r" ]; then tar -C "$r/" -czhf - .; else cat "$r"; fi"""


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

    async def _script(
        self, owner: str, box: str, script: str, *args: str, timeout: int = 90
    ) -> str:
        try:
            command = ["bash", "-c", script, "bash", *args]
            return await self._boxes.execute(owner, box, command, timeout=timeout)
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
            out = await self._script(owner, box, _INSPECT, name, timeout=_SLOW)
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
            Action.LINT: (
                "nix run --inputs-from . nixpkgs#statix -- check . ; "
                "nix run --inputs-from . nixpkgs#deadnix -- ."
            ),
            Action.EVALUATE: "nix build --dry-run "
            + shlex.quote(f".#nixosConfigurations.{output}.config.system.build.toplevel"),
        }[action]
        return await self._type(owner, box, name, f"cd ~/projects/{name} && {command}")

    async def delete(self, owner: str, box: str, name: str) -> None:
        _check_name(name)
        _check_done(name, await self._script(owner, box, _REMOVE, name))

    async def rename(self, owner: str, box: str, name: str, to: str) -> None:
        _check_name(name)
        _check_name(to)
        _check_done(name, await self._script(owner, box, _RENAME, name, to), to)

    async def problems(self, owner: str, box: str, name: str) -> list[Problem]:
        """Syntax errors and undefined names, which Nix finds without building anything."""
        _check_name(name)
        out = await self._script(owner, box, _PARSE, name)
        _check_done(name, out)
        found = []
        for record in out.split("\x1f"):
            file, mark, said = record.partition("\x1e")
            if not mark:
                continue
            lines = said.strip().splitlines() or [""]
            first = next((s for s in lines if s.lstrip().startswith("error:")), lines[0])
            at = _AT.search(said)
            line, column = (int(at[1]), int(at[2])) if at else (0, 0)
            found.append(Problem(file, line, column, first.strip().removeprefix("error: ")))
        return found

    async def search(self, owner: str, box: str, name: str, kind: str, term: str) -> list[Match]:
        _check_name(name)
        prefix = ""
        if kind == "packages":
            prefix, _, word = term.strip().rpartition(".")
            word = word.lower()
            if not _SET.fullmatch(prefix) or not _WORD.fullmatch(word):
                raise InvalidProjectError("give a name such as git or python3Packages.rich")
            base = f"pkgs.{prefix} or {{ }}" if prefix else "pkgs"
            function = PACKAGES.replace("@term@", word).replace("@base@", base)
        elif kind == "options":
            word = term.strip().lower()
            if not _OPTION.fullmatch(word):
                raise InvalidProjectError("search for part of an option name, such as openssh")
            function = OPTIONS.replace("@term@", word)
        else:
            raise InvalidProjectError("search packages or options")
        try:
            out = await self._script(owner, box, _SEARCH, name, function, timeout=_SLOW)
        except ServerFullError:
            raise
        except LimitError as error:
            raise ProjectInspectError(str(error)) from error
        _check_done(name, out)
        head = f"{prefix}." if prefix else ""
        try:
            return [
                Match(head + m["name"], str(m["version"]), str(m["description"]).strip()[:400])
                for m in json.loads(out)
            ]
        except (ValueError, KeyError, TypeError) as error:
            raise ProjectInspectError("Nix answered in a form that was not understood") from error

    async def download(
        self, owner: str, box: str, name: str, what: str
    ) -> tuple[str, AsyncGenerator[bytes]]:
        """A file name and its bytes: the project's source, or the last build's result."""
        _check_name(name)
        if what == "source":
            if name not in await self.names(owner, box):
                raise ProjectNotFoundError(f"there is no flake.nix in ~/projects/{name}")
            command, filename = ["bash", "-c", _ARCHIVE, "bash", name], f"{name}.tar.gz"
        elif what == "result":
            said = (await self._script(owner, box, _RESULT)).split()
            if said[:1] == ["missing"] or len(said) != 3:
                raise ProjectNotFoundError("nothing has been built yet: press Build first")
            kind, size, store = said
            if int(size) > self._config.download_mb * 2**20:
                raise LimitError(
                    f"the result is {int(size) // 2**20} MiB; "
                    f"downloads stop at {self._config.download_mb} MiB"
                )
            label = re.sub(r"^[a-z0-9]{32}-", "", store)
            filename = re.sub(r"[^A-Za-z0-9._+-]", "-", label) or "result"
            filename += ".tar.gz" if kind == "dir" else ""
            command = ["bash", "-c", _SEND]
        else:
            raise InvalidProjectError("download the source or the result")
        limit = self._config.download_mb * 2**20
        return filename, self._boxes.download(owner, box, command, limit)

    async def _type(self, owner: str, box: str, name: str, command: str) -> Started:
        try:
            session = await self._boxes.type_line(owner, box, f"project-{name}", command)
        except KeyError:
            raise ProjectNotFoundError("no such sandbox") from None
        return Started(session, command)


def _check_name(name: str) -> None:
    if not _NAME.fullmatch(name):
        raise InvalidProjectError("use 1-40 lowercase letters, digits or hyphens")


def _check_done(name: str, out: str, taken: str = "") -> None:
    if out.strip() == "missing":
        raise ProjectNotFoundError(f"there is no project in ~/projects/{name}")
    if out.strip() == "exists":
        raise ProjectExistsError(f"a project called {taken or name} already exists")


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
    outputs += tuple(
        Output("nixosConfigurations", key, "")
        for key, value in show.get("nixosConfigurations", {}).items()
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
