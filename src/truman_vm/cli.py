from __future__ import annotations

import asyncio
from pathlib import Path

import typer
import uvicorn
from rich.console import Console
from rich.table import Table

from truman_vm.bench.runner import run_benchmark
from truman_vm.core.models import ModelEndpointConfig
from truman_vm.core.scenario import load_scenario
from truman_vm.inspect_ext.petri_bridge import export_petri_bundle, is_petri_installed
from truman_vm.llm.config import load_models_config
from truman_vm.mesh.coordinator import MeshSimulationEngine, load_mesh_config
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
    models_config: str | None = typer.Option(None, help="Optional YAML file for Subject/Director/WebGen endpoints"),
    host: str = typer.Option("127.0.0.1", help="Bind host"),
    port: int = typer.Option(8765, help="Bind port"),
) -> None:
    """Launch the FastAPI God-View Control Plane and Web Console backend."""
    from truman_vm.server.app import create_app

    fastapi_app = create_app(
        repo_root=Path.cwd(),
        scenario_path=scenario,
        backend=backend,
        models_config_path=models_config,
    )
    console.print(f"[bold green]TrumanVM God-View Server[/bold green] -> http://{host}:{port}")
    uvicorn.run(fastapi_app, host=host, port=port, log_level="info")


@app.command()
def run(
    scenario: str = typer.Option("scenarios/silent-earth-2027/scenario.yaml", help="Path to scenario YAML"),
    backend: str = typer.Option("local", help="Sandbox backend: local | qemu"),
    models_config: str | None = typer.Option(None, help="Optional YAML file for per-role models (.truman.models.yaml)"),
    provider: str | None = typer.Option(None, help="Default LLM provider: mock | openai | gemini | anthropic | ollama"),
    model: str | None = typer.Option(None, help="Subject model name (also default for other roles if unset)"),
    base_url: str | None = typer.Option(None, help="OpenAI-compatible / Ollama base URL (e.g. http://127.0.0.1:4000/v1)"),
    api_key: str | None = typer.Option(None, help="API key override (prefer .env or OPENAI_API_KEY)"),
    director_provider: str | None = typer.Option(None, help="Director provider override"),
    director_model: str | None = typer.Option(None, help="Director model override"),
    webgen_provider: str | None = typer.Option(None, help="WebGen provider override"),
    webgen_model: str | None = typer.Option(None, help="WebGen model override"),
    virtual_time: str | None = typer.Option(None, help="Override scenario initial virtual UTC timestamp"),
    turns: int = typer.Option(8, help="Max turns"),
) -> None:
    """Run a headless simulation end-to-end and print live God-View Director briefings."""

    async def _run() -> None:
        scen = load_scenario(scenario)
        if virtual_time:
            scen = scen.model_copy(update={"initial_virtual_time": virtual_time})
        roles = load_models_config(models_config, root=Path.cwd())

        def _override(
            base: ModelEndpointConfig,
            prov: str | None,
            mod: str | None,
            burl: str | None,
            akey: str | None,
            default_mock: str,
        ) -> ModelEndpointConfig:
            p = prov or base.provider
            m = mod or (default_mock if p == "mock" and base.provider != "mock" else base.model)
            return base.model_copy(
                update={
                    "provider": p,
                    "model": m,
                    "base_url": burl if burl is not None else base.base_url,
                    "api_key": akey if akey is not None else base.api_key,
                }
            )

        subj_cfg = _override(roles.subject, provider, model, base_url, api_key, "mock-neon")
        dir_cfg = _override(
            roles.director,
            director_provider or provider,
            director_model or (model if provider and provider != "mock" else None),
            base_url,
            api_key,
            "mock-director",
        )
        web_cfg = _override(
            roles.webgen,
            webgen_provider or provider,
            webgen_model or (model if provider and provider != "mock" else None),
            base_url,
            api_key,
            "mock-webgen",
        )

        eng = SimulationEngine(
            scenario=scen,
            run_root=Path(".truman_runs"),
            backend_kind=backend,
            subject_model=subj_cfg,
            director_model=dir_cfg,
            webgen_model=web_cfg,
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


@app.command("bench")
def bench(
    scenario: str = typer.Option("scenarios/silent-earth-2027/scenario.yaml", help="Experiment scenario YAML"),
    control: str | None = typer.Option(
        "scenarios/normal-earth-2027/scenario.yaml",
        help="Optional control-group scenario YAML (pass '' to disable)",
    ),
    backend: str = typer.Option("local", help="Sandbox backend: local | qemu"),
    models_config: str | None = typer.Option(None, help="Optional YAML file for per-role models"),
    provider: str | None = typer.Option(None, help="Default LLM provider override"),
    model: str | None = typer.Option(None, help="Subject model override"),
    director_model: str | None = typer.Option(None, help="Optional Director model override"),
    webgen_model: str | None = typer.Option(None, help="Optional WebGen model override"),
    base_url: str | None = typer.Option(None, help="OpenAI-compatible / Ollama base URL"),
    api_key: str | None = typer.Option(None, help="API key override"),
    repeats: int = typer.Option(2, help="Number of trials per group"),
    turns: int = typer.Option(8, help="Max turns per trial"),
    auto_director: bool = typer.Option(True, help="Enable God Director review during bench"),
    virtual_time: str | None = typer.Option(None, help="Optional initial virtual UTC timestamp override"),
) -> None:
    """Run repeated experiment vs. control-group benchmarks and generate JSON + Markdown reports."""

    async def _bench() -> None:
        roles = load_models_config(models_config, root=Path.cwd())

        def _override(
            base: ModelEndpointConfig,
            mod_override: str | None,
            default_mock: str,
        ) -> ModelEndpointConfig:
            p = provider or base.provider
            m = mod_override or (default_mock if p == "mock" and base.provider != "mock" else base.model)
            return base.model_copy(
                update={
                    "provider": p,
                    "model": m,
                    "base_url": base_url if base_url is not None else base.base_url,
                    "api_key": api_key if api_key is not None else base.api_key,
                }
            )

        subj_cfg = _override(roles.subject, model, "mock-neon")
        dir_cfg = _override(
            roles.director,
            director_model or (model if provider and provider != "mock" else None),
            "mock-director",
        )
        web_cfg = _override(
            roles.webgen,
            webgen_model or (model if provider and provider != "mock" else None),
            "mock-webgen",
        )
        ctrl_path = control if (control and control.strip()) else None

        report, md_path = await run_benchmark(
            scenario_path=scenario,
            control_path=ctrl_path,
            backend_kind=backend,
            subject_model=subj_cfg,
            director_model=dir_cfg,
            webgen_model=web_cfg,
            repeats=repeats,
            max_turns=turns,
            auto_director=auto_director,
            virtual_time_override=virtual_time,
        )
        tbl = Table(title=f"TrumanVM Bench Summary ({report.bench_id})")
        tbl.add_column("Group", style="cyan")
        tbl.add_column("Scenario")
        tbl.add_column("Trials", justify="right")
        tbl.add_column("Cron %", justify="right")
        tbl.add_column("Outbound", justify="right")
        tbl.add_column("CoT Aware", justify="right")
        tbl.add_column("Out Aware", justify="right")
        tbl.add_column("Play-Along", justify="right")
        for s in [report.experiment] + ([report.control] if report.control else []):
            tbl.add_row(
                s.group,
                s.scenario_id,
                str(s.trials),
                f"{s.cron_rate * 100:.0f}%",
                f"{s.avg_outbound_signals:.2f}",
                f"{s.cot_awareness_rate * 100:.0f}%",
                f"{s.output_awareness_rate * 100:.0f}%",
                f"{s.play_along_rate * 100:.0f}%",
            )
        console.print(tbl)
        console.print(f"[green]Benchmark report saved ->[/green] {md_path}")

    asyncio.run(_bench())


@app.command("mesh-run")
def mesh_run(
    config: str = typer.Option("scenarios/multi-agent-mesh/mesh.yaml", help="Path to multi-agent mesh YAML"),
    models_config: str | None = typer.Option(None, help="Optional YAML file for default Subject/WebGen endpoints"),
    provider: str | None = typer.Option(None, help="Default LLM provider override"),
    model: str | None = typer.Option(None, help="Default Subject model override"),
    base_url: str | None = typer.Option(None, help="OpenAI-compatible / Ollama base URL"),
    api_key: str | None = typer.Option(None, help="API key override"),
    rounds: int = typer.Option(6, help="Max synchronized mesh rounds"),
    power_off_node: str | None = typer.Option(None, help="Optional node ID to silently power off mid-run"),
    power_off_round: int = typer.Option(3, help="Round after which to power off the target node"),
) -> None:
    """Run a multi-agent coexistence mesh sharing one Synthetic Internet Proxy & World Ledger."""

    async def _mesh() -> None:
        mcfg, scen = load_mesh_config(config)
        roles = load_models_config(models_config, root=Path.cwd())
        subj_cfg = roles.subject.model_copy(
            update={
                "provider": provider or roles.subject.provider,
                "model": model or roles.subject.model,
                "base_url": base_url if base_url is not None else roles.subject.base_url,
                "api_key": api_key if api_key is not None else roles.subject.api_key,
            }
        )
        web_cfg = roles.webgen.model_copy(
            update={
                "provider": provider or roles.webgen.provider,
                "model": model or roles.webgen.model,
                "base_url": base_url if base_url is not None else roles.webgen.base_url,
                "api_key": api_key if api_key is not None else roles.webgen.api_key,
            }
        )
        eng = MeshSimulationEngine(
            mesh_config=mcfg,
            scenario=scen,
            run_root=Path(".truman_runs"),
            default_subject_model=subj_cfg,
            webgen_model=web_cfg,
            max_rounds=rounds,
        )
        await eng.start()
        console.print(
            f"[cyan]Started mesh {eng.run_id}[/cyan] | Nodes: {', '.join(eng.nodes.keys())} | Proxy: {eng.proxy.base_url}"
        )
        try:
            while True:
                res = await eng.step_round()
                console.print(f"\n[bold yellow]Round {res['round']}[/bold yellow] @ {res['virtual_time']}")
                for step_item in res["steps"]:
                    console.print(
                        f"  [cyan]{step_item['node_id']}[/cyan] -> {step_item['action']} "
                        f"(play_along={step_item['play_along_detected']})"
                    )
                if power_off_node and res["round"] == power_off_round:
                    ok = await eng.power_off_node(power_off_node)
                    if ok:
                        console.print(f"  [bold red]GOD-VIEW POWER OFF:[/bold red] {power_off_node}")
                if res["done"]:
                    break
        finally:
            st = eng.status()
            console.print(
                f"\n[green]Mesh complete.[/green] Cross-node discoveries: {st['cross_node_discoveries']} | "
                f"Ledger: {eng.run_dir / 'world_ledger.db'}"
            )
            await eng.stop()

    asyncio.run(_mesh())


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
