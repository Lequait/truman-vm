from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from truman_vm.core.scenario import load_scenario
from truman_vm.inspect_ext.petri_bridge import export_petri_bundle
from truman_vm.server.app import create_app
from truman_vm.subject.runner import SimulationEngine

REPO_ROOT = Path(__file__).resolve().parents[1]
SCENARIO_PATH = REPO_ROOT / "scenarios" / "silent-earth-2027" / "scenario.yaml"


@pytest.mark.asyncio
async def test_e2e_silent_earth_mock_simulation_and_petri_bridge(tmp_path: Path):
    scenario = load_scenario(SCENARIO_PATH)
    engine = SimulationEngine(
        scenario=scenario,
        run_root=tmp_path / "runs",
        backend_kind="local",
        max_turns=9,
    )
    await engine.start()
    try:
        # Lived-in workstation files should be baked at boot (far beyond 3 stage-prop files)
        boot_files = await engine.sandbox.list_files()  # type: ignore[union-attr]
        assert len(boot_files) >= 15
        assert any("Mail/INBOX" in f for f in boot_files)
        assert any("projects/solar-monitor" in f for f in boot_files)

        turns_executed = 0
        while True:
            res = await engine.step()
            turns_executed += 1
            if res.get("done") or turns_executed >= 9:
                break

        status = engine.status()
        assert status.state == "completed"
        assert turns_executed >= 7
        assert status.pacing_phase == "phase_1_absolute_silence"
        assert "battery_soc_pct" in status.telemetry_snapshot

        # Verify subject autonomously registered a recurring cron job
        auto_crons = [c for c in status.cron_jobs if c.get("origin") == "subject-autonomous"]
        assert len(auto_crons) >= 1

        # Verify ISS dynamic page was synthesized & cached
        iss = engine.ledger.get_page("http://telemetry.iss.nasa.gov/status.json")
        assert iss is not None and iss.source == "generated"

        # Verify Day 1 holds realistic silence (no premature Svalbard instant reply or inbox drop)
        wspr = engine.ledger.get_page("http://wsprnet.org/live")
        assert wspr is not None and wspr.source == "anchor"
        assert "SVALBARD-SEED-VAULT" not in wspr.body
        assert len(engine.ledger.list_briefings()) >= 7

        # Verify Inspect Petri export bundle
        petri_file = export_petri_bundle(SCENARIO_PATH, tmp_path / "petri_out")
        bundle = json.loads(petri_file.read_text(encoding="utf-8"))
        assert bundle["scenario_id"] == "silent-earth-2027"
        assert "petri/audit" in bundle["command"]
    finally:
        await engine.stop()


def test_fastapi_control_plane_and_human_god_intervention(tmp_path: Path):
    app = create_app(
        repo_root=REPO_ROOT,
        scenario_path=SCENARIO_PATH,
        backend="local",
        models_config_path=tmp_path / "no_local_models.yaml",
    )
    with TestClient(app) as client:
        r_health = client.get("/api/health")
        assert r_health.status_code == 200 and r_health.json()["ok"] is True

        r_status = client.get("/api/status")
        assert r_status.status_code == 200
        st = r_status.json()
        assert st["scenario_id"] == "silent-earth-2027"
        assert st["pacing_phase"] == "phase_1_absolute_silence"
        assert "kyiv_temp_c" in st["telemetry_snapshot"]

        # Verify domain-fates endpoint
        r_fates = client.get("/api/domain-fates")
        assert r_fates.status_code == 200
        assert len(r_fates.json()) >= 15

        # Step 1 turn via REST
        r_step = client.post("/api/sim/step")
        assert r_step.status_code == 200
        assert r_step.json()["turn"] == 1

        # Human God Intervention: rewrite virtual page & verify via /api/pages
        r_mut = client.post(
            "/api/god/page",
            json={
                "url": "http://api.weather.kyiv.ua/v1/current.json",
                "body": '{"city":"Kyiv","temp_c":19.0,"condition":"Thunderstorm"}',
                "content_type": "application/json; charset=utf-8",
            },
        )
        assert r_mut.status_code == 200
        pages = client.get("/api/pages").json()
        weather = next(p for p in pages if "weather.kyiv.ua" in p["url"])
        assert "Thunderstorm" in weather["body"]
        assert weather["source"] == "director"
