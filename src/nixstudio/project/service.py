"""Flake projects in a person's sandbox: create, import, inspect, run, and track jobs.

A project is a folder of ``~/projects`` with a ``flake.nix``. Build outputs live per project at
``~/projects/<name>/result`` so two projects never overwrite each other's artifact. When the
sandbox image includes ``nixws-agent``, operations go through typed JSON RPC instead of shell
string interpolation, and batch actions record structured status/exit/log state in
``project_builds``.
"""

from __future__ import annotations

import contextlib
import json
import re
import secrets
import shlex
import time
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any
from urllib.parse import urlsplit

from arche.core import DeferredLogger, LogTarget
from arche.ext.database import DatabaseProtocol
from arche.telemetry import TelemetryProtocol
from nixstudio.project.errors import (
    InvalidProjectError,
    ProjectExistsError,
    ProjectInspectError,
    ProjectJobLimitError,
    ProjectNotFoundError,
)
from nixstudio.project.jobs import ProjectJobStore
from nixstudio.project.models import (
    Action,
    Details,
    Input,
    JobStatus,
    Match,
    Output,
    Problem,
    ProjectJob,
    Started,
    Template,
)
from nixstudio.project.properties import ProjectConfig
from nixstudio.project.search import OPTIONS, PACKAGES
from nixstudio.project.templates import TEMPLATES
from nixstudio.workspace.errors import LimitError, ServerFullError, WorkspaceNotFoundError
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

# Interactive commands run directly in the pane so stdin/TTY stay untouched.
_INTERACTIVE = frozenset({Action.DEVELOP, Action.RUN})
# Seconds after which a job the sandbox cannot vouch for is taken to be over.
_LOST_AFTER = 120

_NAMES = """cd "$HOME/projects" 2>/dev/null || exit 0
for f in */flake.nix; do [ -f "$f" ] && printf '%s\\n' "${f%/flake.nix}"; done
true"""
# $1 is the folder, then pairs of path and content. Prints remaining names after creation.
_CREATE = """d="$HOME/projects/$1"; shift
mkdir -p "$HOME/projects"
mkdir "$d" 2>/dev/null || { echo exists; exit 0; }
while [ $# -gt 1 ]; do printf %s "$2" >"$d/$1"; shift 2; done
cd "$HOME/projects" 2>/dev/null || exit 0
for f in */flake.nix; do [ -f "$f" ] && printf '%s\\n' "${f%/flake.nix}"; done
true"""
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
_RESULT = """r="$HOME/projects/$1/result"
[ -e "$r" ] || { echo missing; exit 0; }
t=$(readlink -f "$r")
size=$(du -sLb "$t" 2>/dev/null | cut -f1)
if [ -d "$t" ]; then echo "dir $size ${t##*/}"; else echo "file $size ${t##*/}"; fi"""
_SEND = """r="$HOME/projects/$1/result"
if [ -d "$r" ]; then tar -C "$r/" -czhf - .; else cat "$r"; fi"""


class ProjectService:
    def __init__(
        self,
        config: ProjectConfig,
        workspaces: WorkspaceProtocol | None = None,
        *,
        database: DatabaseProtocol | None = None,
    ) -> None:
        self._config = config
        self._workspaces = workspaces
        self._jobs = ProjectJobStore(database)
        self._log = DeferredLogger()
        self._job_counter: Any = None

    def use_workspaces(self, workspaces: WorkspaceProtocol) -> None:
        self._workspaces = workspaces

    def use_database(self, database: DatabaseProtocol) -> None:
        self._jobs.use_database(database)

    def attach_logger(self, logger: LogTarget) -> None:
        self._log.attach(logger)

    def use_telemetry(self, telemetry: TelemetryProtocol) -> None:
        self._job_counter = telemetry.counter(
            "nixstudio_project_jobs_total",
            "Project jobs by action and status.",
            ("action", "status"),
        )

    def _count_job(self, action: str, status: str) -> None:
        if self._job_counter is not None:
            self._job_counter.inc(action=action, status=status)

    @property
    def _boxes(self) -> WorkspaceProtocol:
        if self._workspaces is None:
            raise ProjectNotFoundError("workspaces are not available here")
        return self._workspaces

    def templates(self) -> tuple[Template, ...]:
        return TEMPLATES

    async def _agent(
        self, owner: str, box: str, request: dict[str, Any], timeout: int = 90
    ) -> dict[str, Any] | None:
        fn = getattr(self._boxes, "agent", None)
        if fn is None:
            return None
        try:
            res = await fn(owner, box, request, timeout=timeout)
            return None if res is None else dict(res)
        except KeyError, WorkspaceNotFoundError:
            raise ProjectNotFoundError("no such sandbox") from None

    async def _script(
        self, owner: str, box: str, script: str, *args: str, timeout: int = 90
    ) -> str:
        try:
            command = ["bash", "-c", script, "bash", *args]
            return await self._boxes.execute(owner, box, command, timeout=timeout)
        except KeyError, WorkspaceNotFoundError:
            raise ProjectNotFoundError("no such sandbox") from None

    async def names(self, owner: str, box: str) -> list[str]:
        res = await self._agent(owner, box, {"op": "project-list"})
        if res is not None:
            if not res.get("ok"):
                raise ProjectInspectError(str(res.get("error", "could not list projects")))
            return sorted(
                n for n in (res.get("data") or {}).get("names", []) if _NAME.fullmatch(str(n))
            )
        out = await self._script(owner, box, _NAMES)
        return sorted(n for n in out.splitlines() if _NAME.fullmatch(n))

    async def create(self, owner: str, box: str, name: str, template: str) -> None:
        await self.create_and_list(owner, box, name, template)

    async def create_and_list(self, owner: str, box: str, name: str, template: str) -> list[str]:
        """Create a project and return the updated project list in a single round-trip."""
        _check_name(name)
        chosen = next((t for t in TEMPLATES if t.id == template), None)
        if chosen is None:
            raise InvalidProjectError("no such template")
        branch = self._config.nixpkgs
        if not _BRANCH.fullmatch(branch):
            raise InvalidProjectError("project_nixpkgs is not a branch name")
        rendered = [(path, content.replace("@nixpkgs@", branch)) for path, content in chosen.files]
        started = time.monotonic()
        res = await self._agent(
            owner,
            box,
            {
                "op": "project-create",
                "name": name,
                "files": [{"path": path, "content": content} for path, content in rendered],
            },
        )
        if res is not None:
            if not res.get("ok"):
                raise InvalidProjectError(str(res.get("error", "could not create project")))
            data = res.get("data") or {}
            if data.get("status") == "exists":
                raise ProjectExistsError(f"a project called {name} already exists")
            names = sorted(n for n in data.get("names", []) if _NAME.fullmatch(str(n)))
        else:
            files = [part for pair in rendered for part in pair]
            out = await self._script(owner, box, _CREATE, name, *files)
            if out.strip() == "exists":
                raise ProjectExistsError(f"a project called {name} already exists")
            names = sorted(n for n in out.splitlines() if _NAME.fullmatch(n))
        self._log.info(
            "project.create",
            owner=owner,
            sandbox=box,
            project=name,
            template=template,
            duration_ms=round((time.monotonic() - started) * 1000, 1),
        )
        return names

    async def clone(self, owner: str, box: str, name: str, url: str) -> Started:
        _check_name(name)
        _check_url(url)
        await self._check_job_limit(owner)
        command = f"mkdir -p ~/projects && git clone -- {shlex.quote(url)} ~/projects/{name}"
        job_id = secrets.token_hex(12)
        started = await self._type(owner, box, name, command, job_id=job_id)
        await self._record_job(
            job_id, owner, box, name, "clone", "default", started.session, command
        )
        self._log.info(
            "project.clone",
            owner=owner,
            sandbox=box,
            project=name,
            job_id=job_id,
            session=started.session,
        )
        return started

    async def inspect(self, owner: str, box: str, name: str) -> Details:
        _check_name(name)
        started = time.monotonic()
        try:
            res = await self._agent(
                owner, box, {"op": "project-inspect", "name": name, "timeout": _SLOW}, timeout=_SLOW
            )
            if res is not None:
                if not res.get("ok"):
                    raise ProjectInspectError(str(res.get("error", "Nix could not read the flake")))
                data = res.get("data") or {}
                if data.get("status") == "missing":
                    raise ProjectNotFoundError(f"there is no flake.nix in ~/projects/{name}")
                details = _details(name, str(data["system"]), data["show"], data["metadata"])
            else:
                out = await self._script(owner, box, _INSPECT, name, timeout=_SLOW)
                if out.strip() == "missing":
                    raise ProjectNotFoundError(f"there is no flake.nix in ~/projects/{name}")
                system, show, metadata = out.split("\x1e")
                details = _details(name, system.strip(), json.loads(show), json.loads(metadata))
        except ServerFullError:
            raise
        except LimitError as error:
            raise ProjectInspectError(str(error)) from error
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise ProjectInspectError("Nix answered in a form that was not understood") from error
        self._log.info(
            "project.inspect",
            owner=owner,
            sandbox=box,
            project=name,
            outputs=len(details.outputs),
            duration_ms=round((time.monotonic() - started) * 1000, 1),
        )
        return details

    async def run(self, owner: str, box: str, name: str, action: Action, output: str) -> Started:
        _check_name(name)
        if not _OUTPUT.fullmatch(output):
            raise InvalidProjectError("that output name is not supported")
        async with self._awake(owner, box):
            if name not in await self.names(owner, box):
                raise ProjectNotFoundError(f"there is no flake.nix in ~/projects/{name}")
            ref = shlex.quote(f".#{output}")
            display_cmd = {
                Action.BUILD: f'nix build -L {ref} -o "$HOME/projects/{name}/result"',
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
            job_id: str | None = None
            typed_line = f"cd ~/projects/{name} && {display_cmd}"
            # Track non-interactive actions with nixws-agent run-job when available.
            # Only a job the agent follows is counted: nothing else could ever report its end.
            if action not in _INTERACTIVE and await self._has_agent(owner, box):
                await self._check_job_limit(owner)
                job_id = secrets.token_hex(12)
                inner = _job_argv(name, action, output)
                quoted = " ".join(shlex.quote(part) for part in inner)
                typed_line = (
                    f'nixws-agent run-job {job_id} {name} {action.value} "$HOME/projects/{name}" '
                    f"-- {quoted}"
                )
            started = await self._type(
                owner,
                box,
                name,
                typed_line,
                shown=f"cd ~/projects/{name} && {display_cmd}",
                job_id=job_id,
            )
        if job_id:
            await self._record_job(
                job_id, owner, box, name, action.value, output, started.session, started.command
            )
        self._log.info(
            "project.job.start",
            owner=owner,
            sandbox=box,
            project=name,
            action=action.value,
            output=output,
            job_id=job_id,
            session=started.session,
        )
        return started

    async def delete(self, owner: str, box: str, name: str) -> None:
        _check_name(name)
        res = await self._agent(owner, box, {"op": "project-delete", "name": name})
        if res is not None:
            if not res.get("ok"):
                raise InvalidProjectError(str(res.get("error", "could not delete project")))
            _check_done(name, str((res.get("data") or {}).get("status", "")))
        else:
            _check_done(name, await self._script(owner, box, _REMOVE, name))
        self._log.info("project.delete", owner=owner, sandbox=box, project=name)

    async def rename(self, owner: str, box: str, name: str, to: str) -> None:
        _check_name(name)
        _check_name(to)
        res = await self._agent(owner, box, {"op": "project-rename", "name": name, "to": to})
        if res is not None:
            if not res.get("ok"):
                raise InvalidProjectError(str(res.get("error", "could not rename project")))
            _check_done(name, str((res.get("data") or {}).get("status", "")), to)
        else:
            _check_done(name, await self._script(owner, box, _RENAME, name, to), to)
        self._log.info("project.rename", owner=owner, sandbox=box, project=name, to=to)

    async def problems(self, owner: str, box: str, name: str) -> list[Problem]:
        """Syntax errors and undefined names, which Nix finds without building anything."""
        _check_name(name)
        started = time.monotonic()
        res = await self._agent(owner, box, {"op": "project-problems", "name": name})
        if res is not None:
            if not res.get("ok"):
                raise ProjectInspectError(str(res.get("error", "could not check problems")))
            data = res.get("data") or {}
            if data.get("status") == "missing":
                raise ProjectNotFoundError(f"there is no project in ~/projects/{name}")
            found = [
                Problem(str(p["file"]), int(p["line"]), int(p["column"]), str(p["message"]))
                for p in data.get("problems", [])
            ]
        else:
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
        self._log.info(
            "project.problems",
            owner=owner,
            sandbox=box,
            project=name,
            count=len(found),
            duration_ms=round((time.monotonic() - started) * 1000, 1),
        )
        return found

    async def search(self, owner: str, box: str, name: str, kind: str, term: str) -> list[Match]:
        _check_name(name)
        started = time.monotonic()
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
            res = await self._agent(
                owner,
                box,
                {"op": "project-search", "name": name, "expr": function, "timeout": _SLOW},
                timeout=_SLOW,
            )
            if res is not None:
                if not res.get("ok"):
                    raise ProjectInspectError(str(res.get("error", "search failed")))
                data = res.get("data") or {}
                if data.get("status") == "missing":
                    raise ProjectNotFoundError(f"there is no project in ~/projects/{name}")
                raw_matches = data.get("matches", [])
            else:
                out = await self._script(owner, box, _SEARCH, name, function, timeout=_SLOW)
                _check_done(name, out)
                raw_matches = json.loads(out)
        except ServerFullError:
            raise
        except LimitError as error:
            raise ProjectInspectError(str(error)) from error
        except (ValueError, KeyError, TypeError) as error:
            raise ProjectInspectError("Nix answered in a form that was not understood") from error
        head = f"{prefix}." if prefix else ""
        matches = [
            Match(head + m["name"], str(m["version"]), str(m["description"]).strip()[:400])
            for m in raw_matches
        ]
        self._log.info(
            "project.search",
            owner=owner,
            sandbox=box,
            project=name,
            kind=kind,
            results=len(matches),
            duration_ms=round((time.monotonic() - started) * 1000, 1),
        )
        return matches

    async def download(
        self, owner: str, box: str, name: str, what: str
    ) -> tuple[str, AsyncGenerator[bytes]]:
        """A file name and its bytes: the project's source, or this project's last build result."""
        _check_name(name)
        use_agent = await self._has_agent(owner, box)
        if what == "source":
            if name not in await self.names(owner, box):
                raise ProjectNotFoundError(f"there is no flake.nix in ~/projects/{name}")
            command = (
                ["nixws-agent", "stream", "archive", name]
                if use_agent
                else ["bash", "-c", _ARCHIVE, "bash", name]
            )
            filename = f"{name}.tar.gz"
        elif what == "result":
            res = await self._agent(owner, box, {"op": "project-result-info", "name": name})
            if res is not None and res.get("ok"):
                info = res.get("data") or {}
                if info.get("status") == "missing":
                    raise ProjectNotFoundError("nothing has been built yet: press Build first")
                kind = str(info["kind"])
                size = int(info["size"])
                store = str(info["store_name"])
            else:
                said = (await self._script(owner, box, _RESULT, name)).split()
                if said[:1] == ["missing"] or len(said) != 3:
                    raise ProjectNotFoundError("nothing has been built yet: press Build first")
                kind, raw_size, store = said
                size = int(raw_size)
            if size > self._config.download_mb * 2**20:
                raise LimitError(
                    f"the result is {size // 2**20} MiB; "
                    f"downloads stop at {self._config.download_mb} MiB"
                )
            label = re.sub(r"^[a-z0-9]{32}-", "", store)
            filename = re.sub(r"[^A-Za-z0-9._+-]", "-", label) or "result"
            filename += ".tar.gz" if kind == "dir" else ""
            command = (
                ["nixws-agent", "stream", "result", name]
                if use_agent
                else ["bash", "-c", _SEND, "bash", name]
            )
        else:
            raise InvalidProjectError("download the source or the result")
        limit = self._config.download_mb * 2**20
        self._log.info("project.download", owner=owner, sandbox=box, project=name, what=what)
        return filename, self._boxes.download(owner, box, command, limit)

    async def jobs(
        self,
        owner: str,
        box: str,
        name: str,
        *,
        status: JobStatus | None = None,
        limit: int = 50,
    ) -> list[ProjectJob]:
        _check_name(name)
        items = await self._jobs.list_for_project(owner, box, name, status=status, limit=limit)
        refreshed: list[ProjectJob] = []
        for item in items:
            refreshed.append(await self._refresh_job(item))
        return refreshed

    async def job(self, owner: str, box: str, name: str, job_id: str) -> ProjectJob:
        _check_name(name)
        item = await self._jobs.get(owner, box, name, job_id)
        if item is None:
            raise ProjectNotFoundError(f"no such job: {job_id}")
        return await self._refresh_job(item)

    async def cancel_job(self, owner: str, box: str, name: str, job_id: str) -> ProjectJob:
        _check_name(name)
        item = await self._jobs.get(owner, box, name, job_id)
        if item is None:
            raise ProjectNotFoundError(f"no such job: {job_id}")
        await self._agent(owner, box, {"op": "job-cancel", "job_id": job_id}, timeout=15)
        updated = await self._jobs.mark_cancelled(job_id)
        assert updated is not None
        self._count_job(updated.action, JobStatus.CANCELLED.value)
        self._log.info("project.job.cancel", owner=owner, sandbox=box, project=name, job_id=job_id)
        return updated

    async def erase_owner(self, owner: str) -> int:
        return await self._jobs.erase_owner(owner)

    @contextlib.asynccontextmanager
    async def _awake(self, owner: str, box: str) -> AsyncIterator[None]:
        """Keep the sandbox up over several steps: a stopped one cannot answer the agent."""
        enter = getattr(self._boxes, "enter", None)
        leave = getattr(self._boxes, "leave", None)
        if enter is None or leave is None:
            yield
            return
        if box not in await self._boxes.boxes(owner):
            raise ProjectNotFoundError("no such sandbox")
        await enter(owner, box)
        try:
            yield
        finally:
            await leave(owner, box)

    async def _has_agent(self, owner: str, box: str) -> bool:
        fn = getattr(self._boxes, "agent", None)
        if fn is None:
            return False
        res = await self._agent(owner, box, {"op": "ping"}, timeout=10)
        return bool(res and res.get("ok"))

    async def _check_job_limit(self, owner: str) -> None:
        running = 0
        for item in await self._jobs.running(owner):  # ask: a finished job gives up its place
            latest = await self._refresh_job(item)
            running += latest.status in (JobStatus.QUEUED, JobStatus.RUNNING)
        if running >= self._config.max_concurrent_jobs:
            raise ProjectJobLimitError(
                f"you already have {running} running job(s); wait for one or cancel it"
            )

    async def _record_job(
        self,
        job_id: str,
        owner: str,
        box: str,
        name: str,
        action: str,
        output: str,
        session: str,
        command: str,
    ) -> None:
        job = ProjectJob(
            id=job_id,
            owner=owner,
            sandbox=box,
            project=name,
            action=action,
            output=output,
            session=session,
            command=command,
            status=JobStatus.RUNNING,
            started_at=time.time(),
        )
        await self._jobs.create(job)
        self._count_job(action, JobStatus.RUNNING.value)

    async def _refresh_job(self, item: ProjectJob) -> ProjectJob:
        if item.status is not JobStatus.RUNNING:
            return item
        try:
            async with self._awake(item.owner, item.sandbox):
                request = {"op": "job-status", "job_id": item.id}
                res = await self._agent(item.owner, item.sandbox, request)
        except ProjectNotFoundError:
            res = None  # its sandbox was deleted
        except LimitError:
            return item  # the server is busy: ask again later
        data = (res.get("data") or {}) if res and res.get("ok") else {}
        raw_status = str(data.get("status", "missing"))
        if raw_status == "missing":
            if time.time() - item.started_at < _LOST_AFTER:
                return item  # it may not have started yet
            raw_status = "failed"
            data = {"finished_at": time.time(), "log_tail": "the sandbox has no record of this job"}
        try:
            new_status = JobStatus(raw_status)
        except ValueError:
            return item
        updated = await self._jobs.update(
            item.id,
            status=new_status,
            finished_at=(
                float(data["finished_at"]) if data.get("finished_at") is not None else None
            ),
            exit_code=int(data["exit_code"]) if data.get("exit_code") is not None else None,
            log_tail=str(data.get("log_tail", "")),
            store_path=str(data.get("store_path", "")),
        )
        if updated is not None and new_status is not item.status:
            duration_ms = (
                round((updated.finished_at - updated.started_at) * 1000, 1)
                if updated.finished_at is not None
                else 0.0
            )
            self._log.info(
                "project.job.finish",
                owner=updated.owner,
                sandbox=updated.sandbox,
                project=updated.project,
                action=updated.action,
                job_id=updated.id,
                status=new_status.value,
                exit_code=updated.exit_code,
                duration_ms=duration_ms,
            )
            self._count_job(updated.action, new_status.value)
        return updated or item

    async def _type(
        self,
        owner: str,
        box: str,
        name: str,
        command: str,
        *,
        shown: str | None = None,
        job_id: str | None = None,
    ) -> Started:
        try:
            session = await self._boxes.type_line(owner, box, f"project-{name}", command)
        except KeyError, WorkspaceNotFoundError:
            raise ProjectNotFoundError("no such sandbox") from None
        return Started(session, shown if shown is not None else command, job_id=job_id)


def _job_argv(name: str, action: Action, output: str) -> list[str]:
    ref = f".#{output}"
    return {
        Action.BUILD: ["nix", "build", "-L", ref, "-o", "result"],
        Action.CHECK: ["nix", "flake", "check", "-L"],
        Action.SHOW: ["nix", "flake", "show"],
        Action.UPDATE: ["nix", "flake", "update"],
        Action.FORMAT: ["nix", "fmt"],
        Action.LINT: [
            "sh",
            "-c",
            "nix run --inputs-from . nixpkgs#statix -- check . ; "
            "nix run --inputs-from . nixpkgs#deadnix -- .",
        ],
        Action.EVALUATE: [
            "nix",
            "build",
            "--dry-run",
            f".#nixosConfigurations.{output}.config.system.build.toplevel",
        ],
    }[action]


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
