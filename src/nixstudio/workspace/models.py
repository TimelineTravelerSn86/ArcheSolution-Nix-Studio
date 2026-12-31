"""Plain data types of nixstudio.workspace."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SessionInfo:
    id: str
    sandbox: str


@dataclass(frozen=True, slots=True)
class SandboxStats:
    sandbox: str
    cpu: str
    memory: str = ""
    memory_percent: str = ""
    processes: str = ""
    disk: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "sandbox": self.sandbox,
            "cpu": self.cpu,
            "memory": self.memory,
            "memory_percent": self.memory_percent,
            "processes": self.processes,
            "disk": self.disk,
        }


@dataclass(frozen=True, slots=True)
class FileContent:
    path: str
    content: str
