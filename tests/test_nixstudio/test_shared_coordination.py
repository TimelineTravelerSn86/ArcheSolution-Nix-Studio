"""Two API replicas with one coordination store must see each other's tickets and sockets."""

import asyncio
from types import SimpleNamespace

from test_workspace import LocalShell

from nixstudio.workspace.properties import WorkspaceConfig
from nixstudio.workspace.service import WorkspaceService


class SharedStore:
    """Stands in for Redis, where only the async names reach the shared data."""

    def __init__(self):
        self.tickets, self.sockets = {}, 0

    async def issue_ticket_async(self, owner, ttl=30.0):
        self.tickets["key"] = owner
        return "key"

    async def redeem_ticket_async(self, key):
        return self.tickets.pop(key, None)

    async def acquire_socket_async(self, owner, limit):
        if self.sockets >= limit:
            return False
        self.sockets += 1
        return True

    async def release_socket_async(self, owner):
        self.sockets -= 1


def test_a_ticket_from_one_replica_opens_a_terminal_on_another():
    async def story():
        config = WorkspaceConfig(SimpleNamespace(workspace_max_sockets=1))
        first, second = (WorkspaceService(config, sandbox=LocalShell()) for _ in range(2))
        first._coord = second._coord = SharedStore()
        key = await first.ticket("ann")
        assert await second.redeem(key) == "ann"
        assert await first.redeem(key) is None  # single use, on every replica
        assert await first.acquire_socket("ann") is True
        assert await second.acquire_socket("ann") is False  # one limit, not one each
        await first.release_socket("ann")
        assert await second.acquire_socket("ann") is True

    asyncio.run(story())
