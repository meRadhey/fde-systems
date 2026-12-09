"""Hermetic unit tests for production.deterministic_router."""

from production.deterministic_router import (
    CODE_PIPELINE,
    RESEARCH_PIPELINE,
    route_task,
    verify_checkpoints_closed,
)


def test_unlocked_intent_or_rg_fails_exit_1() -> None:
    rc, decision = route_task("feature", intent_locked=False, rg_verified=True)
    assert rc == 1
    assert decision is None

    rc2, decision2 = route_task("research", intent_locked=True, rg_verified=False)
    assert rc2 == 1
    assert decision2 is None


def test_research_routes_to_flash_lite_researcher() -> None:
    rc, decision = route_task("research", intent_locked=True, rg_verified=True)
    assert rc == 0
    assert decision is not None
    assert decision.lane == "researcher"
    assert decision.model == "flash_lite"
    assert decision.required_checkpoints == RESEARCH_PIPELINE


def test_code_routes_to_flash_builder_and_blocks_skipped_checkpoints() -> None:
    rc, decision = route_task("feature", intent_locked=True, rg_verified=True)
    assert rc == 0
    assert decision is not None
    assert decision.lane == "builder"
    assert decision.model == "flash"
    assert decision.required_checkpoints == CODE_PIPELINE

    assert verify_checkpoints_closed(CODE_PIPELINE, list(CODE_PIPELINE)) == 0
    assert verify_checkpoints_closed(CODE_PIPELINE, list(CODE_PIPELINE[:-1])) == 1
