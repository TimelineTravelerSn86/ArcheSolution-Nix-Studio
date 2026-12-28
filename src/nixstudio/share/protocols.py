"""The contracts of nixstudio.share: what other modules may depend on."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from nixstudio.share.models import Shared


class ShareSettings(Protocol):
    @property
    def share_enabled(self) -> bool: ...


@runtime_checkable
class ShareProtocol(Protocol):
    async def create(self, owner: str, notebook_id: str) -> str: ...
    async def revoke(self, owner: str, notebook_id: str) -> None: ...
    async def view(self, token: str) -> Shared: ...
    async def copy(self, token: str, viewer: str) -> str: ...
    async def erase_owner(self, owner: str) -> int: ...
