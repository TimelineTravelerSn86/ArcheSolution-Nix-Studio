"""The contracts of nixstudio.scope: what other modules may depend on."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Protocol, runtime_checkable

from nixstudio.scope.models import Program, Source


@runtime_checkable
class ScopeSettings(Protocol):
    """The settings this module reserves (missing keys fall back to ``ScopeConfig``)."""

    @property
    def scope_enabled(self) -> bool: ...

    @property
    def scope_nixpkgs_url(self) -> str: ...


@runtime_checkable
class ScopeProtocol(Protocol):
    def compose(self, sources: Sequence[Source], target: int) -> Program:
        """The program for cell ``target``, given every Nix cell of its notebook in order.

        Raises ``LockError`` when the notebook's lock lines do not name one commit."""
        ...

    def locked(self, sources: Sequence[Source]) -> str:
        """Where the notebook's ``<nixpkgs>`` is fetched from; empty when it locks none."""
        ...

    def meanings(self, sources: Sequence[Source]) -> Mapping[int, str]:
        """A digest per cell of what its result depends on."""
        ...
