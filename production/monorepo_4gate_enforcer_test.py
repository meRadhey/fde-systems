"""Hermetic unit tests for production.monorepo_4gate_enforcer."""

from production.monorepo_4gate_enforcer import FourGateStatus, enforce_four_gates


def test_four_gates_all_pass_returns_exit_0() -> None:
    rc, reasons = enforce_four_gates(
        FourGateStatus(
            citc_isolated=True,
            bazel_visibility_ok=True,
            tap_exit_code=0,
            critique_approved=True,
        )
    )
    assert rc == 0
    assert reasons == []


def test_four_gates_any_bypass_returns_exit_1() -> None:
    rc, reasons = enforce_four_gates(
        FourGateStatus(
            citc_isolated=False,
            bazel_visibility_ok=False,
            tap_exit_code=1,
            critique_approved=False,
        )
    )
    assert rc == 1
    assert len(reasons) == 4
