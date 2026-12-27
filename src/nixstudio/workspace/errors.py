"""Failures of nixstudio.workspace: catch LimitError to catch them all."""

from __future__ import annotations


class LimitError(RuntimeError):
    """A limit was reached, a name is not allowed, or Docker refused."""


class ServerFullError(LimitError):
    """Too many workspaces are running; one will free up."""
