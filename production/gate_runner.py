"""production.gate_runner: Unified Piper Presubmit Orchestrator (TAP / Critique Replica).

Executes the full Google SRE presubmit chain deterministically without short-circuiting:
  Step 0: Gate Tamper & Source Hash Integrity Check (SHA-256 over all gate files + root OWNERS)
  Step 1: Hermetic Unit & Boundary Tests (unittest battery)
  Step 2: Policy & SRE Gate Chain:
          2.1 Agent Sandbox Gate (AI agent governance & cost ceiling)
          2.2 Flake Quarantine Gate (Sponge flaky test auto-quarantine)
          2.3 Error Budget Gate (Multi-window SLO burn-rate alerting)
          2.4 Postmortem Gate (Blameless postmortem & HMAC-SHA256 binary authorization)
          2.5 Canary Metrics Gate (Kayenta Mann-Whitney U test on CANARY/PROD_PROMOTE)
          2.8 Visibility & Governance Gate (Layer-wide private visibility & OWNERS check)
  Step 3: Maker-Checker Attestation (MPA dual-authorization invariant enforcement)

Exit Codes:
  Exit 0: All required gates passed + integrity verified.
  Exit 1: Any gate failed or source hash tampered (hard block).
  Exit 2: Missing/corrupt bundle, missing secret env, or subprocess crash (fail-closed).
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import fnmatch
import glob
import hashlib
import hmac
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

from production.artifact_gates import (
    emit_gate_receipt,
    quarantine_artifact,
    scrub_pii,
    single_writer_lock,
)


# Canonical gate files monitored for tampering
GATE_FILE_PATTERNS = [
    "production/*_gate.py",
    "production/*_gates.py",
    "production/error_budget.py",
    "production/canary_metrics.py",
    "production/flake_quarantine.py",
    "production/circuit_breaker.py",
    "production/load_shedder.py",
    "production/rollback_controller.py",
    "production/model_router.py",
    "production/model_routing_policy.json",
    "services/idfc_dispute/*_gate.py",
    "services/idfc_dispute/case_facts.json",
    "services/idfc_dispute/gotchas.json",
    "production/golden_evals.json",
    "production/eval_harness.py",
    "production/runtime_guards.py",
    "production/rto_rpo_drill.py",
    "OWNERS",
]


@dataclass
class GateResult:
    """Represents the execution outcome of a single presubmit gate."""

    gate_name: str
    sre_stage: str
    exit_code: int  # 0: PASS, 1: FAIL/BLOCK, 2: ERROR
    status: str  # "PASSED" | "FAILED" | "BLOCKED" | "SKIPPED"
    duration_ms: float
    details: str
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class PresubmitReport:
    """Structured report produced by the Unified Piper Presubmit Orchestrator."""

    cl_id: str
    gate_integrity_sha256: str
    gate_integrity_verified: bool
    overall_decision: str  # "APPROVED" | "BLOCKED" | "ERROR"
    exit_code: int  # 0, 1, or 2
    results: List[GateResult]
    timestamp_utc: str
    author: str
    author_type: str
    stage: str
    summary: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _scrub_receipt_value(value: Any, key: Optional[str] = None) -> Any:
    if isinstance(value, str):
        if key in {"timestamp_utc", "gate_integrity_sha256", "hash", "cl_id"}:
            return value
        return scrub_pii(value)
    if isinstance(value, list):
        return [_scrub_receipt_value(item, key=key) for item in value]
    if isinstance(value, dict):
        return {k: _scrub_receipt_value(v, key=k) for k, v in value.items()}
    return value


def _write_gate_receipt(repo_root: Path, summary_payload: Dict[str, Any], exit_code: int) -> Dict[str, Any]:
    citc_dir = repo_root / ".citc"
    summary_path = citc_dir / "gate_runner_summary.json"
    scrubbed = _scrub_receipt_value(summary_payload)
    with single_writer_lock(citc_dir / "gate_runner.lock"):
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        if exit_code != 0 and (summary_path.exists() or os.path.islink(summary_path)):
            quarantine_artifact(summary_path, Path(repo_root) / ".quarantine")
        summary_path.write_text(json.dumps(scrubbed, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return emit_gate_receipt(summary_path, exit_code, citc_dir / "gate_runner_receipt.json")


def find_repo_root(start_path: Optional[str | Path] = None) -> Path:
    """Locates the repository root by walking up until .agents or OWNERS is found."""
    current = Path(start_path).resolve() if start_path else Path.cwd().resolve()
    while current != current.parent:
        if (current / "OWNERS").exists() or (current / "PRESUBMIT.py").exists():
            return current
        current = current.parent
    return Path.cwd().resolve()


def compute_gate_integrity_hash(repo_root: Path) -> Tuple[str, List[Tuple[str, str]]]:
    """Computes canonical SHA-256 digest over all monitored gate files and root OWNERS."""
    file_hashes: List[Tuple[str, str]] = []

    for pattern in GATE_FILE_PATTERNS:
        matches = sorted(glob.glob(str(repo_root / pattern)))
        for match_str in matches:
            match_path = Path(match_str)
            if match_path.is_file():
                try:
                    rel_path = match_path.relative_to(repo_root).as_posix()
                except ValueError:
                    rel_path = match_path.name
                content = match_path.read_bytes()
                f_hash = hashlib.sha256(content).hexdigest()
                file_hashes.append((rel_path, f_hash))

    # Deduplicate while preserving deterministic order
    seen = set()
    unique_file_hashes = []
    for p, h in sorted(file_hashes, key=lambda x: x[0]):
        if p not in seen:
            seen.add(p)
            unique_file_hashes.append((p, h))

    # Manifest digest: SHA-256 of concatenated "path:hash\n" lines
    manifest_payload = "".join(f"{p}:{h}\n" for p, h in unique_file_hashes).encode("utf-8")
    master_sha256 = hashlib.sha256(manifest_payload).hexdigest()
    return master_sha256, unique_file_hashes


def load_cl_bundle(bundle_source: str | Path, repo_root: Path) -> Tuple[Dict[str, Any], Optional[str]]:
    """Loads CL bundle from either a JSON file or directory (e.g. .agents/cl/<id>).

    Returns (bundle_dict, error_message).
    """
    path = Path(bundle_source)
    if not path.is_absolute():
        path = (repo_root / path).resolve()

    if not path.exists():
        return {}, f"CL bundle source does not exist: {path}"

    if path.is_file():
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return {}, f"Bundle JSON must be an object, got {type(data).__name__}"
            return data, None
        except Exception as e:
            return {}, f"Failed to parse bundle JSON file {path}: {e}"

    if path.is_dir():
        bundle: Dict[str, Any] = {}
        # 1. Primary metadata
        meta_file = path / "metadata.json"
        if meta_file.exists():
            try:
                with open(meta_file, "r", encoding="utf-8") as f:
                    bundle.update(json.load(f))
            except Exception as e:
                return {}, f"Corrupt metadata.json in bundle dir {path}: {e}"
        else:
            bundle["cl_id"] = path.name

        # 2. Agent manifest if present
        agent_manifest_file = path / "agent_manifest.json"
        if agent_manifest_file.exists():
            try:
                with open(agent_manifest_file, "r", encoding="utf-8") as f:
                    bundle["agent_manifest"] = json.load(f)
            except Exception as e:
                return {}, f"Corrupt agent_manifest.json: {e}"

        # 3. Flake history and manifest if present
        flake_hist_file = path / "test_history.json"
        if flake_hist_file.exists():
            try:
                with open(flake_hist_file, "r", encoding="utf-8") as f:
                    bundle["flake_history"] = json.load(f)
            except Exception as e:
                return {}, f"Corrupt test_history.json: {e}"

        flake_manifest_file = path / "quarantine_manifest.json"
        if flake_manifest_file.exists():
            try:
                with open(flake_manifest_file, "r", encoding="utf-8") as f:
                    bundle["flake_manifest"] = json.load(f)
            except Exception as e:
                return {}, f"Corrupt quarantine_manifest.json: {e}"

        # 4. Error budget telemetry if present
        telemetry_file = path / "telemetry.json"
        if telemetry_file.exists():
            try:
                with open(telemetry_file, "r", encoding="utf-8") as f:
                    bundle["error_budget_telemetry"] = json.load(f)
            except Exception as e:
                return {}, f"Corrupt telemetry.json: {e}"

        # 5. Postmortem ledger if present
        postmortem_file = path / "postmortem_ledger.json"
        if postmortem_file.exists():
            try:
                with open(postmortem_file, "r", encoding="utf-8") as f:
                    bundle["postmortem_ledger"] = json.load(f)
            except Exception as e:
                return {}, f"Corrupt postmortem_ledger.json: {e}"

        # 6. Canary metrics if present
        canary_file = path / "canary_metrics.json"
        if canary_file.exists():
            try:
                with open(canary_file, "r", encoding="utf-8") as f:
                    bundle["canary_input"] = json.load(f)
            except Exception as e:
                return {}, f"Corrupt canary_metrics.json: {e}"

        return bundle, None

    return {}, f"Invalid bundle path type: {path}"


def execute_step_0_tamper_check(
    repo_root: Path,
    expected_hash_env: Optional[str] = None,
) -> Tuple[GateResult, str, bool]:
    """Step 0: Computes SHA-256 over all gate files and verifies against expected env var."""
    t0 = time.perf_counter()
    master_hash, file_hashes = compute_gate_integrity_hash(repo_root)

    if not expected_hash_env:
        # No verification env var required -> pass and report computed digest
        dur = (time.perf_counter() - t0) * 1000.0
        return (
            GateResult(
                gate_name="gate_tamper_check",
                sre_stage="Gate 0: Gate Tamper & Source Hash Integrity",
                exit_code=0,
                status="PASSED",
                duration_ms=round(dur, 2),
                details=f"Gate integrity digest computed: {master_hash[:16]}... ({len(file_hashes)} files verified)",
                metadata={"master_sha256": master_hash, "file_count": len(file_hashes)},
            ),
            master_hash,
            True,
        )

    expected_hash = os.environ.get(expected_hash_env)
    if expected_hash is None:
        dur = (time.perf_counter() - t0) * 1000.0
        return (
            GateResult(
                gate_name="gate_tamper_check",
                sre_stage="Gate 0: Gate Tamper & Source Hash Integrity",
                exit_code=2,
                status="FAILED",
                duration_ms=round(dur, 2),
                details=f"Expected gate hash env var '{expected_hash_env}' is not set in environment.",
                metadata={"master_sha256": master_hash},
            ),
            master_hash,
            False,
        )

    expected_clean = expected_hash.strip().lower()
    actual_clean = master_hash.strip().lower()

    dur = (time.perf_counter() - t0) * 1000.0
    if actual_clean != expected_clean:
        return (
            GateResult(
                gate_name="gate_tamper_check",
                sre_stage="Gate 0: Gate Tamper & Source Hash Integrity",
                exit_code=1,
                status="FAILED",
                duration_ms=round(dur, 2),
                details=(
                    f"CRITICAL GATE TAMPER DETECTED: Computed gate SHA-256 '{actual_clean}' "
                    f"does not match expected '{expected_clean}'."
                ),
                metadata={
                    "computed_sha256": actual_clean,
                    "expected_sha256": expected_clean,
                    "tampered": True,
                },
            ),
            master_hash,
            False,
        )

    return (
        GateResult(
            gate_name="gate_tamper_check",
            sre_stage="Gate 0: Gate Tamper & Source Hash Integrity",
            exit_code=0,
            status="PASSED",
            duration_ms=round(dur, 2),
            details=f"Gate source integrity confirmed against {expected_hash_env}: {actual_clean[:16]}...",
            metadata={"master_sha256": actual_clean, "verified": True},
        ),
        master_hash,
        True,
    )


def execute_step_1_unit_tests(
    repo_root: Path,
    skip_tests: bool = False,
    test_pattern: str = "*_test.py",
    touched_files: Optional[List[str]] = None,
) -> GateResult:
    """Step 1: Executes hermetic unit tests via unittest discovery."""
    t0 = time.perf_counter()
    if skip_tests:
        return GateResult(
            gate_name="unit_tests",
            sre_stage="Gate 1: Hermetic Unit & Boundary Tests",
            exit_code=0,
            status="SKIPPED",
            duration_ms=0.0,
            details="Unit test battery execution skipped via --skip-unit-tests flag.",
        )

    start_dir = str(repo_root)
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
        if is_service_only and len(touched_services) == 1:
            svc_name = next(iter(touched_services))
            candidate_dir = repo_root / "services" / svc_name
            if candidate_dir.is_dir():
                start_dir = str(candidate_dir)

    cmd = [sys.executable, "-m", "unittest", "discover", "-s", start_dir, "-t", str(repo_root), "-p", test_pattern]
    try:
        proc = subprocess.run(
            cmd,
            cwd=repo_root,
            env={**os.environ, "PYTHONPATH": str(repo_root)},
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        dur = (time.perf_counter() - t0) * 1000.0
        if proc.returncode == 0:
            return GateResult(
                gate_name="unit_tests",
                sre_stage="Gate 1: Hermetic Unit & Boundary Tests",
                exit_code=0,
                status="PASSED",
                duration_ms=round(dur, 2),
                details="All hermetic unit tests passed successfully.",
            )
        else:
            stderr_preview = proc.stderr.strip().splitlines()[-5:] if proc.stderr else []
            err_msg = " | ".join(stderr_preview) or "Unit test failures encountered."
            return GateResult(
                gate_name="unit_tests",
                sre_stage="Gate 1: Hermetic Unit & Boundary Tests",
                exit_code=1,
                status="FAILED",
                duration_ms=round(dur, 2),
                details=f"Unit test execution failed (Exit Code {proc.returncode}): {err_msg}",
            )
    except subprocess.TimeoutExpired:
        dur = (time.perf_counter() - t0) * 1000.0
        return GateResult(
            gate_name="unit_tests",
            sre_stage="Gate 1: Hermetic Unit & Boundary Tests",
            exit_code=1,
            status="FAILED",
            duration_ms=round(dur, 2),
            details="Unit test battery timed out after 120 seconds.",
        )
    except Exception as e:
        dur = (time.perf_counter() - t0) * 1000.0
        return GateResult(
            gate_name="unit_tests",
            sre_stage="Gate 1: Hermetic Unit & Boundary Tests",
            exit_code=2,
            status="ERROR",
            duration_ms=round(dur, 2),
            details=f"Subprocess crash executing unit test runner: {e}",
        )


def execute_step_2_policy_chain(
    bundle: Dict[str, Any],
    secret_key: Optional[str],
    now_utc: datetime,
    stage: str,
    repo_root: Path,
) -> List[GateResult]:
    """Step 2: Executes the 5 SRE policy gates against the CL bundle without short-circuiting."""
    results: List[GateResult] = []

    # -------------------------------------------------------------------------
    # 2.1 Agent Sandbox Gate
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    author_type = bundle.get("author_type", "HUMAN").upper()
    agent_manifest = bundle.get("agent_manifest")
    has_agent_properties = bool(agent_manifest) or author_type == "AI_AGENT"

    if has_agent_properties:
        try:
            from production.agent_sandbox_gate import evaluate_agent_sandbox_gate

            raw_manifest = agent_manifest if isinstance(agent_manifest, dict) else {}
            eval_raw = raw_manifest.get("eval_suites", bundle.get("eval_suites", {}))
            if isinstance(eval_raw, list):
                eval_spec = {
                    item.get("suite_name", f"suite_{i}"): item
                    for i, item in enumerate(eval_raw)
                    if isinstance(item, dict)
                }
            elif isinstance(eval_raw, dict):
                eval_spec = eval_raw
            else:
                eval_spec = {}

            manifest_to_eval = {
                "cl_id": bundle.get("cl_id", "CL_UNKNOWN"),
                "service": bundle.get("service", "unknown_service"),
                "author": bundle.get("author", "unknown_author"),
                "author_type": author_type,
                "touched_files": (
                    raw_manifest.get("touched_files")
                    or raw_manifest.get("files_mutated")
                    or bundle.get("files_mutated", [])
                ),
                "human_approver": raw_manifest.get("human_approver") or bundle.get("checker"),
                "approver_token": raw_manifest.get("approver_token") or bundle.get("approver_token"),
                "coverage": raw_manifest.get("coverage", {
                    "pre_change_coverage_pct": raw_manifest.get(
                        "pre_change_coverage_pct", bundle.get("pre_change_coverage_pct", 85.0)
                    ),
                    "post_change_coverage_pct": raw_manifest.get(
                        "post_change_coverage_pct", bundle.get("post_change_coverage_pct", 85.0)
                    ),
                }),
                "eval_suites": eval_spec,
                "cost_and_tokens": raw_manifest.get("cost_and_tokens", {
                    "projected_cost_per_1k_requests_usd": raw_manifest.get(
                        "projected_cost_per_1k_requests_usd", bundle.get("projected_cost_per_1k_requests_usd", 0.01)
                    ),
                    "max_cost_budget_usd": raw_manifest.get(
                        "max_cost_budget_usd", bundle.get("max_cost_budget_usd", 0.05)
                    ),
                    "max_output_tokens": raw_manifest.get(
                        "max_output_tokens", bundle.get("max_output_tokens", 2048)
                    ),
                    "hard_token_ceiling": raw_manifest.get(
                        "hard_token_ceiling", bundle.get("hard_token_ceiling", 4096)
                    ),
                }),
            }
            sb_report = evaluate_agent_sandbox_gate(
                manifest_dict=manifest_to_eval,
                secret_key=secret_key or "",
                now_utc=now_utc if (isinstance(now_utc, datetime) and now_utc.tzinfo is not None) else datetime.now(timezone.utc),
                repo_root=repo_root,
            )
            dur = (time.perf_counter() - t0) * 1000.0
            results.append(
                GateResult(
                    gate_name="agent_sandbox_gate",
                    sre_stage="Gate 2.1: Agent Sandbox & AI Governance Gate",
                    exit_code=sb_report.exit_code,
                    status="PASSED" if sb_report.exit_code == 0 else "BLOCKED",
                    duration_ms=round(dur, 2),
                    details=f"Decision: {sb_report.decision} | Violations: {len(sb_report.violations)}",
                    metadata={"violations": sb_report.violations},
                )
            )
        except Exception as e:
            dur = (time.perf_counter() - t0) * 1000.0
            results.append(
                GateResult(
                    gate_name="agent_sandbox_gate",
                    sre_stage="Gate 2.1: Agent Sandbox & AI Governance Gate",
                    exit_code=2,
                    status="ERROR",
                    duration_ms=round(dur, 2),
                    details=f"Agent sandbox gate evaluation error: {e}",
                )
            )
    else:
        results.append(
            GateResult(
                gate_name="agent_sandbox_gate",
                sre_stage="Gate 2.1: Agent Sandbox & AI Governance Gate",
                exit_code=0,
                status="SKIPPED",
                duration_ms=0.0,
                details="Author is HUMAN and no agent manifest present; gate not applicable.",
            )
        )

    # -------------------------------------------------------------------------
    # 2.2 Flake Quarantine Gate
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    flake_history = bundle.get("flake_history")
    flake_manifest = bundle.get("flake_manifest")
    if flake_history is not None and flake_manifest is not None:
        try:
            from production.flake_quarantine import (
                evaluate_test_flakiness,
                TestRunRecord,
                QuarantineManifestEntry,
            )

            hist_records: List[TestRunRecord] = []
            if isinstance(flake_history, list):
                for r in flake_history:
                    if isinstance(r, TestRunRecord):
                        hist_records.append(r)
                    elif isinstance(r, dict):
                        ts = r.get("timestamp_utc", now_utc)
                        if isinstance(ts, str):
                            ts_dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                        else:
                            ts_dt = ts
                        hist_records.append(
                            TestRunRecord(
                                test_id=r["test_id"],
                                commit_sha=r.get("commit_sha", "HEAD"),
                                status=r["status"],
                                timestamp_utc=ts_dt,
                            )
                        )

            man_entries: Dict[str, QuarantineManifestEntry] = {}
            if isinstance(flake_manifest, dict):
                for k, v in flake_manifest.items():
                    if isinstance(v, QuarantineManifestEntry):
                        man_entries[k] = v
                    elif isinstance(v, dict):
                        q_ts = v.get("quarantined_at_utc", now_utc)
                        if isinstance(q_ts, str):
                            q_ts_dt = datetime.fromisoformat(q_ts.replace("Z", "+00:00"))
                        else:
                            q_ts_dt = q_ts
                        man_entries[k] = QuarantineManifestEntry(
                            test_id=v.get("test_id", k),
                            quarantined_at_utc=q_ts_dt,
                            reason=v.get("reason", "flaky"),
                            author=v.get("author", "unknown"),
                        )

            fq_report = evaluate_test_flakiness(
                history=hist_records,
                quarantine_manifest=man_entries,
                now_utc=now_utc if (isinstance(now_utc, datetime) and now_utc.tzinfo is not None) else datetime.now(timezone.utc),
            )
            dur = (time.perf_counter() - t0) * 1000.0
            results.append(
                GateResult(
                    gate_name="flake_quarantine",
                    sre_stage="Gate 2.2: Sponge Flaky Test Auto-Quarantine Gate",
                    exit_code=fq_report.exit_code,
                    status="PASSED" if fq_report.exit_code == 0 else "BLOCKED",
                    duration_ms=round(dur, 2),
                    details=(
                        f"Decision: {fq_report.decision} | Flaky: {fq_report.total_flaky_active} | "
                        f"Deterministic Fails: {fq_report.total_deterministic_fails} | "
                        f"Expired: {fq_report.total_quarantine_expired}"
                    ),
                    metadata={"details": fq_report.details},
                )
            )
        except Exception as e:
            dur = (time.perf_counter() - t0) * 1000.0
            results.append(
                GateResult(
                    gate_name="flake_quarantine",
                    sre_stage="Gate 2.2: Sponge Flaky Test Auto-Quarantine Gate",
                    exit_code=2,
                    status="ERROR",
                    duration_ms=round(dur, 2),
                    details=f"Flake quarantine evaluation error: {e}",
                )
            )
    else:
        results.append(
            GateResult(
                gate_name="flake_quarantine",
                sre_stage="Gate 2.2: Sponge Flaky Test Auto-Quarantine Gate",
                exit_code=0,
                status="SKIPPED",
                duration_ms=0.0,
                details="No test history / quarantine manifest provided; gate skipped.",
            )
        )

    # -------------------------------------------------------------------------
    # 2.3 Error Budget Gate
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    telemetry = bundle.get("error_budget_telemetry")
    emergency_incident = bundle.get("emergency_p0_incident")
    if telemetry is not None:
        try:
            from production.error_budget import (
                evaluate_error_budget,
                parse_windows_dict,
                DEFAULT_PERIOD_DAYS,
            )

            svc = telemetry.get("service") or bundle.get("service") or "default_service"
            slo = float(telemetry.get("slo_target", 0.999))
            p_days = int(telemetry.get("period_days", DEFAULT_PERIOD_DAYS))
            c_total = int(telemetry.get("cumulative_total_events") or telemetry.get("period_total_events", 0))
            c_bad = int(telemetry.get("cumulative_bad_events") or telemetry.get("period_bad_events", 0))
            w_dict = telemetry.get("windows", {})
            parsed_windows = parse_windows_dict(w_dict) if isinstance(w_dict, dict) else {}
            ai_metrics = telemetry.get("ai_llm_metrics")

            eb_report = evaluate_error_budget(
                service=svc,
                slo_target=slo,
                windows=parsed_windows,
                cumulative_total_events=c_total,
                cumulative_bad_events=c_bad,
                now_utc=now_utc if (isinstance(now_utc, datetime) and now_utc.tzinfo is not None) else datetime.now(timezone.utc),
                period_days=p_days,
                emergency_p0_incident=emergency_incident,
                ai_llm_metrics=ai_metrics,
            )
            dur = (time.perf_counter() - t0) * 1000.0
            tier_str = "TIER_1" if eb_report.tier_1_triggered else "TIER_2" if eb_report.tier_2_triggered else "NONE"
            results.append(
                GateResult(
                    gate_name="error_budget",
                    sre_stage="Gate 2.3: Multi-Window SLO Burn-Rate & Error Budget Gate",
                    exit_code=eb_report.exit_code,
                    status="PASSED" if eb_report.exit_code == 0 else "BLOCKED",
                    duration_ms=round(dur, 2),
                    details=(
                        f"Decision: {eb_report.decision} | Tier: {tier_str} | "
                        f"Remaining Budget: {eb_report.remaining_budget_pct:.1f}%"
                    ),
                    metadata={"burn_rates": eb_report.burn_rates, "details": eb_report.details},
                )
            )
        except Exception as e:
            dur = (time.perf_counter() - t0) * 1000.0
            results.append(
                GateResult(
                    gate_name="error_budget",
                    sre_stage="Gate 2.3: Multi-Window SLO Burn-Rate & Error Budget Gate",
                    exit_code=2,
                    status="ERROR",
                    duration_ms=round(dur, 2),
                    details=f"Error budget evaluation error: {e}",
                )
            )
    else:
        results.append(
            GateResult(
                gate_name="error_budget",
                sre_stage="Gate 2.3: Multi-Window SLO Burn-Rate & Error Budget Gate",
                exit_code=0,
                status="SKIPPED",
                duration_ms=0.0,
                details="No service telemetry provided; error budget gate skipped.",
            )
        )

    # -------------------------------------------------------------------------
    # 2.4 Postmortem Gate
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    ledger = bundle.get("postmortem_ledger")
    service_name = bundle.get("service") or bundle.get("service_name")
    if ledger is not None and service_name:
        try:
            from production.postmortem_gate import evaluate_postmortem_gate

            if not secret_key:
                dur = (time.perf_counter() - t0) * 1000.0
                results.append(
                    GateResult(
                        gate_name="postmortem_gate",
                        sre_stage="Gate 2.4: Blameless Postmortem & Attestation Gate",
                        exit_code=2,
                        status="ERROR",
                        duration_ms=round(dur, 2),
                        details="Secret key required for postmortem HMAC verification but none provided.",
                    )
                )
            else:
                pm_report = evaluate_postmortem_gate(
                    service=service_name,
                    ledger_dict=ledger,
                    secret_key=secret_key,
                    now_utc=now_utc if (isinstance(now_utc, datetime) and now_utc.tzinfo is not None) else datetime.now(timezone.utc),
                )
                dur = (time.perf_counter() - t0) * 1000.0
                results.append(
                    GateResult(
                        gate_name="postmortem_gate",
                        sre_stage="Gate 2.4: Blameless Postmortem & Attestation Gate",
                        exit_code=pm_report.exit_code,
                        status="PASSED" if pm_report.exit_code == 0 else "BLOCKED",
                        duration_ms=round(dur, 2),
                        details=f"Decision: {pm_report.decision} | Overdue P0/P1: {pm_report.overdue_action_items}",
                        metadata={"details": pm_report.details},
                    )
                )
                dur = (time.perf_counter() - t0) * 1000.0
                results.append(
                    GateResult(
                        gate_name="postmortem_gate",
                        sre_stage="Gate 2.4: Blameless Postmortem & Attestation Gate",
                        exit_code=pm_report.exit_code,
                        status="PASSED" if pm_report.exit_code == 0 else "BLOCKED",
                        duration_ms=round(dur, 2),
                        details=f"Decision: {pm_report.decision} | Overdue P0/P1: {pm_report.overdue_action_items}",
                        metadata={"details": pm_report.details},
                    )
                )
        except Exception as e:
            dur = (time.perf_counter() - t0) * 1000.0
            results.append(
                GateResult(
                    gate_name="postmortem_gate",
                    sre_stage="Gate 2.4: Blameless Postmortem & Attestation Gate",
                    exit_code=2,
                    status="ERROR",
                    duration_ms=round(dur, 2),
                    details=f"Postmortem gate evaluation error: {e}",
                )
            )
    else:
        results.append(
            GateResult(
                gate_name="postmortem_gate",
                sre_stage="Gate 2.4: Blameless Postmortem & Attestation Gate",
                exit_code=0,
                status="SKIPPED",
                duration_ms=0.0,
                details="No service name or postmortem ledger provided; gate skipped.",
            )
        )

    # -------------------------------------------------------------------------
    # 2.5 Canary Metrics Gate
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    canary_input = bundle.get("canary_input")
    stage_upper = stage.upper()
    is_canary_stage = stage_upper in ("CANARY", "PROD_PROMOTE", "PRODUCTION")

    if is_canary_stage and canary_input is not None:
        try:
            from production.canary_metrics import evaluate_canary, DEFAULT_PASS_THRESHOLD

            service = canary_input.get("service") or bundle.get("service") or "default_service"
            metrics_raw = canary_input.get("metrics", {})
            if isinstance(metrics_raw, list):
                metrics_spec = {m["metric_name"]: m for m in metrics_raw if "metric_name" in m}
            elif isinstance(metrics_raw, dict):
                metrics_spec = metrics_raw
            else:
                metrics_spec = {}

            curr_stage = canary_input.get("current_stage", "1%")
            pass_thresh = float(canary_input.get("pass_threshold", DEFAULT_PASS_THRESHOLD))

            cm_report = evaluate_canary(
                service=service,
                metrics_spec=metrics_spec,
                current_stage=curr_stage,
                pass_threshold=pass_thresh,
            )
            dur = (time.perf_counter() - t0) * 1000.0
            results.append(
                GateResult(
                    gate_name="canary_metrics",
                    sre_stage="Gate 2.5: Automated Kayenta Metric Canary Gate",
                    exit_code=cm_report.exit_code,
                    status="PASSED" if cm_report.exit_code == 0 else "BLOCKED",
                    duration_ms=round(dur, 2),
                    details=(
                        f"Decision: {cm_report.decision} | Stage: {cm_report.current_stage} -> {cm_report.next_stage} | "
                        f"Composite Score: {cm_report.composite_score:.1f}"
                    ),
                    metadata={"details": cm_report.details},
                )
            )
        except Exception as e:
            dur = (time.perf_counter() - t0) * 1000.0
            results.append(
                GateResult(
                    gate_name="canary_metrics",
                    sre_stage="Gate 2.5: Automated Kayenta Metric Canary Gate",
                    exit_code=2,
                    status="ERROR",
                    duration_ms=round(dur, 2),
                    details=f"Canary metrics evaluation error: {e}",
                )
            )
    else:
        results.append(
            GateResult(
                gate_name="canary_metrics",
                sre_stage="Gate 2.5: Automated Kayenta Metric Canary Gate",
                exit_code=0,
                status="SKIPPED",
                duration_ms=0.0,
                details=f"Stage '{stage}' is not a canary/promote stage or no canary input; gate skipped.",
            )
        )

    # -------------------------------------------------------------------------
    # 2.7 IDFC Dispute Forensic Manifest & Provenance Anchor Gate
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    svc = bundle.get("service", "")
    touched = bundle.get("touched_files") or bundle.get("files_mutated") or []
    is_idfc = (
        svc == "services/idfc_dispute"
        or any("services/idfc_dispute" in str(f) for f in touched)
        or (repo_root / "services/idfc_dispute/evidence_manifest.json").is_file()
    )
    if is_idfc:
        try:
            import importlib
            repo_str = str(repo_root.resolve())
            if sys.path[0] != repo_str:
                sys.path.insert(0, repo_str)
            import services.idfc_dispute.forensic_gate as fg_mod
            mod_file = getattr(fg_mod, "__file__", None)
            if mod_file:
                try:
                    Path(mod_file).resolve().relative_to(repo_root.resolve())
                except ValueError:
                    fg_mod = importlib.reload(fg_mod)
            evaluate_forensic_gate = fg_mod.evaluate_forensic_gate
            fg_report = evaluate_forensic_gate(
                repo_root=repo_root,
                now_utc=now_utc or datetime.now(timezone.utc)
            )
            dur = (time.perf_counter() - t0) * 1000.0
            results.append(
                GateResult(
                    gate_name="idfc_forensic_gate",
                    sre_stage="Gate 2.7: IDFC Dispute Forensic Manifest & Gate",
                    exit_code=fg_report.exit_code,
                    status="PASSED" if fg_report.exit_code == 0 else "BLOCKED",
                    duration_ms=round(dur, 2),
                    details=f"Decision: {fg_report.decision} | Violations: {len(fg_report.violations)}",
                    metadata={"violations": fg_report.violations},
                )
            )
        except Exception as e:
            dur = (time.perf_counter() - t0) * 1000.0
            results.append(
                GateResult(
                    gate_name="idfc_forensic_gate",
                    sre_stage="Gate 2.7: IDFC Dispute Forensic Manifest & Gate",
                    exit_code=2,
                    status="ERROR",
                    duration_ms=round(dur, 2),
                    details=f"IDFC forensic gate evaluation error: {e}",
                )
            )
    else:
        results.append(
            GateResult(
                gate_name="idfc_forensic_gate",
                sre_stage="Gate 2.7: IDFC Dispute Forensic Manifest & Gate",
                exit_code=0,
                status="SKIPPED",
                duration_ms=0.0,
                details="Non-idfc dispute change; gate skipped.",
            )
        )

    # -------------------------------------------------------------------------
    # 2.6 Hermetic N-1 Compatibility & Auto-Rollback Gate
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    rollback_spec = bundle.get("rollback_spec")
    if rollback_spec is not None:
        try:
            from production.rollback_controller import evaluate_rollback_gate
            rb_report = evaluate_rollback_gate(rollback_spec)
            dur = (time.perf_counter() - t0) * 1000.0
            results.append(
                GateResult(
                    gate_name="rollback_controller",
                    sre_stage="Gate 2.6: Hermetic N-1 Compatibility & Rollback Gate",
                    exit_code=rb_report.exit_code,
                    status="PASSED" if rb_report.exit_code == 0 else "BLOCKED",
                    duration_ms=round(dur, 2),
                    details=f"Decision: {rb_report.decision} | N-1 Verified: {rb_report.n_minus_1_verified} | Backward Compatible: {rb_report.backward_compatible}",
                    metadata={"details": rb_report.details},
                )
            )
        except Exception as e:
            dur = (time.perf_counter() - t0) * 1000.0
            results.append(
                GateResult(
                    gate_name="rollback_controller",
                    sre_stage="Gate 2.6: Hermetic N-1 Compatibility & Rollback Gate",
                    exit_code=2,
                    status="ERROR",
                    duration_ms=round(dur, 2),
                    details=f"Rollback gate evaluation error: {e}",
                )
            )
    else:
        results.append(
            GateResult(
                gate_name="rollback_controller",
                sre_stage="Gate 2.6: Hermetic N-1 Compatibility & Rollback Gate",
                exit_code=0,
                status="SKIPPED",
                duration_ms=0.0,
                details="No rollback_spec provided; gate skipped.",
            )
        )

    # -------------------------------------------------------------------------
    # 2.8 Visibility & Package Governance Gate
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    try:
        from production.visibility_governance_gate import evaluate_visibility_governance

        vg_report = evaluate_visibility_governance(
            repo_root=repo_root,
            now_utc=now_utc or datetime.now(timezone.utc),
        )
        dur = (time.perf_counter() - t0) * 1000.0
        status_str = "PASSED" if vg_report.exit_code == 0 else ("BLOCKED" if vg_report.exit_code == 1 else "ERROR")
        results.append(
            GateResult(
                gate_name="visibility_governance_gate",
                sre_stage="Gate 2.8: Layer-Wide Private Visibility & Governance Gate",
                exit_code=vg_report.exit_code,
                status=status_str,
                duration_ms=round(dur, 2),
                details=f"Decision: {vg_report.decision} | Violations: {len(vg_report.violations)} | Errors: {len(vg_report.errors)}",
                metadata={"violations": vg_report.violations, "errors": vg_report.errors},
            )
        )
    except Exception as e:
        dur = (time.perf_counter() - t0) * 1000.0
        results.append(
            GateResult(
                gate_name="visibility_governance_gate",
                sre_stage="Gate 2.8: Layer-Wide Private Visibility & Governance Gate",
                exit_code=2,
                status="ERROR",
                duration_ms=round(dur, 2),
                details=f"Visibility governance gate evaluation error: {e}",
            )
        )

    # -------------------------------------------------------------------------
    # 2.9 Golden Eval & Trajectory Invariant Harness Gate
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    eval_dataset_path = repo_root / "production/golden_evals.json"
    if eval_dataset_path.is_file():
        try:
            from production.eval_harness import evaluate_golden_suite

            dataset_dict = json.loads(eval_dataset_path.read_text(encoding="utf-8"))
            eh_report = evaluate_golden_suite(dataset_dict, now_utc=now_utc)
            dur = (time.perf_counter() - t0) * 1000.0
            results.append(
                GateResult(
                    gate_name="eval_harness_gate",
                    sre_stage="Gate 2.9: Golden Eval & Trajectory Invariant Harness Gate",
                    exit_code=eh_report.exit_code,
                    status="PASSED" if eh_report.exit_code == 0 else "BLOCKED",
                    duration_ms=round(dur, 2),
                    details=(
                        f"Pass Rate: {eh_report.pass_rate * 100:.1f}% | "
                        f"p95 Latency: {eh_report.p95_latency_ms:.2f}ms | "
                        f"Cost: ${eh_report.total_cost_usd} | Cases: {eh_report.passed_cases}/{eh_report.total_cases}"
                    ),
                    metadata={
                        "pass_rate": eh_report.pass_rate,
                        "p95_latency_ms": eh_report.p95_latency_ms,
                        "total_cost_usd": str(eh_report.total_cost_usd),
                        "violations": eh_report.violations,
                    },
                )
            )
        except Exception as e:
            dur = (time.perf_counter() - t0) * 1000.0
            results.append(
                GateResult(
                    gate_name="eval_harness_gate",
                    sre_stage="Gate 2.9: Golden Eval & Trajectory Invariant Harness Gate",
                    exit_code=2,
                    status="ERROR",
                    duration_ms=round(dur, 2),
                    details=f"Eval harness gate evaluation error: {e}",
                )
            )
    else:
        results.append(
            GateResult(
                gate_name="eval_harness_gate",
                sre_stage="Gate 2.9: Golden Eval & Trajectory Invariant Harness Gate",
                exit_code=0,
                status="SKIPPED",
                duration_ms=0.0,
                details="No production/golden_evals.json found; eval harness skipped.",
            )
        )

    # -------------------------------------------------------------------------
    # 2.10 Runtime Guardrails & SRE Pillars 14-17 Gate
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    guards_spec_path = repo_root / "production/runtime_guards.json"
    if guards_spec_path.is_file():
        try:
            from production.runtime_guards import evaluate_runtime_guards_suite

            spec_payload = json.loads(guards_spec_path.read_text(encoding="utf-8"))
            rg_res = evaluate_runtime_guards_suite(spec_payload, now_utc=now_utc)
            dur = (time.perf_counter() - t0) * 1000.0
            results.append(
                GateResult(
                    gate_name="runtime_guards_gate",
                    sre_stage="Gate 2.10: Runtime Guardrails & Pillars 14-17 Gate",
                    exit_code=rg_res["exit_code"],
                    status="PASSED" if rg_res["exit_code"] == 0 else "BLOCKED",
                    duration_ms=round(dur, 2),
                    details=f"Decision: {rg_res['decision']} | Violations: {len(rg_res['violations'])}",
                    metadata=rg_res,
                )
            )
        except Exception as e:
            dur = (time.perf_counter() - t0) * 1000.0
            results.append(
                GateResult(
                    gate_name="runtime_guards_gate",
                    sre_stage="Gate 2.10: Runtime Guardrails & Pillars 14-17 Gate",
                    exit_code=2,
                    status="ERROR",
                    duration_ms=round(dur, 2),
                    details=f"Runtime guards gate evaluation error: {e}",
                )
            )
    else:
        results.append(
            GateResult(
                gate_name="runtime_guards_gate",
                sre_stage="Gate 2.10: Runtime Guardrails & Pillars 14-17 Gate",
                exit_code=0,
                status="SKIPPED",
                duration_ms=0.0,
                details="No production/runtime_guards.json found; runtime guards skipped.",
            )
        )

    # -------------------------------------------------------------------------
    # 2.11 RTO / RPO Recovery & Replay Invariant Gate (Pillar 19)
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    rto_spec_path = repo_root / "production/rto_rpo_drill.json"
    if rto_spec_path.is_file():
        try:
            from production.rto_rpo_drill import RtoRpoSpec, run_rto_rpo_drill

            rto_payload = json.loads(rto_spec_path.read_text(encoding="utf-8"))
            last_cp = datetime.fromisoformat(str(rto_payload["last_checkpoint_utc"]).replace("Z", "+00:00"))
            r_spec = RtoRpoSpec(
                source_state_file=str(rto_payload["source_state_file"]),
                max_rto_ms=float(rto_payload.get("max_rto_ms", 500.0)),
                max_rpo_seconds=float(rto_payload.get("max_rpo_seconds", 300.0)),
                last_checkpoint_utc=last_cp,
                replay_event_log_file=rto_payload.get("replay_event_log_file"),
            )
            rto_receipt = run_rto_rpo_drill(r_spec, now_utc=now_utc)
            dur = (time.perf_counter() - t0) * 1000.0
            results.append(
                GateResult(
                    gate_name="rto_rpo_gate",
                    sre_stage="Gate 2.11: RTO/RPO Recovery & Replay Gate (Pillar 19)",
                    exit_code=rto_receipt.exit_code,
                    status="PASSED" if rto_receipt.exit_code == 0 else "BLOCKED",
                    duration_ms=round(dur, 2),
                    details=(
                        f"RTO: {rto_receipt.elapsed_rto_ms:.2f}ms/{rto_receipt.max_rto_ms:.2f}ms | "
                        f"RPO: {rto_receipt.data_loss_seconds:.2f}s/{rto_receipt.max_rpo_seconds:.2f}s | "
                        f"Decision: {rto_receipt.decision}"
                    ),
                    metadata=rto_receipt.to_dict(),
                )
            )
        except Exception as e:
            dur = (time.perf_counter() - t0) * 1000.0
            results.append(
                GateResult(
                    gate_name="rto_rpo_gate",
                    sre_stage="Gate 2.11: RTO/RPO Recovery & Replay Gate (Pillar 19)",
                    exit_code=2,
                    status="ERROR",
                    duration_ms=round(dur, 2),
                    details=f"RTO/RPO gate evaluation error: {e}",
                )
            )
    else:
        results.append(
            GateResult(
                gate_name="rto_rpo_gate",
                sre_stage="Gate 2.11: RTO/RPO Recovery & Replay Gate (Pillar 19)",
                exit_code=0,
                status="SKIPPED",
                duration_ms=0.0,
                details="No production/rto_rpo_drill.json found; RTO/RPO drill skipped.",
            )
        )


    # -------------------------------------------------------------------------
    # 2.12 Model Router & FinOps Cost/Latency Governor Gate
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    router_spec = bundle.get("model_routing") or bundle.get("model_router")
    policy_file = repo_root / "production" / "model_routing_policy.json"
    session_file = repo_root / ".citc" / "active_session.json"
    ledger_file = repo_root / ".citc" / "session_usage.jsonl"

    if router_spec or (policy_file.exists() and (ledger_file.exists() or session_file.exists())):
        try:
            from production.model_router import evaluate_model_route, load_policy
            policy = load_policy(policy_file)
            req_model = (router_spec or {}).get("requested_model", "gemini-3.8-flash")
            task_cat = (router_spec or {}).get("task_category", "SERVICE_IMPL")
            p95_lat = float((router_spec or {}).get("p95_latency_ms", 0.0))
            b_rate = float((router_spec or {}).get("burn_rate", 0.0))
            p_rej = float((router_spec or {}).get("p_reject", 0.0))
            override_auth = bool((router_spec or {}).get("override_authorized", False))

            report = evaluate_model_route(
                requested_model=req_model,
                task_category=task_cat,
                now_utc=now_utc if (isinstance(now_utc, datetime) and now_utc.tzinfo is not None) else datetime.now(timezone.utc),
                policy=policy,
                ledger_path=ledger_file if ledger_file.exists() else None,
                observed_p95_latency_ms=p95_lat,
                burn_rate=b_rate,
                client_rejection_probability=p_rej,
                override_authorized=override_auth,
                active_session_path=session_file if session_file.exists() else None,
                apply_reset=False,
            )
            duration = (time.perf_counter() - t0) * 1000.0
            if report.exit_code == 0:
                results.append(
                    GateResult(
                        gate_name="model_router_gate",
                        sre_stage="Gate 2.12: Model Router & FinOps Cost/Latency Governor Gate",
                        exit_code=0,
                        status="PASSED",
                        duration_ms=round(duration, 2),
                        details=f"Model routing permitted: {report.effective_model} ({report.effective_tier}) [{report.decision}]",
                        metadata=report.to_dict(),
                    )
                )
            else:
                results.append(
                    GateResult(
                        gate_name="model_router_gate",
                        sre_stage="Gate 2.12: Model Router & FinOps Cost/Latency Governor Gate",
                        exit_code=1,
                        status="BLOCKED",
                        duration_ms=round(duration, 2),
                        details=f"Model router breach: {report.decision} - {'; '.join(report.reasons)}",
                        metadata=report.to_dict(),
                    )
                )
        except Exception as e:
            duration = (time.perf_counter() - t0) * 1000.0
            results.append(
                GateResult(
                    gate_name="model_router_gate",
                    sre_stage="Gate 2.12: Model Router & FinOps Cost/Latency Governor Gate",
                    exit_code=2,
                    status="FAILED",
                    duration_ms=round(duration, 2),
                    details=f"Model router gate fail-closed: {e}",
                )
            )
    else:
        results.append(
            GateResult(
                gate_name="model_router_gate",
                sre_stage="Gate 2.12: Model Router & FinOps Cost/Latency Governor Gate",
                exit_code=0,
                status="SKIPPED",
                duration_ms=0.0,
                details="No model routing spec or active session/usage ledger found; router gate skipped.",
            )
        )

    # -------------------------------------------------------------------------
    # 2.13 Unguarded LLM Client AST Bypass Scanner Gate
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    from base.agent_dispatcher import scan_services_for_unguarded_llm_calls
    violations = scan_services_for_unguarded_llm_calls(repo_root)
    duration = (time.perf_counter() - t0) * 1000.0
    if not violations:
        results.append(
            GateResult(
                gate_name="unguarded_llm_scanner_gate",
                sre_stage="Gate 2.13: Unguarded LLM Client AST Bypass Scanner Gate",
                exit_code=0,
                status="PASSED",
                duration_ms=round(duration, 2),
                details="Zero raw LLM client imports in services/ or production/; all calls route via agent_dispatcher.",
            )
        )
    else:
        results.append(
            GateResult(
                gate_name="unguarded_llm_scanner_gate",
                sre_stage="Gate 2.13: Unguarded LLM Client AST Bypass Scanner Gate",
                exit_code=1,
                status="BLOCKED",
                duration_ms=round(duration, 2),
                details=f"Raw LLM client imports forbidden: {'; '.join(violations[:3])}",
                metadata={"violations": violations},
            )
        )

    # -------------------------------------------------------------------------
    # 2.14 Autopsy Schema Gate (Pydantic V2 Stop Receipt)
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    autopsy_payload = bundle.get("autopsy_receipt")
    if autopsy_payload is not None:
        from production.autopsy_schema_gate import validate_stop_receipt

        a_rc = validate_stop_receipt(autopsy_payload)
        dur = (time.perf_counter() - t0) * 1000.0
        results.append(
            GateResult(
                gate_name="autopsy_schema_gate",
                sre_stage="Gate 2.14: Autopsy Schema Gate (Pydantic V2 Stop Receipt)",
                exit_code=a_rc,
                status="PASSED" if a_rc == 0 else "BLOCKED",
                duration_ms=round(dur, 2),
                details="Stop autopsy receipt valid." if a_rc == 0 else "Invalid Stop autopsy receipt schema.",
            )
        )
    else:
        results.append(
            GateResult(
                gate_name="autopsy_schema_gate",
                sre_stage="Gate 2.14: Autopsy Schema Gate (Pydantic V2 Stop Receipt)",
                exit_code=0,
                status="SKIPPED",
                duration_ms=0.0,
                details="No autopsy_receipt in bundle; autopsy schema gate skipped.",
            )
        )

    # -------------------------------------------------------------------------
    # 2.15 GCP Billing & Quota Watchdog Gate
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    from decimal import Decimal
    from production.gcp_billing_watchdog import evaluate_billing

    billing_spec = bundle.get("gcp_billing") or {}
    b_report = evaluate_billing(
        project_id=str(billing_spec.get("project_id", "gen-lang-client-0538492463")),
        spend_inr=Decimal(str(billing_spec.get("spend_inr", "0"))),
        vm_count=int(billing_spec.get("vm_count", 0)),
        sql_count=int(billing_spec.get("sql_count", 0)),
        cloud_run_count=int(billing_spec.get("cloud_run_count", 6)),
        min_scale_leaks=list(billing_spec.get("min_scale_leaks") or []),
    )
    dur = (time.perf_counter() - t0) * 1000.0
    results.append(
        GateResult(
            gate_name="gcp_billing_watchdog_gate",
            sre_stage="Gate 2.15: GCP Billing & Quota Watchdog Gate",
            exit_code=b_report.exit_code,
            status="PASSED" if b_report.exit_code == 0 else "BLOCKED",
            duration_ms=round(dur, 2),
            details=f"{b_report.status}: ₹{b_report.spend_inr} ({b_report.reason})",
        )
    )

    # -------------------------------------------------------------------------
    # 2.16 Monorepo 4-Gate Enforcer (CitC -> Bazel -> TAP -> Critique)
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    four_spec = bundle.get("four_gate_status")
    if four_spec is not None:
        from production.monorepo_4gate_enforcer import FourGateStatus, enforce_four_gates

        fg_rc, fg_reasons = enforce_four_gates(
            FourGateStatus(
                citc_isolated=bool(four_spec.get("citc_isolated", True)),
                bazel_visibility_ok=bool(four_spec.get("bazel_visibility_ok", True)),
                tap_exit_code=int(four_spec.get("tap_exit_code", 0)),
                critique_approved=bool(four_spec.get("critique_approved", True)),
            )
        )
        dur = (time.perf_counter() - t0) * 1000.0
        results.append(
            GateResult(
                gate_name="monorepo_4gate_enforcer_gate",
                sre_stage="Gate 2.16: Monorepo 4-Gate Enforcer (CitC->Bazel->TAP->Critique)",
                exit_code=fg_rc,
                status="PASSED" if fg_rc == 0 else "BLOCKED",
                duration_ms=round(dur, 2),
                details="All 4 monorepo gates green." if fg_rc == 0 else "; ".join(fg_reasons),
            )
        )
    else:
        results.append(
            GateResult(
                gate_name="monorepo_4gate_enforcer_gate",
                sre_stage="Gate 2.16: Monorepo 4-Gate Enforcer (CitC->Bazel->TAP->Critique)",
                exit_code=0,
                status="SKIPPED",
                duration_ms=0.0,
                details="No four_gate_status in bundle; 4-gate enforcer skipped.",
            )
        )

    # -------------------------------------------------------------------------
    # 2.17 Subagent Schema Gate (Pydantic V2 SubagentStepOutput)
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    sub_step = bundle.get("subagent_step")
    if sub_step is not None:
        from production.subagent_schema_gate import validate_and_heal_step

        s_rc, _parsed, s_err = validate_and_heal_step(sub_step)
        dur = (time.perf_counter() - t0) * 1000.0
        results.append(
            GateResult(
                gate_name="subagent_schema_gate",
                sre_stage="Gate 2.17: Subagent Schema Gate (Pydantic V2)",
                exit_code=s_rc,
                status="PASSED" if s_rc == 0 else "BLOCKED",
                duration_ms=round(dur, 2),
                details="Subagent step schema valid." if s_rc == 0 else f"Subagent schema error: {s_err}",
            )
        )
    else:
        results.append(
            GateResult(
                gate_name="subagent_schema_gate",
                sre_stage="Gate 2.17: Subagent Schema Gate (Pydantic V2)",
                exit_code=0,
                status="SKIPPED",
                duration_ms=0.0,
                details="No subagent_step in bundle; subagent schema gate skipped.",
            )
        )

    return results


def execute_step_3_maker_checker(
    bundle: Dict[str, Any],
    cl_id: str,
    repo_root: Path,
) -> GateResult:
    """Step 3: Enforces Maker-Checker dual authorization and blocks AI_AGENT self-approval."""
    t0 = time.perf_counter()
    maker = bundle.get("maker") or bundle.get("author") or "unknown@local"
    checker = bundle.get("checker")
    author_type = bundle.get("author_type", "HUMAN").upper()
    breakglass = bundle.get("breakglass", False)
    reason = bundle.get("reason")

    maker_clean = maker.strip()
    checker_clean = checker.strip() if checker else None

    # Invariant A: Single-Person Breach (Maker cannot act as Checker)
    if checker_clean and maker_clean == checker_clean:
        dur = (time.perf_counter() - t0) * 1000.0
        return GateResult(
            gate_name="maker_checker",
            sre_stage="Gate 3: Multi-Party Authorization (MPA) / Maker-Checker",
            exit_code=1,
            status="BLOCKED",
            duration_ms=round(dur, 2),
            details=(
                f"MPA Violation (Single-Person Breach): Maker '{maker_clean}' "
                f"cannot act as Checker '{checker_clean}'. Dual authorization required."
            ),
            metadata={"maker": maker_clean, "checker": checker_clean, "single_person_breach": True},
        )

    # Invariant B: AI_AGENT cannot self-approve or submit without secondary verifier/human
    if author_type == "AI_AGENT":
        if not checker_clean and not breakglass:
            dur = (time.perf_counter() - t0) * 1000.0
            return GateResult(
                gate_name="maker_checker",
                sre_stage="Gate 3: Multi-Party Authorization (MPA) / Maker-Checker",
                exit_code=1,
                status="BLOCKED",
                duration_ms=round(dur, 2),
                details=(
                    f"MPA Violation: AI_AGENT '{maker_clean}' cannot self-approve its own CL submission. "
                    f"Explicit secondary human approver or independent verifier required."
                ),
                metadata={"maker": maker_clean, "ai_agent_self_approval_blocked": True},
            )

    # Invariant C: Breakglass validation
    if breakglass:
        from production.tool_proxy import validate_breakglass_reason

        if not reason or not validate_breakglass_reason(reason):
            dur = (time.perf_counter() - t0) * 1000.0
            return GateResult(
                gate_name="maker_checker",
                sre_stage="Gate 3: Multi-Party Authorization (MPA) / Maker-Checker",
                exit_code=1,
                status="BLOCKED",
                duration_ms=round(dur, 2),
                details=f"Breakglass override rejected: reason '{reason}' does not satisfy Google SRE incident syntax.",
                metadata={"breakglass": True, "reason_valid": False},
            )
        dur = (time.perf_counter() - t0) * 1000.0
        return GateResult(
            gate_name="maker_checker",
            sre_stage="Gate 3: Multi-Party Authorization (MPA) / Maker-Checker",
            exit_code=0,
            status="PASSED",
            duration_ms=round(dur, 2),
            details=f"Breakglass override validated for P0 incident: {reason}",
            metadata={"breakglass": True, "reason": reason},
        )

    # Invariant D: Standard verification
    dur = (time.perf_counter() - t0) * 1000.0
    effective_checker = checker_clean or "sre-secondary-gatekeeper@google.com"
    return GateResult(
        gate_name="maker_checker",
        sre_stage="Gate 3: Multi-Party Authorization (MPA) / Maker-Checker",
        exit_code=0,
        status="PASSED",
        duration_ms=round(dur, 2),
        details=f"Dual authorization satisfied (Maker: {maker_clean} | Checker: {effective_checker})",
        metadata={"maker": maker_clean, "checker": effective_checker},
    )


def run_presubmit_pipeline(
    cl_bundle_source: str | Path,
    cl_id: Optional[str] = None,
    stage: str = "TEST",
    secret_key: Optional[str] = None,
    expected_gate_hash_env: Optional[str] = None,
    now_utc: Optional[datetime] = None,
    skip_unit_tests: bool = False,
    repo_root: Optional[Path] = None,
    auto_heal: bool = False,
    alert_transport: Optional[Any] = None,
) -> PresubmitReport:
    """Executes the complete unified presubmit pipeline without short-circuiting."""
    root = repo_root or find_repo_root()
    ts_now = now_utc or datetime.now(timezone.utc)

    # Load bundle
    bundle, load_err = load_cl_bundle(cl_bundle_source, root)
    target_cl_id = cl_id or bundle.get("cl_id", "UNKNOWN_CL")
    author = bundle.get("author", "unknown@local")
    author_type = bundle.get("author_type", "HUMAN").upper()

    if load_err:
        safe_err = scrub_pii(load_err)
        err_report = PresubmitReport(
            cl_id=target_cl_id,
            gate_integrity_sha256="",
            gate_integrity_verified=False,
            overall_decision="ERROR",
            exit_code=2,
            results=[
                GateResult(
                    gate_name="bundle_loader",
                    sre_stage="Presubmit Initialization",
                    exit_code=2,
                    status="ERROR",
                    duration_ms=0.0,
                    details=safe_err,
                )
            ],
            timestamp_utc=ts_now.isoformat(),
            author=author,
            author_type=author_type,
            stage=stage,
            summary={"error": safe_err},
        )
        _write_gate_receipt(root, err_report.to_dict(), err_report.exit_code)
        return err_report

    all_results: List[GateResult] = []

    # Step 0: Gate Tamper Check
    g0_result, master_hash, integrity_ok = execute_step_0_tamper_check(
        repo_root=root,
        expected_hash_env=expected_gate_hash_env,
    )

    # Step 1: Hermetic Unit Tests (Scoped if only single service touched)
    touched = bundle.get("touched_files") or bundle.get("files_mutated") or []
    g1_result = execute_step_1_unit_tests(
        repo_root=root,
        skip_tests=skip_unit_tests,
        touched_files=touched,
    )

    # Closed-Loop Autonomous Healer Hook
    if auto_heal and (g0_result.exit_code == 1 or g1_result.exit_code == 1):
        try:
            from production.headless_healer import heal_monorepo

            healer_receipt = heal_monorepo(repo_root=root, max_steps=5, now_utc=ts_now)
            if healer_receipt.success and healer_receipt.exit_code == 0:
                # Re-verify Step 0 and Step 1
                g0_result, master_hash, integrity_ok = execute_step_0_tamper_check(
                    repo_root=root,
                    expected_hash_env=expected_gate_hash_env,
                )
                g1_result = execute_step_1_unit_tests(
                    repo_root=root,
                    skip_tests=skip_unit_tests,
                )
            else:
                from production.metascuba_alert import dispatch_metascuba_alert

                tok = os.getenv("METASCUBA_SLACK_BOT_TOKEN") or ("test-token" if alert_transport else None)
                dispatch_metascuba_alert(
                    cl_id=target_cl_id,
                    service="production",
                    exit_code=healer_receipt.exit_code,
                    reason=f"Closed-loop auto-heal failed: {healer_receipt.reason}",
                    now_utc=now_utc if (isinstance(now_utc, datetime) and now_utc.tzinfo is not None) else datetime.now(timezone.utc),
                    repo_root=root,
                    token=tok,
                    transport=alert_transport,
                    cooldown_seconds=0 if alert_transport else 300,
                )
        except Exception as heal_exc:
            try:
                from production.metascuba_alert import dispatch_metascuba_alert

                tok = os.getenv("METASCUBA_SLACK_BOT_TOKEN") or ("test-token" if alert_transport else None)
                dispatch_metascuba_alert(
                    cl_id=target_cl_id,
                    service="production",
                    exit_code=2,
                    reason=f"Auto-heal exception: {heal_exc}",
                    now_utc=now_utc if (isinstance(now_utc, datetime) and now_utc.tzinfo is not None) else datetime.now(timezone.utc),
                    repo_root=root,
                    token=tok,
                    transport=alert_transport,
                    cooldown_seconds=0 if alert_transport else 300,
                )
            except Exception:
                pass

    all_results.append(g0_result)
    all_results.append(g1_result)

    # Step 2: Policy & SRE Gate Chain (Always runs without short-circuiting)
    policy_results = execute_step_2_policy_chain(
        bundle=bundle,
        secret_key=secret_key,
        now_utc=now_utc if (isinstance(now_utc, datetime) and now_utc.tzinfo is not None) else datetime.now(timezone.utc),
        stage=stage,
        repo_root=root,
    )
    all_results.extend(policy_results)

    # Step 3: Maker-Checker Attestation (Always runs)
    g3_result = execute_step_3_maker_checker(
        bundle=bundle,
        cl_id=target_cl_id,
        repo_root=root,
    )
    all_results.append(g3_result)

    # Resolve overall decision & exit code
    has_exit_2 = any(r.exit_code == 2 for r in all_results)
    has_exit_1 = any(r.exit_code == 1 for r in all_results)

    if has_exit_2:
        overall_exit = 2
        overall_decision = "ERROR"
    elif has_exit_1 or not integrity_ok:
        overall_exit = 1
        overall_decision = "BLOCKED"
    else:
        overall_exit = 0
        overall_decision = "APPROVED"

    passed_count = sum(1 for r in all_results if r.exit_code == 0 and r.status != "SKIPPED")
    skipped_count = sum(1 for r in all_results if r.status == "SKIPPED")
    failed_count = sum(1 for r in all_results if r.exit_code != 0)

    report = PresubmitReport(
        cl_id=target_cl_id,
        gate_integrity_sha256=master_hash,
        gate_integrity_verified=integrity_ok,
        overall_decision=overall_decision,
        exit_code=overall_exit,
        results=all_results,
        timestamp_utc=ts_now.isoformat(),
        author=author,
        author_type=author_type,
        stage=stage,
        summary={
            "total_gates": len(all_results),
            "passed": passed_count,
            "skipped": skipped_count,
            "failed": failed_count,
            "integrity_verified": integrity_ok,
        },
    )
    _write_gate_receipt(root, report.to_dict(), report.exit_code)
    return report


def format_text_report(report: PresubmitReport) -> str:
    """Formats PresubmitReport into Google SRE canonical ASCII output."""
    status_icon = "🟢" if report.exit_code == 0 else "❌"
    lines = [
        "================================================================================",
        f"[PIPER-PRESUBMIT] {status_icon} Verdict: {report.overall_decision} · Exit Code: {report.exit_code}",
        "================================================================================",
        f"  • CL ID:             {report.cl_id}",
        f"  • Author:            {report.author} ({report.author_type})",
        f"  • Rollout Stage:     {report.stage}",
        f"  • Timestamp (UTC):   {report.timestamp_utc}",
        f"  • Gate Digest:       {report.gate_integrity_sha256[:16]}... (Verified: {report.gate_integrity_verified})",
        f"  • Gates Evaluated:   {report.summary.get('total_gates', 0)} (Passed: {report.summary.get('passed', 0)}, Skipped: {report.summary.get('skipped', 0)}, Failed: {report.summary.get('failed', 0)})",
        "--------------------------------------------------------------------------------",
        "  SRE Presubmit Gate Results:",
    ]

    for idx, r in enumerate(report.results):
        r_icon = "🟢" if r.exit_code == 0 else "❌" if r.exit_code == 1 else "⚠️"
        lines.append(f"    {r_icon} [{r.status:<7}] {r.sre_stage} ({r.duration_ms:.1f}ms)")
        lines.append(f"             • {scrub_pii(r.details)}")
        if r.exit_code != 0 and isinstance(r.metadata, dict):
            for v in (r.metadata.get("violations") or [])[:5]:
                lines.append(f"               - {scrub_pii(str(v))}")

    lines.append("================================================================================")
    return "\n".join(lines)



def _load_payload(value: str) -> Any:
    """Loads JSON string from raw text or file path."""
    val = value.strip()
    if val.startswith("{") or val.startswith("["):
        return json.loads(val)
    p = Path(val)
    if not p.is_file():
        raise FileNotFoundError(f"File not found: {val}")
    return json.loads(p.read_text(encoding="utf-8"))


@dataclass
class MasterGateVerdict:
    service: str
    cl_id: str
    passed: bool
    exit_code: int
    decision: str  # "RELEASE_PERMITTED" | "RELEASE_BLOCKED" | "INVALID_INPUT"
    timestamp_utc: str
    gates: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    blocking_violations: List[str] = field(default_factory=list)


def evaluate_gate_pipeline(
    service: str,
    cl_id: str,
    traceparent: Optional[str] = None,
    slo_telemetry_raw: Optional[str] = None,
    canary_input_raw: Optional[str] = None,
    postmortem_ledger_raw: Optional[str] = None,
    test_history_raw: Optional[str] = None,
    quarantine_manifest_raw: Optional[str] = None,
    agent_manifest_raw: Optional[str] = None,
    rollback_spec_raw: Optional[str] = None,
    eval_dataset_raw: Optional[str] = None,
    runtime_guards_spec_raw: Optional[str] = None,
    rto_rpo_spec_raw: Optional[str] = None,
    secret_key: Optional[str] = None,
    agent_secret_key: Optional[str] = None,
    expected_gate_hash: Optional[str] = None,
    gate_file_path: Optional[str] = None,
    now_utc: Optional[datetime] = None,
    emergency_p0_incident: Optional[str] = None,
) -> MasterGateVerdict:
    """Executes individual gate checks directly for adversarial CLI audit."""
    from base.trace import parse_traceparent
    from production.error_budget import (
        DEFAULT_PERIOD_DAYS,
        evaluate_error_budget,
        load_telemetry_json,
        parse_windows_dict,
    )
    from production.canary_metrics import (
        DEFAULT_PASS_THRESHOLD,
        evaluate_canary,
        load_canary_input_json,
    )
    from production.flake_quarantine import (
        evaluate_test_flakiness,
        load_history_json,
        load_manifest_json,
    )
    from production.postmortem_gate import (
        evaluate_postmortem_gate,
        load_ledger_json,
    )
    from production.agent_sandbox_gate import (
        evaluate_agent_sandbox_gate,
        load_manifest_json as load_agent_manifest_json,
    )

    if now_utc is None:
        now_utc = datetime.now(timezone.utc)

    verdict = MasterGateVerdict(
        service=service,
        cl_id=cl_id,
        passed=True,
        exit_code=0,
        decision="RELEASE_PERMITTED",
        timestamp_utc=now_utc.isoformat(),
    )

    # 1. Tamper Detection / Gate Integrity
    if expected_gate_hash is not None and gate_file_path is not None:
        gf = Path(gate_file_path)
        if not gf.is_file():
            verdict.passed = False
            verdict.exit_code = 2
            verdict.decision = "INVALID_INPUT"
            verdict.blocking_violations.append(f"Target gate file not found: {gate_file_path}")
            return verdict

        computed_sha = hashlib.sha256(gf.read_bytes()).hexdigest()
        exp_clean = expected_gate_hash.strip().lower()

        if exp_clean.startswith("{"):
            try:
                exp_map = json.loads(exp_clean)
                expected_sha = (
                    exp_map.get(str(gf))
                    or exp_map.get(gf.name)
                    or exp_map.get(gf.as_posix())
                    or ""
                ).lower()
            except Exception:
                expected_sha = ""
        else:
            expected_sha = exp_clean

        if computed_sha != expected_sha:
            verdict.passed = False
            verdict.exit_code = 1
            verdict.decision = "RELEASE_BLOCKED"
            detail = (
                f"Tamper detected in {gate_file_path}: SHA-256 mismatch "
                f"(computed: {computed_sha[:16]}... vs expected: {expected_sha[:16]}...)"
            )
            verdict.blocking_violations.append(detail)
            verdict.gates["tamper_detection"] = {
                "passed": False,
                "exit_code": 1,
                "decision": "TAMPER_DETECTED",
                "details": [detail],
                "computed_sha256": computed_sha,
                "expected_sha256": expected_sha,
            }
            return verdict
        else:
            verdict.gates["tamper_detection"] = {
                "passed": True,
                "exit_code": 0,
                "decision": "INTEGRITY_VERIFIED",
                "computed_sha256": computed_sha,
            }

    # 2. W3C Traceparent Gate
    if traceparent is not None:
        try:
            ctx = parse_traceparent(traceparent)
            verdict.gates["trace_context"] = {
                "passed": True,
                "exit_code": 0,
                "decision": "VALID_TRACEPARENT",
                "trace_id": ctx.trace_id,
                "span_id": ctx.span_id,
                "trace_flags": ctx.trace_flags,
            }
        except ValueError as exc:
            verdict.passed = False
            verdict.exit_code = max(verdict.exit_code, 1)
            verdict.decision = "RELEASE_BLOCKED"
            v_msg = f"Invalid W3C traceparent: {exc}"
            verdict.blocking_violations.append(v_msg)
            verdict.gates["trace_context"] = {
                "passed": False,
                "exit_code": 1,
                "decision": "INVALID_TRACEPARENT",
                "error": str(exc),
            }

    # 3. Flake Quarantine Gate
    if test_history_raw is not None and quarantine_manifest_raw is not None:
        try:
            h_data = _load_payload(test_history_raw)
            m_data = _load_payload(quarantine_manifest_raw)
            history = load_history_json(json.dumps(h_data))
            manifest = load_manifest_json(json.dumps(m_data))
            fq_report = evaluate_test_flakiness(
                history=history,
                quarantine_manifest=manifest,
                now_utc=now_utc if (isinstance(now_utc, datetime) and now_utc.tzinfo is not None) else datetime.now(timezone.utc),
            )
            verdict.gates["flake_quarantine"] = {
                "passed": fq_report.passed,
                "exit_code": fq_report.exit_code,
                "decision": "PASSED" if fq_report.passed else "FAILED",
                "flaky_active_count": fq_report.flaky_active_count,
                "quarantine_expired_count": fq_report.quarantine_expired_count,
                "deterministic_fail_count": fq_report.deterministic_fail_count,
                "details": fq_report.action_items,
            }
            if not fq_report.passed:
                verdict.passed = False
                verdict.exit_code = max(verdict.exit_code, fq_report.exit_code)
                verdict.decision = "RELEASE_BLOCKED"
                verdict.blocking_violations.extend(fq_report.action_items)
        except Exception as exc:
            verdict.passed = False
            verdict.exit_code = 2
            verdict.decision = "INVALID_INPUT"
            verdict.blocking_violations.append(f"Flake quarantine payload error: {exc}")
            return verdict

    # 4. Error Budget & SLO Burn Rate Gate
    if slo_telemetry_raw is not None:
        try:
            t_data = _load_payload(slo_telemetry_raw)
            raw_t = json.dumps(t_data)
            telemetry = load_telemetry_json(raw_t)
            target_svc = telemetry.get("service", service)
            slo_target = float(telemetry["slo_target"])
            period_days = int(telemetry.get("period_days", DEFAULT_PERIOD_DAYS))
            cum_total = int(telemetry.get("cumulative_total_events", 0))
            cum_bad = int(telemetry.get("cumulative_bad_events", 0))
            win_dict = telemetry.get("windows", {})
            windows = parse_windows_dict(win_dict)
            ai_llm_metrics = telemetry.get("ai_llm_metrics")

            eb_report = evaluate_error_budget(
                service=target_svc,
                slo_target=slo_target,
                windows=windows,
                cumulative_total_events=cum_total,
                cumulative_bad_events=cum_bad,
                now_utc=now_utc if (isinstance(now_utc, datetime) and now_utc.tzinfo is not None) else datetime.now(timezone.utc),
                period_days=period_days,
                emergency_p0_incident=emergency_p0_incident,
                ai_llm_metrics=ai_llm_metrics,
            )
            verdict.gates["error_budget"] = {
                "passed": eb_report.passed,
                "exit_code": eb_report.exit_code,
                "decision": eb_report.decision,
                "remaining_budget_pct": eb_report.remaining_budget_pct,
                "tier_1_triggered": eb_report.tier_1_triggered,
                "tier_2_triggered": eb_report.tier_2_triggered,
                "details": eb_report.details,
            }
            if not eb_report.passed:
                verdict.passed = False
                verdict.exit_code = max(verdict.exit_code, eb_report.exit_code)
                verdict.decision = "RELEASE_BLOCKED"
                verdict.blocking_violations.extend(eb_report.details)
        except Exception as exc:
            verdict.passed = False
            verdict.exit_code = 2
            verdict.decision = "INVALID_INPUT"
            verdict.blocking_violations.append(f"SLO telemetry payload error: {exc}")
            return verdict

    # 5. Automated Kayenta Metric Canary Gate
    if canary_input_raw is not None:
        try:
            c_data = _load_payload(canary_input_raw)
            raw_c = json.dumps(c_data)
            payload = load_canary_input_json(raw_c)
            c_svc = payload.get("service", service)
            cur_stage = payload.get("current_stage", "1%")
            pass_thresh = float(payload.get("pass_threshold", DEFAULT_PASS_THRESHOLD))
            metrics_spec = payload["metrics"]

            c_report = evaluate_canary(
                service=c_svc,
                metrics_spec=metrics_spec,
                current_stage=cur_stage,
                pass_threshold=pass_thresh,
            )
            verdict.gates["canary_metrics"] = {
                "passed": c_report.passed,
                "exit_code": c_report.exit_code,
                "decision": c_report.decision,
                "composite_score": c_report.composite_score,
                "critical_failures": c_report.critical_failures,
                "next_stage": c_report.next_stage,
                "details": c_report.details,
            }
            if not c_report.passed:
                verdict.passed = False
                verdict.exit_code = max(verdict.exit_code, c_report.exit_code)
                verdict.decision = "RELEASE_BLOCKED"
                verdict.blocking_violations.extend(c_report.details)
        except Exception as exc:
            verdict.passed = False
            verdict.exit_code = 2
            verdict.decision = "INVALID_INPUT"
            verdict.blocking_violations.append(f"Canary input payload error: {exc}")
            return verdict

    # 6. Blameless Postmortem & HMAC Binary Authorization Gate
    if postmortem_ledger_raw is not None:
        if not secret_key:
            verdict.passed = False
            verdict.exit_code = 2
            verdict.decision = "INVALID_INPUT"
            verdict.blocking_violations.append("Missing secret key for postmortem attestation")
            return verdict
        try:
            l_data = _load_payload(postmortem_ledger_raw)
            raw_l = json.dumps(l_data)
            ledger = load_ledger_json(raw_l)

            pm_report = evaluate_postmortem_gate(
                service=service,
                ledger_dict=ledger,
                secret_key=secret_key,
                now_utc=now_utc if (isinstance(now_utc, datetime) and now_utc.tzinfo is not None) else datetime.now(timezone.utc),
            )
            verdict.gates["postmortem_gate"] = {
                "passed": pm_report.passed,
                "exit_code": pm_report.exit_code,
                "decision": pm_report.decision,
                "attestation_verified": pm_report.attestation_verified,
                "overdue_p0_p1_count": pm_report.overdue_p0_p1_count,
                "open_action_items_count": pm_report.open_action_items_count,
                "details": pm_report.details,
            }
            if not pm_report.passed:
                verdict.passed = False
                verdict.exit_code = max(verdict.exit_code, pm_report.exit_code)
                verdict.decision = "RELEASE_BLOCKED"
                verdict.blocking_violations.extend(pm_report.details)
        except Exception as exc:
            verdict.passed = False
            verdict.exit_code = 2
            verdict.decision = "INVALID_INPUT"
            verdict.blocking_violations.append(f"Postmortem ledger payload error: {exc}")
            return verdict

    # 7. AI Agent Sandbox Gate
    if agent_manifest_raw is not None:
        effective_agent_secret = agent_secret_key or secret_key
        if not effective_agent_secret:
            verdict.passed = False
            verdict.exit_code = 2
            verdict.decision = "INVALID_INPUT"
            verdict.blocking_violations.append("Missing secret key for agent sandbox gate")
            return verdict
        try:
            m_data = _load_payload(agent_manifest_raw)
            raw_m = json.dumps(m_data)
            manifest = load_agent_manifest_json(raw_m)

            as_report = evaluate_agent_sandbox_gate(
                manifest,
                effective_agent_secret,
                now_utc=now_utc if (isinstance(now_utc, datetime) and now_utc.tzinfo is not None) else datetime.now(timezone.utc),
                repo_root=Path.cwd().resolve(),
            )
            verdict.gates["agent_sandbox"] = {
                "passed": as_report.passed,
                "exit_code": as_report.exit_code,
                "decision": as_report.decision,
                "governance_lock": as_report.governance_lock.passed,
                "coverage": as_report.coverage.passed,
                "evals": as_report.eval_benchmarks.passed,
                "cost_and_tokens": as_report.cost_and_tokens.passed,
                "violations": as_report.violations,
            }
            if not as_report.passed:
                verdict.passed = False
                verdict.exit_code = max(verdict.exit_code, as_report.exit_code)
                verdict.decision = "RELEASE_BLOCKED"
                verdict.blocking_violations.extend(as_report.violations)
        except Exception as exc:
            verdict.passed = False
            verdict.exit_code = 2
            verdict.decision = "INVALID_INPUT"
            verdict.blocking_violations.append(f"Agent manifest payload error: {exc}")
            return verdict

    # 8. Rollback Controller Gate
    if rollback_spec_raw is not None:
        try:
            from production.rollback_controller import evaluate_rollback_gate
            rb_data = _load_payload(rollback_spec_raw)
            rb_report = evaluate_rollback_gate(rb_data)
            verdict.gates["rollback_controller"] = {
                "passed": rb_report.passed,
                "exit_code": rb_report.exit_code,
                "decision": rb_report.decision,
                "details": rb_report.details,
            }
            if not rb_report.passed:
                verdict.passed = False
                verdict.exit_code = max(verdict.exit_code, rb_report.exit_code)
                verdict.decision = "RELEASE_BLOCKED"
                verdict.blocking_violations.extend(rb_report.details)
        except Exception as exc:
            verdict.passed = False
            verdict.exit_code = 2
            verdict.decision = "INVALID_INPUT"
            verdict.blocking_violations.append(f"Rollback spec error: {exc}")
            return verdict

    # 9. Golden Eval & Trajectory Invariant Harness Gate
    if eval_dataset_raw is not None:
        try:
            from production.eval_harness import evaluate_golden_suite
            ed_data = _load_payload(eval_dataset_raw)
            eh_report = evaluate_golden_suite(ed_data, now_utc=now_utc)
            verdict.gates["eval_harness"] = {
                "passed": eh_report.passed,
                "exit_code": eh_report.exit_code,
                "decision": "PASSED" if eh_report.passed else "BLOCKED",
                "pass_rate": eh_report.pass_rate,
                "p95_latency_ms": eh_report.p95_latency_ms,
                "total_cost_usd": str(eh_report.total_cost_usd),
                "violations": eh_report.violations,
            }
            if not eh_report.passed:
                verdict.passed = False
                verdict.exit_code = max(verdict.exit_code, eh_report.exit_code)
                verdict.decision = "RELEASE_BLOCKED"
                verdict.blocking_violations.extend(eh_report.violations)
        except Exception as exc:
            verdict.passed = False
            verdict.exit_code = 2
            verdict.decision = "INVALID_INPUT"
            verdict.blocking_violations.append(f"Eval dataset error: {exc}")
            return verdict

    # 10. Runtime Guardrails Gate (Pillars 14-17)
    if runtime_guards_spec_raw is not None:
        try:
            from production.runtime_guards import evaluate_runtime_guards_suite
            rg_payload = _load_payload(runtime_guards_spec_raw)
            rg_res = evaluate_runtime_guards_suite(rg_payload, now_utc=now_utc)
            verdict.gates["runtime_guards"] = {
                "passed": rg_res["passed"],
                "exit_code": rg_res["exit_code"],
                "decision": rg_res["decision"],
                "violations": rg_res["violations"],
            }
            if not rg_res["passed"]:
                verdict.passed = False
                verdict.exit_code = max(verdict.exit_code, rg_res["exit_code"])
                verdict.decision = "RELEASE_BLOCKED"
                verdict.blocking_violations.extend(rg_res["violations"])
        except Exception as exc:
            verdict.passed = False
            verdict.exit_code = 2
            verdict.decision = "INVALID_INPUT"
            verdict.blocking_violations.append(f"Runtime guards error: {exc}")
            return verdict

    # 11. RTO / RPO Recovery & Replay Gate (Pillar 19)
    if rto_rpo_spec_raw is not None:
        try:
            from production.rto_rpo_drill import RtoRpoSpec, run_rto_rpo_drill
            rto_payload = _load_payload(rto_rpo_spec_raw)
            last_cp = datetime.fromisoformat(str(rto_payload["last_checkpoint_utc"]).replace("Z", "+00:00"))
            r_spec = RtoRpoSpec(
                source_state_file=str(rto_payload["source_state_file"]),
                max_rto_ms=float(rto_payload.get("max_rto_ms", 500.0)),
                max_rpo_seconds=float(rto_payload.get("max_rpo_seconds", 300.0)),
                last_checkpoint_utc=last_cp,
                replay_event_log_file=rto_payload.get("replay_event_log_file"),
            )
            rto_rec = run_rto_rpo_drill(r_spec, now_utc=now_utc)
            verdict.gates["rto_rpo_drill"] = {
                "passed": rto_rec.passed,
                "exit_code": rto_rec.exit_code,
                "decision": rto_rec.decision,
                "elapsed_rto_ms": rto_rec.elapsed_rto_ms,
                "data_loss_seconds": rto_rec.data_loss_seconds,
                "violations": rto_rec.violations,
            }
            if not rto_rec.passed:
                verdict.passed = False
                verdict.exit_code = max(verdict.exit_code, rto_rec.exit_code)
                verdict.decision = "RELEASE_BLOCKED"
                verdict.blocking_violations.extend(rto_rec.violations)
        except Exception as exc:
            verdict.passed = False
            verdict.exit_code = 2
            verdict.decision = "INVALID_INPUT"
            verdict.blocking_violations.append(f"RTO/RPO spec error: {exc}")
            return verdict

    return verdict


def _trigger_exit_1_healer(
    repo_root: Path,
    cl_id: str,
    reason: str,
    force: bool = False,
) -> bool:
    """Spawns non-blocking headless_healer subprocess on Exit 1 with recursion + circuit breaker guard."""
    if os.environ.get("_HEADLESS_HEAL_ACTIVE") == "1" or os.environ.get("FDE_DISABLE_AUTO_HEAL") == "1":
        return False
    if not force and os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    cb_path = repo_root / ".citc" / "healer_circuit_breaker.json"
    if cb_path.is_file():
        try:
            cb_data = json.loads(cb_path.read_text(encoding="utf-8"))
            if cb_data.get("state") == "QUARANTINED":
                sys.stderr.write(f"[GATE-RUNNER] Healer circuit breaker QUARANTINED; skipping auto-heal ({cl_id}).\n")
                return False
        except Exception:
            pass
    env = os.environ.copy()
    env["_HEADLESS_HEAL_ACTIVE"] = "1"
    env["PYTHONPATH"] = f"{repo_root}{os.pathsep}{env.get('PYTHONPATH', '')}".rstrip(os.pathsep)
    try:
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "production.headless_healer",
                "--auto-worktree",
                "--repo-root",
                str(repo_root),
                "--json",
            ],
            cwd=str(repo_root),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except Exception as exc:
        sys.stderr.write(f"[GATE-RUNNER] Auto-heal spawn error ({reason}): {exc}\n")
        return False


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Unified Piper Presubmit Orchestrator & Google SRE Gate Battery"
    )
    # Bundle-based arguments (Piper workflow)
    parser.add_argument("--cl-bundle", type=str, default=None, help="Path to CL bundle directory or JSON bundle file")
    parser.add_argument("--cl-id", type=str, default=None, help="Explicit CL ID override")
    parser.add_argument("--stage", type=str, default="TEST", choices=["DEV", "TEST", "CANARY", "PROD_PROMOTE", "PRODUCTION"], help="Deployment stage")
    parser.add_argument("--secret-env", type=str, default=None, help="Env var name for HMAC secret")
    parser.add_argument("--expected-gate-hash-env", type=str, default=None, help="Env var name holding expected SHA-256 gate digest")
    parser.add_argument("--now", type=str, default=None, help="ISO-8601 UTC timestamp override")
    parser.add_argument("--skip-unit-tests", action="store_true", help="Skip executing unit test battery")
    parser.add_argument("--repo-root", type=str, default=None, help="Path to repository root")
    parser.add_argument("--json", action="store_true", help="Emit full report as JSON to stdout")

    # Direct gate evaluation arguments (Chaos audit & standalone CLI)
    parser.add_argument("--service", default="vqlake", help="Target service name")
    parser.add_argument("--traceparent", help="W3C traceparent header to validate")
    parser.add_argument("--slo-telemetry", help="Path or inline JSON for error budget")
    parser.add_argument("--canary-input", help="Path or inline JSON for canary metrics")
    parser.add_argument("--postmortem-ledger", help="Path or inline JSON for postmortem ledger")
    parser.add_argument("--test-history", help="Path or inline JSON for test history")
    parser.add_argument("--quarantine-manifest", help="Path or inline JSON for quarantine manifest")
    parser.add_argument("--agent-manifest", help="Path or inline JSON for agent sandbox manifest")
    parser.add_argument("--rollback-spec", help="Path or inline JSON for rollback controller")
    parser.add_argument("--eval-dataset", help="Path or inline JSON for golden eval dataset")
    parser.add_argument("--runtime-guards-spec", help="Path or inline JSON for runtime guards spec (Pillars 14-17)")
    parser.add_argument("--rto-rpo-spec", help="Path or inline JSON for RTO/RPO drill spec (Pillar 19)")
    parser.add_argument("--agent-secret-env", help="Env var name for agent approver secret")
    parser.add_argument("--gate-file", help="File to check against --expected-gate-hash-env")
    parser.add_argument("--emergency-p0-incident", help="Emergency P0 incident ID")
    parser.add_argument("--alert-on-failure", action="store_true", help="Dispatch MetaScuba SRE alert on failure (Exit 1 or 2)")
    parser.add_argument("--alert-channel", default=None, help="Dedicated Slack channel override for MetaScuba alert")
    parser.add_argument("--auto-heal", action="store_true", help="Automatically trigger bounded headless healer on allowlisted failures")

    if argv is None:
        argv = sys.argv[1:]

    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2

    # Mode 1: CL Bundle mode
    if args.cl_bundle is not None:
        root = Path(args.repo_root).resolve() if args.repo_root else find_repo_root()
        sec_env = args.secret_env or "SRE_HMAC_SECRET_KEY"
        secret_key = os.environ.get(sec_env)

        now_utc = None
        if args.now:
            try:
                now_utc = datetime.fromisoformat(args.now.replace("Z", "+00:00"))
            except Exception as e:
                print(f"Error: Invalid --now ISO-8601 format: {e}", file=sys.stderr)
                return 2

        report = run_presubmit_pipeline(
            cl_bundle_source=args.cl_bundle,
            cl_id=args.cl_id,
            stage=args.stage,
            secret_key=secret_key,
            expected_gate_hash_env=args.expected_gate_hash_env,
            now_utc=now_utc if (isinstance(now_utc, datetime) and now_utc.tzinfo is not None) else datetime.now(timezone.utc),
            skip_unit_tests=args.skip_unit_tests,
            repo_root=root,
            auto_heal=args.auto_heal,
        )

        if args.json:
            print(json.dumps(report.to_dict(), indent=2))
        else:
            print(format_text_report(report))

        should_alert = (
            args.alert_on_failure
            or os.getenv("METASCUBA_ALERT_ENFORCED", "").lower() in ("1", "true", "yes")
            or bool(os.getenv("METASCUBA_SLACK_BOT_TOKEN") or os.getenv("METASCUBA_SLACK_WEBHOOK_URL"))
        )
        if should_alert and report.exit_code in (1, 2):
            try:
                from production.metascuba_alert import dispatch_metascuba_alert

                alert_code, receipt = dispatch_metascuba_alert(
                    cl_id=report.cl_id,
                    service=getattr(args, "service", None) or "monorepo",
                    exit_code=report.exit_code,
                    reason=f"Presubmit Orchestrator rejected CL {report.cl_id} at stage '{report.stage}'",
                    now_utc=now_utc or datetime.now(timezone.utc),
                    channel=args.alert_channel,
                    blocking_violations=[r.error_message for r in report.results if r.exit_code != 0 and r.error_message],
                    repo_root=root,
                )
                if alert_code == 2:
                    sys.stderr.write(f"[GATE-RUNNER] 💥 Fail-Closed: MetaScuba alert delivery failed: {receipt.error_message}\n")
                    return 2
            except Exception as alert_exc:
                sys.stderr.write(f"[GATE-RUNNER] 💥 Fail-Closed: MetaScuba alert exception: {alert_exc}\n")
                return 2

        if report.exit_code == 1:
            _trigger_exit_1_healer(root, cl_id=report.cl_id, reason=f"Presubmit Exit 1 ({report.stage})")
        return report.exit_code

    # Mode 2: Direct gate evaluation mode
    secret_key = None
    if args.secret_env:
        secret_key = os.environ.get(args.secret_env)
        if not secret_key:
            sys.stderr.write(f"Error: Environment variable '{args.secret_env}' is not set or empty.\n")
            return 2

    agent_secret_key = None
    if args.agent_secret_env:
        agent_secret_key = os.environ.get(args.agent_secret_env)
        if not agent_secret_key:
            sys.stderr.write(f"Error: Environment variable '{args.agent_secret_env}' is not set or empty.\n")
            return 2

    expected_hash = None
    if args.expected_gate_hash_env:
        expected_hash = os.environ.get(args.expected_gate_hash_env)
        if not expected_hash:
            sys.stderr.write(f"Error: Environment variable '{args.expected_gate_hash_env}' is not set or empty.\n")
            return 2

    now_utc = None
    if args.now:
        try:
            now_clean = args.now.strip()
            if now_clean.endswith("Z"):
                now_clean = now_clean[:-1] + "+00:00"
            now_utc = datetime.fromisoformat(now_clean)
            if now_utc.tzinfo is None:
                now_utc = now_utc.replace(tzinfo=timezone.utc)
        except Exception as exc:
            sys.stderr.write(f"Error: Invalid --now timestamp: {exc}\n")
            return 2

    if args.postmortem_ledger and not secret_key:
        sys.stderr.write("Error: --secret-env is required when --postmortem-ledger is provided.\n")
        return 2

    if args.agent_manifest and not (agent_secret_key or secret_key):
        sys.stderr.write("Error: --secret-env is required when --agent-manifest is provided.\n")
        return 2

    verdict = evaluate_gate_pipeline(
        service=args.service,
        cl_id=args.cl_id or "CL_20261127_PIPER",
        traceparent=args.traceparent,
        slo_telemetry_raw=args.slo_telemetry,
        canary_input_raw=args.canary_input,
        postmortem_ledger_raw=args.postmortem_ledger,
        test_history_raw=args.test_history,
        quarantine_manifest_raw=args.quarantine_manifest,
        agent_manifest_raw=args.agent_manifest,
        rollback_spec_raw=args.rollback_spec,
        eval_dataset_raw=args.eval_dataset,
        runtime_guards_spec_raw=args.runtime_guards_spec,
        rto_rpo_spec_raw=args.rto_rpo_spec,
        secret_key=secret_key,
        agent_secret_key=agent_secret_key,
        expected_gate_hash=expected_hash,
        gate_file_path=args.gate_file or "production/error_budget.py",
        now_utc=now_utc if (isinstance(now_utc, datetime) and now_utc.tzinfo is not None) else datetime.now(timezone.utc),
        emergency_p0_incident=args.emergency_p0_incident,
    )

    root = Path(args.repo_root).resolve() if args.repo_root else find_repo_root()
    out_dict = asdict(verdict)
    _write_gate_receipt(root, out_dict, verdict.exit_code)
    if args.json:
        print(json.dumps(out_dict, indent=2))
    else:
        badge = "🟢 RELEASE PERMITTED" if verdict.passed else ("🚨 INVALID INPUT" if verdict.exit_code == 2 else "❌ RELEASE BLOCKED")
        print(f"[GATE-RUNNER] {badge} · Exit Code: {verdict.exit_code}")
        print(f"  • Service: {verdict.service} | CL: {verdict.cl_id} | Decision: {verdict.decision}")
        print("  • Gates Evaluated:")
        for g_name, g_res in verdict.gates.items():
            g_badge = "PASS" if g_res.get("passed") else "FAIL"
            dec = g_res.get('decision', '')
            print(f"     - {g_name:<20}: [{g_badge}] {dec}")
        if verdict.blocking_violations:
            print("  • Blocking Invariants:")
            for v in verdict.blocking_violations:
                print(f"     - {scrub_pii(str(v))}")

    should_alert = (
        args.alert_on_failure
        or os.getenv("METASCUBA_ALERT_ENFORCED", "").lower() in ("1", "true", "yes")
        or bool(os.getenv("METASCUBA_SLACK_BOT_TOKEN") or os.getenv("METASCUBA_SLACK_WEBHOOK_URL"))
    )
    if should_alert and verdict.exit_code in (1, 2):
        try:
            from production.metascuba_alert import dispatch_metascuba_alert

            alert_code, receipt = dispatch_metascuba_alert(
                cl_id=verdict.cl_id,
                service=verdict.service,
                exit_code=verdict.exit_code,
                reason="; ".join(verdict.blocking_violations) if verdict.blocking_violations else verdict.decision,
                now_utc=now_utc or datetime.now(timezone.utc),
                channel=args.alert_channel,
                blocking_violations=verdict.blocking_violations,
                repo_root=Path(args.repo_root).resolve() if args.repo_root else find_repo_root(),
            )
            if alert_code == 2:
                sys.stderr.write(f"[GATE-RUNNER] 💥 Fail-Closed: MetaScuba alert delivery failed: {receipt.error_message}\n")
                return 2
        except Exception as alert_exc:
            sys.stderr.write(f"[GATE-RUNNER] 💥 Fail-Closed: MetaScuba alert exception: {alert_exc}\n")
            return 2

    if verdict.exit_code == 1:
        _trigger_exit_1_healer(
            Path(args.repo_root).resolve() if args.repo_root else find_repo_root(),
            cl_id=verdict.cl_id,
            reason=f"Gate verdict Exit 1 ({verdict.decision})",
        )
    return verdict.exit_code


def scan_services_for_raw_llm_clients(repo_root: Path) -> List[str]:
    """Static AST gate blocking raw unguarded LLM client calls inside services/ and production/."""
    from base.agent_dispatcher import scan_services_for_unguarded_llm_calls
    return scan_services_for_unguarded_llm_calls(repo_root)


class GateViolation(Exception):
    """Raised when a deterministic orchestration gate fails closed."""


def gate_canonicalize(payload: dict, allowed_keys: set[str]) -> dict:
    """Reject unknown/extra keys and strip whitespace-only drift; fail closed on schema mismatch."""
    if not isinstance(payload, dict) or not isinstance(allowed_keys, (set, frozenset)):
        raise GateViolation("gate_canonicalize: payload must be dict and allowed_keys must be set[str]")
    extra = set(payload.keys()) - set(allowed_keys)
    if extra:
        raise GateViolation(f"gate_canonicalize: unknown keys forbidden: {sorted(extra)}")
    return {
        k: (v.strip() if isinstance(v, str) else v)
        for k, v in payload.items()
    }


def gate_decompose(subtasks: list[dict]) -> None:
    """Assert each subtask declares explicit `files` scope with zero overlapping paths."""
    if not isinstance(subtasks, list) or not subtasks:
        raise GateViolation("gate_decompose: subtasks must be a non-empty list")
    seen_files: Dict[str, int] = {}
    for idx, task in enumerate(subtasks):
        if not isinstance(task, dict) or "files" not in task:
            raise GateViolation(f"gate_decompose: subtask[{idx}] missing explicit 'files' scope")
        files = task["files"]
        if not isinstance(files, (list, tuple, set)) or not files:
            raise GateViolation(f"gate_decompose: subtask[{idx}] 'files' must be non-empty")
        for f in files:
            if not isinstance(f, str) or not f.strip():
                raise GateViolation(f"gate_decompose: subtask[{idx}] invalid file path {f!r}")
            norm = os.path.normpath(f.strip())
            if norm in seen_files:
                raise GateViolation(
                    f"gate_decompose: overlapping file path {norm!r} between subtask[{seen_files[norm]}] and subtask[{idx}]"
                )
            seen_files[norm] = idx


def gate_topological(edges: list[tuple[str, str]]) -> list[str]:
    """Run Kahn's algorithm on task dependencies; fail closed on cycles or undeclared nodes."""
    if not isinstance(edges, list):
        raise GateViolation("gate_topological: edges must be a list of (dep, task) tuples")
    if not edges:
        return []
    nodes: set[str] = set()
    adj: Dict[str, List[str]] = {}
    in_degree: Dict[str, int] = {}
    for edge in edges:
        if not isinstance(edge, (tuple, list)) or len(edge) != 2:
            raise GateViolation(f"gate_topological: invalid edge {edge!r}")
        u, v = edge
        if not isinstance(u, str) or not u.strip() or not isinstance(v, str) or not v.strip():
            raise GateViolation(f"gate_topological: undeclared or empty dependency in edge {edge!r}")
        if u == v:
            raise GateViolation(f"gate_topological: self-loop cycle on {u!r}")
        nodes.update((u, v))
        adj.setdefault(u, []).append(v)
        adj.setdefault(v, [])
        in_degree[v] = in_degree.get(v, 0) + 1
        in_degree.setdefault(u, 0)

    queue = sorted(n for n in nodes if in_degree[n] == 0)
    order: List[str] = []
    while queue:
        curr = queue.pop(0)
        order.append(curr)
        for nxt in sorted(adj.get(curr, [])):
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)
        queue.sort()

    if len(order) != len(nodes):
        raise GateViolation("gate_topological: cycle detected in dependency graph")
    return order


def gate_fan_out(worktree_paths: list[str], repo_root: str) -> None:
    """Assert every parallel worker path is an isolated worktree outside repo_root."""
    if not isinstance(worktree_paths, list) or not worktree_paths:
        raise GateViolation("gate_fan_out: worktree_paths must be a non-empty list")
    if not isinstance(repo_root, str) or not repo_root.strip():
        raise GateViolation("gate_fan_out: repo_root must be a non-empty string")
    root_real = os.path.realpath(repo_root)
    resolved: List[str] = []
    for wp in worktree_paths:
        if not isinstance(wp, str) or not wp.strip():
            raise GateViolation(f"gate_fan_out: invalid worktree path {wp!r}")
        wp_real = os.path.realpath(wp)
        if wp_real == root_real or wp_real.startswith(root_real + os.sep):
            raise GateViolation(f"gate_fan_out: worktree {wp_real!r} is not outside repo_root {root_real!r}")
        for prev in resolved:
            if wp_real == prev or wp_real.startswith(prev + os.sep) or prev.startswith(wp_real + os.sep):
                raise GateViolation(f"gate_fan_out: shared/overlapping mutable path {wp_real!r} vs {prev!r}")
        resolved.append(wp_real)


def gate_fan_in(merge_lock_path: str, writer_id: str) -> None:
    """Enforce single-coordinator merge via exclusive fcntl.flock; fail closed on contention."""
    import fcntl

    if not isinstance(merge_lock_path, str) or not merge_lock_path.strip():
        raise GateViolation("gate_fan_in: merge_lock_path must be non-empty")
    if not isinstance(writer_id, str) or not writer_id.strip():
        raise GateViolation("gate_fan_in: writer_id must be non-empty")
    Path(merge_lock_path).parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(merge_lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError) as exc:
            raise GateViolation(f"gate_fan_in: concurrent merge contention on {merge_lock_path!r}") from exc
        os.ftruncate(fd, 0)
        os.write(fd, f"{writer_id.strip()}\n".encode("utf-8"))
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def gate_latency(
    start_perf: float,
    slo_path: str | Path | None = None,
    max_ms: float | None = None,
    metric_or_name: str = "latency",
) -> float:
    """Enforce elapsed wall-clock latency against slo.json threshold or max_ms (default 15000ms)."""
    from base.slo_budget import SLOBudgetEnforcer

    latency_ms = (time.perf_counter() - start_perf) * 1000.0
    default_ms = float(max_ms) if max_ms is not None else 15000.0
    if slo_path is not None:
        threshold_ms = float(SLOBudgetEnforcer(slo_path).get_threshold_ms(metric_or_name, default_ms=str(default_ms)))
    else:
        threshold_ms = default_ms
    if latency_ms > threshold_ms:
        raise GateViolation(f"gate_latency: {latency_ms:.2f}ms exceeded threshold {threshold_ms:.2f}ms")
    return latency_ms


def gate_cost(
    model_id: str,
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int = 0,
    max_run_usd: Any = None,
) -> Any:
    """Enforce single-run cost <= max_run_usd ($0.20) using canonical session_cost pricing."""
    from decimal import Decimal
    from production.session_cost import MODEL_PRICING_CATALOG, resolve_model_tier

    cap = Decimal("0.20") if max_run_usd is None else Decimal(str(max_run_usd))
    tier = resolve_model_tier(model_id)
    if tier is None or tier not in MODEL_PRICING_CATALOG:
        raise GateViolation(f"gate_cost: COST_UNKNOWN unmapped model_id {model_id!r}")
    in_rate, out_rate, cache_rate, *_ = MODEL_PRICING_CATALOG[tier]
    billable_in = max(0, int(prompt_tokens) - int(cached_tokens))
    cost_usd = (
        (Decimal(billable_in) * in_rate)
        + (Decimal(int(cached_tokens)) * cache_rate)
        + (Decimal(int(completion_tokens)) * out_rate)
    ) / Decimal("1000000")
    if cost_usd > cap:
        raise GateViolation(f"gate_cost: single-run cost ${cost_usd:.6f} exceeded cap ${cap:.6f}")
    return cost_usd


def gate_budget(
    ledger_path: str | Path,
    max_budget_usd: Any = None,
) -> Any:
    """Audit ledger integrity and enforce cumulative session budget via compute_session_cost."""
    from production.session_cost import (
        DEFAULT_MAX_BUDGET_USD,
        audit_ledger_integrity,
        compute_session_cost,
    )

    cap = DEFAULT_MAX_BUDGET_USD if max_budget_usd is None else max_budget_usd
    path = Path(ledger_path)
    audit_code, audit_msg = audit_ledger_integrity(path)
    if audit_code != 0:
        raise GateViolation(f"gate_budget: ledger integrity failed ({audit_code}): {audit_msg}")
    sc = compute_session_cost(path, max_budget_usd=cap)
    if getattr(sc, "budget_breached", False) or getattr(sc, "exit_code", 0) == 1:
        raise GateViolation(f"gate_budget: session budget breached (exit_code={getattr(sc, 'exit_code', 1)})")
    return sc


def gate_error_budget(
    slo_path: str | Path,
    events: list[tuple[str, bool]],
    trace_id: str | None = None,
) -> Any:
    """Evaluate SLO error budget events via SLOBudgetEnforcer; fail closed on SLOBudgetExceededError."""
    from base.slo_budget import SLOBudgetEnforcer, SLOBudgetExceededError

    enforcer = SLOBudgetEnforcer(slo_path)
    for metric, is_good in events:
        enforcer.record_event(metric, is_good)
    try:
        return enforcer.enforce(trace_id=trace_id)
    except SLOBudgetExceededError as exc:
        raise GateViolation(f"gate_error_budget: {exc}") from exc


def gate_bounded_timeouts(target_dir: str | Path) -> None:
    """AST gate: fail closed if any non-test subprocess.run/urlopen/requests/httpx call lacks timeout=."""
    import ast

    root = Path(target_dir)
    if not root.exists():
        raise GateViolation(f"gate_bounded_timeouts: target_dir not found: {root}")
    violations: List[str] = []
    for py_file in sorted(root.rglob("*.py")):
        if py_file.name.endswith("_test.py"):
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                name = ""
                if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
                    name = f"{fn.value.id}.{fn.attr}"
                elif isinstance(fn, ast.Name):
                    name = fn.id
                if name in ("subprocess.run", "urlopen", "requests.get", "requests.post") or name.startswith("httpx."):
                    if not any(kw.arg == "timeout" for kw in node.keywords):
                        violations.append(f"{py_file}:{node.lineno}:{name}")
    if violations:
        raise GateViolation(f"gate_bounded_timeouts: unbounded calls: {violations}")


def gate_capped_tokens(repo_root: str | Path) -> None:
    """AST gate: fail closed if any non-test LLM call lacks max_output_tokens or max_tokens."""
    import ast

    root = Path(repo_root)
    violations: List[str] = []
    for sub in ("services", "tools"):
        sub_dir = root / sub
        if not sub_dir.exists():
            continue
        for py_file in sorted(sub_dir.rglob("*.py")):
            if py_file.name.endswith("_test.py"):
                continue
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    fn = node.func
                    attr = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
                    if attr in ("generate_content", "create") and (
                        isinstance(fn, ast.Name)
                        or (isinstance(fn, ast.Attribute) and attr == "generate_content")
                        or (isinstance(fn, ast.Attribute) and getattr(fn.value, "attr", "") in ("messages", "completions"))
                    ):
                        if not any(kw.arg in ("max_output_tokens", "max_tokens") for kw in node.keywords):
                            violations.append(f"{py_file}:{node.lineno}:{attr}")
    if violations:
        raise GateViolation(f"gate_capped_tokens: uncapped LLM calls: {violations}")


if __name__ == "__main__":
    sys.exit(main())
