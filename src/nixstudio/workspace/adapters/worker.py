"""HTTP adapter talking to the standalone ``nixstudio.worker`` sandbox daemon.

Lets the public API container run without ``/var/run/docker.sock`` or raw ``docker`` CLI access.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Any

import httpx

from nixstudio.workspace.errors import (
    InvalidWorkspaceRequestError,
    LimitError,
    WorkerUnavailableError,
    WorkspaceNotFoundError,
)
from nixstudio.workspace.properties import WorkspaceConfig


class RemoteShell:
    """PTY-compatible handle streaming terminal bytes from ``nixstudio.worker``."""

    KEEP = 200_000

    def __init__(
        self,
        sid: str,
        owner: str,
        box: str,
        client: httpx.AsyncClient,
        on_exit: Callable[[RemoteShell], Awaitable[None]],
    ) -> None:
        self.id, self.owner, self.box = sid, owner, box
        self._client = client
        self._on_exit = on_exit
        self.history = bytearray()
        self.viewers: set[asyncio.Queue[bytes]] = set()
        self.active = asyncio.get_running_loop().time()
        self._pump = asyncio.get_running_loop().create_task(self._stream())

    def publish(self, data: bytes) -> None:
        for queue in self.viewers:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(data)

    async def _stream(self) -> None:
        url = f"/v1/sessions/{self.id}/stream"
        try:
            async with self._client.stream("GET", url, params={"owner": self.owner}) as resp:
                if resp.status_code >= 400:
                    return
                async for chunk in resp.aiter_bytes():
                    if not chunk:
                        continue
                    self.active = asyncio.get_running_loop().time()
                    self.history += chunk
                    del self.history[: -self.KEEP]
                    self.publish(chunk)
        except httpx.HTTPError, asyncio.CancelledError:
            pass
        finally:
            await self._on_exit(self)

    async def write(self, data: bytes) -> None:
        encoded = base64.b64encode(data).decode("ascii")
        resp = await self._client.post(
            f"/v1/sessions/{self.id}/input",
            json={"owner": self.owner, "data_b64": encoded},
        )
        _raise_for_status(resp)

    def resize(self, rows: int, cols: int) -> None:
        task = asyncio.get_running_loop().create_task(self._resize_async(rows, cols))
        task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)

    async def _resize_async(self, rows: int, cols: int) -> None:
        with contextlib.suppress(httpx.HTTPError):
            await self._client.post(
                f"/v1/sessions/{self.id}/resize",
                json={"owner": self.owner, "rows": rows, "cols": cols},
            )

    def release(self) -> None:
        self._pump.cancel()


class RemoteProcess:
    """What the cell runner uses of ``asyncio.subprocess.Process``, for a command on a worker."""

    def __init__(self, response: httpx.Response) -> None:
        self.stdout, self.stderr = asyncio.StreamReader(), asyncio.StreamReader()
        self.returncode: int | None = None  # stays None if the worker never said how it ended
        self._response = response
        self._pump = asyncio.get_running_loop().create_task(self._read())

    async def _read(self) -> None:
        streams = {"stdout": self.stdout, "stderr": self.stderr}
        try:
            async for line in self._response.aiter_lines():
                event = json.loads(line)
                if "exit" in event:
                    self.returncode = int(event["exit"])
                else:
                    streams[event["s"]].feed_data(base64.b64decode(event["d"]))
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            self.stderr.feed_data(f"\nthe sandbox worker stopped answering: {exc}\n".encode())
        finally:
            for stream in streams.values():
                stream.feed_eof()
            await self._response.aclose()

    async def wait(self) -> int:
        await asyncio.wait([self._pump])
        return 1 if self.returncode is None else self.returncode

    def kill(self) -> None:
        self._pump.cancel()


def _raise_for_status(resp: httpx.Response) -> None:
    if resp.status_code < 400:
        return
    try:
        detail = str(resp.json().get("detail", resp.text))
    except ValueError:
        detail = resp.text.strip() or f"worker returned HTTP {resp.status_code}"
    if resp.status_code == 404:
        raise WorkspaceNotFoundError(detail)
    # the worker answers 409 for a LimitError, such as a command that failed: keep that type,
    # or a caller that tolerates a failing command would not
    if resp.status_code == 409:
        raise LimitError(detail)
    if resp.status_code == 422:
        raise InvalidWorkspaceRequestError(detail)
    if resp.status_code == 429:
        raise LimitError(detail)
    if resp.status_code >= 500:
        raise WorkerUnavailableError(detail)
    raise LimitError(detail)


class RemoteWorkerSandbox:
    """Talks to a dedicated ``nixstudio.worker`` service over authenticated HTTP."""

    def __init__(
        self,
        config: WorkspaceConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self._base_url = config.worker_url.rstrip("/")
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    def available(self) -> bool:
        return bool(self._base_url)

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            if not self._base_url:
                raise WorkerUnavailableError("workspace_worker_url is not configured")
            headers = {}
            if self.config.worker_token:
                headers["Authorization"] = f"Bearer {self.config.worker_token}"
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                headers=headers,
                timeout=httpx.Timeout(300.0, connect=10.0),
                transport=self._transport,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            resp = await self._http().request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise WorkerUnavailableError(f"sandbox worker unreachable: {exc}") from exc
        _raise_for_status(resp)
        return resp

    def exec_argv(self, owner: str, box: str, *flags: str) -> list[str]:
        raise WorkerUnavailableError("direct exec_argv is not supported in worker mode")

    async def disk(self, owner: str, box: str) -> int | None:
        resp = await self._request("GET", "/v1/sandboxes/disk", params={"owner": owner, "box": box})
        value = resp.json().get("bytes")
        return int(value) if value is not None else None

    async def create(self, owner: str, box: str, size: str) -> None:
        await self._request(
            "POST", "/v1/sandboxes", json={"owner": owner, "box": box, "size": size}
        )

    async def start(self, owner: str, box: str) -> None:
        await self._request("POST", "/v1/sandboxes/start", json={"owner": owner, "box": box})

    async def stop(self, owner: str, box: str) -> None:
        await self._request("POST", "/v1/sandboxes/stop", json={"owner": owner, "box": box})

    async def remove(self, owner: str, box: str) -> None:
        await self._request("DELETE", "/v1/sandboxes", params={"owner": owner, "box": box})

    async def boxes(self, owner: str) -> list[str]:
        resp = await self._request("GET", "/v1/sandboxes", params={"owner": owner})
        return [str(b) for b in resp.json().get("boxes", [])]

    async def stats(self, owner: str) -> list[dict[str, str]]:
        resp = await self._request("GET", "/v1/sandboxes/stats", params={"owner": owner})
        return list(resp.json().get("stats", []))

    async def has_agent(self, owner: str, box: str) -> bool:
        try:
            resp = await self._request(
                "GET", "/v1/sandboxes/agent-status", params={"owner": owner, "box": box}
            )
            return bool(resp.json().get("available", False))
        except WorkerUnavailableError:
            return False

    async def agent(
        self, owner: str, box: str, request: dict[str, Any], timeout: int = 90
    ) -> dict[str, Any] | None:
        resp = await self._request(
            "POST",
            "/v1/sandboxes/agent",
            json={"owner": owner, "box": box, "request": request, "timeout": timeout},
        )
        data = resp.json()
        return None if not data.get("available", True) else dict(data)

    async def execute(
        self, owner: str, box: str, command: list[str], stdin: bytes = b"", timeout: int = 90
    ) -> str:
        resp = await self._request(
            "POST",
            "/v1/sandboxes/execute",
            json={
                "owner": owner,
                "box": box,
                "command": command,
                "stdin_b64": base64.b64encode(stdin).decode("ascii"),
                "timeout": timeout,
            },
        )
        return str(resp.json().get("stdout", ""))

    async def download(
        self, owner: str, box: str, command: list[str], limit: int
    ) -> AsyncGenerator[bytes]:
        try:
            async with self._http().stream(
                "POST",
                "/v1/sandboxes/download",
                json={"owner": owner, "box": box, "command": command, "limit": limit},
            ) as resp:
                _raise_for_status(resp)
                sent = 0
                async for chunk in resp.aiter_bytes(65536):
                    sent += len(chunk)
                    if sent > limit:
                        raise LimitError("the download is too large")
                    yield chunk
        except httpx.HTTPError as exc:
            raise WorkerUnavailableError(f"sandbox worker download failed: {exc}") from exc

    async def spawn(self, owner: str, box: str, command: list[str]) -> RemoteProcess:
        """Start a command on the worker and follow its output."""
        client = self._http()
        request = client.build_request(
            "POST",
            "/v1/sandboxes/spawn",
            json={"owner": owner, "box": box, "command": command},
            timeout=httpx.Timeout(None, connect=10.0),  # a quiet command is not a dead one
        )
        try:
            response = await client.send(request, stream=True)
            if response.status_code >= 400:
                await response.aread()
                _raise_for_status(response)
        except httpx.HTTPError as exc:
            raise WorkerUnavailableError(f"sandbox worker could not run it: {exc}") from exc
        return RemoteProcess(response)

    async def open_shell(
        self,
        owner: str,
        box: str,
        sid: str,
        nixpkgs: str,
        on_exit: Callable[[RemoteShell], Awaitable[None]],
    ) -> RemoteShell:
        await self._request(
            "POST",
            "/v1/sessions",
            json={"owner": owner, "box": box, "session": sid, "nixpkgs": nixpkgs},
        )
        return RemoteShell(sid, owner, box, self._http(), on_exit)

    async def close_shell(self, owner: str, sid: str) -> None:
        with contextlib.suppress(WorkerUnavailableError, WorkspaceNotFoundError):
            await self._request("DELETE", f"/v1/sessions/{sid}", params={"owner": owner})
