"""Per-user Nix sandboxes, shells that outlive the page, and the cell runner."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import pty
import re
import secrets
import shutil
import string
import struct
import sys
import termios
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Coroutine
from contextvars import ContextVar
from typing import Any

from nixstudio.runner.errors import RunnerBusyError, RunnerUnavailableError
from nixstudio.runner.models import (
    CellKind,
    EvalMode,
    Execution,
    KeptOutput,
    RunRequest,
    expression_argv,
    flake_registry,
    own_error,
    summarised,
)
from nixstudio.workspace.errors import LimitError, ServerFullError
from nixstudio.workspace.properties import WorkspaceConfig

Emit = Callable[[str, str], None]  # (stream, text), as output arrives

#: (owner, account kind, notebook id) of the request being served; set where sign-in is resolved.
acting_user: ContextVar[tuple[str, str, str] | None] = ContextVar("acting_user", default=None)

# Runs in the child once the PTY is its stdio; uvloop calls preexec_fn before that.
_LOGIN = "import os, sys; os.login_tty(0); os.execvp(sys.argv[1], sys.argv[1:])"
_FULL = "this sandbox is over its disk limit: run nix-collect-garbage -d, or delete files"
# Shells live in tmux inside the sandbox, so they outlast this server. $1 is the session id.
_FIND = 'T=$(command -v tmux || echo "$HOME/.nixws-tmux/bin/tmux"); '
# Sets $__conf to a system configuration of Nix in which the registry ($2) says where nixpkgs is
# ($1 names the folder), so that "nixpkgs#..." means the locked one.
_PIN_CONF = """__conf="/tmp/nixws-pin-$(printf %s "$1" | sha256sum | cut -c1-16)"
mkdir -p "$__conf"; cp /etc/nix/nix.conf "$__conf/" 2>/dev/null
printf %s "$2" >"$__conf/registry.json"
"""
# Remembers that the store path $1 was needed, and deletes pins beyond the $2 last used.
_RETIRE = r"""f="$HOME/.nixws-pins"; touch "$f"
{ while IFS= read -r p; do [ "$p" = "$1" ] || printf '%s\n' "$p"; done <"$f"
  printf '%s\n' "$1"; } >"$f.new"; mv "$f.new" "$f"
while [ "$(wc -l <"$f")" -gt "$2" ]; do
    old=$(head -n 1 "$f"); tail -n +2 "$f" >"$f.new"; mv "$f.new" "$f"
    nix-store --delete "$old" >/dev/null 2>&1
    rm -rf "$HOME/.cache/nix/tarball-cache"
done
true
"""
_SESSION = (
    _FIND
    + """
export PROMPT_COMMAND='history -a'  # save every command at once
# The pin goes into the session's own command, never into the tmux server's environment,
# where it would reach the sessions that have no pin.
run="env BASHOPTS=histappend"; hello=""
if [ -n "$2" ]; then
    sid=$1; set -- "$2" "$3"
"""
    + _PIN_CONF
    + """
    run="$run NIX_PATH=nixpkgs=$1 NIX_CONF_DIR=$__conf"
    hello="echo 'nixpkgs is locked in this terminal: $1'; "
    set -- "$sid"
fi
if [ ! -x "$T" ] && [ -d /tmp/nixws-setup.lock ]; then
    echo 'Setting up this sandbox (only once). You can close this tab; setup keeps going.'
    while [ -d /tmp/nixws-setup.lock ]; do printf .; sleep 2; done; echo
fi
echo $$ > "/tmp/$1"
[ -x "$T" ] && exec "$T" -u -L nixws start-server \\; set -g status off \\; \\
    set -g history-limit 10000 \\; set -g default-terminal xterm-256color \\; \\
    set -ga terminal-overrides ',xterm*:smcup@:rmcup@' \\; \\
    new-session -A -s "$1" "${hello}exec $run bash -l"
eval "${hello}exec $run bash -l"
"""
)
# exits 0 only when tmux is missing and nobody else is already installing it
_NEEDS_TMUX = (
    "test -x /root/.nixws-tmux/bin/tmux || command -v tmux >/dev/null && exit 1; "
    "mkdir /tmp/nixws-setup.lock 2>/dev/null"
)
_SETUP = (
    "nix build nixpkgs#tmux -o /root/.nixws-tmux >/tmp/nixws-setup.log 2>&1; "
    "rmdir /tmp/nixws-setup.lock"
)
_BUSY = _FIND + '[ -d /tmp/nixws-setup.lock ] && echo setup; "$T" -L nixws ls 2>/dev/null; true'
# Bash cells of one notebook share variables, functions and the current folder, via a file.
# Puts every variable name in __list. ``compgen`` would be shorter, but a Bash built without
# programmable completion, such as the one in a Nix build or dev shell, does not have it.
_LIST_VARIABLES = (
    "__all() { __list=("
    + " ".join(f'"${{!{first}@}}"' for first in "_" + string.ascii_letters)
    + "); }\n"
)
_CELL = (
    """__d="$HOME/.cache/nixws/cells"; mkdir -p "$__d"; __s="$__d/$1.sh"
__code=$2; __pin=$3; __registry=$4; set --
"""
    + _LIST_VARIABLES
    + """__all
for __v in "${__list[@]}"; do
    case $__v in __*) continue ;; esac
    __initial_var=__initial_$__v
    printf -v "$__initial_var" '%s' "$(declare -p "$__v" 2>/dev/null)"
done
[ -f "$__s" ] && . "$__s" >/dev/null 2>&1
__all
for __v in "${__list[@]}"; do
    case $__v in __*) continue ;; esac
    __loaded_var=__loaded_$__v
    printf -v "$__loaded_var" '%s' "$(declare -p "$__v" 2>/dev/null)"
done
if [ -n "$__pin" ]; then
    __path=${NIX_PATH-}; __dir=${NIX_CONF_DIR-}
    set -- "$__pin" "$__registry"
"""
    + _PIN_CONF
    + """
    export NIX_PATH="nixpkgs=$__pin" NIX_CONF_DIR="$__conf"; set --
fi
__save() {
    if [ -n "$__pin" ]; then
        if [ -n "$__path" ]; then NIX_PATH=$__path; else unset NIX_PATH; fi
        if [ -n "$__dir" ]; then NIX_CONF_DIR=$__dir; else unset NIX_CONF_DIR; fi
    fi
    { export -p
      __all
      for __v in "${__list[@]}"; do
          case $__v in __*) continue ;; esac
          __current=$(declare -p "$__v" 2>/dev/null) || continue
          __initial_var=__initial_$__v
          __loaded_var=__loaded_$__v
          __before=${!__initial_var-}
          __loaded_value=${!__loaded_var-}
          if [[ -n $__before && $__before == "$__loaded_value" \
              && $__loaded_value == "$__current" ]]; then
              continue
          fi
          declare -p "$__v"
      done
      declare -f; printf 'cd %q\\n' "$PWD"; } >"$__s" 2>/dev/null
}
trap __save EXIT
eval "$__code"
"""
)
_LIST = _FIND + '"$T" -L nixws list-sessions -F "#{session_name}"'
_PAST = _FIND + '"$T" -L nixws capture-pane -p -e -S -2000 -E -1 -t "$1"'
_KILL = (
    _FIND
    + """"$T" -L nixws kill-session -t "$1" 2>/dev/null
kill -HUP "$(cat "/tmp/$1")" 2>/dev/null; rm -f "/tmp/$1" """
)
# Types $2 into session $1, waiting for it to exist; prints "ok" once it is in.
_TYPE = (
    _FIND
    + """for _ in $(seq 150); do
    "$T" -L nixws has-session -t "=$1" 2>/dev/null && break
    sleep 0.2
done
"$T" -L nixws send-keys -t "=$1:" -l -- "$2" \\
    && "$T" -L nixws send-keys -t "=$1:" Enter && echo ok"""
)
# What the session $1 is running in the foreground.
# On gVisor, tmux's #{pane_current_command} can stay stuck at pane_start_command's first word
# (e.g. "env"); /proc/<pane_pid>/stat's tpgid gives the live foreground process group leader.
_PANE = (
    _FIND
    + """p=$("$T" -L nixws display-message -p -t "=$1:" "#{pane_pid}") || exit 1
if [ -r "/proc/$p/stat" ]; then
    st=$(cat "/proc/$p/stat")
    st=${st##*) }
    read -r _ _ _ _ _ tpgid _ <<<"$st"
    if [ -n "$tpgid" ] && [ "$tpgid" -gt 0 ] && [ -r "/proc/$tpgid/comm" ]; then
        cat "/proc/$tpgid/comm"; exit 0
    fi
fi
"$T" -L nixws display-message -p -t "=$1:" "#{pane_current_command}"
"""
)
# Records the process group of a cell, so that stopping it can end everything it started.
_TRACKED = 'echo $$ >"/tmp/nixws-run-$1"; shift; exec "$@"'
_STOP = 'kill -KILL -- "-$(cat "/tmp/nixws-run-$1")"'
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,23}")


class DockerSandbox:
    """Secure by default: gVisor, few capabilities, hard limits, own /nix and home volumes."""

    def __init__(self, config: WorkspaceConfig | None = None) -> None:
        self.config = config or WorkspaceConfig(None)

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
        return [
            *(
                "run",
                "-d",
                "--init",
                "--name",
                n,
                "--runtime",
                c.runtime,
                "--network",
                c.network,
                "--dns",
                c.dns,
            ),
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
            if code:
                await self.network()
            code, out = await self._docker(*(self.run_args(owner, box) if code else ["start", n]))
            if code:
                raise LimitError(out[-500:])
        # Docker answers names on our own network at 127.0.0.11, which gVisor cannot reach,
        # and --dns does not change what the sandbox is told. Docker rewrites the file on start.
        if stopped:  # a lock left by an install that was cut short
            await self._docker("exec", n, "rmdir", "/tmp/nixws-setup.lock")  # noqa: S108 (in the sandbox)
        line = 'echo "nameserver $1" > /etc/resolv.conf'
        code, out = await self._docker("exec", n, "sh", "-c", line, "sh", self.config.dns)
        if code:
            raise LimitError(out[-500:])
        await self.setup(owner, box)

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
        await self._docker("stop", "-t", "3", self.name(owner, box))

    async def remove(self, owner: str, box: str) -> None:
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


def _write(fd: int, data: bytes) -> None:
    while data:
        data = data[os.write(fd, data) :]


class Shell:
    """One PTY, kept alive with its recent output while nobody is watching."""

    KEEP = 200_000

    def __init__(
        self,
        sid: str,
        owner: str,
        box: str,
        fd: int,
        process: asyncio.subprocess.Process,
        on_exit: Callable[[Shell], Awaitable[None]],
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
            if queue.full():  # a slow viewer loses old output rather than filling memory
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
        await asyncio.to_thread(_write, self.fd, data)

    def resize(self, rows: int, cols: int) -> None:
        size = struct.pack("HHHH", max(1, min(rows, 500)), max(1, min(cols, 500)), 0, 0)
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, size)

    def release(self) -> None:
        asyncio.get_running_loop().remove_reader(self.fd)
        with contextlib.suppress(OSError):
            os.close(self.fd)


class WorkspaceService:
    def __init__(self, config: WorkspaceConfig, sandbox: Any = None) -> None:
        self.config = config
        self.sandbox = sandbox or DockerSandbox(config)
        self.tickets: dict[str, tuple[str, float]] = {}
        self.shells: dict[str, Shell] = {}
        self.running: dict[tuple[str, str], int] = {}
        self.lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()
        self.used: dict[tuple[str, str], int] = {}
        self.over: dict[tuple[str, str], float] = {}  # since when
        self._guard: asyncio.Task[None] | None = None
        self.recovered: set[str] = set()
        self._recovery = asyncio.Lock()
        self._typing = asyncio.Lock()  # one session per key, however many requests

    def allows(self, kind: str) -> bool:
        return kind in self.config.allow.split(",")

    def ticket(self, owner: str) -> str:
        now = time.monotonic()
        self.tickets = {k: v for k, v in self.tickets.items() if v[1] > now}
        key = secrets.token_urlsafe(32)
        self.tickets[key] = (owner, now + 30)
        return key

    def redeem(self, key: str) -> str | None:
        owner, expires = self.tickets.pop(key, ("", 0.0))
        return owner if expires > time.monotonic() else None

    def bind(self) -> CellRunner | None:
        who = acting_user.get()
        if who and self.allows(who[1]) and self.sandbox.available():
            return CellRunner(self, who[0], who[2])
        return None

    async def enter(self, owner: str, box: str) -> None:
        async with self.lock:
            key = (owner, box)
            if key not in self.running and len(self.running) >= self.config.max_active:
                raise ServerFullError("the server is full, try again later")
            await self.sandbox.start(owner, box)
            self.running[key] = self.running.get(key, 0) + 1

    async def leave(self, owner: str, box: str) -> None:
        async with self.lock:
            self.running[owner, box] -= 1
            if not self.running[owner, box]:
                del self.running[owner, box]
                # after a restart there may be sessions we have not reattached to yet
                if not await self._inside(owner, box, _BUSY):
                    await self.sandbox.stop(owner, box)  # files and packages persist

    async def boxes(self, owner: str) -> list[str]:
        return sorted({"main", *await self.sandbox.boxes(owner)})

    async def create(self, owner: str, box: str, size: str = "standard") -> None:
        if not _NAME.fullmatch(box):
            raise LimitError("use 1-24 lowercase letters, digits or hyphens")
        existing = await self.boxes(owner)
        if box not in existing and len(existing) >= self.config.max_sandboxes:
            raise LimitError(f"you can have {self.config.max_sandboxes} sandboxes")
        await self.sandbox.create(owner, box, size)

    async def delete(self, owner: str, box: str) -> None:
        if box not in await self.boxes(owner):
            raise KeyError(box)
        for shell in [s for s in self.sessions(owner) if s.box == box]:
            await self.close(owner, shell.id)
        await self.sandbox.remove(owner, box)

    def sessions(self, owner: str) -> list[Shell]:
        return [s for s in self.shells.values() if s.owner == owner]

    def get(self, owner: str, sid: str) -> Shell:
        shell = self.shells.get(sid)
        if shell is None or shell.owner != owner:
            raise KeyError(sid)
        return shell

    async def open(self, owner: str, box: str, nixpkgs: str = "") -> Shell:
        await self.recover(owner)
        if box not in await self.boxes(owner):
            raise KeyError(box)
        if len(self.sessions(owner)) >= self.config.max_sessions:
            raise LimitError(f"you can have {self.config.max_sessions} sessions")
        return await self._attach(owner, box, "nixws-" + secrets.token_hex(8), nixpkgs)

    async def type_line(self, owner: str, box: str, key: str, line: str) -> str:
        """Type a line into the session kept for ``key``, opening it first if need be."""
        sid = "nixws-" + hashlib.sha256(f"{owner}/{box}/{key}".encode()).hexdigest()[:16]
        async with self._typing:
            await self.recover(owner)
            if sid in self.shells:  # never type into an editor or a running build
                running = (await self._inside(owner, box, _PANE, sid)).strip()
                if running and running not in ("bash", "sh"):
                    raise LimitError(
                        f"the project's terminal is busy running {running}: "
                        "wait for it, or press Ctrl+C there"
                    )
            else:
                if box not in await self.boxes(owner):
                    raise KeyError(box)
                if len(self.sessions(owner)) >= self.config.max_sessions:
                    raise LimitError(f"you can have {self.config.max_sessions} sessions")
                await self._attach(owner, box, sid)
            if not await self._inside(owner, box, _TYPE, sid, line):
                raise LimitError("the terminal is still being set up, try again in a minute")
        return sid

    async def recover(self, owner: str) -> None:
        """Reattach to the shells that outlived a restart of this server."""
        async with self._recovery:
            if owner in self.recovered:
                return
            for box in await self.boxes(owner):
                for sid in (await self._inside(owner, box, _LIST)).split():
                    if sid.startswith("nixws-") and sid not in self.shells:
                        past = await self._inside(owner, box, _PAST, sid)
                        shell = await self._attach(owner, box, sid)
                        if past:  # the blank lines keep it above what tmux redraws
                            text = (past + "\n" * 60).replace("\n", "\r\n")
                            shell.history[:0] = text.encode()
            self.recovered.add(owner)

    async def _inside(self, owner: str, box: str, script: str, *args: str) -> str:
        """Run a script of ours in a sandbox; empty if it is stopped or the script fails."""
        argv = [*self.sandbox.exec_argv(owner, box), "bash", "-c", script, "bash", *args]
        process = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        out, _ = await process.communicate()
        return "" if process.returncode else out.decode(errors="replace")

    async def _attach(self, owner: str, box: str, sid: str, nixpkgs: str = "") -> Shell:
        """Show a session on a new PTY, creating it if it does not exist."""
        await self.enter(owner, box)
        argv = self.sandbox.exec_argv(owner, box, "-it", "-e", "TERM=xterm-256color")
        argv += ["bash", "-c", _SESSION, "bash", sid]
        if nixpkgs:
            argv += [nixpkgs, flake_registry(nixpkgs)]
        master, slave = pty.openpty()
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-c", _LOGIN, *argv, stdin=slave, stdout=slave, stderr=slave
            )
        except BaseException:
            os.close(master)
            await self.leave(owner, box)
            raise
        finally:
            os.close(slave)
        shell = self.shells[sid] = Shell(sid, owner, box, master, process, self._drop)
        self._watch(shell)
        return shell

    async def _drop(self, shell: Shell) -> None:
        if self.shells.pop(shell.id, None) is None:
            return
        shell.publish(b"")
        shell.release()
        if shell.process.returncode is None:
            shell.process.kill()
        await shell.process.wait()
        await self.leave(shell.owner, shell.box)

    async def close(self, owner: str, sid: str) -> None:
        shell = self.get(owner, sid)
        # killing the docker client would leave the session running inside
        await self._inside(owner, shell.box, _KILL, sid)
        await self._drop(shell)

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.get_running_loop().create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _watch(self, shell: Shell) -> None:
        """Close a shell that has had no viewer and no output for the idle time."""

        def check() -> None:
            if shell.id not in self.shells:
                return
            if not shell.viewers and time.monotonic() - shell.active >= self.config.idle:
                self._spawn(self.close(shell.owner, shell.id))
            else:
                asyncio.get_running_loop().call_later(60, check)

        asyncio.get_running_loop().call_later(60, check)

    async def stats(self, owner: str) -> list[dict[str, str]]:
        rows: list[dict[str, str]] = await self.sandbox.stats(owner)
        for row in rows:
            used = self.used.get((owner, row["sandbox"]))
            gib = "" if used is None else f"{used / 2**30:.1f} / {self.config.disk_gb} GiB"
            row["disk"] = gib
        return rows

    async def execute(
        self, owner: str, box: str, command: list[str], stdin: bytes = b"", timeout: int = 90
    ) -> str:
        """Run one command in a sandbox and return its output, or raise with what it said."""
        if stdin and (owner, box) in self.over:
            raise LimitError(_FULL)
        if box not in await self.boxes(owner):
            raise KeyError(box)
        await self.enter(owner, box)
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                *self.sandbox.exec_argv(owner, box, "-i"),
                *("timeout", "-s", "KILL", str(timeout), *command),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            assert process.stdin
            process.stdin.write(stdin)
            process.stdin.close()
            out, err = await asyncio.gather(
                _capped(process.stdout, 4_000_000), _capped(process.stderr, 4_000, ends=True)
            )
            if await process.wait():
                raise LimitError(err[0].strip() or "the command failed or took too long")
            if out[1]:
                raise LimitError("the result is too large")
            return out[0]
        finally:
            if process and process.returncode is None:
                with contextlib.suppress(ProcessLookupError):  # it may have just ended
                    process.kill()
            await self.leave(owner, box)

    async def download(
        self, owner: str, box: str, command: list[str], limit: int
    ) -> AsyncGenerator[bytes]:
        """The bytes a command writes. Going over ``limit`` or failing raises, so that a
        broken transfer is never mistaken for a whole file."""
        await self.enter(owner, box)
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                *self.sandbox.exec_argv(owner, box, "-i"),
                *("timeout", "-s", "KILL", "600", *command),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            assert process.stdout
            sent = 0
            while chunk := await process.stdout.read(65536):
                sent += len(chunk)
                if sent > limit:
                    raise LimitError("the download is too large")
                yield chunk
            if await process.wait():
                raise LimitError("the download failed")
        finally:
            if process and process.returncode is None:
                with contextlib.suppress(ProcessLookupError):  # it may have just ended
                    process.kill()
            await self.leave(owner, box)

    async def purge(self, owner: str) -> int:
        """Delete everything an owner has here: shells, containers and volumes."""
        if not self.sandbox.available():
            return 0
        for shell in self.sessions(owner):
            await self.close(owner, shell.id)
        made = await self.sandbox.boxes(owner)
        for box in {"main", *made}:
            await self.sandbox.remove(owner, box)
        return len(made)

    async def check_disk(self) -> None:
        """Warn a sandbox over its limit; close its shells after 5 minutes, or at 150%."""
        limit = self.config.disk_gb * 2**30
        for key in list(self.running):
            used = await self.sandbox.disk(*key)
            if used is None:
                continue
            self.used[key] = used
            if used <= limit:
                self.over.pop(key, None)
                continue
            first = key not in self.over
            since = self.over.setdefault(key, time.monotonic())
            shells = [s for s in self.sessions(key[0]) if s.box == key[1]]
            for shell in shells:
                if used > limit * 1.5 or time.monotonic() - since >= 300:
                    await self.close(key[0], shell.id)
                elif first:
                    shell.publish(f"\r\n{_FULL} within 5 minutes.\r\n".encode())

    def watch_disk(self) -> None:
        async def loop() -> None:
            while True:
                await asyncio.sleep(30)
                try:
                    await self.check_disk()
                except Exception:
                    logging.getLogger(__name__).exception("disk check failed")

        self._guard = asyncio.get_running_loop().create_task(loop())

    async def shutdown(self) -> None:
        """Let go without ending anything: sandboxes and their sessions keep running."""
        if self._guard:
            self._guard.cancel()
        while self.shells:
            _, shell = self.shells.popitem()
            shell.release()
            if shell.process.returncode is None:
                shell.process.kill()
            await shell.process.wait()


async def _capped(
    stream: asyncio.StreamReader | None,
    limit: int,
    *,
    ends: bool = False,
    emit: Emit | None = None,
    name: str = "",
) -> tuple[str, bool]:
    """Read a stream within ``limit``; with ``emit``, report it as it arrives."""
    kept = KeptOutput(limit, ends=ends)
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    while stream and (chunk := await stream.read(65536)):
        first = kept.add(chunk)
        if emit and (text := decoder.decode(first)):
            emit(name, text)
    if emit and (text := decoder.decode(kept.rest(), final=True)):
        emit(name, text)
    return kept.text(), kept.truncated


class CellRunner:
    """A ``Runner`` that executes a notebook cell in its owner's main sandbox."""

    name = "workspace"

    def __init__(self, service: WorkspaceService, owner: str, notebook: str = "") -> None:
        self.service, self.owner = service, owner
        self.state = hashlib.sha256(notebook.encode()).hexdigest()[:16]

    def available(self, kind: CellKind) -> bool:
        return True

    async def _enter(self) -> None:
        """Start the sandbox, refusing in the runner's own words (and so with a clear answer)."""
        try:
            await self.service.enter(self.owner, "main")
        except ServerFullError as exc:
            raise RunnerBusyError(str(exc)) from exc
        except LimitError as exc:
            raise RunnerUnavailableError(f"the sandbox could not be started: {exc}") from exc

    async def retire(self, used: str, keep: int) -> None:
        await self.service._inside(self.owner, "main", _RETIRE, used, str(keep))

    @contextlib.asynccontextmanager
    async def held(self) -> AsyncIterator[None]:
        """Keep the sandbox running between runs; it is stopped when the last one leaves."""
        await self._enter()
        try:
            yield
        finally:
            await self.service.leave(self.owner, "main")

    async def run(self, request: RunRequest, limits: Any) -> Execution:
        return await self._run(request, limits, None)

    async def run_live(self, request: RunRequest, limits: Any, emit: Emit) -> Execution:
        return await self._run(request, limits, emit)

    async def _run(self, request: RunRequest, limits: Any, emit: Emit | None) -> Execution:
        if request.kind is CellKind.BASH:
            command = ["bash", "-lc", _CELL, "bash", self.state, request.code]
            if request.nixpkgs:
                command += [request.nixpkgs, flake_registry(request.nixpkgs)]
            label = "bash -lc"
        else:
            flags = ["--eval", "--strict"] if request.mode is EvalMode.EVAL else []
            flags += ["--json"] if request.json_output and flags else []
            flags += ["-I", f"nixpkgs={request.nixpkgs}"] if request.nixpkgs else []
            command = ["nix-instantiate", *flags, *expression_argv(request, "-E")]
            label = " ".join(["nix-instantiate", *flags, "-E"])
        if (self.owner, "main") in self.service.over:
            if emit:
                emit("stderr", _FULL)
            return Execution(self.name, "", "", _FULL, 1, 0.0, False, False)
        await self._enter()
        process, started = None, time.monotonic()
        run_id = secrets.token_hex(8)
        brief = summarised(request)  # its errors are tidied up, so they are sent at the end
        try:
            process = await asyncio.create_subprocess_exec(
                *self.service.sandbox.exec_argv(self.owner, "main", "-i"),
                *("bash", "-c", _TRACKED, "bash", run_id),
                *("timeout", "-s", "KILL", str(limits.timeout), *command),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.gather(
                _capped(process.stdout, limits.max_output_bytes, emit=emit, name="stdout"),
                _capped(
                    process.stderr,
                    limits.max_output_bytes,
                    ends=True,
                    emit=None if brief else emit,
                    name="stderr",
                ),
            )
            code = await process.wait()
            spent = time.monotonic() - started
            timed_out = code in (137, -9) and spent >= limits.timeout
            stderr = own_error(err[0]) if brief else err[0]
            if brief and emit and stderr:
                emit("stderr", stderr)
            return Execution(
                *(self.name, label, out[0], stderr, code),
                *(spent * 1000, timed_out, out[1] or err[1]),
            )
        finally:
            if process and process.returncode is None:  # stopped: end it inside the sandbox too
                await self.service._inside(self.owner, "main", _STOP, run_id)
                with contextlib.suppress(ProcessLookupError):  # it may have just ended
                    process.kill()
            await self.service.leave(self.owner, "main")
