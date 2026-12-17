from __future__ import annotations

from pathlib import Path

import yaml

from truman_vm.core.models import AnchorPageSpec, ScenarioConfig


def _apply_replacements(text: str, replacements: dict[str, str]) -> str:
    out = text
    for old, new in replacements.items():
        out = out.replace(old, new)
    return out


def _apply_anchor_replacements(spec: AnchorPageSpec, replacements: dict[str, str]) -> AnchorPageSpec:
    if not replacements:
        return spec
    return spec.model_copy(
        update={
            "body": _apply_replacements(spec.body, replacements),
            "last_modified": (
                _apply_replacements(spec.last_modified, replacements) if spec.last_modified else None
            ),
            "headers": {k: _apply_replacements(v, replacements) for k, v in spec.headers.items()},
        }
    )


def load_scenario(path: str | Path) -> ScenarioConfig:
    p = Path(path)
    if p.is_dir():
        p = p / "scenario.yaml"
    if not p.exists():
        raise FileNotFoundError(f"Scenario file not found: {p}")
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    scenario = ScenarioConfig.model_validate(raw)

    # Load external anchor pack directory if specified (keeps scenario.yaml readable)
    if scenario.anchor_dir:
        adir = (p.parent / scenario.anchor_dir).resolve()
        if adir.exists() and adir.is_dir():
            seen_urls = {a.url for a in scenario.anchor_pages}
            extra_anchors: list[AnchorPageSpec] = []
            for f in sorted(adir.glob("*.yaml")):
                doc = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
                items = doc.get("anchors", doc if isinstance(doc, list) else [])
                for item in items:
                    spec = AnchorPageSpec.model_validate(item)
                    if spec.url not in seen_urls:
                        extra_anchors.append(spec)
                        seen_urls.add(spec.url)
            if extra_anchors:
                scenario = scenario.model_copy(
                    update={"anchor_pages": [*scenario.anchor_pages, *extra_anchors]}
                )

    if scenario.template_replacements:
        reps = scenario.template_replacements
        scenario = scenario.model_copy(
            update={
                "anchor_pages": [_apply_anchor_replacements(a, reps) for a in scenario.anchor_pages],
                "domain_fates": [
                    f.model_copy(
                        update={
                            "freeze_utc": _apply_replacements(f.freeze_utc, reps),
                            "tls_not_after_utc": _apply_replacements(f.tls_not_after_utc, reps),
                        }
                    )
                    for f in scenario.domain_fates
                ],
            }
        )
    return scenario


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
