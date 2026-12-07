#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit and negative tests for util.dapper distributed tracing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from util.dapper import DapperTraceReport, SpanRecorder, TraceContext


def test_trace_context_propagation_and_headers():
    root = TraceContext.root(
        service="vqlake",
        operation="create_invoice",
        trace_id="trace-abc-123",
        span_id="span-root-001",
        latency_ms=42.5,
        baggage={"tenant": "acme"},
    )
    child = root.child_context(
        service="botmart",
        operation="sync_lead",
        latency_ms=118.25,
        span_id="span-child-002",
    )

    assert child.trace_id == root.trace_id
    assert child.parent_span_id == root.span_id
    assert child.span_id == "span-child-002"
    assert child.baggage["tenant"] == "acme"

    headers = child.to_headers()
    restored = TraceContext.from_headers(headers)
    assert restored.trace_id == child.trace_id
    assert restored.span_id == child.span_id
    assert restored.parent_span_id == root.span_id
    assert restored.latency_ms == pytest.approx(118.25, abs=1e-3)
    assert restored.service == "botmart"
    assert restored.baggage == {"tenant": "acme"}


def test_from_headers_rejects_missing_trace_ids():
    with pytest.raises(ValueError, match="x-dapper-trace-id"):
        TraceContext.from_headers({"x-dapper-service": "vqlake"})


def test_span_recorder_cross_service_summary_and_wire_anomaly(tmp_path: Path):
    ticks = iter([1000.0, 1020.0, 1020.0, 1720.0])
    recorder = SpanRecorder(clock_ms=lambda: next(ticks))

    root = TraceContext.root(service="vqlake", operation="ingest", trace_id="tr-999")
    recorder.record_span(root, start_ts_ms=1000.0, end_ts_ms=1750.0, latency_ms=750.0)

    child_ok = root.child_context(service="botmart", operation="lookup", latency_ms=20.0)
    recorder.record_span(child_ok, start_ts_ms=1005.0, end_ts_ms=1025.0, latency_ms=20.0)

    child_err = root.child_context(service="idfc_dispute", operation="decode_wire", latency_ms=650.0)
    recorder.record_span(
        child_err,
        start_ts_ms=1030.0,
        end_ts_ms=1680.0,
        latency_ms=650.0,
        status="ERROR",
        error="WireTypeMismatch: field 2 expected string",
        tags={"expected_schema": {"2": "string"}, "max_retries": 10},
        wire_payload_hex="109601",
    )

    report: DapperTraceReport = recorder.summarize_trace("tr-999", latency_threshold_ms=500.0)
    assert report.passed is False
    assert report.span_count == 3
    assert report.services_touched == ["vqlake", "botmart", "idfc_dispute"]
    assert len(report.error_spans) == 1
    assert len(report.slow_spans) == 2
    assert report.slowest_span is not None
    assert report.slowest_span["service"] == "vqlake"
    assert len(report.wire_anomalies) == 1
    assert report.wire_anomalies[0]["wire_payload_hex"] == "109601"

    trace_path = tmp_path / "trace.json"
    trace_path.write_text(recorder.to_json(), encoding="utf-8")
    loaded = SpanRecorder.load_file(trace_path)
    assert len(loaded.get_trace("tr-999")) == 3
    assert json.loads(loaded.to_json())["spans"][2]["status"] == "ERROR"


def test_start_span_context_manager_records_exception_and_latency():
    clock = [100.0]

    def fake_clock() -> float:
        val = clock[0]
        clock[0] += 35.0
        return val

    rec = SpanRecorder(clock_ms=fake_clock)
    with pytest.raises(RuntimeError, match="boom"):
        with rec.start_span("vqlake", "reconcile", trace_id="tr-err") as ctx:
            assert ctx.trace_id == "tr-err"
            raise RuntimeError("boom")

    spans = rec.get_trace("tr-err")
    assert len(spans) == 1
    assert spans[0].status == "ERROR"
    assert "RuntimeError: boom" in (spans[0].error or "")
    assert spans[0].latency_ms == pytest.approx(35.0, abs=1e-3)


def test_record_span_rejects_negative_latency():
    rec = SpanRecorder()
    ctx = TraceContext.root(service="vqlake", operation="op")
    with pytest.raises(ValueError, match="non-negative"):
        rec.record_span(ctx, latency_ms=-1.0)
