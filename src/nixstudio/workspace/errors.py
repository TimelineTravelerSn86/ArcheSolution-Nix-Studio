"""Failures of nixstudio.workspace: catch WorkspaceError to catch them all."""

from __future__ import annotations


class WorkspaceError(RuntimeError):
    """Base class of every error raised by nixstudio.workspace."""


class WorkspaceNotFoundError(WorkspaceError):
    """No such sandbox, session, or file."""


class InvalidWorkspaceRequestError(WorkspaceError):
    """A sandbox name, path, ticket, or request payload was not accepted."""


class WorkspaceConflictError(WorkspaceError):
    """The target already exists, is not a text file, or cannot be changed right now."""


class WorkerUnavailableError(WorkspaceError):
    """The remote sandbox worker could not be reached or failed."""


class LimitError(WorkspaceError):
    """A limit was reached, a name is not allowed, or the container runtime refused."""


class ServerFullError(LimitError):
    """Too many workspaces are running; one will free up."""


class SocketLimitError(LimitError):
    """Too many concurrent terminal WebSocket connections are open for this user."""
