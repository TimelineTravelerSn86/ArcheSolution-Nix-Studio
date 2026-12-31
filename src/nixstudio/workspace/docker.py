"""Docker CLI sandbox backend with gVisor hardening, egress policies, and ``nixws-agent`` RPC."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from typing import Any

from nixstudio.workspace.errors import LimitError
from nixstudio.workspace.properties import WorkspaceConfig
from nixstudio.workspace.scripts import _NEEDS_TMUX, _SETUP


class DockerSandbox:
    """Secure by default: gVisor, few capabilities, hard limits, own /nix and home volumes."""

    def __init__(self, config: WorkspaceConfig | None = None) -> None:
        self.config = config or WorkspaceConfig(None)
        self._agent_cache: dict[tuple[str, str], bool] = {}

    def available(self) -> bool:
        return shutil.which("docker") is not None

    def name(self, owner: str, box: str = "main") -> str:
        base = "nixws-" + hashlib.sha256(owner.encode()).hexdigest()[:16]
        return base if box == "main" else f"{base}-{box}"

    async def _docker(self, *args: str) -> tuple[int, str]:
        p = await asyncio.create_subprocess_exec(
            "docker", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        out, _ = await p.communicate()
        return p.returncode or 0, out.decode(errors="replace").strip()

    def limits(self, size: str) -> tuple[str, str]:
        """Memory and CPUs of a sandbox size; "standard" is what the settings say."""
        standard = (self.config.memory, self.config.cpus)
        return {"small": ("1g", "1"), "standard": standard, "large": ("4g", "4")}[size]

    async def network(self) -> None:
        """A network of our own, on which sandboxes cannot reach each other."""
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

    async def disk(self, owner: str, box: str) -> int | None:
        """Bytes used by a running sandbox."""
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
        """Make a sandbox of this size, or change the size of an existing one."""
        n = self.name(owner, box)
        memory, cpus = self.limits(size)
        missing, _ = await self._docker("container", "inspect", n)
        if missing:
            await self.network()
            args = ["create", *self.run_args(owner, box, size)[2:]]  # without "run -d"
        else:
            swap = f"{int(memory[:-1]) * 2}{memory[-1]}"
            args = ["update", "--memory", memory, "--memory-swap", swap, "--cpus", cpus, n]
        code, out = await self._docker(*args)
        if code:
            raise LimitError(out[-500:])

    def run_args(self, owner: str, box: str = "main", size: str = "standard") -> list[str]:
        n, c = self.name(owner, box), self.config
        memory, cpus = self.limits(size)
        wanted = ("CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID", "KILL")
        caps = [a for cap in wanted for a in ("--cap-add", cap)]
        strict = c.build_sandbox and c.runtime == "runsc"
        if strict:  # Nix needs namespaces of its own to isolate a build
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
            *("--ulimit", f"fsize={4 * 2**30}"),  # no single file above 4 GiB
            *("--cap-drop", "ALL", *caps, "--security-opt", "no-new-privileges"),
            *("--memory", memory, "--cpus", cpus, "--pids-limit", "512"),
            *("-v", f"{n}-nix:/nix", "-v", f"{n}-home:/root", "-w", "/root"),
            *("-e", "HOME=/root", "-e", f"NIX_CONFIG={nix}", c.image, "sleep", "infinity"),
        ]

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
        # Docker answers names on our own network at 127.0.0.11, which gVisor cannot reach,
        # and --dns does not change what the sandbox is told. Docker rewrites the file on start.
        if stopped:  # a lock left by an install that was cut short
            await self._docker("exec", n, "rmdir", "/tmp/nixws-setup.lock")  # noqa: S108 (in the sandbox)
        if self.config.egress_policy != "none":
            line = 'echo "nameserver $1" > /etc/resolv.conf'
            code, out = await self._docker("exec", n, "sh", "-c", line, "sh", self.config.dns)
            if code:
                raise LimitError(out[-500:])
        await self.setup(owner, box)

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
        payload = json.dumps(request).encode("utf-8")
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(payload), timeout=timeout)
        except TimeoutError:
            process.kill()
            await process.wait()
            return {"ok": False, "code": "timeout", "error": "the command took too long"}
        try:
            return dict(json.loads(stdout.decode("utf-8", errors="replace")))
        except ValueError:
            return {"ok": False, "code": "error", "error": "invalid response from nixws-agent"}

    async def setup(self, owner: str, box: str) -> None:
        n = self.name(owner, box)
        if not (await self._docker("exec", n, "sh", "-c", _NEEDS_TMUX))[0]:
            await self._docker("exec", "-d", "-e", "HOME=/root", n, "sh", "-c", _SETUP)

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
