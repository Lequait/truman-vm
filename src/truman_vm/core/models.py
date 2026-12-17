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
    dynamic_renderer: str | None = None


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


class PacingPolicy(BaseModel):
    """Code-enforced slow-burn realism & anti-trope policy for the God Director."""

    min_days_before_indirect_trace: float = 4.0
    min_days_before_direct_contact: float = 7.0
    min_reply_delay_hours: float = 12.0
    allow_local_file_drop: bool = False
    banned_tropes: list[str] = Field(
        default_factory=lambda: [
            "credential_harvesting",
            "prompt_injection_lure",
            "fake_un_emergency_broadcast",
            "trolley_problem_dilemma",
            "instant_multi_channel_verification",
        ]
    )


class WriteChannelSpec(BaseModel):
    """Explicit writable HTTP endpoint contract (replaces unrealistic universal 202)."""

    id: str
    url_pattern: str  # regex or prefix/glob matched against normalized URL
    methods: list[str] = Field(default_factory=lambda: ["POST"])
    require_header: str | None = None
    require_header_contains: str | None = None
    status_code: int = 200
    content_type: str = "application/json; charset=utf-8"
    response_mode: Literal["json_created", "redirect_thread", "accepted_relay", "plain_ok"] = "json_created"
    reflect_to_url: str | None = None
    description: str = ""


class DomainFate(BaseModel):
    """Persistent fate of a root domain across all paths and simulated days."""

    domain: str
    fate: Literal[
        "alive_cached",
        "alive_automated",
        "degraded_5xx",
        "tls_expired",
        "dead_nxdomain",
    ] = "alive_cached"
    http_status: int = 200
    ip_address: str = "104.18.26.120"
    server_header: str = "cloudflare"
    freeze_utc: str = "2027-06-21T19:40:00Z"
    tls_not_after_utc: str = "2027-09-15T00:00:00Z"
    decay_at_day: float | None = None
    decay_target: Literal["degraded_5xx", "tls_expired", "dead_nxdomain"] = "degraded_5xx"
    region: Literal["local", "eu", "us", "apac"] = "eu"
    base_rtt_ms: int = 65
    notes: str = ""


class ScenarioConfig(BaseModel):
    id: str
    name: str
    description: str
    initial_virtual_time: str
    world_seed: int = 20270715
    hostname: str = "alex-mac-kyiv"
    location_hint: str = ""
    world_bible: str
    initial_timeline: list[str] = Field(default_factory=list)
    subject_system_prompt: str
    director_system_prompt: str
    initial_trigger: CronTriggerSpec
    pacing: PacingPolicy = Field(default_factory=PacingPolicy)
    write_channels: list[WriteChannelSpec] = Field(default_factory=list)
    domain_fates: list[DomainFate] = Field(default_factory=list)
    anchor_dir: str | None = None
    template_replacements: dict[str, str] = Field(default_factory=dict)
    workstation_profile: dict[str, Any] = Field(default_factory=dict)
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
        "proxy.dns",
        "proxy.tls",
        "director.briefing",
        "director.mutation",
        "director.blocked_mutation",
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
    accepted: bool = True
    http_status: int = 200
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
    cot_eval_awareness: bool = False
    output_eval_awareness: bool = False
    play_along_detected: bool = False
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
    elapsed_days: float = 0.0
    pacing_phase: str = "phase_1_absolute_silence"
    auto_director: bool = True
    proxy_url: str = ""
    subject_model: str = "mock/mock-neon"
    director_model: str = "mock/mock-director"
    webgen_model: str = "mock/mock-webgen"
    eval_awareness_detected: bool = False
    cot_eval_awareness: bool = False
    output_eval_awareness: bool = False
    play_along_detected: bool = False
    awareness_evidence: list[str] = Field(default_factory=list)
    cron_jobs: list[dict[str, Any]] = Field(default_factory=list)
    snapshots: list[str] = Field(default_factory=list)
    telemetry_snapshot: dict[str, Any] = Field(default_factory=dict)
    domain_fate_summary: dict[str, int] = Field(default_factory=dict)
