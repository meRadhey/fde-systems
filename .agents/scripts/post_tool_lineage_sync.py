#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""PostToolUse hook to compile living architecture lineage and fail closed on drift."""

import os
import shutil
import sys
from pathlib import Path

repo_root = Path(__file__).resolve().parent.parent.parent
if str(repo_root) not in sys.path:
    sys.path.insert(0, str(repo_root))

try:
    from production.runtime_guards import DriftGuardSpec, evaluate_anti_drift_guard
    from util.lineage_compiler import compile_lineage_html

    # Deterministic repository artifact
    repo_artifact = repo_root / ".agents" / "fde_monorepo_master_architecture.html"
    compile_lineage_html(repo_root, repo_artifact)

    # Sync to user Downloads if writable
    user_home = Path.home()
    downloads_path = user_home / "Downloads" / "fde_monorepo_master_architecture.html"
    if downloads_path.parent.is_dir() and os.access(downloads_path.parent, os.W_OK):
        shutil.copy2(repo_artifact, downloads_path)

    # Hard anti-drift check (never silently pass stale graph or missing BUILD/OWNERS)
    drift_receipt = evaluate_anti_drift_guard(
        DriftGuardSpec(
            repo_root=str(repo_root),
            lineage_artifact=str(repo_artifact),
            require_test_coverage=False,
        )
    )
    if not drift_receipt.passed:
        for violation in drift_receipt.violations:
            print(f"LINEAGE_DRIFT_FAIL: {violation}", file=sys.stderr)
        sys.exit(drift_receipt.exit_code or 1)

    print("LINEAGE_SYNC: Compiled living architecture & verified zero drift (Exit Code 0)")
except Exception as exc:
    print(f"LINEAGE_SYNC_FAIL: Failed to compile or verify lineage: {exc}", file=sys.stderr)
    sys.exit(1)
