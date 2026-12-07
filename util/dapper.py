#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Dapper Distributed Tracing Core for FDE-Systems Monorepo.

Provides cross-service TraceContext propagation (trace_id, span_id,
parent_span_id, latency_ms), structured Span recording, critical-path
latency analysis, and wire-anomaly/error inspection for ScoutAgent and
production.sre_gates.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import time
from typing import Any, Callable, Dict, Iterator, List, Optional
import uuid


def _new_trace_id() -> str:
    return uuid.uuid4().hex


def _new_span_id() -> str:
    return uuid.uuid4().hex[:16]


@dataclass(frozen=True)
class TraceContext:
    """Cross-service Dapper trace propagation context."""

    trace_id: str
    span_id: str
    parent_span_id: Optional[str] = None
    latency_ms: float = 0.0
    service: str = "unknown"
    operation: str = "unknown"
    baggage: Dict[str, str] = field(default_factory=dict)

    @classmethod
    def root(
        cls,
        service: str,
        operation: str,
        trace_id: Optional[str] = None,
        span_id: Optional[str] = None,
        latency_ms: float = 0.0,
        baggage: Optional[Dict[str, str]] = None,
    ) -> "TraceContext":
        """Creates a new root TraceContext with no parent span."""
        return cls(
            trace_id=trace_id or _new_trace_id(),
            span_id=span_id or _new_span_id(),
            parent_span_id=None,
            latency_ms=float(latency_ms),
            service=service,
            operation=operation,
            baggage=dict(baggage or {}),
        )

    def child_context(
        self,
        service: str,
        operation: str,
        latency_ms: float = 0.0,
        span_id: Optional[str] = None,
        baggage_updates: Optional[Dict[str, str]] = None,
    ) -> "TraceContext":
        """Derives a downstream child TraceContext preserving trace_id."""
        merged_baggage = dict(self.baggage)
        if baggage_updates:
            merged_baggage.update(baggage_updates)
        return TraceContext(
            trace_id=self.trace_id,
            span_id=span_id or _new_span_id(),
            parent_span_id=self.span_id,
            latency_ms=float(latency_ms),
            service=service,
            operation=operation,
            baggage=merged_baggage,
        )

    def to_headers(self) -> Dict[str, str]:
        """Serializes trace propagation metadata to canonical Dapper headers."""
        headers = {
            "x-dapper-trace-id": self.trace_id,
            "x-dapper-span-id": self.span_id,
            "x-dapper-latency-ms": f"{self.latency_ms:.3f}",
            "x-dapper-service": self.service,
            "x-dapper-operation": self.operation,
        }
        if self.parent_span_id:
            headers["x-dapper-parent-span-id"] = self.parent_span_id
        if self.baggage:
            headers["x-dapper-baggage"] = json.dumps(self.baggage, sort_keys=True)
        return headers

    @classmethod
    def from_headers(cls, headers: Dict[str, str]) -> "TraceContext":
        """Reconstructs a TraceContext from case-insensitive HTTP/RPC headers."""
        lowered = {str(k).lower(): str(v) for k, v in headers.items()}
        trace_id = lowered.get("x-dapper-trace-id", "").strip()
        span_id = lowered.get("x-dapper-span-id", "").strip()
        if not trace_id or not span_id:
            raise ValueError("Missing required x-dapper-trace-id or x-dapper-span-id header")
        parent = lowered.get("x-dapper-parent-span-id", "").strip() or None
        latency_raw = lowered.get("x-dapper-latency-ms", "0.0")
        baggage_raw = lowered.get("x-dapper-baggage", "")
        baggage = json.loads(baggage_raw) if baggage_raw else {}
        return cls(
            trace_id=trace_id,
            span_id=span_id,
            parent_span_id=parent,
            latency_ms=float(latency_raw),
            service=lowered.get("x-dapper-service", "unknown"),
            operation=lowered.get("x-dapper-operation", "unknown"),
            baggage=baggage if isinstance(baggage, dict) else {},
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Span:
    """Immutable recorded Dapper span."""

    trace_id: str
    span_id: str
    parent_span_id: Optional[str]
    service: str
    operation: str
    start_ts_ms: float
    end_ts_ms: float
    latency_ms: float
    status: str = "OK"
    error: Optional[str] = None
    tags: Dict[str, Any] = field(default_factory=dict)
    wire_payload_hex: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DapperTraceReport:
    """Aggregated cross-service trace diagnosis for ScoutAgent & sre_gates."""

    trace_id: str
    total_latency_ms: float
    critical_path_ms: float
    span_count: int
    services_touched: List[str]
    error_spans: List[Dict[str, Any]]
    slow_spans: List[Dict[str, Any]]
    slowest_span: Optional[Dict[str, Any]]
    wire_anomalies: List[Dict[str, Any]]
    passed: bool

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class SpanRecorder:
    """Structured in-memory & JSON-serializable Dapper span recorder."""

    def __init__(self, clock_ms: Optional[Callable[[], float]] = None) -> None:
        self._spans: List[Span] = []
        self._clock_ms = clock_ms or (lambda: time.monotonic() * 1000.0)

    def record_span(
        self,
        ctx: TraceContext,
        start_ts_ms: Optional[float] = None,
        end_ts_ms: Optional[float] = None,
        latency_ms: Optional[float] = None,
        status: str = "OK",
        error: Optional[str] = None,
        tags: Optional[Dict[str, Any]] = None,
        wire_payload_hex: Optional[str] = None,
    ) -> Span:
        """Records a completed span from a TraceContext."""
        resolved_latency = float(
            latency_ms if latency_ms is not None else ctx.latency_ms
        )
        if resolved_latency < 0.0:
            raise ValueError(f"latency_ms must be non-negative, got {resolved_latency}")

        now_ms = float(self._clock_ms())
        if start_ts_ms is not None and end_ts_ms is not None:
            s_ms = float(start_ts_ms)
            e_ms = float(end_ts_ms)
            if latency_ms is None and ctx.latency_ms == 0.0:
                resolved_latency = max(0.0, e_ms - s_ms)
        elif start_ts_ms is not None:
            s_ms = float(start_ts_ms)
            e_ms = s_ms + resolved_latency
        else:
            e_ms = float(end_ts_ms) if end_ts_ms is not None else now_ms
            s_ms = max(0.0, e_ms - resolved_latency)

        span = Span(
            trace_id=ctx.trace_id,
            span_id=ctx.span_id,
            parent_span_id=ctx.parent_span_id,
            service=ctx.service,
            operation=ctx.operation,
            start_ts_ms=round(s_ms, 3),
            end_ts_ms=round(e_ms, 3),
            latency_ms=round(resolved_latency, 3),
            status=status.upper(),
            error=error,
            tags=dict(tags or {}),
            wire_payload_hex=wire_payload_hex,
        )
        self._spans.append(span)
        return span

    @contextmanager
    def start_span(
        self,
        service: str,
        operation: str,
        parent: Optional[TraceContext] = None,
        trace_id: Optional[str] = None,
        tags: Optional[Dict[str, Any]] = None,
    ) -> Iterator[TraceContext]:
        """Context manager that times execution and records a Dapper span."""
        ctx = (
            parent.child_context(service=service, operation=operation)
            if parent is not None
            else TraceContext.root(service=service, operation=operation, trace_id=trace_id)
        )
        start_ms = float(self._clock_ms())
        status = "OK"
        err_msg: Optional[str] = None
        try:
            yield ctx
        except Exception as exc:
            status = "ERROR"
            err_msg = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            end_ms = float(self._clock_ms())
            elapsed = max(0.0, end_ms - start_ms)
            self.record_span(
                ctx=TraceContext(
                    trace_id=ctx.trace_id,
                    span_id=ctx.span_id,
                    parent_span_id=ctx.parent_span_id,
                    latency_ms=elapsed,
                    service=ctx.service,
                    operation=ctx.operation,
                    baggage=ctx.baggage,
                ),
                start_ts_ms=start_ms,
                end_ts_ms=end_ms,
                latency_ms=elapsed,
                status=status,
                error=err_msg,
                tags=tags,
            )

    def all_spans(self) -> List[Span]:
        return list(self._spans)

    def trace_ids(self) -> List[str]:
        seen: List[str] = []
        for s in self._spans:
            if s.trace_id not in seen:
                seen.append(s.trace_id)
        return seen

    def get_trace(self, trace_id: str) -> List[Span]:
        return [s for s in self._spans if s.trace_id == trace_id]

    def _compute_critical_path_ms(self, spans: List[Span]) -> float:
        if not spans:
            return 0.0
        by_id = {s.span_id: s for s in spans}
        children: Dict[str, List[Span]] = {}
        roots: List[Span] = []
        for s in spans:
            if s.parent_span_id and s.parent_span_id in by_id:
                children.setdefault(s.parent_span_id, []).append(s)
            else:
                roots.append(s)

        def _depth_ms(node: Span, visited: set[str]) -> float:
            if node.span_id in visited:
                return node.latency_ms
            visited = visited | {node.span_id}
            child_list = children.get(node.span_id, [])
            if not child_list:
                return node.latency_ms
            max_child = max(_depth_ms(c, visited) for c in child_list)
            return max(node.latency_ms, node.latency_ms + max_child if node.latency_ms < max_child else node.latency_ms)

        return round(max(_depth_ms(r, set()) for r in roots), 3)

    def summarize_trace(
        self,
        trace_id: str,
        latency_threshold_ms: float = 500.0,
    ) -> DapperTraceReport:
        """Produces a structured diagnostic summary for a single trace_id."""
        spans = self.get_trace(trace_id)
        if not spans:
            return DapperTraceReport(
                trace_id=trace_id,
                total_latency_ms=0.0,
                critical_path_ms=0.0,
                span_count=0,
                services_touched=[],
                error_spans=[],
                slow_spans=[],
                slowest_span=None,
                wire_anomalies=[],
                passed=True,
            )

        services_touched: List[str] = []
        error_spans: List[Dict[str, Any]] = []
        slow_spans: List[Dict[str, Any]] = []
        wire_anomalies: List[Dict[str, Any]] = []

        for s in spans:
            if s.service not in services_touched:
                services_touched.append(s.service)
            if s.status != "OK" or s.error:
                error_spans.append(s.to_dict())
            if s.latency_ms >= latency_threshold_ms:
                slow_spans.append(s.to_dict())
            if s.wire_payload_hex:
                wire_anomalies.append(
                    {
                        "span_id": s.span_id,
                        "service": s.service,
                        "operation": s.operation,
                        "wire_payload_hex": s.wire_payload_hex,
                        "expected_schema": s.tags.get("expected_schema"),
                        "error": s.error,
                    }
                )

        min_start = min(s.start_ts_ms for s in spans)
        max_end = max(s.end_ts_ms for s in spans)
        total_ms = round(max(max_end - min_start, max(s.latency_ms for s in spans)), 3)
        slowest = max(spans, key=lambda s: s.latency_ms)
        critical_ms = self._compute_critical_path_ms(spans)

        return DapperTraceReport(
            trace_id=trace_id,
            total_latency_ms=total_ms,
            critical_path_ms=critical_ms,
            span_count=len(spans),
            services_touched=services_touched,
            error_spans=error_spans,
            slow_spans=slow_spans,
            slowest_span=slowest.to_dict(),
            wire_anomalies=wire_anomalies,
            passed=(len(error_spans) == 0 and len(slow_spans) == 0),
        )

    def analyze_all(self, latency_threshold_ms: float = 500.0) -> List[DapperTraceReport]:
        return [
            self.summarize_trace(tid, latency_threshold_ms=latency_threshold_ms)
            for tid in self.trace_ids()
        ]

    def to_dict(self) -> Dict[str, Any]:
        return {"spans": [s.to_dict() for s in self._spans]}

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "SpanRecorder":
        rec = cls()
        spans_raw = payload.get("spans", [])
        if not isinstance(spans_raw, list):
            raise ValueError("Dapper payload 'spans' must be a list")
        for item in spans_raw:
            if not isinstance(item, dict):
                continue
            rec._spans.append(
                Span(
                    trace_id=str(item["trace_id"]),
                    span_id=str(item["span_id"]),
                    parent_span_id=item.get("parent_span_id"),
                    service=str(item.get("service", "unknown")),
                    operation=str(item.get("operation", "unknown")),
                    start_ts_ms=float(item.get("start_ts_ms", 0.0)),
                    end_ts_ms=float(item.get("end_ts_ms", 0.0)),
                    latency_ms=float(item.get("latency_ms", 0.0)),
                    status=str(item.get("status", "OK")),
                    error=item.get("error"),
                    tags=dict(item.get("tags") or {}),
                    wire_payload_hex=item.get("wire_payload_hex"),
                )
            )
        return rec

    @classmethod
    def from_json(cls, raw: str) -> "SpanRecorder":
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("Dapper JSON payload must be a JSON object")
        return cls.from_dict(data)

    @classmethod
    def load_file(cls, path: str | Path) -> "SpanRecorder":
        return cls.from_json(Path(path).read_text(encoding="utf-8"))
