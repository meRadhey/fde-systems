"""Hermetic unit tests for net.har_dom_gate."""

from net.har_dom_gate import is_ui_facing_service, verify_har_dom_snapshot


def test_backend_only_service_skips_har_dom_gate_exit_0() -> None:
    rc = verify_har_dom_snapshot(
        service="vqlake",
        har_entries=[],
        dom_selectors=[],
        required_selectors=["#app"],
    )
    assert rc == 0
    assert is_ui_facing_service("vqlake") is False


def test_ui_facing_service_passes_when_har_and_dom_valid() -> None:
    rc = verify_har_dom_snapshot(
        service="botmart",
        har_entries=[{"url": "/api/health", "status": 200}],
        dom_selectors=["#app", ".checkout-btn"],
        required_selectors=["#app", ".checkout-btn"],
    )
    assert rc == 0


def test_ui_facing_service_fails_exit_1_on_bad_har_or_missing_dom() -> None:
    assert (
        verify_har_dom_snapshot(
            service="botmart",
            har_entries=[{"url": "/api/fail", "status": 500}],
            dom_selectors=["#app"],
            required_selectors=["#app"],
        )
        == 1
    )
    assert (
        verify_har_dom_snapshot(
            service="botmart",
            har_entries=[{"url": "/api/ok", "status": 200}],
            dom_selectors=["#app"],
            required_selectors=["#app", ".missing"],
        )
        == 1
    )
    assert (
        verify_har_dom_snapshot(
            service="custom_ui",
            har_entries=[],
            dom_selectors=[],
            required_selectors=["#root"],
            ui_facing=True,
        )
        == 1
    )
