#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""TAP Parallel Hermetic Test Runner for Google Canonical Piper Engine."""

from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Optional

from pydantic import BaseModel, Field

from base.cl import find_repo_root


class TapReceipt(BaseModel):
    passed: bool
    exit_code: int
    tests_run: int
    duration_ms: float
    buildifier_passed: bool
    pytest_passed: bool
    details: str = ""
    timestamp: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


def find_buildifier() -> Optional[str]:
    """Finds buildifier binary in standard paths or system PATH."""
    standard_paths = [
        "/opt/homebrew/bin/buildifier",
        "/usr/local/bin/buildifier",
    ]
    for p in standard_paths:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return shutil.which("buildifier")


def _parse_porcelain_path(raw_line: str) -> str:
    """Extracts normalized repo-relative path from a `git status --porcelain` line."""
    if len(raw_line) <= 3:
        return ""
    entry = raw_line[3:].strip()
    if " -> " in entry:
        entry = entry.split(" -> ")[-1].strip()
    return entry.strip('"').lstrip("./").replace("\\", "/")


def discover_affected_tests(repo_root: Optional[str | Path] = None) -> list[str]:
    """Discovers affected *_test.py targets from git diff HEAD and working tree status."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    changed_paths: set[str] = set()

    diff_res = subprocess.run(
        ["git", "diff", "--name-only", "HEAD"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if diff_res.returncode == 0:
        for line in diff_res.stdout.splitlines():
            rel = line.strip().strip('"').lstrip("./").replace("\\", "/")
            if rel and not rel.startswith(".citc/"):
                changed_paths.add(rel)

    status_res = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if status_res.returncode == 0:
        for raw_line in status_res.stdout.splitlines():
            rel = _parse_porcelain_path(raw_line)
            if not rel or rel.startswith(".citc/"):
                continue
            candidate_dir = root / rel
            if candidate_dir.is_dir():
                for py_file in sorted(candidate_dir.rglob("*.py")):
                    changed_paths.add(py_file.relative_to(root).as_posix())
            else:
                changed_paths.add(rel)

    affected_tests: set[str] = set()
    for rel in sorted(changed_paths):
        if rel.endswith("_test.py"):
            if (root / rel).is_file():
                affected_tests.add(rel)
            continue
        if not rel.endswith(".py"):
            continue
        rel_path = Path(rel)
        direct_test = rel_path.with_name(f"{rel_path.stem}_test.py")
        if (root / direct_test).is_file():
            affected_tests.add(direct_test.as_posix())
        elif rel_path.parent != Path("."):
            pkg_dir = root / rel_path.parent
            if pkg_dir.is_dir():
                for candidate in sorted(pkg_dir.glob("*_test.py")):
                    if candidate.is_file():
                        affected_tests.add(candidate.relative_to(root).as_posix())

    return sorted(affected_tests)


def _record_sponge_safe(
    test_name: str,
    passed: bool,
    duration_ms: float,
    exit_code: int,
    details: str,
    root: Path,
) -> None:
    """Best-effort Sponge test recording without failing the TAP runner."""
    try:
        from base.sponge import record_test_result
        record_test_result(
            test_name=test_name,
            status="PASSED" if passed else "FAILED",
            duration_ms=round(duration_ms, 2),
            exit_code=exit_code,
            cl_id=os.environ.get("PIPER_CL_ID", "TRUNK"),
            error_message="" if passed else details,
            repo_root=root,
        )
    except Exception as exc:
        print(f"[tap_runner] Sponge recording skipped: {exc}", file=sys.stderr)


def run_tap(
    repo_root: Optional[str | Path] = None,
    num_cores: Optional[int] = None,
    touched_files: Optional[list[str]] = None,
    fast: bool = False,
) -> TapReceipt:
    """Executes parallel hermetic tests across CPU cores with --disable-socket and runs buildifier."""
    start_time = time.perf_counter()
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    cores = num_cores or os.cpu_count() or 4

    details_parts = []
    buildifier_passed = True
    pytest_passed = True
    tests_run = 0

    if fast:
        affected_tests = discover_affected_tests(root)
        if not affected_tests:
            duration_ms = (time.perf_counter() - start_time) * 1000.0
            details = "TAP Fast Tier: 0 affected test targets found."
            _record_sponge_safe("TAP_FAST_AFFECTED_BATTERY (0 tests)", True, duration_ms, 0, details, root)
            return TapReceipt(
                passed=True,
                exit_code=0,
                tests_run=0,
                duration_ms=round(duration_ms, 2),
                buildifier_passed=True,
                pytest_passed=True,
                details=details,
            )

        cmd_pytest = [
            sys.executable,
            "-m",
            "pytest",
            f"--rootdir={root}",
            *affected_tests,
            "--disable-socket",
        ]
        res_p = subprocess.run(
            cmd_pytest,
            cwd=root,
            env={**os.environ, "PYTHONPATH": str(root)},
            capture_output=True,
            text=True,
            check=False,
        )
        output_p = (res_p.stdout or "") + (res_p.stderr or "")
        match = re.search(r"(\d+)\s+passed", output_p)
        tests_run = int(match.group(1)) if match else output_p.count(".")
        if res_p.returncode != 0:
            pytest_passed = False
            details_parts.append(f"TAP FAST PYTEST FAILED (Exit {res_p.returncode}):\n{output_p}")
        else:
            details_parts.append(
                f"TAP Fast Tier passed: {tests_run} tests across {len(affected_tests)} affected target(s)."
            )
        duration_ms = (time.perf_counter() - start_time) * 1000.0
        passed = pytest_passed
        exit_code = 0 if passed else 1
        details = "\n".join(details_parts)
        _record_sponge_safe(f"TAP_FAST_AFFECTED_BATTERY ({tests_run} tests)", passed, duration_ms, exit_code, details, root)
        return TapReceipt(
            passed=passed,
            exit_code=exit_code,
            tests_run=tests_run,
            duration_ms=round(duration_ms, 2),
            buildifier_passed=True,
            pytest_passed=pytest_passed,
            details=details,
        )

    # 1. Buildifier Check
    buildifier_bin = find_buildifier()
    if buildifier_bin:
        cmd_buildifier = [buildifier_bin, "-mode=check", "-r", str(root)]
        res_b = subprocess.run(cmd_buildifier, cwd=root, capture_output=True, text=True, check=False)
        if res_b.returncode != 0:
            buildifier_passed = False
            details_parts.append(f"BUILDIFIER FAILED:\n{res_b.stderr or res_b.stdout}")
        else:
            details_parts.append("Buildifier Starlark check passed.")
    else:
        details_parts.append("Buildifier binary not found, skipping Starlark check.")

    # 2. Pytest Hermetic Check with xdist parallel execution
    # Scoped execution: if touched_files only touch a specific service, run scoped tests
    canonical_packages = []
    if touched_files:
        is_service_only = True
        touched_services = set()
        for tf in touched_files:
            tf_clean = tf.strip().lstrip("/")
            if tf_clean.startswith("services/"):
                parts = tf_clean.split("/")
                if len(parts) > 1:
                    touched_services.add(parts[1])
            else:
                is_service_only = False
                break
        if is_service_only and touched_services:
            for svc in sorted(touched_services):
                svc_dir = root / "services" / svc
                if svc_dir.is_dir():
                    canonical_packages.append(str(svc_dir))
    
    if not canonical_packages:
        canonical_packages = [
            str(root / pkg)
            for pkg in ["base", "net", "util", "production", "services", "tools"]
            if (root / pkg).is_dir()
        ]
    cmd_pytest = [
        sys.executable,
        "-m",
        "pytest",
        f"--rootdir={root}",
        *canonical_packages,
        "-n",
        str(cores),
        "--disable-socket",
    ]

    res_p = subprocess.run(
        cmd_pytest,
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root)},
        capture_output=True,
        text=True,
        check=False,
    )
    output_p = (res_p.stdout or "") + (res_p.stderr or "")

    # Parse tests passed count
    match = re.search(r"(\d+)\s+passed", output_p)
    if match:
        tests_run = int(match.group(1))
    else:
        # Fallback to dot count if short output
        tests_run = output_p.count(".")

    if res_p.returncode != 0:
        pytest_passed = False
        details_parts.append(f"PYTEST FAILED (Exit {res_p.returncode}):\n{output_p}")
    else:
        details_parts.append(f"Pytest passed: {tests_run} tests verified hermetically.")

    duration_ms = (time.perf_counter() - start_time) * 1000.0
    passed = buildifier_passed and pytest_passed
    exit_code = 0 if passed else 1

    # Wire into Sponge & ResultStore Test Flight Recorder
    try:
        from base.sponge import record_test_result
        record_test_result(
            test_name=f"TAP_PARALLEL_HERMETIC_BATTERY ({tests_run} tests)",
            status="PASSED" if passed else "FAILED",
            duration_ms=round(duration_ms, 2),
            exit_code=exit_code,
            cl_id=os.environ.get("PIPER_CL_ID", "TRUNK"),
            error_message="" if passed else "\n".join(details_parts),
        )
    except Exception:
        pass

    return TapReceipt(
        passed=passed,
        exit_code=exit_code,
        tests_run=tests_run,
        duration_ms=round(duration_ms, 2),
        buildifier_passed=buildifier_passed,
        pytest_passed=pytest_passed,
        details="\n".join(details_parts),
    )


if __name__ == "__main__":
    receipt = run_tap()
    print(receipt.model_dump_json(indent=2))
    sys.exit(receipt.exit_code)
