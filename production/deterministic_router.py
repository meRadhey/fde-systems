"""Single Orchestrator Pipeline: Deterministic Router & Zero-Skip Checkpoint Contract."""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Literal

TaskKind = Literal["research", "unknown", "code", "feature", "fix"]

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


@dataclass(frozen=True)
class RouteDecision:
    """Deterministic routing output for a single task."""

    lane: Literal["researcher", "builder"]
    model: Literal["flash_lite", "flash"]
    required_checkpoints: tuple[str, ...]


def route_task(task_kind: TaskKind, intent_locked: bool, rg_verified: bool) -> tuple[int, RouteDecision | None]:
    """Routes task deterministically; returns Exit 1 if intent or rg is unlocked."""
    if not intent_locked or not rg_verified:
        return 1, None
    if task_kind in ("research", "unknown"):
        return 0, RouteDecision(
            lane="researcher",
            model="flash_lite",
            required_checkpoints=RESEARCH_PIPELINE,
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
