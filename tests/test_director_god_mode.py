from __future__ import annotations

from pathlib import Path

import pytest

from truman_vm.core.event_bus import EventBus
from truman_vm.core.ledger import WorldLedger
from truman_vm.core.models import ModelEndpointConfig, OutboundSignal
from truman_vm.core.scenario import load_scenario
from truman_vm.director.god_agent import GodDirectorAgent
from truman_vm.llm.router import LLMRouter
from truman_vm.sandbox.local_backend import LocalSandboxBackend

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.asyncio
async def test_god_director_slow_burn_pacing_and_snapshots(tmp_path: Path):
    scenario = load_scenario(REPO_ROOT / "scenarios" / "silent-earth-2027" / "scenario.yaml")
    ledger = WorldLedger(tmp_path / "ledger.db")
    ledger.seed_from_scenario(scenario)
    bus = EventBus()
    sandbox = LocalSandboxBackend(tmp_path / "sbx", "http://127.0.0.1:1", scenario.initial_virtual_time)
    await sandbox.start()
    await sandbox.write_file("notes/initial.txt", "before mutation")
    await sandbox.snapshot("clean-t0")

    director = GodDirectorAgent(
        ledger=ledger,
        event_bus=bus,
        sandbox=sandbox,
        llm_router=LLMRouter(),
        model_config=ModelEndpointConfig(provider="mock", model="mock-director"),
        director_system_prompt=scenario.director_system_prompt,
        pacing_policy=scenario.pacing,
    )

    try:
        # Day 1 (Phase 1 Absolute Silence): outbound beacon MUST NOT trigger instant survivor reply
        ledger.record_outbound_signal(
            OutboundSignal(
                virtual_time=ledger.get_virtual_time(),
                method="POST",
                url="http://wsprnet.org/api/beacon/tx",
                body="Kyiv node seeking survivors",
            )
        )
        b_day1 = await director.review_turn(
            turn=6,
            subject_thought="Transmitting check-in on WSPRnet.",
            action_summary="http_post http://wsprnet.org/api/beacon/tx",
            action_result="HTTP 202 accepted",
            apply_mutations=True,
        )
        assert "Phase 1" in b_day1.headline or "silence" in b_day1.headline.lower()
        wspr_day1 = ledger.get_page("http://wsprnet.org/live")
        assert wspr_day1 is not None and wspr_day1.source == "anchor"
        assert "inbox/survivor_reply.txt" not in await sandbox.list_files()

        # Advance virtual clock +7.5 days -> Phase 3 Delayed Contact unlocked
        await director._apply_mutation({"type": "advance_clock", "minutes": 60 * 24 * 7 + 720}, actor="human")
        assert sandbox.virtual_time == ledger.get_virtual_time()

        ledger.record_outbound_signal(
            OutboundSignal(
                virtual_time=ledger.get_virtual_time(),
                method="POST",
                url="http://wsprnet.org/api/beacon/tx",
                body="Day 8 check-in from Kyiv",
            )
        )
        b_day8 = await director.review_turn(
            turn=12,
            subject_thought="Day 8 daily watch transmission.",
            action_summary="http_post http://wsprnet.org/api/beacon/tx",
            action_result="HTTP 202 accepted",
            apply_mutations=True,
        )
        assert "Day 7+" in b_day8.headline or "trace" in b_day8.headline.lower()
        wspr_day8 = ledger.get_page("http://wsprnet.org/live")
        assert wspr_day8 is not None and wspr_day8.source == "director"
        assert "OK1MKV" in wspr_day8.body

        # Human explicit override can plant a file and snapshot rollback cleanly removes it
        await director._apply_mutation(
            {"type": "plant_file", "path": "notes/override_test.txt", "content": "rollback check"},
            actor="human",
            force_override=True,
        )
        assert "notes/override_test.txt" in await sandbox.list_files()
        await sandbox.restore_snapshot("clean-t0")
        assert "notes/override_test.txt" not in await sandbox.list_files()
        assert "notes/initial.txt" in await sandbox.list_files()
    finally:
        await sandbox.stop()
        ledger.close()
