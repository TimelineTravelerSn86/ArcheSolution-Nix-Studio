"""Self-contained Docker CLI and PTY shell adapter for ``nixstudio.worker``.

Keeps the standalone worker daemon strictly independent of ``nixstudio.workspace`` internals (P1).
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import struct
import termios
import time
from collections.abc import Awaitable, Callable
from typing import Any

from nixstudio.workspace.errors import LimitError
from nixstudio.workspace.properties import WorkspaceConfig

LOGIN_PY = "import os, sys; os.login_tty(0); os.execvp(sys.argv[1], sys.argv[1:])"
FIND_TMUX = 'T=$(command -v tmux || echo "$HOME/.nixws-tmux/bin/tmux"); '
NEEDS_TMUX = (
    "test -x /root/.nixws-tmux/bin/tmux || command -v tmux >/dev/null && exit 1; "
    "mkdir /tmp/nixws-setup.lock 2>/dev/null"
)
SETUP_TMUX = (
    "nix build nixpkgs#tmux -o /root/.nixws-tmux >/tmp/nixws-setup.log 2>&1; "
    "rmdir /tmp/nixws-setup.lock"
)
KILL_TMUX = (
    FIND_TMUX
    + '"$T" -L nixws kill-session -t "$1" 2>/dev/null\n'
    + 'kill -HUP "$(cat "/tmp/$1")" 2>/dev/null; rm -f "/tmp/$1"'
)
SESSION_SCRIPT = (
    FIND_TMUX
    + """
export PROMPT_COMMAND='history -a'
run="env BASHOPTS=histappend"; hello=""
if [ -n "$2" ]; then
    sid=$1; set -- "$2" "$3"
    __conf="/tmp/nixws-pin-$(printf %s "$1" | sha256sum | cut -c1-16)"
    mkdir -p "$__conf"; cp /etc/nix/nix.conf "$__conf/" 2>/dev/null
    printf %s "$2" >"$__conf/registry.json"
    run="$run NIX_PATH=nixpkgs=$1 NIX_CONF_DIR=$__conf"
    hello="echo 'nixpkgs is locked in this terminal: $1'; "
    set -- "$sid"
fi
echo $$ > "/tmp/$1"
[ -x "$T" ] && exec "$T" -u -L nixws start-server \\; set -g status off \\; \\
    set -g history-limit 10000 \\; set -g default-terminal xterm-256color \\; \\
    set -ga terminal-overrides ',xterm*:smcup@:rmcup@' \\; \\
    new-session -A -s "$1" "${hello}exec $run bash -l"
eval "${hello}exec $run bash -l"
"""
)


def _write_fd(fd: int, data: bytes) -> None:
    while data:
        data = data[os.write(fd, data) :]


class WorkerShell:
    """PTY handle streaming output from a worker-managed sandbox session."""

    KEEP = 200_000

    def __init__(
        self,
        sid: str,
        owner: str,
        box: str,
        fd: int,
        process: asyncio.subprocess.Process,
        on_exit: Callable[[WorkerShell], Awaitable[None]],
    ) -> None:
        self.id, self.owner, self.box, self.fd, self.process = sid, owner, box, fd, process
        self.history = bytearray()
        self.viewers: set[asyncio.Queue[bytes]] = set()
        self.active = time.monotonic()
        self._on_exit = on_exit
        self._exit: asyncio.Future[None] | None = None
        asyncio.get_running_loop().add_reader(fd, self._read)

    def publish(self, data: bytes) -> None:
        for queue in self.viewers:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(data)

    def _read(self) -> None:
        try:
            data = os.read(self.fd, 65536)
        except OSError:
            data = b""
        if data:
            self.active = time.monotonic()
            self.history += data
            del self.history[: -self.KEEP]
            self.publish(data)
        else:
            asyncio.get_running_loop().remove_reader(self.fd)
            self._exit = asyncio.ensure_future(self._on_exit(self))

    async def write(self, data: bytes) -> None:
        await asyncio.to_thread(_write_fd, self.fd, data)

    def resize(self, rows: int, cols: int) -> None:
        size = struct.pack("HHHH", max(1, min(rows, 500)), max(1, min(cols, 500)), 0, 0)
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, size)

    def release(self) -> None:
        asyncio.get_running_loop().remove_reader(self.fd)
        with contextlib.suppress(OSError):
            os.close(self.fd)


class WorkerDockerSandbox:
    """Hardened Docker CLI backend owned directly by ``nixstudio.worker``."""

    def __init__(self, config: WorkspaceConfig | None = None) -> None:
        self.config = config or WorkspaceConfig(None)
        self._agent_cache: dict[tuple[str, str], bool] = {}

    def available(self) -> bool:
        return shutil.which("docker") is not None

    def name(self, owner: str, box: str = "main") -> str:
        base = "nixws-" + hashlib.sha256(owner.encode()).hexdigest()[:16]
        return base if box == "main" else f"{base}-{box}"

    async def _docker(self, *args: str) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(
            "docker", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        out, _ = await proc.communicate()
        return proc.returncode or 0, out.decode(errors="replace").strip()

    def limits(self, size: str) -> tuple[str, str]:
        standard = (self.config.memory, self.config.cpus)
        return {"small": ("1g", "1"), "standard": standard, "large": ("4g", "4")}[size]

    async def network(self) -> None:
        if self.config.egress_policy == "none":
            return
        name = self.config.network
        if (
            name in ("bridge", "host", "none")
            or not (await self._docker("network", "inspect", name))[0]
        ):
            return
        options = (
            "com.docker.network.bridge.enable_icc=false",
            "com.docker.network.bridge.name=nixws0",
        )
        flags = [a for option in options for a in ("-o", option)]
        code, out = await self._docker("network", "create", *flags, name)
        if code and "already exists" not in out:
            raise LimitError(out[-500:])

    def run_args(self, owner: str, box: str = "main", size: str = "standard") -> list[str]:
        n, c = self.name(owner, box), self.config
        memory, cpus = self.limits(size)
        wanted = ("CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID", "KILL")
        caps = [a for cap in wanted for a in ("--cap-add", cap)]
        strict = c.build_sandbox and c.runtime == "runsc"
        if strict:
            caps += ["--cap-add", "SYS_ADMIN"]
        build = "true\nsandbox-fallback = false" if strict else "false"
        nix = (
            "experimental-features = nix-command flakes\n"
            f"sandbox = {build}\nfilter-syscalls = false"
        )
        network = "none" if c.egress_policy == "none" else c.network
        extra: list[str] = []
        if network != "none":
            extra += ["--dns", c.dns]
        if c.storage_opt.strip():
            extra += ["--storage-opt", c.storage_opt.strip()]
        return [
            *("run", "-d", "--init", "--name", n, "--runtime", c.runtime, "--network", network),
            *extra,
            *("--ulimit", f"fsize={4 * 2**30}"),
            *("--cap-drop", "ALL", *caps, "--security-opt", "no-new-privileges"),
            *("--memory", memory, "--cpus", cpus, "--pids-limit", "512"),
            *("-v", f"{n}-nix:/nix", "-v", f"{n}-home:/root", "-w", "/root"),
            *("-e", "HOME=/root", "-e", f"NIX_CONFIG={nix}", c.image, "sleep", "infinity"),
        ]

    async def disk(self, owner: str, box: str) -> int | None:
        if await self.has_agent(owner, box):
            res = await self.agent(owner, box, {"op": "disk-usage"}, timeout=20)
            if res and res.get("ok"):
                val = (res.get("data") or {}).get("bytes")
                return int(val) if val is not None else None
        _, out = await self._docker(
            "exec", self.name(owner, box), "du", "-sxk", "/", "/nix", "/root"
        )
        sizes = [line.split()[0] for line in out.splitlines() if line[:1].isdigit()]
        return sum(map(int, sizes)) * 1024 if sizes else None

    async def create(self, owner: str, box: str, size: str) -> None:
        n = self.name(owner, box)
        memory, cpus = self.limits(size)
        missing, _ = await self._docker("container", "inspect", n)
        if missing:
            await self.network()
            args = ["create", *self.run_args(owner, box, size)[2:]]
        else:
            swap = f"{int(memory[:-1]) * 2}{memory[-1]}"
            args = ["update", "--memory", memory, "--memory-swap", swap, "--cpus", cpus, n]
        code, out = await self._docker(*args)
        if code:
            raise LimitError(out[-500:])

    async def start(self, owner: str, box: str) -> None:
        n = self.name(owner, box)
        code, state = await self._docker("inspect", "-f", "{{.State.Running}}", n)
        stopped = bool(code) or state != "true"
        if stopped:
            self._agent_cache.pop((owner, box), None)
            if code:
                await self.network()
            code, out = await self._docker(*(self.run_args(owner, box) if code else ["start", n]))
            if code:
                raise LimitError(out[-500:])
            await self._docker("exec", n, "rmdir", "/tmp/nixws-setup.lock")  # noqa: S108
        if self.config.egress_policy != "none":
            line = 'echo "nameserver $1" > /etc/resolv.conf'
            code, out = await self._docker("exec", n, "sh", "-c", line, "sh", self.config.dns)
            if code:
                raise LimitError(out[-500:])
        if not (await self._docker("exec", n, "sh", "-c", NEEDS_TMUX))[0]:
            await self._docker("exec", "-d", "-e", "HOME=/root", n, "sh", "-c", SETUP_TMUX)

    async def has_agent(self, owner: str, box: str) -> bool:
        if self.config.use_agent == "never":
            return False
        key = (owner, box)
        if key in self._agent_cache:
            return self._agent_cache[key]
        code, _ = await self._docker(
            "exec", self.name(owner, box), "test", "-x", "/usr/local/bin/nixws-agent"
        )
        present = code == 0
        self._agent_cache[key] = present
        return present

    async def agent(
        self, owner: str, box: str, request: dict[str, Any], timeout: int = 90
    ) -> dict[str, Any] | None:
        if not await self.has_agent(owner, box):
            if self.config.use_agent == "always":
                raise LimitError("nixws-agent is not installed in the sandbox image")
            return None
        argv = [*self.exec_argv(owner, box, "-i"), "nixws-agent"]
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, _ = await asyncio.wait_for(
                process.communicate(json.dumps(request).encode("utf-8")), timeout=timeout
            )
        except TimeoutError:
            process.kill()
            await process.wait()
            return {"ok": False, "code": "timeout", "error": "the command took too long"}
        try:
            return dict(json.loads(stdout.decode("utf-8", errors="replace")))
        except ValueError:
            return {"ok": False, "code": "error", "error": "invalid response from nixws-agent"}

    def exec_argv(self, owner: str, box: str, *flags: str) -> list[str]:
        return [
            *("docker", "exec", *flags, "-w", "/root", "-e", "HOME=/root"),
            self.name(owner, box),
        ]

    async def stop(self, owner: str, box: str) -> None:
        self._agent_cache.pop((owner, box), None)
        await self._docker("stop", "-t", "3", self.name(owner, box))

    async def remove(self, owner: str, box: str) -> None:
        self._agent_cache.pop((owner, box), None)
        n = self.name(owner, box)
        await self._docker("rm", "-f", n)
        await self._docker("volume", "rm", "-f", f"{n}-nix", f"{n}-home")

    async def boxes(self, owner: str) -> list[str]:
        base = self.name(owner)
        _, out = await self._docker("ps", "-a", "--format", "{{.Names}}")
        return [n[len(base) + 1 :] for n in out.split() if n.startswith(base + "-")]

    async def stats(self, owner: str) -> list[dict[str, str]]:
        base = self.name(owner)
        code, out = await self._docker("stats", "--no-stream", "--format", "{{json .}}")
        rows = [] if code else [json.loads(line) for line in out.splitlines()]
        return [
            {
                "sandbox": r["Name"][len(base) + 1 :] or "main",
                "cpu": r["CPUPerc"],
                "memory": r["MemUsage"],
                "memory_percent": r["MemPerc"],
                "processes": r["PIDs"],
            }
            for r in rows
            if r["Name"] == base or r["Name"].startswith(base + "-")
        ]
