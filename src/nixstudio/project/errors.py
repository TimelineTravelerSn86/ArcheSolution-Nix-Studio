"""Failures of nixstudio.project: catch ProjectError to catch them all."""

from __future__ import annotations


class ProjectError(Exception):
    """Base class of every error raised by nixstudio.project."""


class ProjectNotFoundError(ProjectError):
    """No such project, or no such sandbox."""


class ProjectExistsError(ProjectError):
    """The folder is already taken."""


class InvalidProjectError(ProjectError):
    """A name, address, template or output that is not accepted."""


class ProjectInspectError(ProjectError):
    """Nix could not read the flake; the message is what Nix said."""
