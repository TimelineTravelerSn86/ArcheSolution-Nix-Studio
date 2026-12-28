"""Failures of nixstudio.share: catch ShareError to catch them all."""

from __future__ import annotations


class ShareError(Exception):
    """Base class of every error raised by nixstudio.share."""


class ShareNotFoundError(ShareError):
    """The link is wrong, was turned off, or its notebook is gone."""


class ShareDisabledError(ShareError):
    """Sharing is switched off on this server."""
