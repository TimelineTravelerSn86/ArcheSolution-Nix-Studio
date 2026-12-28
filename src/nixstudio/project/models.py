"""Plain data of nixstudio.project."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class Action(StrEnum):
    """What can be done with a project; each is one Nix command, shown to the person."""

    BUILD = "build"
    RUN = "run"
    DEVELOP = "develop"
    CHECK = "check"
    SHOW = "show"
    UPDATE = "update"
    FORMAT = "format"
    LINT = "lint"
    EVALUATE = "evaluate"


@dataclass(frozen=True, slots=True)
class Template:
    id: str
    title: str
    summary: str
    files: tuple[tuple[str, str], ...]  # (path, content)


@dataclass(frozen=True, slots=True)
class Output:
    kind: str  # packages, devShells, apps, checks or nixosConfigurations
    name: str
    title: str  # the derivation's own name, if Nix gave one


@dataclass(frozen=True, slots=True)
class Input:
    name: str
    source: str
    revision: str
    modified: int  # Unix seconds; 0 when unknown


@dataclass(frozen=True, slots=True)
class Details:
    name: str
    path: str
    description: str
    system: str
    outputs: tuple[Output, ...]
    inputs: tuple[Input, ...]
    formatter: bool


@dataclass(frozen=True, slots=True)
class Started:
    """A command typed into a terminal session, where its output appears live."""

    session: str
    command: str


@dataclass(frozen=True, slots=True)
class Match:
    """A package or a NixOS option; ``version`` holds an option's type."""

    name: str
    version: str
    description: str


@dataclass(frozen=True, slots=True)
class Problem:
    file: str
    line: int  # 0 when Nix gave no position
    column: int
    message: str
