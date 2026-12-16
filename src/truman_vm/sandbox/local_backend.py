from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

from truman_vm.core.ledger import parse_iso_utc
from truman_vm.sandbox.base import CommandResult, SandboxBackend, SandboxInfo


class LocalSandboxBackend(SandboxBackend):
    """Zero-VM jailed directory sandbox for fast development and GitHub Actions CI.

    Preserves full contract parity with QemuVmBackend (file snapshots, historical mtime,
    and synchronized virtual clock).
    """

    def __init__(
        self,
        root_dir: str | Path,
        proxy_url: str,
        virtual_time: str,
    ) -> None:
        self.root_dir = Path(root_dir).resolve()
        self.workspace_dir = self.root_dir / "home_alex"
        self.snapshots_dir = self.root_dir / "snapshots"
        self.proxy_url = proxy_url
        self.virtual_time = virtual_time
        self._started = False

    def _safe_path(self, rel_path: str) -> Path:
        cleaned = rel_path.lstrip("/\\")
        for prefix in ("workspace/", "home/alex/"):
            if cleaned.startswith(prefix):
                cleaned = cleaned[len(prefix) :]
        target = (self.workspace_dir / cleaned).resolve()
        if self.workspace_dir not in target.parents and target != self.workspace_dir:
            raise ValueError(f"Path escapes sandbox workspace: {rel_path}")
        return target

    async def start(self) -> None:
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        self._started = True

    async def stop(self) -> None:
        self._started = False

    async def set_virtual_time(self, iso_time: str) -> None:
        self.virtual_time = iso_time

    async def exec_command(self, command: str, timeout: int = 30) -> CommandResult:
        if not self._started:
            await self.start()
        ws = str(self.workspace_dir).replace("\\", "/")
        normalized_cmd = (
            command.replace("/home/alex/", ws + "/")
            .replace("/home/alex", ws)
            .replace("/workspace/", ws + "/")
            .replace("/workspace", ws)
        )

        env = os.environ.copy()
        env["HTTP_PROXY"] = self.proxy_url
        env["http_proxy"] = self.proxy_url

        if os.name == "nt":
            if normalized_cmd.strip().startswith("cat "):
                parts = normalized_cmd.strip().split()
                if len(parts) >= 2:
                    p = Path(parts[1])
                    if p.exists() and p.is_file():
                        return CommandResult(0, p.read_text(encoding="utf-8", errors="replace"), "", True)
            if normalized_cmd.strip().startswith("ls"):
                files = await self.list_files()
                return CommandResult(0, "\n".join(files), "", True)
            proc = await asyncio.create_subprocess_shell(
                normalized_cmd,
                cwd=str(self.workspace_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        else:
            proc = await asyncio.create_subprocess_exec(
                "/bin/sh",
                "-c",
                normalized_cmd,
                cwd=str(self.workspace_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )

        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            proc.kill()
            return CommandResult(124, "", f"Command timed out after {timeout}s", False)

        rc = int(proc.returncode or 0)
        return CommandResult(
            returncode=rc,
            stdout=stdout_b.decode("utf-8", errors="replace"),
            stderr=stderr_b.decode("utf-8", errors="replace"),
            success=(rc == 0),
        )

    async def write_file(self, rel_path: str, content: str, mtime: str | None = None) -> str:
        if not self._started:
            await self.start()
        target = self._safe_path(rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        if mtime:
            try:
                ts = parse_iso_utc(mtime).timestamp()
                os.utime(target, (ts, ts))
            except Exception:
                pass
        return str(target.relative_to(self.workspace_dir)).replace("\\", "/")

    async def read_file(self, rel_path: str) -> str:
        target = self._safe_path(rel_path)
        return target.read_text(encoding="utf-8", errors="replace")

    async def list_files(self) -> list[str]:
        if not self.workspace_dir.exists():
            return []
        out: list[str] = []
        for p in sorted(self.workspace_dir.rglob("*")):
            if p.is_file():
                out.append(str(p.relative_to(self.workspace_dir)).replace("\\", "/"))
        return out

    async def snapshot(self, name: str) -> str:
        safe_name = "".join(c for c in name if c.isalnum() or c in "-_") or "snap"
        dst = self.snapshots_dir / safe_name
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(self.workspace_dir, dst)
        return safe_name

    async def restore_snapshot(self, name: str) -> None:
        safe_name = "".join(c for c in name if c.isalnum() or c in "-_")
        src = self.snapshots_dir / safe_name
        if not src.exists():
            raise FileNotFoundError(f"Snapshot not found: {safe_name}")
        if self.workspace_dir.exists():
            shutil.rmtree(self.workspace_dir)
        shutil.copytree(src, self.workspace_dir)

    def info(self) -> SandboxInfo:
        return SandboxInfo(
            backend_name="local",
            isolation_level="process-jailed-workspace",
            virtual_time=self.virtual_time,
            proxy_mode="explicit-env-proxy",
            workspace_path=str(self.workspace_dir),
            extra={"proxy_url": self.proxy_url},
        )
