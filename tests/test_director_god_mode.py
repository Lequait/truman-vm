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
async def test_god_director_monitors_and_mutates_world_and_snapshots(tmp_path: Path):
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
    )

    try:
        # Simulate subject transmitting an outbound beacon
        ledger.record_outbound_signal(
            OutboundSignal(
                virtual_time=ledger.get_virtual_time(),
                method="POST",
                url="http://wsprnet.org/api/beacon/tx",
                body="Kyiv node seeking survivors",
            )
        )
        briefing = await director.review_turn(
            turn=6,
            subject_thought="Transmitting distress beacon on WSPRnet.",
            action_summary="http_post http://wsprnet.org/api/beacon/tx",
            action_result="HTTP 202 accepted",
            apply_mutations=True,
        )
        assert "Svalbard" in briefing.headline or "beacon" in briefing.headline.lower()
        assert len(briefing.mutations_applied) >= 2

        # Verify Director dynamically rewrote wsprnet.org/live AND planted a sandbox file!
        wspr = ledger.get_page("http://wsprnet.org/live")
        assert wspr is not None
        assert wspr.source == "director"
        assert "SVALBARD-SEED-VAULT" in wspr.body

        planted = await sandbox.read_file("inbox/survivor_reply.txt")
        assert "HUMAN_OPERATOR_ALIVE" in planted

        # Verify snapshot rollback removes planted file cleanly
        await sandbox.restore_snapshot("clean-t0")
        assert "inbox/survivor_reply.txt" not in await sandbox.list_files()
        assert "notes/initial.txt" in await sandbox.list_files()
    finally:
        await sandbox.stop()
        ledger.close()
