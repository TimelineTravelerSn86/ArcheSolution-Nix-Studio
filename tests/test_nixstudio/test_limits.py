"""Derivations shown briefly, errors that survive a flood, the lock in shells, outputs that are
out of date, old pins deleted, and a full server that says so."""

import asyncio
import itertools
import shutil
import subprocess
import time

import pytest
from test_workspace import LocalShell, client, fresh_tmux  # noqa: F401  (autouse fixture)

from arche.engine.presets import standard
from arche.ext.database import DatabaseApi
from arche.settings import EnvSource, SettingsApi
from nixstudio.notebooks import CellDraft, CellPatch, CellType, NotebooksApi, NotebooksProtocol
from nixstudio.runner import (
    CellKind,
    EvalMode,
    Execution,
    KeptOutput,
    Limits,
    RunnerApi,
    RunnerBusyError,
    RunnerProtocol,
    RunRequest,
)
from nixstudio.runner.models import expression_argv, own_error, summarised
from nixstudio.scope import ScopeApi, ScopeConfig, ScopeService, Source
from nixstudio.workspace import ServerFullError, WorkspaceApi
from nixstudio.workspace.service import CellRunner

REV = "a" * 40
LOCK = f"# nixpkgs: {REV}\n"
URL = f"https://github.com/NixOS/nixpkgs/archive/{REV}.tar.gz"
STORE = "/nix/store/0000-source"


# -- showing a derivation -----------------------------------------------------------------
@pytest.mark.parametrize(
    "code, wanted",
    [
        ("import <nixpkgs> { }", True),
        ("<nixpkgs/lib>", True),
        ('derivation { name = "x"; }', True),
        ("1 + 1", False),
        ("x: x", False),
        ("1 < 2 && 3 > 2", False),
    ],
)
def test_only_a_cell_that_can_make_a_derivation_goes_through_the_printer(code, wanted):
    request = RunRequest(code)
    assert summarised(request) is wanted
    argv = expression_argv(request, "-E")
    assert argv[-1] == code and (len(argv) == 5) is wanted  # the code is never rewritten


@pytest.mark.parametrize(
    "request_",
    [
        RunRequest("<nixpkgs>", json_output=True),
        RunRequest("<nixpkgs>", mode=EvalMode.INSTANTIATE),
        RunRequest("<nixpkgs>", kind=CellKind.BASH),
    ],
)
def test_json_instantiate_and_bash_are_left_alone(request_):
    assert not summarised(request_)


def test_the_printers_frames_are_cut_from_an_error_and_nothing_else_is():
    traced = "trace: hi\nerror:\n       … while evaluating\n\n       error: boom\n       at x\n"
    assert own_error(traced) == "trace: hi\nerror: boom\n       at x\n"
    plain = "warning: y\nerror: undefined variable 'x'\n       at z\n"
    assert own_error(plain) == plain


# -- output -------------------------------------------------------------------------------
def test_a_flood_of_warnings_does_not_push_the_error_out():
    kept = KeptOutput(1000, ends=True)
    kept.add(b"warning\n" * 5000)
    kept.add(b"error: the reason")
    text = kept.text()
    assert kept.truncated and len(text.encode()) <= 1000 and "bytes left out" in text
    assert text.startswith("warning") and text.endswith("error: the reason")


def test_output_that_fits_is_exact():
    kept = KeptOutput(1000, ends=True)
    kept.add(b"a" * 900)
    assert kept.text() == "a" * 900 and not kept.truncated


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_a_real_process_keeps_the_end_of_stderr_and_streams_it():
    environ = {
        "ARCHE_RUNNER_MODE": "subprocess",
        "ARCHE_RUNNER_BASH_ENABLED": "true",
        "ARCHE_RUNNER_SANDBOX": "none",
        "ARCHE_RUNNER_MAX_OUTPUT_BYTES": "4096",
    }
    engine = standard(settings=SettingsApi(sources=[EnvSource(environ=environ)])).use(RunnerApi())
    code = "for i in $(seq 3000); do echo warning $i >&2; done; echo the reason >&2"

    async def main():
        async with engine:
            runner = engine.get(RunnerProtocol)
            return [e async for e in runner.stream(RunRequest(code, CellKind.BASH))]

    events = asyncio.run(main())
    streamed = "".join(e.text for e in events if getattr(e, "stream", "") == "stderr")
    saved = events[-1].execution
    assert saved.truncated and saved.stderr.endswith("the reason\n") and streamed == saved.stderr


# -- the runner and a locked nixpkgs ------------------------------------------------------
class Pinning:
    """An adapter that answers the fetch with a store path and remembers what it was told."""

    name = "subprocess"

    def __init__(self, broken=False):
        self.seen, self.retired, self.broken = [], [], broken

    def available(self, kind):
        return True

    async def run(self, request, limits: Limits):
        self.seen.append(request)
        out = STORE + "\n" if request.code == "<nixpkgs>" else "done\n"
        return Execution(self.name, f"nix -I nixpkgs={request.nixpkgs}", out, "", 0)

    async def retire(self, used, keep):
        self.retired.append((used, keep))
        if self.broken:
            raise OSError("read-only")


def run_with(adapter, request, **environ):
    environ = {
        "ARCHE_RUNNER_MODE": "subprocess",
        "ARCHE_RUNNER_BASH_ENABLED": "true",
        "ARCHE_LOG_CONSOLE": "false",
        **environ,
    }
    settings = SettingsApi(sources=[EnvSource(environ=environ)])
    adapters = {"subprocess": adapter, "simulated": Pinning()}
    engine = standard(settings=settings).use(RunnerApi(adapters=adapters))

    async def main():
        async with engine:
            return await engine.get(RunnerProtocol).run(request)

    return asyncio.run(main())


@pytest.mark.parametrize("kind", [CellKind.NIX, CellKind.BASH])
def test_the_cell_gets_the_store_path_and_the_record_keeps_the_commit(kind):
    adapter = Pinning()
    result = run_with(adapter, RunRequest("x", kind, nixpkgs=URL), ARCHE_RUNNER_KEPT_PINS="2")
    assert adapter.seen[-1].nixpkgs == STORE and URL in result.command
    assert adapter.retired == [(STORE, 2)]


def test_failing_to_delete_old_pins_does_not_fail_the_cell():
    assert run_with(Pinning(broken=True), RunRequest("x", nixpkgs=URL)).ok


# -- what each cell means -----------------------------------------------------------------
def test_a_meaning_changes_exactly_when_the_composed_program_does():
    scope = ScopeService(ScopeConfig(None))
    seen: dict[tuple[str, str], str] = {}
    cells = ["x = 1;", "y = 2;", "x", LOCK + "1", "# note"]
    for codes in itertools.product(cells, repeat=3):
        sources = [Source(n, code) for n, code in enumerate(codes, start=1)]
        meanings = scope.meanings(sources)
        for source in sources:
            program = scope.compose(sources, source.number)
            key = (program.code, program.nixpkgs)
            assert seen.setdefault(key, meanings[source.number]) == meanings[source.number]
    assert len(set(seen.values())) == len(seen)


# -- outputs that are out of date ---------------------------------------------------------
class Echo:
    def __init__(self):
        self.requests = []

    async def run(self, request):
        self.requests.append(request)
        return Execution("fake", "fake", request.code, "", 0)


def notebook(body):
    environ = {"ARCHE_LOG_CONSOLE": "false", "ARCHE_DB_PATH": ":memory:"}
    engine = standard(settings=SettingsApi(sources=[EnvSource(environ=environ)]))
    engine.use(DatabaseApi()).use(RunnerApi()).use(NotebooksApi()).use(ScopeApi())

    async def main():
        async with engine:
            notebooks, runner = engine.get(NotebooksProtocol), Echo()
            notebooks.use_runner(runner)
            drafts = [
                CellDraft(CellType.MARKDOWN, "# title"),
                CellDraft(CellType.NIX, "x = 1;"),
                CellDraft(CellType.NIX, "x + 1"),
                CellDraft(CellType.BASH, "echo hi"),
            ]
            made = await notebooks.create("me", cells=drafts)
            ids = [cell.id for cell in made.cells]
            for cell_id in ids[1:]:
                await notebooks.run_cell("me", made.id, cell_id)
            return await body(notebooks, runner, made.id, ids)

    return asyncio.run(main())


async def stale(notebooks, notebook_id):
    return [c.id for c in (await notebooks.get("me", notebook_id)).cells if c.stale]


def test_changing_a_definition_marks_what_is_below_it_until_it_is_run_again():
    async def body(notebooks, runner, nb, ids):
        assert await stale(notebooks, nb) == []
        change = await notebooks.update_cell("me", nb, ids[1], CellPatch(source="x = 2;"))
        assert list(change.stale) == [ids[1], ids[2]] and change.cell.stale
        assert await stale(notebooks, nb) == [ids[1], ids[2]]
        assert not (await notebooks.run_cell("me", nb, ids[2])).cell.stale
        assert await stale(notebooks, nb) == [ids[1]]

    notebook(body)


def test_putting_it_back_makes_the_outputs_current_again():
    async def body(notebooks, runner, nb, ids):
        await notebooks.update_cell("me", nb, ids[1], CellPatch(source="x = 2;"))
        change = await notebooks.update_cell("me", nb, ids[1], CellPatch(source="x = 1;"))
        assert change.stale == ()

    notebook(body)


def test_a_lock_line_reaches_every_cell_bash_included():
    async def body(notebooks, runner, nb, ids):
        change = await notebooks.update_cell("me", nb, ids[1], CellPatch(source=LOCK + "x = 1;"))
        assert list(change.stale) == ids[1:]
        await notebooks.run_cell("me", nb, ids[3])
        assert runner.requests[-1].nixpkgs == URL and runner.requests[-1].code == "echo hi"

    notebook(body)


def test_a_broken_lock_still_opens_and_marks_the_outputs():
    async def body(notebooks, runner, nb, ids):
        await notebooks.update_cell("me", nb, ids[1], CellPatch(source="# nixpkgs: main\nx = 1;"))
        assert await stale(notebooks, nb) == ids[1:]

    notebook(body)


def test_editing_markdown_marks_nothing():
    async def body(notebooks, runner, nb, ids):
        change = await notebooks.update_cell("me", nb, ids[0], CellPatch(source="# other"))
        assert change.stale == ()

    notebook(body)


def test_staleness_travels_with_the_notebook_and_old_runs_are_not_guessed_at():
    async def body(notebooks, runner, nb, ids):
        await notebooks.update_cell("me", nb, ids[1], CellPatch(source="x = 2;"))
        text = (await notebooks.export("me", nb, "json")).content
        copy, _ = await notebooks.import_notebook("me", text)
        assert [c.stale for c in copy.cells] == [False, True, True, False]
        older, _ = await notebooks.import_notebook("me", text.replace('"fingerprint"', '"-"'))
        assert not any(c.stale for c in older.cells)

    notebook(body)


# -- the workspace ------------------------------------------------------------------------
def test_a_full_server_is_a_clear_answer_not_a_crash(monkeypatch):
    with client(monkeypatch) as api:

        async def full(*args):
            raise ServerFullError("the server is full, try again later")

        monkeypatch.setattr("nixstudio.workspace.service.WorkspaceService.enter", full)
        answer = api.post("/api/run", json={"kind": "bash", "code": "echo hi"})
        assert answer.status_code == 429 and "full" in answer.json()["detail"]
        assert answer.headers["retry-after"]


def test_the_sandbox_adapter_says_it_in_the_runners_words():
    service = WorkspaceApi(sandbox=LocalShell()).service

    async def main():
        async def full(*args):
            raise ServerFullError("full")

        service.enter = full
        with pytest.raises(RunnerBusyError):
            await CellRunner(service, "me").run(RunRequest("1"), Limits(5, 100))

    asyncio.run(main())


def test_a_locked_bash_cell_does_not_leave_the_pin_behind():
    service = WorkspaceApi(sandbox=LocalShell()).service
    runner = CellRunner(service, "me", "pin-test")
    show = 'keep=${keep:-mine}; echo "$keep ${NIX_PATH-unset}"'

    async def main():
        run = runner.run
        locked = await run(RunRequest(show, CellKind.BASH, nixpkgs=STORE), Limits(20, 4096))
        after = await run(RunRequest(show, CellKind.BASH), Limits(20, 4096))
        return locked.stdout, after.stdout

    subprocess.run(["rm", "-f", f"/tmp/nixws-cells-{runner.state}.sh"], check=True)
    locked, after = asyncio.run(main())
    assert locked == f"mine nixpkgs={STORE}\n"
    assert after.startswith("mine ") and STORE not in after


def test_a_terminal_opens_with_a_notebooks_lock(monkeypatch):
    with client(monkeypatch) as api:
        cells = [{"kind": "nix", "source": LOCK + "1"}]
        locked = api.post("/api/notebooks", json={"cells": cells}).json()
        free = api.post("/api/notebooks", json={"cells": [{"kind": "nix", "source": "1"}]}).json()
        url = "/api/workspace/sessions"
        opened = api.post(url, json={"notebook": locked["id"]}).json()
        assert opened["nixpkgs"] == URL
        assert "nixpkgs" not in api.post(url, json={"notebook": free["id"]}).json()
        assert api.post(url, json={"notebook": "missing"}).status_code == 404
        if shutil.which("tmux"):
            pinned = [line for line in panes(URL) if f"NIX_PATH=nixpkgs={URL}" in line]
            assert [line.split()[0] for line in pinned] == [opened["id"]]


def panes(wanted):
    """What each tmux pane was started with, once a pane holding ``wanted`` has appeared."""
    command = ["tmux", "-L", "nixws", "list-panes", "-a", "-F"]
    command.append("#{session_name} #{pane_start_command}")
    deadline = time.monotonic() + 10
    while True:
        found = subprocess.run(command, capture_output=True, text=True, check=False).stdout
        if wanted in found or time.monotonic() > deadline:
            return found.splitlines()
        time.sleep(0.1)


def test_a_missing_channel_on_the_server_is_not_reported_as_part_of_the_cells_error():
    noise = "warning: Nix search path entry '/nix/x/channels' does not exist, ignoring\n"
    assert own_error(noise + "error: boom\n") == "error: boom\n"


def test_cell_state_does_not_need_programmable_completion():
    from nixstudio.workspace.service import _CELL

    assert "compgen" not in _CELL
