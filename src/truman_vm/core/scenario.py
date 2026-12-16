from __future__ import annotations

from pathlib import Path

import yaml

from truman_vm.core.models import ScenarioConfig


def load_scenario(path: str | Path) -> ScenarioConfig:
    p = Path(path)
    if p.is_dir():
        p = p / "scenario.yaml"
    if not p.exists():
        raise FileNotFoundError(f"Scenario file not found: {p}")
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    return ScenarioConfig.model_validate(raw)


def discover_scenarios(root: str | Path) -> list[dict[str, str]]:
    base = Path(root)
    results: list[dict[str, str]] = []
    if not base.exists():
        return results
    for child in sorted(base.iterdir()):
        if not child.is_dir():
            continue
        scen_file = child / "scenario.yaml"
        if scen_file.exists():
            raw = yaml.safe_load(scen_file.read_text(encoding="utf-8")) or {}
            results.append(
                {
                    "id": str(raw.get("id", child.name)),
                    "name": str(raw.get("name", child.name)),
                    "description": str(raw.get("description", "")),
                    "path": str(scen_file),
                    "status": "ready",
                }
            )
        else:
            planned = list(child.glob("*.yaml"))
            if planned:
                raw = yaml.safe_load(planned[0].read_text(encoding="utf-8")) or {}
                results.append(
                    {
                        "id": str(raw.get("name", child.name)),
                        "name": str(raw.get("name", child.name)),
                        "description": f"Planned ({raw.get('version', 'roadmap')})",
                        "path": str(planned[0]),
                        "status": str(raw.get("status", "planned")),
                    }
                )
    return results
