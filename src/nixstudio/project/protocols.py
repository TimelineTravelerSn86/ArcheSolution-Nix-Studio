"""The contracts of nixstudio.project: what other modules may depend on."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from nixstudio.project.models import Action, Details, Started, Template


class ProjectSettings(Protocol):
    @property
    def project_nixpkgs(self) -> str: ...


@runtime_checkable
class ProjectProtocol(Protocol):
    def templates(self) -> tuple[Template, ...]: ...
    async def names(self, owner: str, box: str) -> list[str]: ...
    async def create(self, owner: str, box: str, name: str, template: str) -> None: ...
    async def clone(self, owner: str, box: str, name: str, url: str) -> Started: ...
    async def inspect(self, owner: str, box: str, name: str) -> Details: ...
    async def run(
        self, owner: str, box: str, name: str, action: Action, output: str
    ) -> Started: ...
