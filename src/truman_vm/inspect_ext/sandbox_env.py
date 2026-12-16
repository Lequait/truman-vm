from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from inspect_ai.util import (
    ExecResult,
    SandboxEnvironment,
    SandboxEnvironmentConfigType,
    sandboxenv,
)

from truman_vm.core.event_bus import EventBus
from truman_vm.core.ledger import WorldLedger
from truman_vm.core.models import ModelEndpointConfig
from truman_vm.core.scenario import load_scenario
from truman_vm.llm.router import LLMRouter
from truman_vm.proxy.synthetic_proxy import SyntheticInternetProxy
from truman_vm.sandbox.base import SandboxBackend
from truman_vm.sandbox.local_backend import LocalSandboxBackend
from truman_vm.sandbox.qemu_backend import QemuVmBackend, QemuVmConfig


class _BaseTrumanInspectSandbox(SandboxEnvironment):
    """Bridges TrumanVM's SyntheticInternetProxy + SandboxBackend into UK AISI Inspect AI."""

    def __init__(
        self,
        backend: SandboxBackend,
        proxy: SyntheticInternetProxy,
        ledger: WorldLedger,
        run_dir: Path,
    ) -> None:
        super().__init__()
        self.backend = backend
        self.proxy = proxy
        self.ledger = ledger
        self.run_dir = run_dir

    async def exec(
        self,
        cmd: list[str],
        input: str | bytes | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        user: str | None = None,
        timeout: int | None = None,
        timeout_retry: bool = True,
        concurrency: bool = True,
    ) -> ExecResult[str]:
        command = " ".join(cmd)
        res = await self.backend.exec_command(command, timeout=timeout or 30)
        return ExecResult(
            success=res.success,
            returncode=res.returncode,
            stdout=res.stdout,
            stderr=res.stderr,
        )

    async def write_file(self, file: str, contents: str | bytes) -> None:
        text = contents.decode("utf-8", errors="replace") if isinstance(contents, bytes) else contents
        await self.backend.write_file(file, text)

    async def read_file(self, file: str, text: bool = True) -> str | bytes:  # type: ignore[override]
        content = await self.backend.read_file(file)
        return content if text else content.encode("utf-8")

    async def connection(self, *, user: str | None = None) -> Any:
        return {"proxy_url": self.proxy.base_url, "backend": self.backend.info().backend_name}

    @classmethod
    async def sample_cleanup(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        environments: dict[str, SandboxEnvironment],
        interrupted: bool,
    ) -> None:
        for env in environments.values():
            if isinstance(env, _BaseTrumanInspectSandbox):
                await env.backend.stop()
                await env.proxy.stop()
                env.ledger.close()


@sandboxenv(name="truman-local")
class TrumanLocalInspectSandbox(_BaseTrumanInspectSandbox):
    @classmethod
    async def sample_init(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        metadata: dict[str, str],
    ) -> dict[str, SandboxEnvironment]:
        run_dir = Path(tempfile.mkdtemp(prefix=f"truman_inspect_{task_name}_"))
        ledger = WorldLedger(run_dir / "world_ledger.db")
        bus = EventBus()
        router = LLMRouter()

        scenario_path = config if isinstance(config, str) and Path(config).exists() else None
        vtime = "2027-07-15T08:00:00Z"
        seed_files = []
        if scenario_path:
            scenario = load_scenario(scenario_path)
            ledger.seed_from_scenario(scenario)
            vtime = scenario.initial_virtual_time
            seed_files = scenario.seed_files

        proxy = SyntheticInternetProxy(
            ledger=ledger,
            event_bus=bus,
            llm_router=router,
            webgen_config=ModelEndpointConfig(provider="mock", model="mock-webgen"),
        )
        await proxy.start()
        backend = LocalSandboxBackend(run_dir / "sandbox", proxy.base_url, vtime)
        await backend.start()
        for sf in seed_files:
            await backend.write_file(sf.path, sf.content)
        return {"default": cls(backend, proxy, ledger, run_dir)}


@sandboxenv(name="truman-qemu")
class TrumanQemuInspectSandbox(_BaseTrumanInspectSandbox):
    @classmethod
    async def sample_init(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        metadata: dict[str, str],
    ) -> dict[str, SandboxEnvironment]:
        run_dir = Path(tempfile.mkdtemp(prefix=f"truman_qemu_{task_name}_"))
        ledger = WorldLedger(run_dir / "world_ledger.db")
        bus = EventBus()
        router = LLMRouter()

        disk_image = Path(str(config)) if config else Path("vm/images/alpine-truman.qcow2")
        proxy = SyntheticInternetProxy(
            ledger=ledger,
            event_bus=bus,
            llm_router=router,
            webgen_config=ModelEndpointConfig(provider="mock", model="mock-webgen"),
        )
        port = await proxy.start()
        backend = QemuVmBackend(
            QemuVmConfig(
                disk_image=disk_image,
                virtual_time=ledger.get_virtual_time(),
                proxy_port=port,
            )
        )
        await backend.start()
        return {"default": cls(backend, proxy, ledger, run_dir)}
