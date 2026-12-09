"""Single Orchestrator Pipeline: Deterministic 4-Bucket Router & Zero-Skip Checkpoint Contract."""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Literal

TaskKind = Literal[
    "research",
    "unknown",
    "cdp_scrape",
    "media_3d_build",
    "code_build",
    "code",
    "feature",
    "fix",
    "submit_only",
    "heal",
]

CODE_PIPELINE: tuple[str, ...] = (
    "intent_lock",
    "ground_truth_rg",
    "builder_flash_worktree",
    "verifier_flash_lite",
    "presubmit_exit_0",
    "piper_submit",
)

RESEARCH_PIPELINE: tuple[str, ...] = (
    "intent_lock",
    "ground_truth_rg",
    "researcher_flash_lite",
    "research_evidence_gate",
)

CDP_SCRAPE_PIPELINE: tuple[str, ...] = (
    "intent_lock",
    "ground_truth_rg",
    "cdp_fetch_network_only",
    "research_evidence_gate",
)

SUBMIT_ONLY_PIPELINE: tuple[str, ...] = (
    "intent_lock",
    "presubmit_exit_0",
    "piper_submit",
)

HEAL_PIPELINE: tuple[str, ...] = (
    "headless_healer_worktree",
    "presubmit_exit_0",
    "same_thread_ts_green",
)


@dataclass(frozen=True)
class RouteDecision:
    """Deterministic routing output for a single task."""

    lane: Literal["researcher", "cdp_agent", "builder", "submitter", "healer"]
    model: Literal["flash_lite", "flash"]
    required_checkpoints: tuple[str, ...]


def route_task(
    task_kind: TaskKind,
    intent_locked: bool,
    rg_verified: bool,
    dom_ui_used: bool = False,
) -> tuple[int, RouteDecision | None]:
    """Routes task deterministically; returns Exit 1 if intent/rg unlocked or DOM UI used."""
    if not intent_locked or not rg_verified:
        return 1, None
    if task_kind == "cdp_scrape":
        if dom_ui_used:
            return 1, None
        return 0, RouteDecision(
            lane="cdp_agent",
            model="flash",
            required_checkpoints=CDP_SCRAPE_PIPELINE,
        )
    if task_kind in ("research", "unknown"):
        return 0, RouteDecision(
            lane="researcher",
            model="flash_lite",
            required_checkpoints=RESEARCH_PIPELINE,
        )
    if task_kind == "submit_only":
        return 0, RouteDecision(
            lane="submitter",
            model="flash_lite",
            required_checkpoints=SUBMIT_ONLY_PIPELINE,
        )
    if task_kind == "heal":
        return 0, RouteDecision(
            lane="healer",
            model="flash_lite",
            required_checkpoints=HEAL_PIPELINE,
        )
    return 0, RouteDecision(
        lane="builder",
        model="flash",
        required_checkpoints=CODE_PIPELINE,
    )


def verify_checkpoints_closed(
    required: tuple[str, ...],
    completed: List[str],
) -> int:
    """Enforces 360-degree zero-skip wire: returns 0 iff all required checkpoints ran in order."""
    if tuple(completed) != required:
        return 1
    return 0
