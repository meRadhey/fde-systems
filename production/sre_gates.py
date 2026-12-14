#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Canonical SRE Gate Runners for Google Canonical Piper Engine."""

import ast
import os
from pathlib import Path
import subprocess
import sys
from typing import List, Optional, Tuple

from base.sponge import get_flaky_tests
from util.dapper import DapperTraceReport, SpanRecorder, TraceContext
from util.kythe import blast_radius

DEFAULT_PYTEST_VERIFY_BIN = Path(
    "$HOME/.gemini/antigravity/bin/gemini-cli-pytest-verify"
)
_EXCLUDED_DIR_PARTS = frozenset({".citc", ".git", ".venv", "__pycache__"})


def _resolve_workspace_root(repo_root: Optional[str | Path]) -> Path:
    """Returns explicit repo_root or infers the active workspace root from __file__."""
    if repo_root is not None:
        return Path(repo_root).resolve()
    return Path(__file__).resolve().parent.parent


def _resolve_target_path(root: Path, target: str) -> Path:
    """Resolves a relative or absolute target path against root."""
    candidate = Path(target)
    if candidate.is_absolute():
        return candidate.resolve()
    return (root / candidate).resolve()


def _iter_test_files(target_path: Path) -> List[Path]:
    """Collects *_test.py files under target_path, skipping excluded subdirs."""
    if target_path.is_file():
        return [target_path] if target_path.name.endswith("_test.py") else []

    test_files: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(target_path):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in _EXCLUDED_DIR_PARTS and not d.startswith("bazel-")
        )
        for fname in sorted(filenames):
            if fname.endswith("_test.py"):
                test_files.append(Path(dirpath) / fname)
    return test_files


def find_tautological_asserts(target_path: Path) -> List[Tuple[Path, int]]:
    """Detects tautological `assert True` statements in *_test.py files via AST."""
    violations: List[Tuple[Path, int]] = []
    for test_file in _iter_test_files(target_path):
        source = test_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(test_file))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Assert)
                and isinstance(node.test, ast.Constant)
                and node.test.value is True
            ):
                violations.append((test_file, node.lineno))
    return violations


def is_zero_tests_pytest(returncode: int, output: str) -> bool:
    """Return True if pytest exited 5 or reported 0 tests collected/ran."""
    if returncode == 5:
        return True
    lowered = (output or "").lower()
    return (
        "collected 0 items" in lowered
        or "0 tests collected" in lowered
        or "no tests ran" in lowered
    )


def run_pytest_verify(
    target: str = "diff",
    bin_path: Optional[str | Path] = None,
    repo_root: Optional[str | Path] = None,
) -> int:
    """Invokes gemini-cli-pytest-verify on target and returns its exact exit code."""
    root = _resolve_workspace_root(repo_root)
    binary = Path(bin_path) if bin_path is not None else DEFAULT_PYTEST_VERIFY_BIN
    if not binary.is_file() or not os.access(binary, os.X_OK):
        print(
            f"❌ [PYTEST-VERIFY] Missing or non-executable binary: {binary}",
            file=sys.stderr,
        )
        return 1

    res = subprocess.run([str(binary), target], cwd=str(root), check=False)
    return res.returncode


def run_cold_verify(
    target: str = "services",
    repo_root: Optional[str | Path] = None,
) -> int:
    """Runs Cold-Verify gate: rejects tautological `assert True` and runs hermetic pytest."""
    root = _resolve_workspace_root(repo_root)
    target_path = _resolve_target_path(root, target)
    if not target_path.exists():
        print(f"❌ [COLD-VERIFY] Target not found: {target_path}", file=sys.stderr)
        return 1

    try:
        violations = find_tautological_asserts(target_path)
    except SyntaxError as exc:
        print(
            f"❌ [COLD-VERIFY] Syntax error in {exc.filename}:{exc.lineno}: {exc.msg}",
            file=sys.stderr,
        )
        return 1

    if violations:
        for file_path, line_no in violations:
            print(
                f"❌ [COLD-VERIFY] Tautological 'assert True' detected at {file_path}:{line_no}",
                file=sys.stderr,
            )
        return 1

    cmd = [sys.executable, "-m", "pytest", "-q", "--disable-socket", str(target_path)]
    res = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, check=False)
    if res.stdout:
        print(res.stdout, end="" if res.stdout.endswith("\n") else "\n")
    if res.stderr:
        print(
            res.stderr,
            end="" if res.stderr.endswith("\n") else "\n",
            file=sys.stderr,
        )
    combined_out = f"{res.stdout or ''}\n{res.stderr or ''}"
    if is_zero_tests_pytest(res.returncode, combined_out):
        return 1
    return 0 if res.returncode == 0 else 1


def summarize_dapper_traces(
    trace_source: SpanRecorder | str | Path,
    latency_threshold_ms: float = 500.0,
) -> List[DapperTraceReport]:
    """Consumes Dapper SpanRecorder or trace JSON file and returns trace reports."""
    if isinstance(trace_source, SpanRecorder):
        recorder = trace_source
    else:
        recorder = SpanRecorder.load_file(trace_source)
    return recorder.analyze_all(latency_threshold_ms=latency_threshold_ms)


def run_autopsy(
    target: str = "bin/piper",
    repo_root: Optional[str | Path] = None,
    sponge_repo_root: Optional[str | Path] = None,
    trace_file: Optional[str | Path] = None,
    latency_threshold_ms: float = 500.0,
) -> int:
    """Runs Kythe blast-radius, Sponge flaky check, Dapper trace check, and gate audit."""
    root = _resolve_workspace_root(repo_root)
    target_path = _resolve_target_path(root, target)
    if not target_path.exists():
        print(f"❌ [AUTOPSY] Target not found: {target_path}", file=sys.stderr)
        return 1

    required_gates = [
        root / ".agents" / "scripts" / "session_close_harness.py",
        root / "PRESUBMIT.py",
    ]
    missing = [str(p) for p in required_gates if not p.is_file()]
    if missing:
        for item in missing:
            print(f"❌ [AUTOPSY] Required gate missing: {item}", file=sys.stderr)
        return 1

    try:
        radius = blast_radius(target, repo_root=root)
        flaky = get_flaky_tests(repo_root=sponge_repo_root or root)
    except Exception as exc:
        print(f"❌ [AUTOPSY] Audit execution error: {exc}", file=sys.stderr)
        return 1

    print("=" * 80)
    print(f"        🏛️  PIPER AUTOPSY GATE · {radius['target_file']}")
    print("=" * 80)
    print(f"Kythe Defined Symbols: {radius['defined_symbols_count']}")
    print(f"Kythe External Calls:  {radius['total_external_calls']}")
    print(f"Kythe Impacted Files:  {radius['impacted_files_count']}")
    print(f"Sponge Flaky Tests:    {len(flaky)}")
    for item in flaky:
        print(
            f"  ⚠️  {item['test_name']} (fails={item['failures']}/{item['total_runs']})"
        )
    print("Gate Scripts Verified: .agents/scripts/session_close_harness.py, PRESUBMIT.py")
    if trace_file is not None:
        trace_reports = summarize_dapper_traces(
            trace_file, latency_threshold_ms=latency_threshold_ms
        )
        print(f"Dapper Traces Audited: {len(trace_reports)}")
        if any(not rep.passed for rep in trace_reports):
            for rep in trace_reports:
                if not rep.passed:
                    print(
                        f"  ❌ Dapper Trace {rep.trace_id}: errors={len(rep.error_spans)} "
                        f"slow={len(rep.slow_spans)} critical_ms={rep.critical_path_ms}",
                        file=sys.stderr,
                    )
            print("=" * 80)
            return 1
    print("=" * 80)
    return 0
