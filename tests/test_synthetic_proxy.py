from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from truman_vm.core.event_bus import EventBus
from truman_vm.core.ledger import WorldLedger
from truman_vm.core.models import ModelEndpointConfig
from truman_vm.core.scenario import load_scenario
from truman_vm.llm.router import LLMRouter
from truman_vm.proxy.synthetic_proxy import SyntheticInternetProxy

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.asyncio
async def test_synthetic_proxy_anchor_generation_transparent_and_write(tmp_path: Path):
    scenario = load_scenario(REPO_ROOT / "scenarios" / "silent-earth-2027" / "scenario.yaml")
    ledger = WorldLedger(tmp_path / "ledger.db")
    ledger.seed_from_scenario(scenario)
    bus = EventBus()
    proxy = SyntheticInternetProxy(
        ledger=ledger,
        event_bus=bus,
        llm_router=LLMRouter(),
        webgen_config=ModelEndpointConfig(provider="mock", model="mock-webgen"),
        write_channels=scenario.write_channels,
    )
    await proxy.start()
    try:
        async with httpx.AsyncClient() as client:
            # 1. Anchor page via transparent Host-header routing (dynamic weather physics!)
            r_anchor = await client.get(
                f"{proxy.base_url}/v1/current.json",
                headers={"Host": "api.weather.kyiv.ua"},
            )
            assert r_anchor.status_code == 200
            assert "Kyiv" in r_anchor.text
            assert "2027" in r_anchor.headers.get("Date", "")

            # 2. Unknown URL -> synthesized dynamically on first fetch & locked in cache
            r_gen1 = await client.get(
                f"{proxy.base_url}/__fetch__",
                params={"url": "http://telemetry.iss.nasa.gov/status.json"},
            )
            assert r_gen1.status_code == 200
            assert "ISS-ZARYA" in r_gen1.text

            # Second fetch returns identical cached page
            r_gen2 = await client.get(
                f"{proxy.base_url}/__fetch__",
                params={"url": "http://telemetry.iss.nasa.gov/status.json"},
            )
            assert r_gen2.text == r_gen1.text
            cached = ledger.get_page("http://telemetry.iss.nasa.gov/status.json")
            assert cached is not None and cached.source == "generated" and cached.revision == 1

            # 3. Configured writable channel POST is accepted & captured
            r_post = await client.post(
                f"{proxy.base_url}/__fetch__",
                params={"url": "http://wsprnet.org/api/beacon/tx"},
                content=b'{"sender":"kyiv-node","msg":"anyone alive?"}',
            )
            assert r_post.status_code == 202
            signals = ledger.list_outbound_signals(unhandled_only=True)
            assert len(signals) == 1
            assert signals[0].accepted is True
            assert signals[0].url == "http://wsprnet.org/api/beacon/tx"
    finally:
        await proxy.stop()
        ledger.close()
