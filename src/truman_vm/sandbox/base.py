from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass
class CommandResult:
    returncode: int
    stdout: str
    stderr: str
    success: bool = True


@dataclass
class SandboxInfo:
    backend_name: str
    isolation_level: str
    virtual_time: str
    proxy_mode: str
    workspace_path: str
    extra: dict[str, Any] = field(default_factory=dict)


class SandboxBackend(ABC):
    """Pluggable isolation contract implemented by QEMU VM and Local Sandbox backends."""

    @abstractmethod
    async def start(self) -> None:
        ...

    @abstractmethod
    async def stop(self) -> None:
        ...

    @abstractmethod
    async def exec_command(self, command: str, timeout: int = 30) -> CommandResult:
        ...

    @abstractmethod
    async def write_file(self, rel_path: str, content: str, mtime: str | None = None) -> str:
        ...

    @abstractmethod
    async def read_file(self, rel_path: str) -> str:
        ...

    @abstractmethod
    async def list_files(self) -> list[str]:
        ...

    @abstractmethod
    async def snapshot(self, name: str) -> str:
        ...

    @abstractmethod
    async def restore_snapshot(self, name: str) -> None:
        ...

    async def set_virtual_time(self, iso_time: str) -> None:
        """Synchronize the sandbox guest clock with WorldLedger virtual_time."""
        return None

    @abstractmethod
    def info(self) -> SandboxInfo:
        ...
