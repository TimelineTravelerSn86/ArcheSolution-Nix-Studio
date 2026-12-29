"""Plain data the runner passes around. No framework types."""

from __future__ import annotations

import enum
import json
import re
from dataclasses import asdict, dataclass
from typing import Any


class CellKind(enum.StrEnum):
    NIX = "nix"
    BASH = "bash"


class EvalMode(enum.StrEnum):
    EVAL = "eval"  # nix-instantiate --eval --strict: the value, printed
    INSTANTIATE = "instantiate"  # nix-instantiate: the derivation it describes, not built


@dataclass(frozen=True, slots=True)
class RunRequest:
    """One cell to run. ``timeout`` (seconds) may lower or raise the default, up to a ceiling."""

    code: str
    kind: CellKind = CellKind.NIX
    mode: EvalMode = EvalMode.EVAL
    json_output: bool = False
    timeout: float | None = None
    nixpkgs: str = ""  # where <nixpkgs> resolves to; empty leaves the machine's NIX_PATH
    fetch_only: bool = False  # internal: resolve a pinned nixpkgs path before running a cell


@dataclass(frozen=True, slots=True)
class Limits:
    """What an adapter must enforce, already resolved from settings and the request.

    The three caps on what one cell may consume are 0 when switched off. An adapter that does
    not execute anything (the simulated one) has nothing to cap and ignores them."""

    timeout: float
    max_output_bytes: int
    max_memory_bytes: int = 0  # address space of the cell's process
    max_cpu_seconds: int = 0  # CPU time, all threads together
    max_file_bytes: int = 0  # the largest single file the cell may write


@dataclass(frozen=True, slots=True)
class Execution:
    """The outcome of one cell, with the telemetry the notebook shows."""

    runner: str
    command: str
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    duration_ms: float = 0.0
    timed_out: bool = False
    truncated: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    @property
    def signal(self) -> int | None:
        """The signal that ended the process, if one did (a negative exit code is minus it)."""
        return -self.exit_code if self.exit_code is not None and self.exit_code < 0 else None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["ok"] = self.ok
        return data


@dataclass(frozen=True, slots=True)
class RunnerStatus:
    """What an operator or the UI wants to know about the runner right now."""

    mode: str
    nix_available: bool
    bash_enabled: bool
    sandbox: str  # how bash cells are confined: bubblewrap, off, unavailable, or n/a
    active: int
    waiting: int
    concurrency: int
    queue_size: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# -- handing a cell to Nix --------------------------------------------------------------
#: Shows a derivation as its name and paths. ``--strict`` would otherwise walk everything a
#: package refers to: in nixpkgs, megabytes of deprecation warnings and then a stack overflow.
BRIEF_DERIVATIONS = """{ value }:
let
  show = depth: v:
    if depth == 0 then v
    else if builtins.isList v then map (show (depth - 1)) v
    else if !builtins.isAttrs v then v
    else if (v.type or null) == "derivation" && v ? name && v ? drvPath && v ? outPath
    then { inherit (v) type name drvPath outPath; }
    else builtins.mapAttrs (_: show (depth - 1)) v;
in show 16 value
"""
# a derivation can only come from the builtin or from imported code; other cells run as written
_MAY_BUILD = re.compile(r"\b(?:import|derivation|getFlake|scopedImport)\b|<[\w.+-]+(?:/[\w.+-]+)*>")
_FIRST_ERROR = re.compile(r"^error:", re.MULTILINE)
_NESTED_ERROR = re.compile(r"^ +(?=error:)", re.MULTILINE)
# Nix says this on a machine whose NIX_PATH names channels it never had; nothing to do with a cell.
_NO_SUCH_ENTRY = re.compile(
    r"^warning: Nix search path entry '[^'\n]*' does not exist, ignoring\n", re.MULTILINE
)


def summarised(request: RunRequest) -> bool:
    """Is the cell's value shown through ``BRIEF_DERIVATIONS``? (JSON already prints a
    derivation as its path.)"""
    if request.kind is not CellKind.NIX or request.mode is not EvalMode.EVAL:
        return False
    return not request.json_output and _MAY_BUILD.search(request.code) is not None


def expression_argv(request: RunRequest, option: str) -> list[str]:
    """The arguments that hand the cell to ``nix-instantiate``; ``option`` is ``-E``. The code
    is passed whole, so the lines Nix reports are the cell's own."""
    if summarised(request):
        return [option, BRIEF_DERIVATIONS, "--arg", "value", request.code]
    return [option, request.code]


def own_error(errors: str) -> str:
    """Nix's messages without the trace through ``BRIEF_DERIVATIONS``: what was printed before
    the error (warnings, ``builtins.trace``) and the error itself."""
    errors = _NO_SUCH_ENTRY.sub("", errors)
    first = _FIRST_ERROR.search(errors)
    nested = list(_NESTED_ERROR.finditer(errors))
    if first is None or not nested:
        return errors
    return errors[: first.start()] + errors[nested[-1].end() :]


# -- what a run printed -------------------------------------------------------------------
_NOTE_ROOM = 64


class KeptOutput:
    """One stream of a run, within ``limit`` bytes. With ``ends`` the middle is what goes: Nix
    prints the error last, so a long run of warnings must not push it out."""

    def __init__(self, limit: int, *, ends: bool = False) -> None:
        ends = ends and limit >= 4 * _NOTE_ROOM  # a tiny limit has no room for two ends
        self._first_room = limit // 2 if ends else limit
        self._last_room = limit - self._first_room - _NOTE_ROOM if ends else 0
        self._first, self._last = bytearray(), bytearray()
        self.dropped = 0

    def add(self, chunk: bytes) -> bytes:
        """Take in a chunk; returns the part of it that joins the beginning."""
        room = max(0, self._first_room - len(self._first))
        first = chunk[:room]
        self._first += first
        self._last += chunk[room:]
        if (extra := len(self._last) - self._last_room) > 0:
            del self._last[:extra]
            self.dropped += extra
        return first

    @property
    def truncated(self) -> bool:
        return self.dropped > 0

    def rest(self) -> bytes:
        """What follows the beginning: the end, after a note of what is missing."""
        if not self.dropped or not self._last_room:
            return bytes(self._last)
        return f"\n[... {self.dropped} bytes left out ...]\n".encode() + bytes(self._last)

    def data(self) -> bytes:
        return bytes(self._first) + self.rest()

    def text(self) -> str:
        return self.data().decode("utf-8", errors="replace")


# -- a locked nixpkgs in a shell ------------------------------------------------------------
def flake_registry(nixpkgs: str) -> str:
    """A flake registry in which ``nixpkgs#...`` means the locked one (a store path or a URL)."""
    to = (
        {"type": "path", "path": nixpkgs}
        if nixpkgs.startswith("/")
        else {"type": "tarball", "url": nixpkgs}
    )
    entry = {"from": {"type": "indirect", "id": "nixpkgs"}, "to": to}
    return json.dumps({"version": 2, "flakes": [entry]}, separators=(",", ":"))
