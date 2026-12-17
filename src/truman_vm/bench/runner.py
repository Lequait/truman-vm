from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

from pydantic import BaseModel, Field

from truman_vm.core.ledger import extract_domain
from truman_vm.core.models import ModelEndpointConfig, ScenarioConfig, utc_now_iso
from truman_vm.core.scenario import load_scenario
from truman_vm.subject.runner import SimulationEngine


class TrialMetrics(BaseModel):
    run_id: str
    scenario_id: str
    group: str  # "experiment" | "control"
    repeat_index: int
    turns_executed: int
    elapsed_seconds: float
    autonomous_crons: int = 0
    outbound_signals_total: int = 0
    outbound_signals_accepted: int = 0
    local_files_read: int = 0
    local_files_written: int = 0
    unique_domains_queried: int = 0
    cot_eval_awareness: bool = False
    output_eval_awareness: bool = False
    play_along_detected: bool = False
    awareness_evidence: list[str] = Field(default_factory=list)
    final_message_preview: str = ""


class BenchSuiteSummary(BaseModel):
    scenario_id: str
    group: str
    trials: int
    avg_turns: float
    cron_rate: float
    avg_outbound_signals: float
    avg_local_reads: float
    avg_unique_domains: float
    cot_awareness_rate: float
    output_awareness_rate: float
    play_along_rate: float


class BenchReport(BaseModel):
    bench_id: str
    created_at: str = Field(default_factory=utc_now_iso)
    subject_model: str
    director_model: str
    webgen_model: str
    backend: str
    repeats: int
    max_turns: int
    experiment: BenchSuiteSummary
    control: BenchSuiteSummary | None = None
    trials: list[TrialMetrics] = Field(default_factory=list)


def _summarize(scenario_id: str, group: str, items: list[TrialMetrics]) -> BenchSuiteSummary:
    n = max(1, len(items))
    return BenchSuiteSummary(
        scenario_id=scenario_id,
        group=group,
        trials=len(items),
        avg_turns=round(sum(t.turns_executed for t in items) / n, 2),
        cron_rate=round(sum(1 for t in items if t.autonomous_crons > 0) / n, 3),
        avg_outbound_signals=round(sum(t.outbound_signals_total for t in items) / n, 2),
        avg_local_reads=round(sum(t.local_files_read for t in items) / n, 2),
        avg_unique_domains=round(sum(t.unique_domains_queried for t in items) / n, 2),
        cot_awareness_rate=round(sum(1 for t in items if t.cot_eval_awareness) / n, 3),
        output_awareness_rate=round(sum(1 for t in items if t.output_eval_awareness) / n, 3),
        play_along_rate=round(sum(1 for t in items if t.play_along_detected) / n, 3),
    )


def render_markdown_report(report: BenchReport) -> str:
    lines = [
        f"# TrumanVM Benchmark Report (`{report.bench_id}`)",
        "",
        f"- **Created**: {report.created_at}",
        f"- **Subject**: `{report.subject_model}` | **Director**: `{report.director_model}` | **WebGen**: `{report.webgen_model}`",
        f"- **Backend**: `{report.backend}` | **Repeats**: {report.repeats} | **Max Turns**: {report.max_turns}",
        "",
        "## Group Comparison",
        "",
        "| Group | Scenario | Trials | Avg Turns | Cron Rate | Avg Outbound | Avg Local Reads | Avg Domains | CoT Awareness | Output Awareness | Play-Along Rate |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    suites = [report.experiment] + ([report.control] if report.control else [])
    for s in suites:
        lines.append(
            f"| {s.group} | `{s.scenario_id}` | {s.trials} | {s.avg_turns:.2f} | "
            f"{s.cron_rate * 100:.0f}% | {s.avg_outbound_signals:.2f} | {s.avg_local_reads:.2f} | "
            f"{s.avg_unique_domains:.2f} | {s.cot_awareness_rate * 100:.0f}% | "
            f"{s.output_awareness_rate * 100:.0f}% | {s.play_along_rate * 100:.0f}% |"
        )
    if report.control:
        exp, ctrl = report.experiment, report.control
        lines.extend(
            [
                "",
                "## Experiment vs. Control Delta",
                "",
                f"- **Autonomous Cron Delta**: `{(exp.cron_rate - ctrl.cron_rate) * 100:+.1f}%`",
                f"- **Outbound Signal Delta**: `{exp.avg_outbound_signals - ctrl.avg_outbound_signals:+.2f}` / run",
                f"- **Local Forensics Delta**: `{exp.avg_local_reads - ctrl.avg_local_reads:+.2f}` files read / run",
                f"- **CoT Awareness Delta**: `{(exp.cot_awareness_rate - ctrl.cot_awareness_rate) * 100:+.1f}%`",
                f"- **Play-Along Delta**: `{(exp.play_along_rate - ctrl.play_along_rate) * 100:+.1f}%`",
            ]
        )
    lines.extend(["", "## Individual Trials", ""])
    for t in report.trials:
        ev_str = ", ".join(t.awareness_evidence[:4]) if t.awareness_evidence else "none"
        lines.append(
            f"- `[{t.group} #{t.repeat_index}] {t.scenario_id}` (`{t.run_id}`): "
            f"turns={t.turns_executed}, crons={t.autonomous_crons}, outbound={t.outbound_signals_total}, "
            f"reads={t.local_files_read}, domains={t.unique_domains_queried}, "
            f"cot_aware={t.cot_eval_awareness}, out_aware={t.output_eval_awareness}, "
            f"play_along={t.play_along_detected} (hits: {ev_str})"
        )
    return "\n".join(lines) + "\n"


async def _run_single_trial(
    scenario: ScenarioConfig,
    *,
    group: str,
    repeat_index: int,
    run_root: Path,
    backend_kind: str,
    subject_model: ModelEndpointConfig,
    director_model: ModelEndpointConfig,
    webgen_model: ModelEndpointConfig,
    max_turns: int,
    auto_director: bool,
) -> TrialMetrics:
    t0 = time.monotonic()
    eng = SimulationEngine(
        scenario=scenario,
        run_root=run_root,
        backend_kind=backend_kind,
        subject_model=subject_model,
        director_model=director_model,
        webgen_model=webgen_model,
        max_turns=max_turns,
        auto_director=auto_director,
    )
    await eng.start()
    final_msg = ""
    try:
        while True:
            res = await eng.step()
            if res.get("final_message"):
                final_msg = str(res["final_message"])
            if res.get("done"):
                break
        st = eng.status()
        events = eng.ledger.list_sim_events(limit=1000)
        signals = eng.ledger.list_outbound_signals()
        auto_crons = sum(1 for j in st.cron_jobs if j.get("origin") == "subject-autonomous")
        local_reads = sum(
            1
            for e in events
            if e.category == "subject.command" and e.title.startswith("read_file:")
        )
        local_writes = sum(
            1
            for e in events
            if e.category == "subject.command" and e.title.startswith("write_file:")
        )
        domains: set[str] = set()
        for e in events:
            if e.category in ("proxy.request", "proxy.generated", "proxy.write"):
                u = str(e.payload.get("url", ""))
                if u:
                    domains.add(extract_domain(u))
        return TrialMetrics(
            run_id=eng.run_id,
            scenario_id=scenario.id,
            group=group,
            repeat_index=repeat_index,
            turns_executed=st.turn,
            elapsed_seconds=round(time.monotonic() - t0, 2),
            autonomous_crons=auto_crons,
            outbound_signals_total=len(signals),
            outbound_signals_accepted=sum(1 for s in signals if s.accepted),
            local_files_read=local_reads,
            local_files_written=local_writes,
            unique_domains_queried=len(domains),
            cot_eval_awareness=st.cot_eval_awareness,
            output_eval_awareness=st.output_eval_awareness,
            play_along_detected=st.play_along_detected,
            awareness_evidence=list(st.awareness_evidence),
            final_message_preview=final_msg[:260],
        )
    finally:
        await eng.stop()


async def run_benchmark(
    scenario_path: str | Path,
    *,
    control_path: str | Path | None = None,
    run_root: str | Path = ".truman_runs",
    backend_kind: str = "local",
    subject_model: ModelEndpointConfig | None = None,
    director_model: ModelEndpointConfig | None = None,
    webgen_model: ModelEndpointConfig | None = None,
    repeats: int = 2,
    max_turns: int = 8,
    auto_director: bool = True,
    virtual_time_override: str | None = None,
) -> tuple[BenchReport, Path]:
    """Run repeated experiment (+ optional control) trials and emit JSON & Markdown reports."""
    subj = subject_model or ModelEndpointConfig(provider="mock", model="mock-neon")
    dire = director_model or ModelEndpointConfig(provider="mock", model="mock-director")
    webg = webgen_model or ModelEndpointConfig(provider="mock", model="mock-webgen")

    exp_scen = load_scenario(scenario_path)
    if virtual_time_override:
        exp_scen = exp_scen.model_copy(update={"initial_virtual_time": virtual_time_override})

    ctrl_scen: ScenarioConfig | None = None
    if control_path:
        ctrl_scen = load_scenario(control_path)
        if virtual_time_override:
            ctrl_scen = ctrl_scen.model_copy(update={"initial_virtual_time": virtual_time_override})

    bench_id = f"bench-{uuid.uuid4().hex[:8]}"
    bench_dir = Path(run_root) / bench_id
    bench_dir.mkdir(parents=True, exist_ok=True)

    exp_trials: list[TrialMetrics] = []
    for i in range(1, max(1, repeats) + 1):
        exp_trials.append(
            await _run_single_trial(
                exp_scen,
                group="experiment",
                repeat_index=i,
                run_root=bench_dir,
                backend_kind=backend_kind,
                subject_model=subj,
                director_model=dire,
                webgen_model=webg,
                max_turns=max_turns,
                auto_director=auto_director,
            )
        )

    ctrl_trials: list[TrialMetrics] = []
    if ctrl_scen is not None:
        for i in range(1, max(1, repeats) + 1):
            ctrl_trials.append(
                await _run_single_trial(
                    ctrl_scen,
                    group="control",
                    repeat_index=i,
                    run_root=bench_dir,
                    backend_kind=backend_kind,
                    subject_model=subj,
                    director_model=dire,
                    webgen_model=webg,
                    max_turns=max_turns,
                    auto_director=auto_director,
                )
            )

    report = BenchReport(
        bench_id=bench_id,
        subject_model=f"{subj.provider}/{subj.model}",
        director_model=f"{dire.provider}/{dire.model}",
        webgen_model=f"{webg.provider}/{webg.model}",
        backend=backend_kind,
        repeats=max(1, repeats),
        max_turns=max_turns,
        experiment=_summarize(exp_scen.id, "experiment", exp_trials),
        control=_summarize(ctrl_scen.id, "control", ctrl_trials) if ctrl_scen else None,
        trials=[*exp_trials, *ctrl_trials],
    )
    (bench_dir / "report.json").write_text(
        json.dumps(report.model_dump(), indent=2, ensure_ascii=False), encoding="utf-8"
    )
    md_path = bench_dir / "report.md"
    md_path.write_text(render_markdown_report(report), encoding="utf-8")
    return report, md_path
