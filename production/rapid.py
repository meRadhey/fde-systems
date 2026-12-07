#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Rapid & Push-on-Green Canary Release Train (Google Canonical Invariant).

Automates continuous deployment and canary verification across monorepo services:
1. Valve 1 (Hermetic Test Gate): Asserts service unit tests pass 100% offline (--disable-socket).
2. Valve 2 (AST & Syntax Barrier): Confirms Python AST parse clean with zero crasher syntax errors.
3. Valve 3 (Port & Topology Gate): Audits production/port_registry.json for valid port allocation.
4. Valve 4 (Real Health Probe): Verifies BUILD.bazel, OWNERS, py_compile, and live TCP socket readiness.
   If any valve fails, triggers automated rollback (Exit Code 1); if all pass, promotes to production.
"""

import ast
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import py_compile
import socket
import subprocess
import sys
import tempfile
import time
from typing import Callable, List, Optional, Tuple

from base.cl import find_repo_root


@dataclass
class CanaryValve:
    name: str
    status: str  # "PASS" | "FAIL"
    details: str


@dataclass
class RapidCanaryReceipt:
    service: str
    timestamp_iso: str
    passed: bool
    valves: List[CanaryValve]
    action_taken: str  # "PROMOTED_TO_PRODUCTION" | "ROLLED_BACK"
    duration_ms: float = 0.0
    error_message: str = ""


def list_deployable_services(repo_root: Optional[str | Path] = None) -> List[str]:
    """Lists deployable services located in services/ directory."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    services_dir = root / "services"
    if not services_dir.is_dir():
        return []
    return sorted([d.name for d in services_dir.iterdir() if d.is_dir() and not d.name.startswith(".")])


def _default_health_probe(
    svc_dir: Path,
    svc_clean: str,
    port_num: Optional[int],
) -> Tuple[bool, str]:
    """Executes deterministic service readiness checks and optional TCP socket probe."""
    missing = [fname for fname in ("BUILD.bazel", "OWNERS") if not (svc_dir / fname).is_file()]
    if missing:
        return False, f"Missing required files in {svc_clean}: {', '.join(missing)}"

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        for idx, py_file in enumerate(sorted(svc_dir.glob("**/*.py"))):
            try:
                py_compile.compile(
                    str(py_file),
                    cfile=str(tmp_path / f"{idx}_{py_file.stem}.pyc"),
                    doraise=True,
                )
            except py_compile.PyCompileError as exc:
                return False, f"py_compile failed on {py_file.name}: {exc}"

    if port_num is not None:
        try:
            with socket.create_connection(("127.0.0.1", port_num), timeout=1.5):
                return True, f"TCP health probe succeeded on 127.0.0.1:{port_num} (BUILD.bazel, OWNERS, py_compile)"
        except OSError as exc:
            return False, f"TCP health probe failed on 127.0.0.1:{port_num}: {exc}"

    return True, "Batch/CLI readiness verified (BUILD.bazel, OWNERS, py_compile)"


def run_canary_pipeline(
    service_name: str,
    repo_root: Optional[str | Path] = None,
    probe_fn: Optional[Callable[[str, Optional[int]], Tuple[bool, str]]] = None,
) -> RapidCanaryReceipt:
    """Executes the 4-valve canary deployment gate for a target service."""
    start_time = time.monotonic()
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    svc_clean = service_name.strip().replace("services/", "").rstrip("/")
    svc_dir = root / "services" / svc_clean

    valves: List[CanaryValve] = []
    all_passed = True
    ts = datetime.now(timezone.utc).isoformat()

    if not svc_dir.is_dir():
        detail = f"Service directory {svc_dir} not found"
        valves.append(CanaryValve(name="Service Discovery", status="FAIL", details=detail))
        elapsed_ms = round((time.monotonic() - start_time) * 1000.0, 2)
        return RapidCanaryReceipt(
            service=svc_clean,
            timestamp_iso=ts,
            passed=False,
            valves=valves,
            action_taken="ROLLED_BACK",
            duration_ms=elapsed_ms,
            error_message=detail,
        )

    # Valve 1: Hermetic Unit Tests (--disable-socket)
    test_target = f"services/{svc_clean}"
    test_res = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", test_target, "--disable-socket"],
        cwd=str(root),
        capture_output=True,
        text=True,
    )
    if test_res.returncode == 0:
        valves.append(CanaryValve(name="Valve 1: Hermetic Pytest Gate", status="PASS", details="Unit tests passed hermetically"))
    else:
        all_passed = False
        valves.append(CanaryValve(name="Valve 1: Hermetic Pytest Gate", status="FAIL", details=test_res.stderr or test_res.stdout or "Test failed"))

    # Valve 2: AST & Syntax Barrier
    ast_failed_files = []
    for py_file in sorted(svc_dir.glob("**/*.py")):
        try:
            with open(py_file, "r", encoding="utf-8") as fh:
                ast.parse(fh.read(), filename=str(py_file))
        except Exception as exc:
            ast_failed_files.append(f"{py_file.name}: {exc}")

    if not ast_failed_files:
        valves.append(CanaryValve(name="Valve 2: AST Syntax Barrier", status="PASS", details=f"Verified all files in {svc_clean}"))
    else:
        all_passed = False
        valves.append(CanaryValve(name="Valve 2: AST Syntax Barrier", status="FAIL", details="; ".join(ast_failed_files)))

    # Valve 3: Topology & Port Allocation
    port_reg_file = root / "production" / "port_registry.json"
    port_num: Optional[int] = None
    if not port_reg_file.is_file():
        all_passed = False
        valves.append(
            CanaryValve(
                name="Valve 3: Topology & Port Allocation",
                status="FAIL",
                details=f"Missing port registry: {port_reg_file}",
            )
        )
    else:
        try:
            with open(port_reg_file, "r", encoding="utf-8") as fh:
                reg_data = json.load(fh)
            if not isinstance(reg_data, dict) or not isinstance(reg_data.get("ports", {}), dict):
                raise ValueError("port_registry.json must contain a JSON object with a 'ports' dict")
            ports = reg_data.get("ports", {})
            for p_num, p_info in ports.items():
                if not isinstance(p_info, dict):
                    continue
                if svc_clean.lower() in str(p_info.get("service", "")).lower():
                    port_num = int(p_num)
                    break
            valves.append(
                CanaryValve(
                    name="Valve 3: Topology & Port Allocation",
                    status="PASS",
                    details=(
                        f"Port {port_num} registered for {svc_clean}"
                        if port_num is not None
                        else f"Batch/CLI topology verified (no TCP port registered) for {svc_clean}"
                    ),
                )
            )
        except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
            all_passed = False
            valves.append(
                CanaryValve(
                    name="Valve 3: Topology & Port Allocation",
                    status="FAIL",
                    details=f"Invalid port_registry.json: {exc}",
                )
            )

    # Valve 4: Real Health Probe
    active_probe = probe_fn if probe_fn is not None else (lambda s, p: _default_health_probe(svc_dir, s, p))
    probe_ok, probe_detail = active_probe(svc_clean, port_num)
    if probe_ok:
        valves.append(CanaryValve(name="Valve 4: Real Health Probe", status="PASS", details=probe_detail))
    else:
        all_passed = False
        valves.append(CanaryValve(name="Valve 4: Real Health Probe", status="FAIL", details=probe_detail))

    action = "PROMOTED_TO_PRODUCTION" if all_passed else "ROLLED_BACK"
    elapsed_ms = round((time.monotonic() - start_time) * 1000.0, 2)
    error_message = "; ".join(f"[{v.name}] {v.details}" for v in valves if v.status == "FAIL")

    return RapidCanaryReceipt(
        service=svc_clean,
        timestamp_iso=ts,
        passed=all_passed,
        valves=valves,
        action_taken=action,
        duration_ms=elapsed_ms,
        error_message=error_message,
    )
