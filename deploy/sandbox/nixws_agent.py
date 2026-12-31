#!/usr/bin/env python3
"""Typed, zero-dependency in-sandbox helper agent for Nix Studio workspaces.

Replaces fragile inline shell interpolation with a structured JSON RPC interface
over stdin/stdout, plus binary streaming helpers for archives and build outputs.

Usage:
    nixws-agent                       # JSON request on stdin -> JSON response on stdout
    nixws-agent stream archive <name> # Stream ~/projects/<name> (.tar.gz, excluding result)
    nixws-agent stream result <name>  # Stream ~/projects/<name>/result
    nixws-agent run-job <id> <name> <kind> <cwd> -- <argv...>
                                      # Run a tracked project command with exit/log capture
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any

_PROJECT_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_JOB_ID = re.compile(r"^[a-f0-9]{12,64}$")
_RUN_ID = re.compile(r"^[a-f0-9]{8,64}$")
_AT = re.compile(r"\bat [^\n]*?:(\d+):(\d+):")
_MAX_FILES_PARSE = 100
_MAX_LOG_TAIL = 16_384
_MAX_READ_BYTES = 4_000_000
_MAX_FILE_BYTES = 2_000_000


def _home() -> Path:
    return Path(os.environ.get("HOME") or "/root").resolve()


def _projects_dir() -> Path:
    return _home() / "projects"


def _jobs_dir() -> Path:
    return _home() / ".cache" / "nixws" / "jobs"


def _tmux_bin() -> str:
    found = shutil.which("tmux")
    if found:
        return found
    fallback = _home() / ".nixws-tmux" / "bin" / "tmux"
    return str(fallback)


def _bin(name: str) -> str:
    return shutil.which(name) or name


def _check_project_name(name: str) -> str:
    if not isinstance(name, str) or not _PROJECT_NAME.fullmatch(name):
        raise ValueError("use 1-40 lowercase letters, digits or hyphens")
    return name


def _check_session_id(sid: str) -> str:
    if not isinstance(sid, str) or not _SESSION_ID.fullmatch(sid):
        raise ValueError("invalid session id")
    return sid


def _check_job_id(job_id: str) -> str:
    if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
        raise ValueError("invalid job id")
    return job_id


def _check_rel_file(rel: str) -> Path:
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        raise ValueError("invalid file path")
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts:
        raise ValueError("path must stay inside the project folder")
    return p


def _resolve_home_path(raw: str) -> Path:
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise ValueError("invalid path")
    home = _home()
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = home / candidate
    resolved = candidate.resolve(strict=False)
    strict = os.environ.get("NIXWS_STRICT_HOME", "1") != "0"
    if strict and resolved != home and home not in resolved.parents:
        raise ValueError("path must stay inside the sandbox home directory")
    return resolved


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".nixws-tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _atomic_write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".nixws-tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _project_names() -> list[str]:
    root = _projects_dir()
    if not root.is_dir():
        return []
    found: list[str] = []
    for child in sorted(root.iterdir()):
        if (
            child.is_dir()
            and _PROJECT_NAME.fullmatch(child.name)
            and (child / "flake.nix").is_file()
        ):
            found.append(child.name)
    return found


def _run_cmd(
    argv: list[str], *, cwd: Path | None = None, timeout: int = 90
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        argv,
        cwd=str(cwd) if cwd is not None else None,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _dir_size_bytes(target: Path) -> int:
    if target.is_symlink():
        target = target.resolve(strict=False)
    if not target.exists():
        return 0
    if target.is_file():
        return target.stat().st_size
    total = 0
    for root, _, files in os.walk(target):
        for fname in files:
            fpath = Path(root) / fname
            with contextlib.suppress(OSError):
                if not fpath.is_symlink():
                    total += fpath.stat().st_size
    return total


def _tail_text(path: Path, max_bytes: int = _MAX_LOG_TAIL) -> str:
    if not path.is_file():
        return ""
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
            return handle.read(max_bytes).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _op_ping(_: dict[str, Any]) -> dict[str, Any]:
    return {
        "home": str(_home()),
        "tmux": os.access(_tmux_bin(), os.X_OK),
        "nix": shutil.which("nix") is not None,
        "git": shutil.which("git") is not None,
        "statix": shutil.which("statix") is not None,
        "deadnix": shutil.which("deadnix") is not None,
        "jq": shutil.which("jq") is not None,
    }


def _op_disk_usage(_: dict[str, Any]) -> dict[str, Any]:
    proc = _run_cmd([_bin("du"), "-sxk", "/", "/nix", str(_home())], timeout=20)
    total_kib = 0
    found = False
    for line in proc.stdout.splitlines():
        parts = line.split()
        if parts and parts[0].isdigit():
            total_kib += int(parts[0])
            found = True
    return {"bytes": total_kib * 1024 if found else None}


def _op_file_list(req: dict[str, Any]) -> dict[str, Any]:
    target = _resolve_home_path(str(req.get("path", ".")))
    if not target.is_dir():
        raise FileNotFoundError(f"not a directory: {req.get('path', '.')}")
    entries: list[str] = []
    for child in sorted(target.iterdir(), key=lambda p: p.name):
        entries.append(child.name + ("/" if child.is_dir() else ""))
    return {"entries": entries}


def _op_file_read(req: dict[str, Any]) -> dict[str, Any]:
    raw = str(req["path"])
    target = _resolve_home_path(raw)
    if not target.is_file():
        raise FileNotFoundError(f"no such file: {raw}")
    data = target.read_bytes()
    if len(data) > _MAX_READ_BYTES:
        raise ValueError("the result is too large")
    if b"\x00" in data:
        return {"path": raw, "content": "", "binary": True}
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return {"path": raw, "content": "", "binary": True}
    return {"path": raw, "content": text, "binary": False}


def _op_file_write(req: dict[str, Any]) -> dict[str, Any]:
    raw = str(req["path"])
    target = _resolve_home_path(raw)
    content = str(req["content"]).encode("utf-8")
    if len(content) > _MAX_FILE_BYTES:
        raise ValueError("file exceeds maximum allowed size")
    _atomic_write_bytes(target, content)
    return {"path": raw, "bytes": len(content)}


def _op_file_delete(req: dict[str, Any]) -> dict[str, Any]:
    raw = str(req["path"])
    target = _resolve_home_path(raw)
    if target.is_dir() and not target.is_symlink():
        raise ValueError("cannot delete a directory with this operation")
    if not target.exists() and not target.is_symlink():
        raise FileNotFoundError(f"no such file: {raw}")
    target.unlink()
    return {"deleted": raw}


def _op_file_rename(req: dict[str, Any]) -> dict[str, Any]:
    src = _resolve_home_path(str(req["path"]))
    dst = _resolve_home_path(str(req["to"]))
    if not src.exists() and not src.is_symlink():
        raise FileNotFoundError(f"no such file: {req['path']}")
    if dst.exists() or dst.is_symlink():
        raise FileExistsError("that name is taken")
    dst.parent.mkdir(parents=True, exist_ok=True)
    os.rename(src, dst)
    return {"renamed": str(req["to"])}


def _op_project_list(_: dict[str, Any]) -> dict[str, Any]:
    return {"names": _project_names()}


def _op_project_create(req: dict[str, Any]) -> dict[str, Any]:
    name = _check_project_name(str(req["name"]))
    files = req.get("files") or []
    if not isinstance(files, list):
        raise ValueError("files must be a list")
    root = _projects_dir()
    root.mkdir(parents=True, exist_ok=True)
    project_dir = root / name
    try:
        project_dir.mkdir(exist_ok=False)
    except FileExistsError:
        return {"status": "exists", "names": _project_names()}
    try:
        for item in files:
            rel = _check_rel_file(str(item["path"]))
            _atomic_write_text(project_dir / rel, str(item["content"]))
    except BaseException:
        shutil.rmtree(project_dir, ignore_errors=True)
        raise
    return {"status": "created", "name": name, "names": _project_names()}


def _op_project_delete(req: dict[str, Any]) -> dict[str, Any]:
    name = _check_project_name(str(req["name"]))
    project_dir = _projects_dir() / name
    if not project_dir.is_dir():
        return {"status": "missing"}
    shutil.rmtree(project_dir)
    return {"status": "deleted"}


def _op_project_rename(req: dict[str, Any]) -> dict[str, Any]:
    name = _check_project_name(str(req["name"]))
    to = _check_project_name(str(req["to"]))
    root = _projects_dir()
    src = root / name
    dst = root / to
    if not src.is_dir():
        return {"status": "missing"}
    if dst.exists() or dst.is_symlink():
        return {"status": "exists"}
    os.rename(src, dst)
    return {"status": "renamed"}


def _op_project_inspect(req: dict[str, Any]) -> dict[str, Any]:
    name = _check_project_name(str(req["name"]))
    project_dir = _projects_dir() / name
    if not (project_dir / "flake.nix").is_file():
        return {"status": "missing"}
    timeout = int(req.get("timeout", 280))
    nix = _bin("nix")
    sys_proc = _run_cmd(
        [nix, "eval", "--impure", "--raw", "--expr", "builtins.currentSystem"],
        cwd=project_dir,
        timeout=timeout,
    )
    if sys_proc.returncode != 0:
        raise RuntimeError(sys_proc.stderr.strip() or "nix eval failed")
    show_proc = _run_cmd(
        [nix, "flake", "show", "--json", "."],
        cwd=project_dir,
        timeout=timeout,
    )
    if show_proc.returncode != 0:
        raise RuntimeError(show_proc.stderr.strip() or "nix flake show failed")
    meta_proc = _run_cmd(
        [nix, "flake", "metadata", "--json", "."],
        cwd=project_dir,
        timeout=timeout,
    )
    if meta_proc.returncode != 0:
        raise RuntimeError(meta_proc.stderr.strip() or "nix flake metadata failed")
    return {
        "status": "ok",
        "system": sys_proc.stdout.strip(),
        "show": json.loads(show_proc.stdout),
        "metadata": json.loads(meta_proc.stdout),
    }


def _op_project_problems(req: dict[str, Any]) -> dict[str, Any]:
    name = _check_project_name(str(req["name"]))
    project_dir = _projects_dir() / name
    if not project_dir.is_dir():
        return {"status": "missing"}
    nix_inst = _bin("nix-instantiate")
    candidates: list[Path] = []
    for root, dirs, files in os.walk(project_dir):
        dirs[:] = sorted(d for d in dirs if d != ".git")
        for fname in sorted(files):
            if fname.endswith(".nix"):
                candidates.append(Path(root) / fname)
                if len(candidates) >= _MAX_FILES_PARSE:
                    break
        if len(candidates) >= _MAX_FILES_PARSE:
            break
    problems: list[dict[str, Any]] = []
    for fpath in candidates:
        proc = _run_cmd([nix_inst, "--parse", str(fpath)], cwd=project_dir, timeout=30)
        if proc.returncode == 0:
            continue
        said = proc.stderr.strip()
        lines = said.splitlines() or [""]
        first = next((ln for ln in lines if ln.lstrip().startswith("error:")), lines[0])
        at = _AT.search(said)
        line, col = (int(at[1]), int(at[2])) if at else (0, 0)
        problems.append(
            {
                "file": str(fpath.relative_to(project_dir)),
                "line": line,
                "column": col,
                "message": first.strip().removeprefix("error: "),
            }
        )
    return {"status": "ok", "problems": problems}


def _op_project_search(req: dict[str, Any]) -> dict[str, Any]:
    name = _check_project_name(str(req["name"]))
    expr = str(req["expr"])
    project_dir = _projects_dir() / name
    if not project_dir.is_dir():
        return {"status": "missing"}
    timeout = int(req.get("timeout", 280))
    nix = _bin("nix")
    sys_proc = _run_cmd(
        [nix, "eval", "--impure", "--raw", "--expr", "builtins.currentSystem"],
        cwd=project_dir,
        timeout=timeout,
    )
    if sys_proc.returncode != 0:
        raise RuntimeError(sys_proc.stderr.strip() or "nix eval failed")
    system = sys_proc.stdout.strip()
    proc = _run_cmd(
        [
            nix,
            "eval",
            "--json",
            "--inputs-from",
            ".",
            f"nixpkgs#legacyPackages.{system}",
            "--apply",
            expr,
        ],
        cwd=project_dir,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "nix search failed")
    return {"status": "ok", "matches": json.loads(proc.stdout)}


def _op_project_result_info(req: dict[str, Any]) -> dict[str, Any]:
    name = _check_project_name(str(req["name"]))
    link = _projects_dir() / name / "result"
    if not link.exists():
        return {"status": "missing"}
    target = link.resolve(strict=True)
    kind = "dir" if target.is_dir() else "file"
    return {
        "status": "ok",
        "kind": kind,
        "size": _dir_size_bytes(target),
        "store_name": target.name,
        "store_path": str(target),
    }


def _op_tmux_list(_: dict[str, Any]) -> dict[str, Any]:
    tmux = _tmux_bin()
    if not os.access(tmux, os.X_OK):
        return {"sessions": []}
    proc = _run_cmd([tmux, "-L", "nixws", "list-sessions", "-F", "#{session_name}"], timeout=10)
    if proc.returncode != 0:
        return {"sessions": []}
    return {"sessions": [s.strip() for s in proc.stdout.splitlines() if s.strip()]}


def _op_tmux_busy(_: dict[str, Any]) -> dict[str, Any]:
    setup = Path("/tmp/nixws-setup.lock").is_dir()  # noqa: S108 (in-sandbox lock path)
    tmux = _tmux_bin()
    has_sessions = False
    if os.access(tmux, os.X_OK):
        proc = _run_cmd([tmux, "-L", "nixws", "ls"], timeout=10)
        has_sessions = proc.returncode == 0 and bool(proc.stdout.strip())
    return {"busy": setup or has_sessions, "setup": setup, "sessions": has_sessions}


def _op_tmux_capture(req: dict[str, Any]) -> dict[str, Any]:
    sid = _check_session_id(str(req["session"]))
    lines = int(req.get("lines", 2000))
    tmux = _tmux_bin()
    if not os.access(tmux, os.X_OK):
        return {"text": ""}
    proc = _run_cmd(
        [tmux, "-L", "nixws", "capture-pane", "-p", "-e", "-S", f"-{lines}", "-E", "-1", "-t", sid],
        timeout=10,
    )
    return {"text": proc.stdout if proc.returncode == 0 else ""}


def _op_tmux_pane_command(req: dict[str, Any]) -> dict[str, Any]:
    sid = _check_session_id(str(req["session"]))
    tmux = _tmux_bin()
    if not os.access(tmux, os.X_OK):
        return {"command": ""}
    pid_proc = _run_cmd(
        [tmux, "-L", "nixws", "display-message", "-p", "-t", f"={sid}:", "#{pane_pid}"],
        timeout=10,
    )
    if pid_proc.returncode != 0:
        return {"command": ""}
    pane_pid = pid_proc.stdout.strip()
    # On gVisor, tmux's #{pane_current_command} can remain stuck at the initial wrapper (e.g. env);
    # /proc/<pane_pid>/stat field tpgid identifies the live foreground process group leader.
    if pane_pid.isdigit():
        stat_path = Path(f"/proc/{pane_pid}/stat")
        with contextlib.suppress(OSError, ValueError, IndexError):
            stat_text = stat_path.read_text(encoding="utf-8")
            after_comm = stat_text.rsplit(") ", 1)[1].split()
            tpgid = int(after_comm[5])
            if tpgid > 0:
                comm = Path(f"/proc/{tpgid}/comm").read_text(encoding="utf-8").strip()
                if comm:
                    return {"command": comm}
    cmd_proc = _run_cmd(
        [tmux, "-L", "nixws", "display-message", "-p", "-t", f"={sid}:", "#{pane_current_command}"],
        timeout=10,
    )
    return {"command": cmd_proc.stdout.strip() if cmd_proc.returncode == 0 else ""}


def _op_tmux_type(req: dict[str, Any]) -> dict[str, Any]:
    sid = _check_session_id(str(req["session"]))
    line = str(req["line"])
    wait_seconds = float(req.get("wait_seconds", 30.0))
    tmux = _tmux_bin()
    if not os.access(tmux, os.X_OK):
        return {"ok": False}
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        check = _run_cmd([tmux, "-L", "nixws", "has-session", "-t", f"={sid}"], timeout=5)
        if check.returncode == 0:
            break
        time.sleep(0.2)
    else:
        return {"ok": False}
    s1 = _run_cmd(
        [tmux, "-L", "nixws", "send-keys", "-t", f"={sid}:", "-l", "--", line], timeout=10
    )
    if s1.returncode != 0:
        return {"ok": False}
    s2 = _run_cmd([tmux, "-L", "nixws", "send-keys", "-t", f"={sid}:", "Enter"], timeout=10)
    return {"ok": s2.returncode == 0}


def _op_tmux_kill(req: dict[str, Any]) -> dict[str, Any]:
    sid = _check_session_id(str(req["session"]))
    tmux = _tmux_bin()
    if os.access(tmux, os.X_OK):
        _run_cmd([tmux, "-L", "nixws", "kill-session", "-t", sid], timeout=10)
    pidfile = Path(f"/tmp/{sid}")  # noqa: S108 (in-sandbox pidfile)
    if pidfile.is_file():
        with contextlib.suppress(OSError, ValueError):
            os.kill(int(pidfile.read_text(encoding="utf-8").strip()), signal.SIGHUP)
        with contextlib.suppress(OSError):
            pidfile.unlink()
    return {"ok": True}


def _op_pin_retire(req: dict[str, Any]) -> dict[str, Any]:
    used = str(req["used"])
    keep = max(0, int(req["keep"]))
    pin_file = _home() / ".nixws-pins"
    entries: list[str] = []
    if pin_file.is_file():
        entries = [
            ln for ln in pin_file.read_text(encoding="utf-8").splitlines() if ln and ln != used
        ]
    entries.append(used)
    removed: list[str] = []
    while len(entries) > keep:
        old = entries.pop(0)
        _run_cmd([_bin("nix-store"), "--delete", old], timeout=60)
        shutil.rmtree(_home() / ".cache" / "nix" / "tarball-cache", ignore_errors=True)
        removed.append(old)
    _atomic_write_text(pin_file, "\n".join(entries) + "\n")
    return {"kept": entries, "removed": removed}


def _op_cell_stop(req: dict[str, Any]) -> dict[str, Any]:
    run_id = str(req["run_id"])
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError("invalid run id")
    pidfile = Path(f"/tmp/nixws-run-{run_id}")  # noqa: S108 (in-sandbox run pidfile)
    if not pidfile.is_file():
        return {"killed": False}
    try:
        pgid = int(pidfile.read_text(encoding="utf-8").strip())
        os.killpg(pgid, signal.SIGKILL)
        return {"killed": True}
    except OSError, ValueError:
        return {"killed": False}


def _op_job_status(req: dict[str, Any]) -> dict[str, Any]:
    job_id = _check_job_id(str(req["job_id"]))
    meta_path = _jobs_dir() / f"{job_id}.json"
    if not meta_path.is_file():
        return {"status": "missing"}
    data = json.loads(meta_path.read_text(encoding="utf-8"))
    agent = data.get("agent_pid")
    if data.get("status") == "running" and agent and not _alive(int(agent)):
        # the sandbox was restarted under it, so nothing will ever finish this job
        data.update(status="failed", finished_at=time.time())
    log_path = _jobs_dir() / f"{job_id}.log"
    data["log_tail"] = _tail_text(log_path)
    return data


def _op_job_cancel(req: dict[str, Any]) -> dict[str, Any]:
    job_id = _check_job_id(str(req["job_id"]))
    meta_path = _jobs_dir() / f"{job_id}.json"
    if not meta_path.is_file():
        return {"status": "missing"}
    data = json.loads(meta_path.read_text(encoding="utf-8"))
    pid = data.get("pgid")
    if data.get("status") == "running" and isinstance(pid, int) and pid > 0:
        with contextlib.suppress(OSError):
            os.killpg(pid, signal.SIGTERM)
            time.sleep(0.2)
            os.killpg(pid, signal.SIGKILL)
    data["status"] = "cancelled"
    data["finished_at"] = time.time()
    _atomic_write_text(meta_path, json.dumps(data))
    return {"status": "cancelled"}


_HANDLERS = {
    "ping": _op_ping,
    "disk-usage": _op_disk_usage,
    "file-list": _op_file_list,
    "file-read": _op_file_read,
    "file-write": _op_file_write,
    "file-delete": _op_file_delete,
    "file-rename": _op_file_rename,
    "project-list": _op_project_list,
    "project-create": _op_project_create,
    "project-delete": _op_project_delete,
    "project-rename": _op_project_rename,
    "project-inspect": _op_project_inspect,
    "project-problems": _op_project_problems,
    "project-search": _op_project_search,
    "project-result-info": _op_project_result_info,
    "tmux-list": _op_tmux_list,
    "tmux-busy": _op_tmux_busy,
    "tmux-capture": _op_tmux_capture,
    "tmux-pane-command": _op_tmux_pane_command,
    "tmux-type": _op_tmux_type,
    "tmux-kill": _op_tmux_kill,
    "pin-retire": _op_pin_retire,
    "cell-stop": _op_cell_stop,
    "job-status": _op_job_status,
    "job-cancel": _op_job_cancel,
}


def _stream_archive(name: str) -> int:
    name = _check_project_name(name)
    project_dir = _projects_dir() / name
    if not project_dir.is_dir():
        sys.stderr.write("missing\n")
        return 2

    def exclude_result(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        parts = Path(info.name).parts
        if len(parts) >= 2 and parts[1] == "result":
            return None
        return info

    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz") as archive:
        archive.add(project_dir, arcname=name, filter=exclude_result)
    return 0


def _stream_result(name: str) -> int:
    name = _check_project_name(name)
    link = _projects_dir() / name / "result"
    if not link.exists():
        sys.stderr.write("missing\n")
        return 2
    target = link.resolve(strict=True)
    if target.is_dir():
        with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz", dereference=True) as archive:
            for child in sorted(target.iterdir(), key=lambda p: p.name):
                archive.add(child, arcname=child.name)
    else:
        with target.open("rb") as handle:
            shutil.copyfileobj(handle, sys.stdout.buffer, length=65536)
    return 0


def _stop_group(proc: subprocess.Popen[bytes]) -> None:
    """The command has its own process group, so Ctrl+C does not reach it by itself."""
    with contextlib.suppress(OSError):
        os.killpg(proc.pid, signal.SIGINT)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired, KeyboardInterrupt:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _run_job(args: list[str]) -> int:
    if "--" not in args:
        sys.stderr.write("missing -- separator\n")
        return 2
    sep = args.index("--")
    meta_args, cmd = args[:sep], args[sep + 1 :]
    if len(meta_args) != 4 or not cmd:
        sys.stderr.write("usage: run-job <id> <project> <action> <cwd> -- <argv...>\n")
        return 2
    job_id = _check_job_id(meta_args[0])
    project = _check_project_name(meta_args[1])
    action = meta_args[2]
    cwd = Path(meta_args[3])
    jobs = _jobs_dir()
    jobs.mkdir(parents=True, exist_ok=True)
    meta_path = jobs / f"{job_id}.json"
    log_path = jobs / f"{job_id}.log"
    started = time.time()
    meta: dict[str, Any] = {
        "id": job_id,
        "project": project,
        "action": action,
        "status": "running",
        "started_at": started,
        "finished_at": None,
        "exit_code": None,
        "store_path": "",
        "pgid": os.getpid(),
        "agent_pid": os.getpid(),
    }
    _atomic_write_text(meta_path, json.dumps(meta))
    exit_code = 1
    proc: subprocess.Popen[bytes] | None = None
    # a closed terminal or a stop request ends the job the same way Ctrl+C does
    for name in ("SIGTERM", "SIGHUP"):
        signal.signal(getattr(signal, name), signal.default_int_handler)
    try:
        with log_path.open("wb") as log_handle:
            proc = subprocess.Popen(  # noqa: S603
                cmd,
                cwd=str(cwd) if cwd.is_dir() else str(_home()),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            meta["pgid"] = proc.pid
            _atomic_write_text(meta_path, json.dumps(meta))
            assert proc.stdout is not None
            while chunk := proc.stdout.read(4096):
                sys.stdout.buffer.write(chunk)
                sys.stdout.buffer.flush()
                log_handle.write(chunk)
                log_handle.flush()
            exit_code = proc.wait()
    except KeyboardInterrupt:
        exit_code = 130
        if proc is not None:
            _stop_group(proc)
    except OSError as exc:
        sys.stderr.write(f"{exc}\n")
        with log_path.open("ab") as log_handle:
            log_handle.write(f"{exc}\n".encode())
        exit_code = 127
    finally:
        store_path = ""
        result_link = _projects_dir() / project / "result"
        if action == "build" and exit_code == 0 and result_link.exists():
            with contextlib.suppress(OSError):
                store_path = str(result_link.resolve(strict=True))
        # Preserve cancelled status if cancel arrived while running.
        current_status = ""
        with contextlib.suppress(OSError, ValueError):
            raw_meta = meta_path.read_text(encoding="utf-8")
            current_status = str(json.loads(raw_meta).get("status", ""))
        if current_status == "cancelled":
            status = "cancelled"
        elif exit_code == 0:
            status = "succeeded"
        elif exit_code == 130:
            status = "cancelled"
        else:
            status = "failed"
        meta.update(
            {
                "status": status,
                "finished_at": time.time(),
                "exit_code": exit_code,
                "store_path": store_path,
            }
        )
        _atomic_write_text(meta_path, json.dumps(meta))
    return exit_code


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] == "stream" and len(args) == 3:
        if args[1] == "archive":
            return _stream_archive(args[2])
        if args[1] == "result":
            return _stream_result(args[2])
        sys.stderr.write("unknown stream op\n")
        return 2
    if args and args[0] == "run-job":
        return _run_job(args[1:])
    try:
        raw = sys.stdin.read()
        req = json.loads(raw) if raw.strip() else {}
        op = str(req.get("op", ""))
        handler = _HANDLERS.get(op)
        if handler is None:
            raise ValueError(f"unknown op: {op!r}")
        data = handler(req)
        sys.stdout.write(json.dumps({"ok": True, "data": data}))
        return 0
    except FileNotFoundError as exc:
        sys.stdout.write(json.dumps({"ok": False, "code": "not_found", "error": str(exc)}))
        return 1
    except FileExistsError as exc:
        sys.stdout.write(json.dumps({"ok": False, "code": "exists", "error": str(exc)}))
        return 1
    except ValueError as exc:
        sys.stdout.write(json.dumps({"ok": False, "code": "invalid", "error": str(exc)}))
        return 1
    except subprocess.TimeoutExpired:
        sys.stdout.write(json.dumps({"ok": False, "code": "timeout", "error": "command timed out"}))
        return 1
    except Exception as exc:
        sys.stdout.write(json.dumps({"ok": False, "code": "error", "error": str(exc)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
