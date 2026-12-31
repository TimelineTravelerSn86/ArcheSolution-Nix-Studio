"""nixstudio.workspace: per-user Nix sandboxes, persistent shells, and cell execution."""

from nixstudio.workspace.api import WorkspaceApi
from nixstudio.workspace.errors import (
    InvalidWorkspaceRequestError,
    LimitError,
    ServerFullError,
    SocketLimitError,
    WorkerUnavailableError,
    WorkspaceConflictError,
    WorkspaceError,
    WorkspaceNotFoundError,
)
from nixstudio.workspace.models import FileContent, SandboxStats, SessionInfo
from nixstudio.workspace.protocols import CoordinationStore, WorkspaceProtocol
from nixstudio.workspace.service import DockerSandbox, acting_user

__all__ = [
    "CoordinationStore",
    "DockerSandbox",
    "FileContent",
    "InvalidWorkspaceRequestError",
    "LimitError",
    "SandboxStats",
    "ServerFullError",
    "SessionInfo",
    "SocketLimitError",
    "WorkerUnavailableError",
    "WorkspaceApi",
    "WorkspaceConflictError",
    "WorkspaceError",
    "WorkspaceNotFoundError",
    "WorkspaceProtocol",
    "acting_user",
]
