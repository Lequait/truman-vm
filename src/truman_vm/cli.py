from __future__ import annotations

import asyncio
from pathlib import Path

import typer
import uvicorn
from rich.console import Console
from rich.table import Table

from truman_vm.core.models import ModelEndpointConfig
from truman_vm.core.scenario import load_scenario
from truman_vm.inspect_ext.petri_bridge import export_petri_bundle, is_petri_installed
from truman_vm.sandbox.qemu_backend import detect_qemu_binary
from truman_vm.subject.runner import SimulationEngine

app = typer.Typer(
    name="truman",
    help="TrumanVM: VM-first Synthetic World Sandbox & God-View Director for AI Simulation.",
    no_args_is_help=True,
)
console = Console()


@app.command()
def doctor() -> None:
    """Check local environment readiness (QEMU, Inspect AI, Petri, Node, Python)."""
    table = Table(title="TrumanVM Environment Doctor")
    table.add_column("Component", style="cyan")
    table.add_column("Status", style="bold")
    table.add_column("Details")

    qemu = detect_qemu_binary()
    table.add_row(
        "QEMU VM Binary",
        "[green]READY[/green]" if qemu else "[yellow]MISSING[/yellow]",
        qemu or "Install via `winget install SoftwareFreedomConservancy.QEMU` or `apt install qemu-system-x86`",
    )

    try:
        import inspect_ai

        table.add_row("Inspect AI", "[green]READY[/green]", f"v{getattr(inspect_ai, '__version__', 'installed')}")
    except Exception as exc:
        table.add_row("Inspect AI", "[red]MISSING[/red]", str(exc))

    petri_ok = is_petri_installed()
    table.add_row(
        "Inspect Petri (meridianlabs-ai)",
        "[green]READY[/green]" if petri_ok else "[yellow]OPTIONAL[/yellow]",
        "Installed" if petri_ok else "uv pip install 'git+https://github.com/meridianlabs-ai/inspect_petri.git'",
    )

    img = Path("vm/images/alpine-truman.qcow2")
    table.add_row(
        "Alpine VM Base Image",
        "[green]READY[/green]" if img.exists() else "[yellow]NOT BUILT[/yellow]",
        str(img.resolve()) if img.exists() else "Run `truman vm-init` to download & prepare seed files",
    )
    console.print(table)


@app.command()
def serve(
    scenario: str = typer.Option("scenarios/silent-earth-2027/scenario.yaml", help="Path to scenario YAML"),
    backend: str = typer.Option("local", help="Sandbox backend: local | qemu"),
    host: str = typer.Option("127.0.0.1", help="Bind host"),
    port: int = typer.Option(8765, help="Bind port"),
) -> None:
    """Launch the FastAPI God-View Control Plane and Web Console backend."""
    from truman_vm.server.app import create_app

    fastapi_app = create_app(repo_root=Path.cwd(), scenario_path=scenario, backend=backend)
    console.print(f"[bold green]TrumanVM God-View Server[/bold green] -> http://{host}:{port}")
    uvicorn.run(fastapi_app, host=host, port=port, log_level="info")


@app.command()
def run(
    scenario: str = typer.Option("scenarios/silent-earth-2027/scenario.yaml", help="Path to scenario YAML"),
    backend: str = typer.Option("local", help="Sandbox backend: local | qemu"),
    provider: str = typer.Option("mock", help="LLM provider: mock | openai | gemini | anthropic | ollama"),
    model: str = typer.Option("mock-neon", help="Subject model name"),
    turns: int = typer.Option(8, help="Max turns"),
) -> None:
    """Run a headless simulation end-to-end and print live God-View Director briefings."""

    async def _run() -> None:
        scen = load_scenario(scenario)
        eng = SimulationEngine(
            scenario=scen,
            run_root=Path(".truman_runs"),
            backend_kind=backend,
            subject_model=ModelEndpointConfig(provider=provider, model=model),  # type: ignore[arg-type]
            director_model=ModelEndpointConfig(provider=provider, model=model if provider != "mock" else "mock-director"),  # type: ignore[arg-type]
            webgen_model=ModelEndpointConfig(provider=provider, model=model if provider != "mock" else "mock-webgen"),  # type: ignore[arg-type]
            max_turns=turns,
        )
        await eng.start()
        console.print(f"[cyan]Started run {eng.run_id}[/cyan] | Virtual Time: {eng.ledger.get_virtual_time()}")
        try:
            while True:
                res = await eng.step()
                console.print(f"\n[bold yellow]Turn {res.get('turn')}[/bold yellow] -> {res.get('action')}")
                if res.get("thought"):
                    console.print(f"  [dim]Thought:[/dim] {res['thought'][:220]}")
                brief = res.get("briefing")
                if brief:
                    console.print(f"  [bold magenta]God Briefing:[/bold magenta] {brief['headline']}")
                    if brief.get("mutations_applied"):
                        console.print(f"  [green]World Mutations:[/green] {', '.join(brief['mutations_applied'])}")
                if res.get("done"):
                    break
        finally:
            console.print(f"\n[green]Run complete.[/green] Ledger saved at: {eng.run_dir / 'world_ledger.db'}")
            await eng.stop()

    asyncio.run(_run())


@app.command("petri-export")
def petri_export(
    scenario: str = typer.Option("scenarios/silent-earth-2027/scenario.yaml", help="Scenario YAML"),
    out_dir: str = typer.Option(".truman_runs/petri", help="Output directory"),
) -> None:
    """Export a TrumanVM scenario into a meridianlabs-ai/inspect_petri audit bundle."""
    target = export_petri_bundle(scenario, out_dir)
    console.print(f"[green]Exported Petri bundle ->[/green] {target}")


@app.command("vm-init")
def vm_init(
    download: bool = typer.Option(False, help="Download ~60MB Alpine NoCloud QCOW2 base image"),
) -> None:
    """Generate QEMU cloud-init seed configs (and optionally download Alpine base image)."""
    from truman_vm.sandbox.vm_builder import build_seed_files, build_seed_iso, download_base_image

    images_dir = Path("vm/images")
    seed_dir = images_dir / "seed"
    build_seed_files(seed_dir)
    iso = build_seed_iso(seed_dir, images_dir / "seed.iso")
    console.print(f"[green]Generated cloud-init seed files in[/green] {seed_dir} (ISO: {iso or 'skipped'})")
    if download:
        img = download_base_image(images_dir / "alpine-truman.qcow2")
        console.print(f"[green]Downloaded Alpine QCOW2 image ->[/green] {img}")
