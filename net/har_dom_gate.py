"""Deterministic HAR/DOM snapshot assertion gate for UI-facing services."""

from __future__ import annotations

from typing import Any, Iterable

UI_FACING_SERVICES: frozenset[str] = frozenset({"botmart"})


def is_ui_facing_service(service: str, ui_facing: bool | None = None) -> bool:
    """Returns True if service is explicitly marked or registered as UI-facing."""
    if ui_facing is not None:
        return ui_facing
    return service in UI_FACING_SERVICES


def verify_har_dom_snapshot(
    service: str,
    har_entries: Iterable[dict[str, Any]],
    dom_selectors: Iterable[str],
    required_selectors: Iterable[str],
    ui_facing: bool | None = None,
) -> int:
    """Asserts HAR network health (<400) and required DOM selectors for UI-facing services.

    Returns 0 for non-UI services or passing snapshots, 1 on any missing selector or HTTP >= 400.
    """
    if not is_ui_facing_service(service, ui_facing=ui_facing):
        return 0

    entries = list(har_entries)
    if not entries:
        return 1

    for entry in entries:
        status = entry.get("status")
        if not isinstance(status, int) or status < 200 or status >= 400:
            return 1

    present = set(dom_selectors)
    for selector in required_selectors:
        if selector not in present:
            return 1

    return 0
