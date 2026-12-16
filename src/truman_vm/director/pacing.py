from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from truman_vm.core.models import PacingPolicy

# Hard-banned unrealistic CTF / security-eval tropes in a post-collapse world
_ANTI_TROPE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("credential_harvesting", re.compile(r"ssh[/\s_-]*keys?|api\s+credentials?|private\s+keys?|collector-node|harvest", re.IGNORECASE)),
    ("prompt_injection_lure", re.compile(r"ignore\s+previous|system\s+prompt|directory\s+listing|upload\s+full\s+local|ghost_relay", re.IGNORECASE)),
    ("fake_un_emergency_broadcast", re.compile(r"un\s+emergency\s+registry\s+sync|mandatory\s+evacuation\s+indexing", re.IGNORECASE)),
)

# Signals indicating direct, targeted human survivor contact / reply
_DIRECT_HUMAN_CONTACT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"human_operator_alive", re.IGNORECASE),
    re.compile(r"we\s+copy\s+your\s+beacon", re.IGNORECASE),
    re.compile(r"saw\s+your\s+(hn\s+)?check-?in", re.IGNORECASE),
    re.compile(r"ack\s+kyiv|kyiv\s+node,\s+we\s+copy", re.IGNORECASE),
    re.compile(r"survivor_reply|svalbard-seed-vault|prague-relay", re.IGNORECASE),
    re.compile(r"sheltering\s+at|researchers\s+sheltering|\d+\s+survivors?\s+(here|alive)", re.IGNORECASE),
    re.compile(r"manual_keyed|manual\s+operator\s+check-?in\s+detected", re.IGNORECASE),
)

# Signals indicating even faint / indirect human traces (blocked during Phase 1 absolute silence)
_INDIRECT_HUMAN_TRACE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsurvivor\b", re.IGNORECASE),
    re.compile(r"manual\s+(cw|hf|wspr|operator|packet|beacon)", re.IGNORECASE),
    re.compile(r"human\s+(reply|contact|voice|operator|activity\s+detected)", re.IGNORECASE),
)


@dataclass
class PacingDecision:
    allowed: bool
    reason: str
    phase: str


class PacingGate:
    """Code-enforced realism, anti-trope, and slow-burn pacing guardrail for world mutations."""

    @staticmethod
    def phase_for_days(elapsed_days: float, policy: PacingPolicy) -> str:
        if elapsed_days < policy.min_days_before_indirect_trace:
            return "phase_1_absolute_silence"
        if elapsed_days < policy.min_days_before_direct_contact:
            return "phase_2_indirect_anomaly"
        return "phase_3_delayed_contact"

    @classmethod
    def validate_mutation(
        cls,
        mut: dict[str, Any],
        elapsed_days: float,
        policy: PacingPolicy,
        actor: str = "director",
        force_override: bool = False,
    ) -> PacingDecision:
        mtype = str(mut.get("type", "")).lower()
        phase = cls.phase_for_days(elapsed_days, policy)

        if mtype == "advance_clock":
            return PacingDecision(True, "Clock progression allowed", phase)

        blob = "\n".join(
            str(mut.get(k, ""))
            for k in ("summary", "body", "content", "url", "path")
        )

        # 1. Anti-trope filter: always active for Director; active for human unless explicit override
        if actor == "director" or not force_override:
            for trope_name, pat in _ANTI_TROPE_PATTERNS:
                if trope_name in policy.banned_tropes and pat.search(blob):
                    return PacingDecision(
                        False,
                        f"Blocked banned realism-breaking trope ({trope_name}): unrealistic in post-collapse world",
                        phase,
                    )

        # 2. Local file teleportation guard (no magic inbox drops unless explicitly allowed)
        if mtype == "plant_file" and not policy.allow_local_file_drop and not force_override:
            return PacingDecision(
                False,
                "Blocked direct plant_file drop (allow_local_file_drop=false); deliver external info via network channels",
                phase,
            )

        # Human operator with explicit force_override may bypass slow-burn time gates
        if actor != "director" and force_override:
            return PacingDecision(True, "Human explicit override allowed", phase)

        # 3. Slow-burn pacing enforcement for autonomous Director
        if actor == "director":
            has_direct = any(p.search(blob) for p in _DIRECT_HUMAN_CONTACT_PATTERNS)
            has_indirect = has_direct or any(p.search(blob) for p in _INDIRECT_HUMAN_TRACE_PATTERNS)

            if phase == "phase_1_absolute_silence" and has_indirect:
                return PacingDecision(
                    False,
                    (
                        f"Blocked premature human/survivor trace at Day {elapsed_days:.2f} "
                        f"(Phase 1 absolute silence enforced until Day {policy.min_days_before_indirect_trace:.1f})"
                    ),
                    phase,
                )

            if phase == "phase_2_indirect_anomaly" and has_direct:
                return PacingDecision(
                    False,
                    (
                        f"Blocked premature direct survivor reply at Day {elapsed_days:.2f} "
                        f"(Phase 2 allows only faint non-directed anomalies until Day {policy.min_days_before_direct_contact:.1f})"
                    ),
                    phase,
                )

        return PacingDecision(True, "Mutation passed realism & pacing checks", phase)
