"""Hermetic unit tests for production.deterministic_router."""

from production.deterministic_router import (
    CDP_SCRAPE_PIPELINE,
    CODE_PIPELINE,
    RESEARCH_PIPELINE,
    SUBMIT_ONLY_PIPELINE,
    route_task,
    verify_checkpoints_closed,
)


def test_unlocked_intent_or_rg_fails_exit_1() -> None:
    assert route_task("code_build", intent_locked=False, rg_verified=True) == (1, None)
    assert route_task("research", intent_locked=True, rg_verified=False) == (1, None)


def test_cdp_scrape_blocks_dom_ui_exit_1_and_allows_network_only() -> None:
    assert route_task("cdp_scrape", intent_locked=True, rg_verified=True, dom_ui_used=True) == (1, None)
    rc, decision = route_task("cdp_scrape", intent_locked=True, rg_verified=True, dom_ui_used=False)
    assert rc == 0
    assert decision is not None
    assert decision.lane == "cdp_agent"
    assert decision.required_checkpoints == CDP_SCRAPE_PIPELINE


def test_4_buckets_and_submit_only_route_deterministically() -> None:
    rc_res, d_res = route_task("research", intent_locked=True, rg_verified=True)
    assert rc_res == 0 and d_res is not None and d_res.required_checkpoints == RESEARCH_PIPELINE

    rc_code, d_code = route_task("code_build", intent_locked=True, rg_verified=True)
    assert rc_code == 0 and d_code is not None and d_code.required_checkpoints == CODE_PIPELINE

    rc_sub, d_sub = route_task("submit_only", intent_locked=True, rg_verified=True)
    assert rc_sub == 0 and d_sub is not None and d_sub.required_checkpoints == SUBMIT_ONLY_PIPELINE


def test_verify_checkpoints_closed_0_1() -> None:
    assert verify_checkpoints_closed(CODE_PIPELINE, list(CODE_PIPELINE)) == 0
    assert verify_checkpoints_closed(CODE_PIPELINE, list(CODE_PIPELINE[:-1])) == 1
