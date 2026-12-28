"""Plain data of nixstudio.share."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SharedCell:
    """A cell as its link shows it: what to run, never what running it printed."""

    kind: str
    source: str
    mode: str
    json_output: bool


@dataclass(frozen=True, slots=True)
class Shared:
    title: str
    cells: tuple[SharedCell, ...]
