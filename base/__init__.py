"""base package: Foundational Google-grade primitives."""


def __getattr__(name: str):
    if name in (
        "TraceContext",
        "extract_headers",
        "get_current_span",
        "inject_headers",
        "parse_traceparent",
        "set_current_span",
        "traced",
        "validate_traceparent",
    ):
        import base.trace as _trace

        return getattr(_trace, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "TraceContext",
    "extract_headers",
    "get_current_span",
    "inject_headers",
    "parse_traceparent",
    "set_current_span",
    "traced",
    "validate_traceparent",
]

