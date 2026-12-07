#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for base/trace.py: Google Dapper W3C TraceContext Propagator."""

from __future__ import annotations

import asyncio
import io
import json
import sys
import unittest
from unittest.mock import patch

from base.trace import (
    TraceContext,
    extract_headers,
    generate_span_id,
    generate_trace_id,
    get_current_span,
    inject_headers,
    main,
    parse_traceparent,
    set_current_span,
    traced,
    validate_traceparent,
)


class TestTraceContextCore(unittest.TestCase):
    def test_generate_ids(self) -> None:
        tid = generate_trace_id()
        sid = generate_span_id()
        self.assertEqual(len(tid), 32)
        self.assertEqual(len(sid), 16)
        self.assertNotEqual(tid, "0" * 32)
        self.assertNotEqual(sid, "0" * 16)

    def test_valid_traceparent_parse_and_format(self) -> None:
        header = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
        ctx = parse_traceparent(header)
        self.assertEqual(ctx.trace_id, "4bf92f3577b34da6a3ce929d0e0e4736")
        self.assertEqual(ctx.span_id, "00f067aa0ba902b7")
        self.assertEqual(ctx.trace_flags, "01")
        self.assertEqual(ctx.to_traceparent(), header)
        self.assertTrue(validate_traceparent(header))

    def test_reject_all_zero_trace_id(self) -> None:
        header = "00-00000000000000000000000000000000-00f067aa0ba902b7-01"
        self.assertFalse(validate_traceparent(header))
        with self.assertRaises(ValueError) as cm:
            parse_traceparent(header)
        self.assertIn("cannot be all zeros", str(cm.exception))

    def test_reject_all_zero_span_id(self) -> None:
        header = "00-4bf92f3577b34da6a3ce929d0e0e4736-0000000000000000-01"
        self.assertFalse(validate_traceparent(header))
        with self.assertRaises(ValueError) as cm:
            parse_traceparent(header)
        self.assertIn("cannot be all zeros", str(cm.exception))

    def test_reject_version_ff(self) -> None:
        header = "ff-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
        self.assertFalse(validate_traceparent(header))
        with self.assertRaises(ValueError) as cm:
            parse_traceparent(header)
        self.assertIn("forbidden", str(cm.exception))

    def test_reject_malformed_formats(self) -> None:
        bad_headers = [
            "",
            "invalid",
            "00-short-00f067aa0ba902b7-01",
            "00-4bf92f3577b34da6a3ce929d0e0e4736-short-01",
            "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7",
            "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-001",
        ]
        for bh in bad_headers:
            self.assertFalse(validate_traceparent(bh), f"Failed for {bh}")

    def test_child_span_creation(self) -> None:
        parent = TraceContext(
            trace_id="4bf92f3577b34da6a3ce929d0e0e4736",
            span_id="00f067aa0ba902b7",
            tracestate="congo=t61rcWkgMzE",
        )
        child = parent.new_child_span()
        self.assertEqual(child.trace_id, parent.trace_id)
        self.assertEqual(child.parent_span_id, parent.span_id)
        self.assertNotEqual(child.span_id, parent.span_id)
        self.assertEqual(child.tracestate, parent.tracestate)


class TestHeaderInjectionExtraction(unittest.TestCase):
    def test_inject_and_extract_roundtrip(self) -> None:
        ctx = TraceContext(
            trace_id=generate_trace_id(),
            span_id=generate_span_id(),
            tracestate="rojo=1",
        )
        headers: dict[str, str] = {}
        inject_headers(headers, ctx)

        self.assertIn("traceparent", headers)
        self.assertEqual(headers["tracestate"], "rojo=1")

        extracted = extract_headers(headers)
        self.assertEqual(extracted.trace_id, ctx.trace_id)
        self.assertEqual(extracted.span_id, ctx.span_id)
        self.assertEqual(extracted.tracestate, "rojo=1")

    def test_extract_fallback_on_corrupt_or_zero_header(self) -> None:
        headers = {"traceparent": "00-00000000000000000000000000000000-0000000000000000-01"}
        extracted = extract_headers(headers)
        self.assertNotEqual(extracted.trace_id, "0" * 32)
        self.assertNotEqual(extracted.span_id, "0" * 16)

    def test_extract_case_insensitivity(self) -> None:
        header = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
        headers = {"TraceParent": header, "TraceState": "vendor=x"}
        extracted = extract_headers(headers)
        self.assertEqual(extracted.trace_id, "4bf92f3577b34da6a3ce929d0e0e4736")
        self.assertEqual(extracted.tracestate, "vendor=x")


class TestTracedDecorator(unittest.TestCase):
    def test_sync_function_traced(self) -> None:
        stderr_capture = io.StringIO()

        @traced("compute_task")
        def sync_task(x: int) -> int:
            self.assertIsNotNone(get_current_span())
            return x * 2

        with patch("sys.stderr", stderr_capture):
            res = sync_task(21)

        self.assertEqual(res, 42)
        output = stderr_capture.getvalue().strip()
        span_data = json.loads(output)
        self.assertEqual(span_data["name"], "compute_task")
        self.assertEqual(span_data["status"], "OK")
        self.assertIn("duration_ms", span_data)
        self.assertIsNone(span_data["parent_span_id"])

    def test_sync_function_error_traced(self) -> None:
        stderr_capture = io.StringIO()

        @traced("failing_task")
        def fail_task() -> None:
            raise RuntimeError("Database connection timeout")

        with patch("sys.stderr", stderr_capture):
            with self.assertRaises(RuntimeError):
                fail_task()

        output = stderr_capture.getvalue().strip()
        span_data = json.loads(output)
        self.assertEqual(span_data["name"], "failing_task")
        self.assertEqual(span_data["status"], "ERROR")
        self.assertIn("Database connection timeout", span_data["error"])

    def test_async_function_traced(self) -> None:
        stderr_capture = io.StringIO()

        @traced("async_fetch")
        async def async_fetch(val: str) -> str:
            return f"result:{val}"

        with patch("sys.stderr", stderr_capture):
            coro = async_fetch("ping")
            try:
                coro.send(None)
            except StopIteration as exc:
                res = exc.value

        self.assertEqual(res, "result:ping")
        output = stderr_capture.getvalue().strip()
        span_data = json.loads(output)
        self.assertEqual(span_data["name"], "async_fetch")
        self.assertEqual(span_data["status"], "OK")

    def test_async_function_error_traced(self) -> None:
        stderr_capture = io.StringIO()

        @traced("async_fail")
        async def async_fail() -> None:
            raise RuntimeError("Async boom")

        with patch("sys.stderr", stderr_capture):
            coro = async_fail()
            with self.assertRaises(RuntimeError):
                coro.send(None)

        output = stderr_capture.getvalue().strip()
        span_data = json.loads(output)
        self.assertEqual(span_data["name"], "async_fail")
        self.assertEqual(span_data["status"], "ERROR")
        self.assertIn("Async boom", span_data["error"])

    def test_nested_spans(self) -> None:
        stderr_capture = io.StringIO()

        @traced("child_task")
        def child_task() -> str:
            return "child_ok"

        @traced("parent_task")
        def parent_task() -> str:
            return child_task()

        with patch("sys.stderr", stderr_capture):
            res = parent_task()

        self.assertEqual(res, "child_ok")
        lines = [json.loads(line) for line in stderr_capture.getvalue().strip().split("\n")]
        self.assertEqual(len(lines), 2)
        child_span, parent_span = lines[0], lines[1]
        self.assertEqual(child_span["name"], "child_task")
        self.assertEqual(parent_span["name"], "parent_task")
        self.assertEqual(child_span["trace_id"], parent_span["trace_id"])
        self.assertEqual(child_span["parent_span_id"], parent_span["span_id"])


class TestCLIContract(unittest.TestCase):
    def test_cli_valid_header_exit_0(self) -> None:
        header = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
        code = main(["--validate-header", header])
        self.assertEqual(code, 0)

    def test_cli_valid_header_json_exit_0(self) -> None:
        stdout_capture = io.StringIO()
        header = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
        with patch("sys.stdout", stdout_capture):
            code = main(["--validate-header", header, "--json"])
        self.assertEqual(code, 0)
        data = json.loads(stdout_capture.getvalue())
        self.assertTrue(data["valid"])
        self.assertEqual(data["trace_id"], "4bf92f3577b34da6a3ce929d0e0e4736")

    def test_cli_invalid_header_exit_1(self) -> None:
        code = main(["--validate-header", "invalid-format"])
        self.assertEqual(code, 1)

    def test_cli_all_zero_header_exit_1(self) -> None:
        header = "00-00000000000000000000000000000000-0000000000000000-01"
        code = main(["--validate-header", header])
        self.assertEqual(code, 1)

    def test_cli_missing_args_exit_2(self) -> None:
        code = main([])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
