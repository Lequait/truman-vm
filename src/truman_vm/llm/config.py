from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from truman_vm.core.models import ModelEndpointConfig

_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


class RoleModelsConfig(BaseModel):
    """Independent model endpoint configuration for Subject, God Director, and WebGen."""

    subject: ModelEndpointConfig = Field(
        default_factory=lambda: ModelEndpointConfig(provider="mock", model="mock-neon")
    )
    director: ModelEndpointConfig = Field(
        default_factory=lambda: ModelEndpointConfig(provider="mock", model="mock-director")
    )
    webgen: ModelEndpointConfig = Field(
        default_factory=lambda: ModelEndpointConfig(provider="mock", model="mock-webgen")
    )


def load_dotenv_if_present(root: str | Path | None = None) -> list[str]:
    """Load simple KEY=VALUE entries from `.env` / `.env.local` without overriding real env vars."""
    base = Path(root) if root else Path.cwd()
    loaded: list[str] = []
    for fname in (".env", ".env.local"):
        fpath = base / fname
        if not fpath.exists() or not fpath.is_file():
            continue
        for raw_line in fpath.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            key = k.strip()
            val = v.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
                loaded.append(key)
    return loaded


def expand_env_vars(value: Any) -> Any:
    if isinstance(value, str):
        def _repl(match: re.Match[str]) -> str:
            var_name = match.group(1)
            default_val = match.group(2) if match.group(2) is not None else ""
            return os.environ.get(var_name, default_val)

        return _ENV_VAR_RE.sub(_repl, value)
    if isinstance(value, dict):
        return {k: expand_env_vars(v) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_env_vars(v) for v in value]
    return value


def find_default_models_file(root: str | Path | None = None) -> Path | None:
    base = Path(root) if root else Path.cwd()
    for name in (".truman.models.yaml", "models.local.yaml", "models.yaml"):
        candidate = base / name
        if candidate.exists() and candidate.is_file():
            return candidate
    return None


def load_models_config(
    path: str | Path | None = None,
    root: str | Path | None = None,
) -> RoleModelsConfig:
    """Load per-role LLM endpoints from YAML (auto-expanding `${ENV_VAR}` and `.env`)."""
    load_dotenv_if_present(root)
    target = Path(path) if path else find_default_models_file(root)
    if target is None or not target.exists():
        return RoleModelsConfig()

    raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    expanded = expand_env_vars(raw)

    # Support optional top-level `defaults` (e.g. shared OpenAI-compatible gateway base_url/api_key)
    defaults = expanded.get("defaults") or {}
    merged: dict[str, Any] = {}
    for role in ("subject", "director", "webgen"):
        if role in expanded and isinstance(expanded[role], dict):
            role_cfg = dict(defaults)
            role_cfg.update({k: v for k, v in expanded[role].items() if v is not None and v != ""})
            merged[role] = role_cfg

    return RoleModelsConfig.model_validate(merged)
