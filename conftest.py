#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Root pytest configuration and autonomous Sponge & ResultStore telemetry hook."""

import os
from pathlib import Path
import signal
import sys
import pytest

# Ensure repo root is available in sys.path
REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


@pytest.fixture(scope="session", autouse=True)
def _isolate_xdist_citc_state(tmp_path_factory):
    """Isolate .citc/ state paths per PYTEST_XDIST_WORKER to prevent lock contention."""
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if worker:
        worker_citc = tmp_path_factory.mktemp(f"citc_{worker}")
        os.environ["CITC_STATE_DIR"] = str(worker_citc)
        os.environ["PIPER_STATE_DIR"] = str(worker_citc)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    """Enforce hard 10s SIGALRM timeout per test unless exempted with @pytest.mark.slow in outage_e2e_test.py."""
    is_slow_marked = item.get_closest_marker("slow") is not None
    is_e2e_file = "production/outage_e2e_test.py" in item.nodeid
    if is_slow_marked and is_e2e_file:
        yield
        return

    def _timeout_handler(signum, frame):
        raise TimeoutError(f"LATENCY_LAW_TIMEOUT: {item.nodeid} exceeded 10s hard limit")

    old_handler = signal.signal(signal.SIGALRM, _timeout_handler)
    signal.alarm(10)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old_handler)


@pytest.hookimpl(tryfirst=True, hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """Autonomous Sponge & ResultStore In-Flight Ingestion Hook (Google SRE Standard).

    Silently streams every individual unit and integration test execution directly
    into the persistent DuckDB ledger (.agents/telemetry/sponge.duckdb) without requiring
    any human intervention or custom wrapper scripts.
    """
    outcome = yield
    rep = outcome.get_result()

    # Capture when test execution finishes, or when setup fails
    if rep.when == "call" or (rep.when == "setup" and rep.failed):
        # Per-Test Latency Law: fail any unexempted unit test exceeding 10.0s
        if rep.when == "call" and rep.passed and rep.duration > 10.0:
            is_slow_marked = item.get_closest_marker("slow") is not None
            is_e2e_file = "production/outage_e2e_test.py" in item.nodeid
            if not (is_slow_marked and is_e2e_file):
                rep.outcome = "failed"
                rep.longrepr = (
                    f"LATENCY_LAW_VIOLATION: {item.nodeid} took {rep.duration:.2f}s (>10.0s limit). "
                    "Stub heavy subprocess/sleep calls or mark documented E2E tests with @pytest.mark.slow."
                )
        try:
            from base.sponge import record_test_result

            duration_ms = round(rep.duration * 1000.0, 2)
            status = "PASSED" if rep.passed else ("FAILED" if rep.failed else "SKIPPED")
            node_id = item.nodeid
            err_msg = str(rep.longrepr) if rep.failed else ""

            record_test_result(
                test_name=node_id,
                status=status,
                duration_ms=duration_ms,
                exit_code=0 if rep.passed else 1,
                git_commit_sha=os.environ.get("GIT_COMMIT_SHA", "LOCAL_DEV"),
                cl_id=os.environ.get("PIPER_CL_ID", "CANONICAL"),
                error_message=err_msg,
                repo_root=REPO_ROOT,
            )
        except Exception:
            # Sponge telemetry must never break primary test assertions
            pass
