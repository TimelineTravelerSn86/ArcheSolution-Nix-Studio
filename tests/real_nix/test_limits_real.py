"""Against a real Nix: a derivation is shown briefly, errors come back clean, a locked Bash
cell sees the locked nixpkgs, and old copies are deleted.

The Bash test downloads one commit of nixpkgs from GitHub.
"""

import asyncio
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from arche.engine.presets import standard
from arche.ext.database import DatabaseApi
from arche.settings import EnvSource, SettingsApi
from nixstudio.notebooks import CellDraft, CellType, NotebooksApi, NotebooksProtocol
from nixstudio.runner import RunnerApi, RunnerConfig, RunnerProtocol, RunRequest, SubprocessRunner
from nixstudio.scope import ScopeApi

pytestmark = [
    pytest.mark.real_nix,
    pytest.mark.skipif(shutil.which("nix-instantiate") is None, reason="no nix on the PATH"),
]

#: nixos-26.11 on 2026-12-26
REV = "a70507a5bf7d2cf17e49402ec3da4471a4d2867d"
# refers to itself, as packages in nixpkgs do
PACKAGE = (
    'let p = derivation { name = "demo"; system = builtins.currentSystem; builder = "/bin/sh"; };'
    " in p // { again = p; tools = [ p ]; }"
)


def engine(tmp_path, **more):
    environ = {
        "ARCHE_LOG_CONSOLE": "false",
        "ARCHE_DB_PATH": ":memory:",
        "ARCHE_RUNNER_MODE": "subprocess",
        "ARCHE_RUNNER_NIX_CACHE": str(tmp_path / "cache"),
        **more,
    }
    built = standard(settings=SettingsApi(sources=[EnvSource(environ=environ)]))
    return built.use(DatabaseApi()).use(RunnerApi()).use(NotebooksApi()).use(ScopeApi())


def run(tmp_path, code):
    built = engine(tmp_path)

    async def main():
        async with built:
            return await built.get(RunnerProtocol).run(RunRequest(code))

    return asyncio.run(main())


def test_a_derivation_is_shown_as_its_name_and_paths(tmp_path):
    shown = run(tmp_path, "[ (" + PACKAGE + ") ]")
    assert shown.exit_code == 0, shown.stderr
    for part in ('name = "demo"', "drvPath = ", "outPath = ", 'type = "derivation"'):
        assert part in shown.stdout
    assert "builder" not in shown.stdout  # its attributes were not walked


def test_an_error_names_the_cells_own_line_without_the_printers_trace(tmp_path):
    failed = run(tmp_path, '# derivation\nlet a = 1; in\n  a + "b"')
    assert failed.exit_code != 0 and failed.stderr.startswith("error: ")
    assert "«string»:3:" in failed.stderr and "while " not in failed.stderr


def test_a_locked_bash_cell_sees_the_locked_nixpkgs(tmp_path):
    built = engine(tmp_path, ARCHE_RUNNER_BASH_ENABLED="true", ARCHE_RUNNER_SANDBOX="none")

    async def main():
        async with built:
            notebooks = built.get(NotebooksProtocol)
            cells = [
                CellDraft(CellType.NIX, f"# nixpkgs: {REV}\n1"),
                CellDraft(CellType.BASH, 'echo "$NIX_PATH"; cat "$NIX_CONF_DIR/registry.json"'),
            ]
            made = await notebooks.create("me", cells=cells)
            return await notebooks.run_cell("me", made.id, made.cells[1].id)

    result = asyncio.run(main()).execution
    assert result.exit_code == 0, result.stderr
    path = result.stdout.split("\n")[0].removeprefix("nixpkgs=")
    assert Path(path, "pkgs").is_dir() and f'"path":"{path}"' in result.stdout


def test_old_copies_are_deleted_and_recent_ones_stay(tmp_path):
    def added(name):
        file = tmp_path / name
        file.write_text(f"{name} {tmp_path}\n")
        argv = ["nix-store", "--add", str(file)]
        return subprocess.run(argv, capture_output=True, text=True, check=True).stdout.strip()

    first, second, third = added("first"), added("second"), added("third")
    settings = SimpleNamespace(runner_nix_cache=str(tmp_path / "cache"))
    adapter = SubprocessRunner(RunnerConfig(settings))

    async def main():
        for used in (first, second, first, third):
            await adapter.retire(used, 2)

    asyncio.run(main())
    assert [Path(p).exists() for p in (first, second, third)] == [True, False, True]
