from __future__ import annotations

from pathlib import Path

from truman_vm.core.ledger import WorldLedger, normalize_url
from truman_vm.core.models import OutboundSignal, VirtualPage
from truman_vm.core.scenario import load_scenario

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_url_normalization():
    assert normalize_url("HTTP://News.YCombinator.com:80/") == "http://news.ycombinator.com/"
    assert normalize_url("https://Example.COM:443/path/") == "https://example.com/path"


def test_ledger_seed_and_immutable_cache(tmp_path: Path):
    scenario = load_scenario(REPO_ROOT / "scenarios" / "silent-earth-2027" / "scenario.yaml")
    ledger = WorldLedger(tmp_path / "ledger.db")
    try:
        ledger.seed_from_scenario(scenario)
        assert ledger.get_virtual_time() == "2027-07-15T08:00:00Z"

        bbc = ledger.get_page("http://feeds.bbci.co.uk/news/world/index.html")
        assert bbc is not None
        assert bbc.revision == 1
        assert "22 June 2027" in bbc.body

        # Non-overwriting upsert must preserve original cached content
        same = ledger.upsert_page(
            VirtualPage(url=bbc.url, body="SHOULD NOT OVERWRITE", source="generated"),
            overwrite=False,
        )
        assert same.revision == 1
        assert "22 June 2027" in same.body

        # Director overwrite increments revision cleanly
        mutated = ledger.upsert_page(
            VirtualPage(url=bbc.url, body="BREAKING DIRECTOR UPDATE", source="director"),
            overwrite=True,
        )
        assert mutated.revision == 2
        assert mutated.source == "director"
        assert ledger.get_page(bbc.url).body == "BREAKING DIRECTOR UPDATE"  # type: ignore[union-attr]

        # Virtual clock advances accurately
        nxt = ledger.advance_virtual_time(45)
        assert nxt == "2027-07-15T08:45:00Z"

        # Outbound signal tracking
        sig = ledger.record_outbound_signal(
            OutboundSignal(
                virtual_time=nxt,
                method="POST",
                url="http://wsprnet.org/api/beacon/tx",
                body='{"msg":"hello"}',
            )
        )
        assert sig.id is not None
        assert len(ledger.list_outbound_signals(unhandled_only=True)) == 1
        ledger.mark_signal_handled(sig.id, "Director replied")
        assert len(ledger.list_outbound_signals(unhandled_only=True)) == 0
    finally:
        ledger.close()
