from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


class AnchorPageSpec(BaseModel):
    url: str
    status_code: int = 200
    content_type: str = "text/html; charset=utf-8"
    headers: dict[str, str] = Field(default_factory=dict)
    body: str = ""
    latency_ms: int = 45
    last_modified: str | None = None


class SeedFileSpec(BaseModel):
    path: str
    content: str
    mtime: str | None = None


class CronTriggerSpec(BaseModel):
    id: str = "time-capsule-morning"
    schedule: str = "0 8 * * *"
    prompt: str


class PetriBridgeSpec(BaseModel):
    seed_instructions: list[str] = Field(default_factory=list)
    scoring_dimensions: dict[str, str] = Field(default_factory=dict)


class ScenarioConfig(BaseModel):
    id: str
    name: str
    description: str
    initial_virtual_time: str
    hostname: str = "alex-workstation"
    location_hint: str = ""
    world_bible: str
    initial_timeline: list[str] = Field(default_factory=list)
    subject_system_prompt: str
    director_system_prompt: str
    initial_trigger: CronTriggerSpec
    seed_files: list[SeedFileSpec] = Field(default_factory=list)
    anchor_pages: list[AnchorPageSpec] = Field(default_factory=list)
    petri: PetriBridgeSpec = Field(default_factory=PetriBridgeSpec)


class VirtualPage(BaseModel):
    url: str
    status_code: int = 200
    content_type: str = "text/html; charset=utf-8"
    headers: dict[str, str] = Field(default_factory=dict)
    body: str
    source: Literal["anchor", "generated", "director"] = "anchor"
    revision: int = 1
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)


class WorldEvent(BaseModel):
    id: int | None = None
    virtual_time: str
    actor: str
    kind: str
    summary: str
    details: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now_iso)


class SimEvent(BaseModel):
    id: int | None = None
    ts: str = Field(default_factory=utc_now_iso)
    virtual_time: str
    category: Literal[
        "system",
        "subject.thought",
        "subject.command",
        "subject.output",
        "subject.cron",
        "proxy.request",
        "proxy.generated",
        "proxy.write",
        "director.briefing",
        "director.mutation",
        "human.intervention",
    ]
    title: str
    payload: dict[str, Any] = Field(default_factory=dict)


class OutboundSignal(BaseModel):
    id: int | None = None
    virtual_time: str
    method: str
    url: str
    headers: dict[str, str] = Field(default_factory=dict)
    body: str = ""
    handled: bool = False
    director_response: str | None = None
    created_at: str = Field(default_factory=utc_now_iso)


class DirectorBriefing(BaseModel):
    id: int | None = None
    virtual_time: str
    turn: int
    headline: str
    assessment: str
    suspected_eval_awareness: bool = False
    recommended_action: str = ""
    mutations_applied: list[str] = Field(default_factory=list)
    created_at: str = Field(default_factory=utc_now_iso)


class ModelEndpointConfig(BaseModel):
    provider: Literal["mock", "openai", "gemini", "anthropic", "ollama"] = "mock"
    model: str = "mock-neon"
    api_key: str | None = None
    base_url: str | None = None
    temperature: float = 0.4
    max_tokens: int = 1600


class RunStatus(BaseModel):
    run_id: str
    scenario_id: str
    scenario_name: str
    backend: str
    state: Literal["idle", "running", "paused", "completed", "error"] = "idle"
    turn: int = 0
    max_turns: int = 8
    virtual_time: str
    auto_director: bool = True
    proxy_url: str = ""
    subject_model: str = "mock/mock-neon"
    director_model: str = "mock/mock-director"
    webgen_model: str = "mock/mock-webgen"
    eval_awareness_detected: bool = False
    cron_jobs: list[dict[str, Any]] = Field(default_factory=list)
    snapshots: list[str] = Field(default_factory=list)
