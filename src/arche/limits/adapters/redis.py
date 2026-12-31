"""Redis-backed fair-use token buckets for multi-replica deployments.

Uses a short Lua script so check, refill, and decrement execute atomically inside Redis.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from arche.ext.redis.protocols import RedisProtocol

_BUCKET_LUA_SCRIPT = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local capacity = tonumber(ARGV[2])
local per_second = tonumber(ARGV[3])
local cost = tonumber(ARGV[4])
local ttl = tonumber(ARGV[5])

local data = redis.call('HMGET', key, 'tokens', 'stamp')
local tokens = tonumber(data[1])
local stamp = tonumber(data[2])
if tokens == nil or stamp == nil then
    tokens = capacity
    stamp = now
else
    local elapsed = math.max(0, now - stamp)
    tokens = math.min(capacity, tokens + elapsed * per_second)
    stamp = math.max(stamp, now)
end

local admitted = 0
if tokens + 1e-9 >= cost then
    tokens = math.max(0, tokens - cost)
    admitted = 1
end

redis.call('HMSET', key, 'tokens', tokens, 'stamp', stamp)
redis.call('EXPIRE', key, ttl)
return {admitted, tostring(tokens)}
"""


@dataclass(frozen=True, slots=True)
class TakenRedis:
    admitted: bool
    tokens: float


class RedisBuckets:
    """Atomic shared token-bucket store backed by ``RedisProtocol``."""

    def __init__(
        self,
        redis: RedisProtocol,
        *,
        prefix: str = "arche:limits",
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._redis = redis
        self._prefix = prefix
        self.clock = clock

    def take(
        self, rule: str, key: str, *, capacity: float, per_second: float, cost: float
    ) -> TakenRedis:
        import asyncio

        now = self.clock()
        ttl = max(60, int(capacity / per_second) + 60)
        rkey = f"{self._prefix}:{rule}:{key}"

        async def _eval() -> Any:
            return await self._redis.client.eval(
                _BUCKET_LUA_SCRIPT, 1, rkey, now, capacity, per_second, cost, ttl
            )

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            raw = asyncio.run(_eval())
        else:
            raise RuntimeError("RedisBuckets.take requires sync execution off the event loop")
        admitted = bool(int(raw[0]))
        tokens = float(raw[1])
        return TakenRedis(admitted, tokens)
