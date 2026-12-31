"""Single-process in-memory implementation of ``CoordinationStore``."""

from __future__ import annotations

import secrets
import threading
import time


class InMemoryCoordinationStore:
    """Default zero-infra coordination store for single-process deployments."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tickets: dict[str, tuple[str, float]] = {}
        self._sockets: dict[str, int] = {}
        self._cancelled: dict[str, float] = {}
        self._active: dict[tuple[str, str], int] = {}

    def issue_ticket(self, owner: str, ttl: float = 30.0) -> str:
        now = time.monotonic()
        key = secrets.token_urlsafe(32)
        with self._lock:
            self._tickets = {k: v for k, v in self._tickets.items() if v[1] > now}
            self._tickets[key] = (owner, now + ttl)
        return key

    def redeem_ticket(self, key: str) -> str | None:
        if not key:
            return None
        with self._lock:
            owner, expires = self._tickets.pop(key, ("", 0.0))
        return owner if expires > time.monotonic() else None

    def acquire_socket(self, owner: str, limit: int) -> bool:
        with self._lock:
            current = self._sockets.get(owner, 0)
            if current >= limit:
                return False
            self._sockets[owner] = current + 1
            return True

    def release_socket(self, owner: str) -> None:
        with self._lock:
            current = self._sockets.get(owner, 0)
            if current <= 1:
                self._sockets.pop(owner, None)
            else:
                self._sockets[owner] = current - 1

    def set_cancelled(self, token: str, ttl: float = 300.0) -> None:
        now = time.monotonic()
        with self._lock:
            self._cancelled = {k: v for k, v in self._cancelled.items() if v > now}
            self._cancelled[token] = now + ttl

    def is_cancelled(self, token: str) -> bool:
        now = time.monotonic()
        with self._lock:
            expires = self._cancelled.get(token)
            if expires is None:
                return False
            if expires <= now:
                self._cancelled.pop(token, None)
                return False
            return True

    def clear_cancelled(self, token: str) -> None:
        with self._lock:
            self._cancelled.pop(token, None)

    def active_count(self) -> int:
        with self._lock:
            return len(self._active)

    def mark_active(self, owner: str, box: str) -> int:
        key = (owner, box)
        with self._lock:
            count = self._active.get(key, 0) + 1
            self._active[key] = count
            return count

    def unmark_active(self, owner: str, box: str) -> int:
        key = (owner, box)
        with self._lock:
            count = self._active.get(key, 0) - 1
            if count <= 0:
                self._active.pop(key, None)
                return 0
            self._active[key] = count
            return count
