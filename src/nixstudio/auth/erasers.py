"""Adapters that let the auth module erase an owner's data held by other modules.

Auth knows *that* data exists per owner, not what it is: each module that keeps some is
wrapped in an ``OwnerEraser``. The wrappers live here (not in those modules) so that notebooks
and the terminal never need to know that accounts exist.
"""

from __future__ import annotations

from nixstudio.notebooks import NotebooksProtocol
from nixstudio.project import ProjectProtocol
from nixstudio.share import ShareProtocol
from nixstudio.terminal import SessionNotFoundError, TerminalProtocol
from nixstudio.workspace import WorkspaceProtocol


class NotebooksEraser:
    """Deletes every notebook (with its cells and tags) an owner has."""

    name = "notebooks"

    def __init__(self, notebooks: NotebooksProtocol) -> None:
        self._notebooks = notebooks

    async def erase_owner(self, owner: str) -> int:
        return await self._notebooks.erase_owner(owner)


class TerminalEraser:
    """Closes every terminal session an owner has open."""

    name = "terminal"

    def __init__(self, terminal: TerminalProtocol) -> None:
        self._terminal = terminal

    async def erase_owner(self, owner: str) -> int:
        closed = 0
        for session in self._terminal.sessions(owner):
            try:
                self._terminal.close(owner, session.id)
            except SessionNotFoundError:  # it ended by itself in the meantime
                continue
            closed += 1
        return closed


class WorkspaceEraser:
    """Removes an owner's sandboxes: containers, files and installed packages."""

    name = "workspace"

    def __init__(self, workspace: WorkspaceProtocol) -> None:
        self._workspace = workspace

    async def erase_owner(self, owner: str) -> int:
        return await self._workspace.purge(owner)


class ShareEraser:
    """Turns off every link an owner made."""

    name = "share"

    def __init__(self, share: ShareProtocol) -> None:
        self._share = share

    async def erase_owner(self, owner: str) -> int:
        return await self._share.erase_owner(owner)


class ProjectEraser:
    """Deletes every persisted build/job record an owner has."""

    name = "projects"

    def __init__(self, projects: ProjectProtocol) -> None:
        self._projects = projects

    async def erase_owner(self, owner: str) -> int:
        return await self._projects.erase_owner(owner)
