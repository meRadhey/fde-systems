#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""services/vqlake/circuit_breaker.py
Lightweight fail-closed Circuit Breaker for outbound HTTP/RPC calls (Pillar 13).

Prevents cascading failure and retry storms against external endpoints (Slack, Zoho).
Three states:
- CLOSED: Requests permitted. Success resets failure counter.
- OPEN: Outages detected (failures >= threshold). Requests immediately rejected without I/O.
- HALF_OPEN: Cooldown expired. Single trial probe permitted.

Thread-safe and deterministic.
"""

from __future__ import annotations

from datetime import datetime
import logging
from pathlib import Path
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple, TypeVar

from base.slo_budget import SLOBudgetExceededError, SLOBudgetReport
from services.vqlake.slo_budget import (
    VQLakeSLOBudgetEnforcer,
    dispatch_vqlake_slo_alert,
)

logger = logging.getLogger("vqlake_circuit_breaker")

T = TypeVar("T")


class CircuitOpenError(RuntimeError):
    """Raised when an outbound call is attempted while circuit is OPEN."""
    pass


class OutboundCircuitBreaker:
    """Fail-closed circuit breaker guarding outbound network calls."""

    def __init__(
        self,
        name: str,
        failure_threshold: int = 3,
        cooldown_seconds: float = 30.0,
        slo_enforcer: Optional[VQLakeSLOBudgetEnforcer] = None,
    ) -> None:
        self.name = name
        self.failure_threshold = max(1, failure_threshold)
        self.cooldown_seconds = max(0.01, cooldown_seconds)
        self.slo_enforcer = slo_enforcer
        self._lock = threading.Lock()
        self._state: str = "CLOSED"  # "CLOSED", "OPEN", "HALF_OPEN"
        self._consecutive_failures: int = 0
        self._last_failure_time: float = 0.0
        self._total_calls: int = 0
        self._rejected_count: int = 0
        self._fallback_count: int = 0
        self._failure_count: int = 0

    @property
    def state(self) -> str:
        with self._lock:
            self._check_cooldown_locked()
            return self._state

    def _check_cooldown_locked(self) -> None:
        if self._state == "OPEN":
            if (time.monotonic() - self._last_failure_time) >= self.cooldown_seconds:
                self._state = "HALF_OPEN"
                logger.info(
                    "CircuitBreaker [%s] transitioned OPEN -> HALF_OPEN (cooldown %.1fs passed)",
                    self.name,
                    self.cooldown_seconds,
                )

    def can_execute(self) -> bool:
        with self._lock:
            self._check_cooldown_locked()
            return self._state in ("CLOSED", "HALF_OPEN")

    def record_success(self) -> None:
        with self._lock:
            if self._state in ("HALF_OPEN", "OPEN"):
                logger.info("CircuitBreaker [%s] recovered -> CLOSED", self.name)
            self._state = "CLOSED"
            self._consecutive_failures = 0

    def record_failure(self, exc: Exception | None = None) -> None:
        with self._lock:
            self._consecutive_failures += 1
            self._failure_count += 1
            self._last_failure_time = time.monotonic()
            if self._state == "HALF_OPEN" or self._consecutive_failures >= self.failure_threshold:
                if self._state != "OPEN":
                    logger.warning(
                        "CircuitBreaker [%s] tripped -> OPEN (%d consecutive failures). Error: %s",
                        self.name,
                        self._consecutive_failures,
                        exc,
                    )
                self._state = "OPEN"

    def reset(self) -> None:
        """Resets circuit breaker state and counters back to CLOSED."""
        with self._lock:
            self._state = "CLOSED"
            self._consecutive_failures = 0
            self._last_failure_time = 0.0
            self._total_calls = 0
            self._rejected_count = 0
            self._fallback_count = 0
            self._failure_count = 0

    def stats(self) -> Dict[str, Any]:
        """Returns a thread-safe snapshot of circuit breaker state and counters."""
        with self._lock:
            self._check_cooldown_locked()
            return {
                "name": self.name,
                "state": self._state,
                "consecutive_failures": self._consecutive_failures,
                "total_calls": self._total_calls,
                "rejected_count": self._rejected_count,
                "fallback_count": self._fallback_count,
                "failure_count": self._failure_count,
            }

    def _trip_open_on_slo_breach_locked(self) -> None:
        self._state = "OPEN"
        self._last_failure_time = time.monotonic()
        self._failure_count += 1
        self._consecutive_failures = max(self._consecutive_failures + 1, self.failure_threshold)
        self._rejected_count += 1

    def enforce_slo_budget(
        self,
        slo_enforcer: Optional[VQLakeSLOBudgetEnforcer] = None,
        *,
        repo_root: Optional[Path] = None,
        mode: str = "dry_run",
        channel: Optional[str] = None,
        slack_client: Optional[Any] = None,
        http_post: Optional[Any] = None,
        now_utc: Optional[datetime] = None,
    ) -> SLOBudgetReport:
        """Validates vqlake/slo.json error budget; trips OPEN, alerts Slack, and fails closed on breach."""
        active_slo = slo_enforcer if slo_enforcer is not None else (
            self.slo_enforcer if self.slo_enforcer is not None else VQLakeSLOBudgetEnforcer()
        )
        report = active_slo.evaluate()
        if not report.compliant:
            with self._lock:
                self._trip_open_on_slo_breach_locked()
            dispatch_vqlake_slo_alert(
                title=f"CircuitBreaker [{self.name}] SLO Budget Breached",
                report=report,
                severity="DANGER",
                now_utc=now_utc,
                mode=mode,
                repo_root=repo_root,
                channel=channel,
                slack_client=slack_client,
                http_post=http_post,
            )
            raise SLOBudgetExceededError(report)
        return report

    def execute(self, func: Callable[..., T], *args, **kwargs) -> T:
        """Executes func with circuit breaker and optional SLO budget protection."""
        if self.slo_enforcer is not None:
            slo_report = self.slo_enforcer.evaluate()
            if not slo_report.compliant:
                with self._lock:
                    self._total_calls += 1
                    self._trip_open_on_slo_breach_locked()
                raise SLOBudgetExceededError(slo_report)
        with self._lock:
            self._total_calls += 1
            self._check_cooldown_locked()
            allowed = self._state in ("CLOSED", "HALF_OPEN")
            if not allowed:
                self._rejected_count += 1
        if not allowed:
            raise CircuitOpenError(
                f"Outbound circuit [{self.name}] is OPEN. Fast-failing outbound call without network I/O."
            )
        try:
            res = func(*args, **kwargs)
            self.record_success()
            return res
        except Exception as exc:
            self.record_failure(exc)
            raise

    def execute_with_fallback(
        self,
        func: Callable[..., T],
        fallback: Callable[..., T] | T,
        *args,
        fallback_on_failure: bool = True,
        **kwargs,
    ) -> T:
        """Executes func with circuit breaker protection and deterministic fallback.

        When the circuit is OPEN, returns `fallback(*args, **kwargs)` (if callable)
        or `fallback` directly without invoking `func`. When `fallback_on_failure`
        is True, transient failures also invoke the fallback after recording failure.
        """
        if self.slo_enforcer is not None:
            slo_report = self.slo_enforcer.evaluate()
            if not slo_report.compliant:
                with self._lock:
                    self._total_calls += 1
                    self._trip_open_on_slo_breach_locked()
                if fallback_on_failure:
                    with self._lock:
                        self._fallback_count += 1
                    return fallback(*args, **kwargs) if callable(fallback) else fallback
                raise SLOBudgetExceededError(slo_report)
        with self._lock:
            self._total_calls += 1
            self._check_cooldown_locked()
            allowed = self._state in ("CLOSED", "HALF_OPEN")
            if not allowed:
                self._rejected_count += 1
                self._fallback_count += 1

        if not allowed:
            logger.warning(
                "Outbound circuit [%s] is OPEN; routing directly to fallback.",
                self.name,
            )
            return fallback(*args, **kwargs) if callable(fallback) else fallback

        try:
            res = func(*args, **kwargs)
            self.record_success()
            return res
        except Exception as exc:
            self.record_failure(exc)
            if fallback_on_failure:
                with self._lock:
                    self._fallback_count += 1
                logger.warning(
                    "Outbound call [%s] failed (%s); routing to fallback.",
                    self.name,
                    exc,
                )
                return fallback(*args, **kwargs) if callable(fallback) else fallback
            raise


# Global shared breaker for Slack outbound API calls
slack_circuit_breaker = OutboundCircuitBreaker("slack_outbound", failure_threshold=3, cooldown_seconds=30.0)

# Global shared breaker for Zoho outbound API calls
zoho_circuit_breaker = OutboundCircuitBreaker("zoho_outbound", failure_threshold=3, cooldown_seconds=30.0)


def run_slo_budget_gate(
    slo_enforcer: Optional[VQLakeSLOBudgetEnforcer] = None,
    *,
    slo_path: Optional[str | Path] = None,
    circuit_breaker: Optional[OutboundCircuitBreaker] = None,
    repo_root: Optional[Path] = None,
    mode: str = "dry_run",
    channel: Optional[str] = None,
    slack_client: Optional[Any] = None,
    http_post: Optional[Any] = None,
    now_utc: Optional[datetime] = None,
) -> Tuple[int, Optional[SLOBudgetReport], Dict[str, Any]]:
    """Deterministic 0/1 gate validating services/vqlake/slo.json fail-closed."""
    try:
        active_slo = slo_enforcer if slo_enforcer is not None else VQLakeSLOBudgetEnforcer(slo_path=slo_path)
    except Exception as exc:
        if circuit_breaker is not None:
            with circuit_breaker._lock:
                circuit_breaker._trip_open_on_slo_breach_locked()
        return (1, None, {"status": "SLO_SPEC_ERROR", "exit_code": 1, "error": str(exc)})

    report = active_slo.evaluate()
    if not report.compliant:
        if circuit_breaker is not None:
            with circuit_breaker._lock:
                circuit_breaker._trip_open_on_slo_breach_locked()
        alert = dispatch_vqlake_slo_alert(
            title="VQLake Runtime SLO Budget Breach",
            report=report,
            severity="DANGER",
            now_utc=now_utc,
            mode=mode,
            repo_root=repo_root,
            channel=channel,
            slack_client=slack_client,
            http_post=http_post,
        )
        return (1, report, alert)

    return (0, report, {"status": "COMPLIANT", "exit_code": 0})
