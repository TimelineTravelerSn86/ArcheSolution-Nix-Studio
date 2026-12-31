"""Redis-backed ``CoordinationStore`` for multi-replica Nix Studio deployments.

Falls back to an in-memory ``CoordinationStore`` when Redis is unavailable, so transient
infrastructure trouble degrades instead of collapsing (P5). Single-use tickets use atomic
``GETDEL`` when supported (or ``GET`` + ``DELETE`` in a pipeline).
"""

from __future__ import annotations

import asyncio
import secrets
from typing import Any

from arche.core import DeferredLogger, LogTarget
from arche.ext.redis.protocols import RedisProtocol
from nixstudio.workspace.coordination import InMemoryCoordinationStore


def _run_sync(coro: Any) -> Any:
    """Execute a Redis coroutine synchronously when called from sync methods."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    # Inside an active loop: callers should prefer the async helpers below.
    coro.close()
    raise RuntimeError("sync Redis call attempted on a running event loop")


class RedisCoordinationStore:
    """Coordinates tickets, cancellation flags, active sandboxes, and socket counts in Redis."""

    def __init__(
        self,
        redis: RedisProtocol,
        *,
        prefix: str = "nixws",
        fallback: InMemoryCoordinationStore | None = None,
        logger: LogTarget | None = None,
    ) -> None:
        self._redis = redis
        self._prefix = prefix
        self._fallback = fallback or InMemoryCoordinationStore()
        self._log = DeferredLogger()
        if logger is not None:
            self._log.attach(logger)

    def attach_logger(self, logger: LogTarget) -> None:
        self._log.attach(logger)

    def _key(self, kind: str, name: str) -> str:
        return f"{self._prefix}:{kind}:{name}"

    def _client(self) -> Any | None:
        try:
            return self._redis.client
        except Exception as exc:
            self._log.warning("redis client unavailable; using local coordination", error=str(exc))
            return None

    # -- async primary API ----------------------------------------------------------
    async def issue_ticket_async(self, owner: str, ttl: float = 30.0) -> str:
        client = self._client()
        if client is None:
            return self._fallback.issue_ticket(owner, ttl)
        key = secrets.token_urlsafe(32)
        try:
            await client.set(self._key("ticket", key), owner, ex=max(1, int(ttl)))
            return key
        except Exception as exc:
            self._log.warning("redis ticket issue failed; falling back to memory", error=str(exc))
            return self._fallback.issue_ticket(owner, ttl)

    async def redeem_ticket_async(self, key: str) -> str | None:
        if not key:
            return None
        client = self._client()
        if client is None:
            return self._fallback.redeem_ticket(key)
        rkey = self._key("ticket", key)
        try:
            if hasattr(client, "getdel"):
                raw = await client.getdel(rkey)
            else:
                pipe = client.pipeline(transaction=True)
                pipe.get(rkey)
                pipe.delete(rkey)
                raw = (await pipe.execute())[0]
            if raw is None:
                # Ticket may have been issued to the local fallback during a blip.
                return self._fallback.redeem_ticket(key)
            return raw.decode() if isinstance(raw, bytes) else str(raw)
        except Exception as exc:
            self._log.warning("redis ticket redeem failed; checking local memory", error=str(exc))
            return self._fallback.redeem_ticket(key)

    async def acquire_socket_async(self, owner: str, limit: int) -> bool:
        client = self._client()
        if client is None:
            return self._fallback.acquire_socket(owner, limit)
        rkey = self._key("sockets", owner)
        try:
            count = int(await client.incr(rkey))
            await client.expire(rkey, 3600)
            if count > limit:
                await client.decr(rkey)
                return False
            return True
        except Exception as exc:
            self._log.warning("redis socket acquire failed; falling back", error=str(exc))
            return self._fallback.acquire_socket(owner, limit)

    async def release_socket_async(self, owner: str) -> None:
        client = self._client()
        if client is None:
            self._fallback.release_socket(owner)
            return
        rkey = self._key("sockets", owner)
        try:
            count = int(await client.decr(rkey))
            if count <= 0:
                await client.delete(rkey)
        except Exception as exc:
            self._log.warning("redis socket release failed; falling back", error=str(exc))
            self._fallback.release_socket(owner)

    async def set_cancelled_async(self, token: str, ttl: float = 300.0) -> None:
        client = self._client()
        if client is None:
            self._fallback.set_cancelled(token, ttl)
            return
        try:
            await client.set(self._key("cancel", token), "1", ex=max(1, int(ttl)))
        except Exception as exc:
            self._log.warning("redis cancel set failed; falling back", error=str(exc))
            self._fallback.set_cancelled(token, ttl)

    async def is_cancelled_async(self, token: str) -> bool:
        client = self._client()
        if client is None:
            return self._fallback.is_cancelled(token)
        try:
            return bool(await client.exists(self._key("cancel", token)))
        except Exception as exc:
            self._log.warning("redis cancel check failed; falling back", error=str(exc))
            return self._fallback.is_cancelled(token)

    async def clear_cancelled_async(self, token: str) -> None:
        client = self._client()
        if client is None:
            self._fallback.clear_cancelled(token)
            return
        try:
            await client.delete(self._key("cancel", token))
        except Exception as exc:
            self._log.warning("redis cancel clear failed; falling back", error=str(exc))
            self._fallback.clear_cancelled(token)

    async def active_count_async(self) -> int:
        client = self._client()
        if client is None:
            return self._fallback.active_count()
        try:
            return int(await client.hlen(self._key("active", "sandboxes")))
        except Exception as exc:
            self._log.warning("redis active count failed; falling back", error=str(exc))
            return self._fallback.active_count()

    async def mark_active_async(self, owner: str, box: str) -> int:
        client = self._client()
        if client is None:
            return self._fallback.mark_active(owner, box)
        try:
            return int(await client.hincrby(self._key("active", "sandboxes"), f"{owner}:{box}", 1))
        except Exception as exc:
            self._log.warning("redis mark active failed; falling back", error=str(exc))
            return self._fallback.mark_active(owner, box)

    async def unmark_active_async(self, owner: str, box: str) -> int:
        client = self._client()
        if client is None:
            return self._fallback.unmark_active(owner, box)
        rkey = self._key("active", "sandboxes")
        field = f"{owner}:{box}"
        try:
            val = int(await client.hincrby(rkey, field, -1))
            if val <= 0:
                await client.hdel(rkey, field)
                return 0
            return val
        except Exception as exc:
            self._log.warning("redis unmark active failed; falling back", error=str(exc))
            return self._fallback.unmark_active(owner, box)

    # -- sync protocol compatibility (delegates to fallback inside active loops) ----
    def issue_ticket(self, owner: str, ttl: float = 30.0) -> str:
        try:
            return str(_run_sync(self.issue_ticket_async(owner, ttl)))
        except RuntimeError:
            return self._fallback.issue_ticket(owner, ttl)

    def redeem_ticket(self, key: str) -> str | None:
        try:
            result = _run_sync(self.redeem_ticket_async(key))
            return None if result is None else str(result)
        except RuntimeError:
            return self._fallback.redeem_ticket(key)

    def acquire_socket(self, owner: str, limit: int) -> bool:
        try:
            return bool(_run_sync(self.acquire_socket_async(owner, limit)))
        except RuntimeError:
            return self._fallback.acquire_socket(owner, limit)

    def release_socket(self, owner: str) -> None:
        try:
            _run_sync(self.release_socket_async(owner))
        except RuntimeError:
            self._fallback.release_socket(owner)

    def set_cancelled(self, token: str, ttl: float = 300.0) -> None:
        try:
            _run_sync(self.set_cancelled_async(token, ttl))
        except RuntimeError:
            self._fallback.set_cancelled(token, ttl)

    def is_cancelled(self, token: str) -> bool:
        try:
            return bool(_run_sync(self.is_cancelled_async(token)))
        except RuntimeError:
            return self._fallback.is_cancelled(token)

    def clear_cancelled(self, token: str) -> None:
        try:
            _run_sync(self.clear_cancelled_async(token))
        except RuntimeError:
            self._fallback.clear_cancelled(token)

    def active_count(self) -> int:
        try:
            return int(_run_sync(self.active_count_async()))
        except RuntimeError:
            return self._fallback.active_count()

    def mark_active(self, owner: str, box: str) -> int:
        try:
            return int(_run_sync(self.mark_active_async(owner, box)))
        except RuntimeError:
            return self._fallback.mark_active(owner, box)

    def unmark_active(self, owner: str, box: str) -> int:
        try:
            return int(_run_sync(self.unmark_active_async(owner, box)))
        except RuntimeError:
            return self._fallback.unmark_active(owner, box)
