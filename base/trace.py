#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Modern Google Dapper -> W3C TraceContext & OTel-Compatible Propagator."""

from __future__ import annotations

import argparse
import asyncio
from contextvars import ContextVar, Token
from dataclasses import dataclass
import functools
import json
import os
import re
import secrets
import sys
import time
from typing import Any, Callable, Coroutine, Mapping, Optional

# W3C Trace Context Regex
# version: 2 hex (00)
# trace-id: 32 hex
# parent-id (span-id): 16 hex
# trace-flags: 2 hex
_TRACEPARENT_RE = re.compile(
    r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$"
)

_ZERO_TRACE_ID = "00000000000000000000000000000000"
_ZERO_SPAN_ID = "0000000000000000"


def generate_trace_id() -> str:
    """Generates a random non-zero 32-hex character trace ID (16 bytes)."""
    while True:
        tid = secrets.token_hex(16)
        if tid != _ZERO_TRACE_ID:
            return tid


def generate_span_id() -> str:
    """Generates a random non-zero 16-hex character span ID (8 bytes)."""
    while True:
        sid = secrets.token_hex(8)
        if sid != _ZERO_SPAN_ID:
            return sid


@dataclass(frozen=True)
class TraceContext:
    """Immutable W3C and OpenTelemetry compatible distributed trace context."""

    trace_id: str
    span_id: str
    parent_span_id: Optional[str] = None
    trace_flags: str = "01"
    tracestate: str = ""

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[0-9a-f]{32}", self.trace_id) or self.trace_id == _ZERO_TRACE_ID:
            raise ValueError(f"Invalid trace_id: {self.trace_id}")
        if not re.fullmatch(r"[0-9a-f]{16}", self.span_id) or self.span_id == _ZERO_SPAN_ID:
            raise ValueError(f"Invalid span_id: {self.span_id}")
        if self.parent_span_id is not None:
            if not re.fullmatch(r"[0-9a-f]{16}", self.parent_span_id) or self.parent_span_id == _ZERO_SPAN_ID:
                raise ValueError(f"Invalid parent_span_id: {self.parent_span_id}")
        if not re.fullmatch(r"[0-9a-f]{2}", self.trace_flags):
            raise ValueError(f"Invalid trace_flags: {self.trace_flags}")

    def to_traceparent(self) -> str:
        """Formats context as a standard W3C traceparent string: 00-<trace_id>-<span_id>-<trace_flags>."""
        return f"00-{self.trace_id}-{self.span_id}-{self.trace_flags}"

    def new_child_span(self) -> TraceContext:
        """Mints a child span linking this span as parent."""
        return TraceContext(
            trace_id=self.trace_id,
            span_id=generate_span_id(),
            parent_span_id=self.span_id,
            trace_flags=self.trace_flags,
            tracestate=self.tracestate,
        )


_CURRENT_SPAN: ContextVar[Optional[TraceContext]] = ContextVar("current_span", default=None)


def get_current_span() -> Optional[TraceContext]:
    """Retrieves the active TraceContext for the current async/thread execution context."""
    return _CURRENT_SPAN.get()


def set_current_span(ctx: Optional[TraceContext]) -> Token:
    """Sets the active TraceContext and returns a reset token."""
    return _CURRENT_SPAN.set(ctx)


def reset_current_span(token: Token) -> None:
    """Restores previous TraceContext state via token."""
    _CURRENT_SPAN.reset(token)


def parse_traceparent(header: str) -> TraceContext:
    """Parses and validates a W3C traceparent header.

    Raises:
        ValueError: If header does not strictly conform to W3C TraceContext specification.
    """
    if not isinstance(header, str):
        raise ValueError(f"traceparent must be a string, got {type(header).__name__}")

    header = header.strip()
    match = _TRACEPARENT_RE.match(header)
    if not match:
        raise ValueError(f"Malformed W3C traceparent header format: '{header}'")

    version, trace_id, span_id, trace_flags = match.groups()

    if version == "ff":
        raise ValueError("W3C traceparent version 'ff' is forbidden")
    if version != "00":
        # W3C spec forward compatibility requires '00' currently
        raise ValueError(f"Unsupported W3C traceparent version: {version}")

    if trace_id == _ZERO_TRACE_ID:
        raise ValueError("W3C traceparent trace_id cannot be all zeros")
    if span_id == _ZERO_SPAN_ID:
        raise ValueError("W3C traceparent span_id cannot be all zeros")

    return TraceContext(
        trace_id=trace_id,
        span_id=span_id,
        trace_flags=trace_flags,
    )


def validate_traceparent(header: str) -> bool:
    """Returns True if header is a valid W3C traceparent, False otherwise."""
    try:
        parse_traceparent(header)
        return True
    except (ValueError, TypeError):
        return False


def inject_headers(headers: dict[str, str], ctx: Optional[TraceContext] = None) -> dict[str, str]:
    """Injects W3C TraceContext headers into the given dictionary.

    If ctx is None, uses active current span or mints a new root TraceContext.
    """
    if ctx is None:
        ctx = get_current_span()
    if ctx is None:
        ctx = TraceContext(trace_id=generate_trace_id(), span_id=generate_span_id())

    headers["traceparent"] = ctx.to_traceparent()
    if ctx.tracestate:
        headers["tracestate"] = ctx.tracestate
    return headers


def extract_headers(headers: Mapping[str, str]) -> TraceContext:
    """Extracts W3C TraceContext from headers.

    If traceparent is absent, malformed, or all zeros, safely mints a fresh root TraceContext.
    """
    traceparent_val: Optional[str] = None
    tracestate_val: str = ""

    for key, val in headers.items():
        lk = key.lower()
        if lk == "traceparent":
            traceparent_val = val
        elif lk == "tracestate":
            tracestate_val = val

    if traceparent_val:
        try:
            parsed = parse_traceparent(traceparent_val)
            if tracestate_val:
                return TraceContext(
                    trace_id=parsed.trace_id,
                    span_id=parsed.span_id,
                    parent_span_id=parsed.parent_span_id,
                    trace_flags=parsed.trace_flags,
                    tracestate=tracestate_val,
                )
            return parsed
        except ValueError:
            pass

    # Fallback: mint fresh root trace
    return TraceContext(
        trace_id=generate_trace_id(),
        span_id=generate_span_id(),
        tracestate=tracestate_val,
    )


def _emit_span(span_record: dict[str, Any]) -> None:
    """Emits structured JSON span to stderr."""
    sys.stderr.write(json.dumps(span_record) + "\n")
    sys.stderr.flush()


def traced(span_name: Optional[str] = None) -> Callable[..., Any]:
    """Decorator supporting both sync and async def functions with automatic parent linking.

    Emits structured JSON spans to stderr on completion.
    """

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        name = span_name or func.__qualname__

        if asyncio.iscoroutinefunction(func):

            @functools.wraps(func)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                parent = get_current_span()
                span_ctx = parent.new_child_span() if parent else TraceContext(
                    trace_id=generate_trace_id(), span_id=generate_span_id()
                )
                token = set_current_span(span_ctx)
                start_ns = time.time_ns()
                status = "OK"
                error_msg: Optional[str] = None
                try:
                    return await func(*args, **kwargs)
                except Exception as exc:
                    status = "ERROR"
                    error_msg = str(exc)
                    raise
                finally:
                    end_ns = time.time_ns()
                    duration_ms = (end_ns - start_ns) / 1_000_000.0
                    record = {
                        "name": name,
                        "trace_id": span_ctx.trace_id,
                        "span_id": span_ctx.span_id,
                        "parent_span_id": span_ctx.parent_span_id,
                        "status": status,
                        "start_time_ns": start_ns,
                        "end_time_ns": end_ns,
                        "duration_ms": duration_ms,
                    }
                    if error_msg:
                        record["error"] = error_msg
                    _emit_span(record)
                    reset_current_span(token)

            return async_wrapper

        else:

            @functools.wraps(func)
            def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
                parent = get_current_span()
                span_ctx = parent.new_child_span() if parent else TraceContext(
                    trace_id=generate_trace_id(), span_id=generate_span_id()
                )
                token = set_current_span(span_ctx)
                start_ns = time.time_ns()
                status = "OK"
                error_msg: Optional[str] = None
                try:
                    return func(*args, **kwargs)
                except Exception as exc:
                    status = "ERROR"
                    error_msg = str(exc)
                    raise
                finally:
                    end_ns = time.time_ns()
                    duration_ms = (end_ns - start_ns) / 1_000_000.0
                    record = {
                        "name": name,
                        "trace_id": span_ctx.trace_id,
                        "span_id": span_ctx.span_id,
                        "parent_span_id": span_ctx.parent_span_id,
                        "status": status,
                        "start_time_ns": start_ns,
                        "end_time_ns": end_ns,
                        "duration_ms": duration_ms,
                    }
                    if error_msg:
                        record["error"] = error_msg
                    _emit_span(record)
                    reset_current_span(token)

            return sync_wrapper

    return decorator


def main(argv: Optional[list[str]] = None) -> int:
    """CLI contract runner:

    Exit 0: Valid W3C traceparent
    Exit 1: Invalid format / version / all-zero IDs
    Exit 2: Missing argument or syntax error
    """
    parser = argparse.ArgumentParser(
        description="Validate and inspect W3C TraceContext headers."
    )
    parser.add_argument(
        "--validate-header",
        metavar="TRACEPARENT",
        help="W3C traceparent string to validate",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output parsed trace attributes as JSON",
    )

    if argv is None:
        argv = sys.argv[1:]

    if not argv:
        parser.print_usage(sys.stderr)
        return 2

    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2

    if not args.validate_header:
        sys.stderr.write("Error: --validate-header is required\n")
        return 2

    header = args.validate_header
    try:
        ctx = parse_traceparent(header)
        if args.json:
            print(
                json.dumps(
                    {
                        "valid": True,
                        "version": "00",
                        "trace_id": ctx.trace_id,
                        "span_id": ctx.span_id,
                        "trace_flags": ctx.trace_flags,
                    }
                )
            )
        else:
            print(f"[TRACE] VALID W3C Traceparent: trace_id={ctx.trace_id} span_id={ctx.span_id}")
        return 0
    except ValueError as exc:
        if args.json:
            print(json.dumps({"valid": False, "error": str(exc)}))
        else:
            sys.stderr.write(f"[TRACE] INVALID W3C Traceparent: {exc}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
