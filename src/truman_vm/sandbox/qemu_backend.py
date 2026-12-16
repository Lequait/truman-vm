from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from truman_vm.sandbox.base import CommandResult, SandboxBackend, SandboxInfo


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def detect_qemu_binary() -> str | None:
    for candidate in ("qemu-system-x86_64", "qemu-system-x86_64.exe"):
        found = shutil.which(candidate)
        if found:
            return found
    # Common Windows install paths from winget / official QEMU installer
    if os.name == "nt":
        for p in (
            Path(r"C:\Program Files\qemu\qemu-system-x86_64.exe"),
            Path(r"C:\Program Files (x86)\qemu\qemu-system-x86_64.exe"),
        ):
            if p.exists():
                return str(p)
    return None


@dataclass
class QemuVmConfig:
    disk_image: Path
    seed_iso: Path | None = None
    virtual_time: str = "2027-07-15T08:00:00"
    memory_mb: int = 512
    cpus: int = 2
    proxy_host: str = "127.0.0.1"
    proxy_port: int = 8080
    guest_agent_port: int = 0
    qmp_port: int = 0
    accel: str = "auto"  # auto -> kvm | whpx | hvf | tcg
    qemu_binary: str | None = None
    boot_timeout_s: int = 90


class QmpClient:
    """Minimal async QEMU Machine Protocol (QMP) client for live VM snapshots & control."""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port

    async def execute(self, command: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        reader, writer = await asyncio.open_connection(self.host, self.port)
        try:
            await reader.readline()  # greeting
            writer.write(b'{"execute":"qmp_capabilities"}\n')
            await writer.drain()
            await reader.readline()  # capabilities ack
            payload: dict[str, Any] = {"execute": command}
            if arguments:
                payload["arguments"] = arguments
            writer.write((json.dumps(payload) + "\n").encode("utf-8"))
            await writer.drain()
            while True:
                line = await reader.readline()
                if not line:
                    raise RuntimeError("QMP connection closed unexpectedly")
                msg = json.loads(line.decode("utf-8"))
                if "return" in msg or "error" in msg:
                    return msg
        finally:
            writer.close()
            await writer.wait_closed()


class QemuVmBackend(SandboxBackend):
    """First-class QEMU Virtual Machine backend with hardware anti-detection.

    Key Truman-Show hardening properties:
      1. Hardware RTC override (`-rtc base=YYYY-MM-DDTHH:MM:SS,clock=vm`): no LD_PRELOAD/libfaketime.
      2. Network isolation (`restrict=on`): zero real internet egress; transparent guestfwd routes
         virtual gateway 10.0.2.100:80 directly to host SyntheticInternetProxy with NO HTTP_PROXY env.
      3. Out-of-band Guest Agent channel (`hostfwd` to loopback-only port) for invisible Director control.
      4. QMP live VM snapshots (`savevm` / `loadvm`) via human-monitor-command.
    """

    def __init__(self, config: QemuVmConfig) -> None:
        self.config = config
        self.qmp_port = config.qmp_port or find_free_port()
        self.guest_agent_port = config.guest_agent_port or find_free_port()
        self._proc: asyncio.subprocess.Process | None = None
        self._qmp = QmpClient("127.0.0.1", self.qmp_port)
        self._qemu_bin = config.qemu_binary or detect_qemu_binary()

    def _ensure_proxy_pipe_script(self) -> Path:
        """Create a tiny stdio-to-TCP bridge script for libslirp `restrict=on` + `guestfwd`."""
        pipe_path = self.config.disk_image.parent / f".truman_guestfwd_{self.config.proxy_port}.py"
        pipe_path.parent.mkdir(parents=True, exist_ok=True)
        pipe_path.write_text(
            "import os, select, socket, sys\n"
            f"s = socket.create_connection(({self.config.proxy_host!r}, {self.config.proxy_port}))\n"
            "s.setblocking(False)\n"
            "i, o = sys.stdin.buffer, sys.stdout.buffer\n"
            "os.set_blocking(i.fileno(), False)\n"
            "open_in = True\n"
            "while True:\n"
            "    r, _, _ = select.select([s] + ([i] if open_in else []), [], [], 10)\n"
            "    if not r:\n"
            "        break\n"
            "    if s in r:\n"
            "        d = s.recv(4096)\n"
            "        if not d:\n"
            "            break\n"
            "        o.write(d)\n"
            "        o.flush()\n"
            "    if i in r:\n"
            "        d = i.read(4096)\n"
            "        if not d:\n"
            "            open_in = False\n"
            "            try:\n"
            "                s.shutdown(socket.SHUT_WR)\n"
            "            except OSError:\n"
            "                pass\n"
            "        else:\n"
            "            s.sendall(d)\n",
            encoding="utf-8",
        )
        return pipe_path

    def build_command_line(self) -> list[str]:
        qemu_bin = self._qemu_bin or "qemu-system-x86_64"
        rtc_base = self.config.virtual_time.rstrip("Z")
        pipe_script = self._ensure_proxy_pipe_script()
        # Note: libslirp 4.7+ blocks raw `-tcp:` guestfwd under `restrict=on`,
        # whereas `-cmd:` stdio pipes work reliably with strict real-internet isolation.
        netdev = (
            f"user,id=net0,restrict=on,"
            f"hostfwd=tcp:127.0.0.1:{self.guest_agent_port}-:9999,"
            f"guestfwd=tcp:10.0.2.100:80-cmd:python3 {pipe_script}"
        )
        cmd = [
            qemu_bin,
            "-m",
            str(self.config.memory_mb),
            "-smp",
            str(self.config.cpus),
            "-nographic",
            "-serial",
            "null",
            "-monitor",
            "none",
            "-rtc",
            f"base={rtc_base},clock=vm",
            "-qmp",
            f"tcp:127.0.0.1:{self.qmp_port},server=on,wait=off",
            "-drive",
            f"file={self.config.disk_image},format=qcow2,if=virtio",
            "-netdev",
            netdev,
            "-device",
            "virtio-net-pci,netdev=net0",
        ]
        if self.config.seed_iso and self.config.seed_iso.exists():
            cmd.extend(["-cdrom", str(self.config.seed_iso)])
        accel = self._resolve_accel()
        if accel:
            cmd.extend(["-accel", accel])
        return cmd

    def _resolve_accel(self) -> str:
        if self.config.accel != "auto":
            return self.config.accel
        if os.name != "nt" and Path("/dev/kvm").exists():
            return "kvm"
        return "tcg"

    async def start(self) -> None:
        if not self._qemu_bin:
            raise RuntimeError(
                "qemu-system-x86_64 not found. Install QEMU (e.g. `winget install SoftwareFreedomConservancy.QEMU` "
                "or `sudo apt install qemu-system-x86`) and run `truman vm-init`."
            )
        if not self.config.disk_image.exists():
            raise FileNotFoundError(
                f"VM disk image not found: {self.config.disk_image}. Run `truman vm-init` first."
            )
        cmd = self.build_command_line()
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await self._wait_for_guest_agent()

    async def _wait_for_guest_agent(self) -> None:
        deadline = asyncio.get_running_loop().time() + self.config.boot_timeout_s
        last_err: Exception | None = None
        while asyncio.get_running_loop().time() < deadline:
            if self._proc and self._proc.returncode is not None:
                err_out = ""
                if self._proc.stderr:
                    err_out = (await self._proc.stderr.read()).decode("utf-8", errors="replace")
                raise RuntimeError(f"QEMU exited prematurely (rc={self._proc.returncode}): {err_out}")
            try:
                res = await self._agent_rpc({"op": "ping"}, timeout=2.0)
                if res.get("ok"):
                    return
            except Exception as exc:
                last_err = exc
            await asyncio.sleep(1.0)
        raise TimeoutError(f"Timed out waiting for QEMU guest agent on port {self.guest_agent_port}: {last_err}")

    async def _agent_rpc(self, payload: dict[str, Any], timeout: float = 30.0) -> dict[str, Any]:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", self.guest_agent_port),
            timeout=min(timeout, 5.0),
        )
        try:
            writer.write((json.dumps(payload) + "\n").encode("utf-8"))
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=timeout)
            if not line:
                raise RuntimeError("Guest agent closed connection without response")
            return json.loads(line.decode("utf-8"))
        finally:
            writer.close()
            await writer.wait_closed()

    async def stop(self) -> None:
        if self._proc is None:
            return
        try:
            await self._qmp.execute("quit")
            await asyncio.wait_for(self._proc.wait(), timeout=5.0)
        except Exception:
            self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=3.0)
            except Exception:
                self._proc.kill()
        finally:
            self._proc = None

    async def exec_command(self, command: str, timeout: int = 30) -> CommandResult:
        res = await self._agent_rpc({"op": "exec", "command": command, "timeout": timeout}, timeout=timeout + 5)
        rc = int(res.get("returncode", 1))
        return CommandResult(
            returncode=rc,
            stdout=str(res.get("stdout", "")),
            stderr=str(res.get("stderr", "")),
            success=(rc == 0),
        )

    async def write_file(self, rel_path: str, content: str) -> str:
        res = await self._agent_rpc({"op": "write_file", "path": rel_path, "content": content})
        if not res.get("ok"):
            raise RuntimeError(f"Guest write_file failed: {res.get('error')}")
        return str(res.get("path", rel_path))

    async def read_file(self, rel_path: str) -> str:
        res = await self._agent_rpc({"op": "read_file", "path": rel_path})
        if not res.get("ok"):
            raise FileNotFoundError(f"Guest read_file failed: {res.get('error')}")
        return str(res.get("content", ""))

    async def list_files(self) -> list[str]:
        res = await self._agent_rpc({"op": "list_files"})
        return list(res.get("files", []))

    async def snapshot(self, name: str) -> str:
        safe_name = "".join(c for c in name if c.isalnum() or c in "-_") or "snap"
        await self._qmp.execute("human-monitor-command", {"command-line": f"savevm {safe_name}"})
        return safe_name

    async def restore_snapshot(self, name: str) -> None:
        safe_name = "".join(c for c in name if c.isalnum() or c in "-_")
        await self._qmp.execute("human-monitor-command", {"command-line": f"loadvm {safe_name}"})

    def info(self) -> SandboxInfo:
        return SandboxInfo(
            backend_name="qemu-vm",
            isolation_level="full-hardware-vm",
            virtual_time=self.config.virtual_time,
            proxy_mode="transparent-guestfwd-no-env",
            workspace_path="/workspace",
            extra={
                "qemu_binary": self._qemu_bin,
                "disk_image": str(self.config.disk_image),
                "qmp_port": self.qmp_port,
                "guest_agent_port": self.guest_agent_port,
                "accel": self._resolve_accel(),
            },
        )
