#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""PostInvocation telemetry & anti-drift guard for FDE-Systems Monorepo."""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _extract_edited_files(data: dict, root: Path) -> list[str]:
    edited: list[str] = []
    if isinstance(data.get("edited_files"), list):
        for item in data["edited_files"]:
            if isinstance(item, str) and item.strip():
                edited.append(item.strip())
    tc = data.get("toolCall") if isinstance(data.get("toolCall"), dict) else {}
    args = tc.get("args") or tc.get("arguments") or data.get("args") or {}
    if isinstance(args, dict):
        p_val = args.get("Path") or args.get("path") or args.get("TargetFile")
        if isinstance(p_val, str) and p_val.strip():
            p = Path(p_val.strip())
            try:
                edited.append(p.resolve().relative_to(root.resolve()).as_posix())
            except ValueError:
                edited.append(p_val.strip())
    return edited


def main() -> int:
    raw_input = sys.stdin.read().strip()
    data: dict = {}
    if raw_input:
        try:
            parsed = json.loads(raw_input)
            if isinstance(parsed, dict):
                data = parsed
        except json.JSONDecodeError:
            data = {}

    target_root = Path(data["repo_root"]).resolve() if data.get("repo_root") else REPO_ROOT
    telemetry_dir = REPO_ROOT / ".agents" / "telemetry"
    telemetry_dir.mkdir(parents=True, exist_ok=True)
    log_path = telemetry_dir / "invocations.jsonl"

    agent_name = (
        data.get("agent")
        or data.get("agent_name")
        or data.get("role")
        or "unknown"
    )

    edited_files = _extract_edited_files(data, target_root)
    violations: list[str] = []
    status = "ok"
    exit_code = 0

    has_coverage_pair = (
        data.get("pre_coverage_pct") is not None
        and data.get("post_coverage_pct") is not None
    )
    # Skip full-monorepo AST/runbook scan when no files were edited and no explicit
    # repo_root/audit_drift target was supplied (keeps telemetry-only PostInvocation <100ms).
    should_audit = bool(
        edited_files or data.get("repo_root") or data.get("audit_drift") or has_coverage_pair
    )

    if should_audit:
        try:
            from production.runtime_guards import (
                DriftGuardSpec,
                evaluate_anti_drift_guard,
                evaluate_runbook_code_drift,
            )

            drift_receipt = evaluate_anti_drift_guard(
                DriftGuardSpec(
                    repo_root=str(target_root),
                    edited_files=edited_files,
                    require_test_coverage=True,
                    pre_coverage_pct=data.get("pre_coverage_pct"),
                    post_coverage_pct=data.get("post_coverage_pct"),
                )
            )
            runbook_receipt = evaluate_runbook_code_drift(target_root)
            if not drift_receipt.passed:
                status = "drift_blocked"
                exit_code = drift_receipt.exit_code or 1
                violations.extend(drift_receipt.violations)
            if not runbook_receipt.passed:
                status = "drift_blocked"
                exit_code = max(exit_code, runbook_receipt.exit_code or 1)
                violations.extend(runbook_receipt.violations)
        except Exception as exc:
            status = "error"
            exit_code = 1
            violations = [f"ANTI_DRIFT_GUARD_ERROR: {exc}"]

    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "event": "PostInvocation",
        "agent": agent_name,
        "status": status,
        "exit_code": exit_code,
    }
    if violations:
        record["violations"] = violations[:10]

    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")

    if exit_code != 0:
        print(json.dumps({"status": status, "exit_code": exit_code, "violations": violations}))
        return exit_code

    print(json.dumps({"status": "ok"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
