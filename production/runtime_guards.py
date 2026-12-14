"""production.runtime_guards: Real-time SRE Safety Invariants & Guardrails.

Enforces Group C Core Production Safety Pillars:
  • Pillar 14: Bounded Queues & Concurrency Caps (Exit 1 on saturation backpressure)
  • Pillar 15: Per-Hop Deadlines & Propagation (Exit 1 on expired deadline)
  • Pillar 16: Canonical Lock Ordering & Timeout Guard (Exit 1 on lock-order inversion or timeout)
  • Pillar 17: High-Cardinality Metric Label Guardrail (Exit 1 on unbounded or forbidden label keys)

Standard Library Only (Python 3.11+).
Deterministic POSIX Exit Codes:
  • 0: PASS / COMPLIANT (within all bounded limits)
  • 1: SRE POLICY / CAPACITY / DEADLINE / DEADLOCK / CARDINALITY BREACH
  • 2: CORRUPT SCHEMA / MISSING INPUT / FAIL-CLOSED
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import fnmatch
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Set, Tuple

_RUNTIME_GUARDS_ROOT = str(Path(__file__).resolve().parents[1])
if _RUNTIME_GUARDS_ROOT not in sys.path and "/.citc/stream_" in _RUNTIME_GUARDS_ROOT:
    sys.path.insert(0, _RUNTIME_GUARDS_ROOT)
elif _RUNTIME_GUARDS_ROOT not in sys.path and not any("/.citc/stream_" in p for p in sys.path):
    sys.path.insert(0, _RUNTIME_GUARDS_ROOT)

# Strict canonical allowlist for metric labels (Pillar 17)
ALLOWED_METRIC_LABEL_KEYS: Set[str] = {
    "service",
    "gate",
    "exit_code",
    "tier",
}

# Forbidden high-cardinality label keys that must be explicitly rejected
FORBIDDEN_LABEL_KEYS: Set[str] = {
    "trace_id",
    "span_id",
    "timestamp",
    "timestamp_utc",
    "user_id",
    "request_id",
    "session_id",
    "email",
    "ip_address",
}


@dataclass(frozen=True)
class QueueCapacitySpec:
    """Capacity specifications for bounded queues and worker concurrency (Pillar 14)."""

    max_queue_depth: int
    max_in_flight: int
    current_queue_depth: int = 0
    current_in_flight: int = 0

    def validate(self) -> Tuple[bool, List[str]]:
        violations: List[str] = []
        if self.max_queue_depth <= 0:
            violations.append(f"max_queue_depth must be > 0, got {self.max_queue_depth}")
        if self.max_in_flight <= 0:
            violations.append(f"max_in_flight must be > 0, got {self.max_in_flight}")
        if self.current_queue_depth < 0:
            violations.append(f"current_queue_depth cannot be negative, got {self.current_queue_depth}")
        if self.current_in_flight < 0:
            violations.append(f"current_in_flight cannot be negative, got {self.current_in_flight}")
        return len(violations) == 0, violations


@dataclass(frozen=True)
class DeadlineHopSpec:
    """Per-hop deadline and cancellation specification (Pillar 15)."""

    hop_name: str
    deadline_utc: datetime
    timeout_ms: Optional[float] = None


@dataclass(frozen=True)
class LockOrderSpec:
    """Canonical lock acquisition order and timeout specification (Pillar 16)."""

    canonical_order: List[str]
    acquired_locks: List[str]
    acquisition_durations_ns: Dict[str, int] = field(default_factory=dict)
    max_lock_timeout_ns: int = 5_000_000_000  # Default 5 seconds


@dataclass(frozen=True)
class MetricLabelsSpec:
    """Metric dimension labels specification (Pillar 17)."""

    metric_name: str
    labels: Dict[str, str]
    max_allowed_cardinality_value_len: int = 128


@dataclass(frozen=True)
class DriftGuardSpec:
    """Anti-drift lineage, Kythe graph, BUILD/OWNERS & test coverage spec (Pillar 18)."""

    repo_root: str
    edited_files: List[str] = field(default_factory=list)
    lineage_artifact: Optional[str] = None
    require_test_coverage: bool = True
    pre_coverage_pct: Optional[float] = None
    post_coverage_pct: Optional[float] = None


@dataclass(frozen=True)
class SchemaWireSpec:
    """Backward-compatibility spec for .proto, .sql, and Python schemas (Pillar 19)."""

    repo_root: Optional[str] = None
    base_ref: str = "HEAD"
    schema_pairs: List[Dict[str, str]] = field(default_factory=list)


@dataclass
class RuntimeGuardReceipt:
    """Receipt summarizing evaluation of all runtime guardrails."""

    pillar_name: str
    passed: bool
    exit_code: int
    decision: str
    violations: List[str] = field(default_factory=list)
    telemetry: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Pillar 14: Bounded Queues & Concurrency Caps
# ---------------------------------------------------------------------------
def evaluate_queue_capacity(spec: QueueCapacitySpec) -> RuntimeGuardReceipt:
    """Evaluates queue depth and in-flight concurrency against hard limits."""
    valid, errors = spec.validate()
    if not valid:
        return RuntimeGuardReceipt(
            pillar_name="Pillar 14: Bounded Queues & Concurrency Caps",
            passed=False,
            exit_code=2,
            decision="INVALID_INPUT",
            violations=errors,
            telemetry={"spec": asdict(spec)},
        )

    violations: List[str] = []
    if spec.current_queue_depth >= spec.max_queue_depth:
        violations.append(
            f"Queue saturated: depth {spec.current_queue_depth} >= max {spec.max_queue_depth}. Immediate backpressure rejection."
        )

    if spec.current_in_flight >= spec.max_in_flight:
        violations.append(
            f"Concurrency cap reached: in-flight {spec.current_in_flight} >= max {spec.max_in_flight}. Immediate backpressure rejection."
        )

    if violations:
        return RuntimeGuardReceipt(
            pillar_name="Pillar 14: Bounded Queues & Concurrency Caps",
            passed=False,
            exit_code=1,
            decision="BACKPRESSURE_REJECTED",
            violations=violations,
            telemetry={
                "current_queue_depth": spec.current_queue_depth,
                "max_queue_depth": spec.max_queue_depth,
                "current_in_flight": spec.current_in_flight,
                "max_in_flight": spec.max_in_flight,
            },
        )

    return RuntimeGuardReceipt(
        pillar_name="Pillar 14: Bounded Queues & Concurrency Caps",
        passed=True,
        exit_code=0,
        decision="CAPACITY_PERMITTED",
        violations=[],
        telemetry={
            "current_queue_depth": spec.current_queue_depth,
            "max_queue_depth": spec.max_queue_depth,
            "current_in_flight": spec.current_in_flight,
            "max_in_flight": spec.max_in_flight,
        },
    )


# ---------------------------------------------------------------------------
# Pillar 15: Per-Hop Deadlines & Propagation
# ---------------------------------------------------------------------------
def evaluate_deadline_hop(
    hop: DeadlineHopSpec,
    now_utc: datetime,
    elapsed_ns: Optional[int] = None,
) -> RuntimeGuardReceipt:
    """Evaluates whether current time has exceeded the hop deadline or timeout."""
    if now_utc.tzinfo is None:
        return RuntimeGuardReceipt(
            pillar_name="Pillar 15: Per-Hop Deadlines & Cancellation",
            passed=False,
            exit_code=2,
            decision="INVALID_INPUT",
            violations=["now_utc must be timezone-aware (+00:00 UTC)"],
            telemetry={"hop_name": hop.hop_name},
        )

    if hop.deadline_utc.tzinfo is None:
        return RuntimeGuardReceipt(
            pillar_name="Pillar 15: Per-Hop Deadlines & Cancellation",
            passed=False,
            exit_code=2,
            decision="INVALID_INPUT",
            violations=["hop.deadline_utc must be timezone-aware (+00:00 UTC)"],
            telemetry={"hop_name": hop.hop_name},
        )

    violations: List[str] = []
    # Check absolute UTC deadline
    if now_utc >= hop.deadline_utc:
        diff_ms = (now_utc - hop.deadline_utc).total_seconds() * 1000.0
        violations.append(
            f"Hop '{hop.hop_name}' deadline expired by {diff_ms:.2f}ms (now: {now_utc.isoformat()} >= deadline: {hop.deadline_utc.isoformat()}). Immediate abort."
        )

    # Check optional relative timeout if elapsed_ns provided
    if hop.timeout_ms is not None and elapsed_ns is not None:
        elapsed_ms = elapsed_ns / 1_000_000.0
        if elapsed_ms > hop.timeout_ms:
            violations.append(
                f"Hop '{hop.hop_name}' exceeded relative timeout: {elapsed_ms:.2f}ms > {hop.timeout_ms:.2f}ms."
            )

    if violations:
        return RuntimeGuardReceipt(
            pillar_name="Pillar 15: Per-Hop Deadlines & Cancellation",
            passed=False,
            exit_code=1,
            decision="DEADLINE_EXPIRED",
            violations=violations,
            telemetry={
                "hop_name": hop.hop_name,
                "now_utc": now_utc.isoformat(),
                "deadline_utc": hop.deadline_utc.isoformat(),
                "timeout_ms": hop.timeout_ms,
            },
        )

    return RuntimeGuardReceipt(
        pillar_name="Pillar 15: Per-Hop Deadlines & Cancellation",
        passed=True,
        exit_code=0,
        decision="DEADLINE_VALID",
        violations=[],
        telemetry={
            "hop_name": hop.hop_name,
            "now_utc": now_utc.isoformat(),
            "deadline_utc": hop.deadline_utc.isoformat(),
            "remaining_ms": (hop.deadline_utc - now_utc).total_seconds() * 1000.0,
        },
    )


# ---------------------------------------------------------------------------
# Pillar 16: Canonical Lock Ordering & Timeout Guard
# ---------------------------------------------------------------------------
def evaluate_lock_ordering(spec: LockOrderSpec) -> RuntimeGuardReceipt:
    """Verifies acquired locks follow canonical sorted order and don't timeout."""
    if not spec.canonical_order:
        return RuntimeGuardReceipt(
            pillar_name="Pillar 16: Canonical Lock Ordering & Timeout Guard",
            passed=False,
            exit_code=2,
            decision="INVALID_INPUT",
            violations=["canonical_order cannot be empty"],
            telemetry={},
        )

    # Verify canonical order itself has no duplicates
    if len(spec.canonical_order) != len(set(spec.canonical_order)):
        return RuntimeGuardReceipt(
            pillar_name="Pillar 16: Canonical Lock Ordering & Timeout Guard",
            passed=False,
            exit_code=2,
            decision="INVALID_INPUT",
            violations=["canonical_order contains duplicate locks"],
            telemetry={"canonical_order": spec.canonical_order},
        )

    canonical_indices = {name: idx for idx, name in enumerate(spec.canonical_order)}
    violations: List[str] = []

    # Check for unknown locks
    for lk in spec.acquired_locks:
        if lk not in canonical_indices:
            violations.append(f"Acquired lock '{lk}' is not present in canonical_order")

    if violations:
        return RuntimeGuardReceipt(
            pillar_name="Pillar 16: Canonical Lock Ordering & Timeout Guard",
            passed=False,
            exit_code=1,
            decision="LOCK_ORDER_BREACH",
            violations=violations,
            telemetry={"acquired_locks": spec.acquired_locks},
        )

    # Check lock ordering (strictly increasing order in canonical sequence)
    last_idx = -1
    for lk in spec.acquired_locks:
        curr_idx = canonical_indices[lk]
        if curr_idx <= last_idx:
            violations.append(
                f"Lock inversion detected: '{lk}' acquired out of order (canonical rank {curr_idx} <= previous {last_idx}). Potential deadlock risk."
            )
        last_idx = curr_idx

    # Check lock acquisition timeout
    for lk, dur_ns in spec.acquisition_durations_ns.items():
        if dur_ns > spec.max_lock_timeout_ns:
            violations.append(
                f"Lock '{lk}' acquisition timed out: {dur_ns}ns > max {spec.max_lock_timeout_ns}ns"
            )

    if violations:
        return RuntimeGuardReceipt(
            pillar_name="Pillar 16: Canonical Lock Ordering & Timeout Guard",
            passed=False,
            exit_code=1,
            decision="LOCK_ORDER_BREACH",
            violations=violations,
            telemetry={
                "acquired_locks": spec.acquired_locks,
                "canonical_order": spec.canonical_order,
                "acquisition_durations_ns": spec.acquisition_durations_ns,
            },
        )

    return RuntimeGuardReceipt(
        pillar_name="Pillar 16: Canonical Lock Ordering & Timeout Guard",
        passed=True,
        exit_code=0,
        decision="LOCK_ORDER_COMPLIANT",
        violations=[],
        telemetry={
            "acquired_locks": spec.acquired_locks,
            "canonical_order": spec.canonical_order,
        },
    )


# ---------------------------------------------------------------------------
# Pillar 17: High-Cardinality Metric Label Guardrail
# ---------------------------------------------------------------------------
def evaluate_metric_labels(spec: MetricLabelsSpec) -> RuntimeGuardReceipt:
    """Enforces allowlist enum keys on metric dimensions to prevent TSDB explosion."""
    if not spec.metric_name or not spec.metric_name.strip():
        return RuntimeGuardReceipt(
            pillar_name="Pillar 17: High-Cardinality Metric Label Guardrail",
            passed=False,
            exit_code=2,
            decision="INVALID_INPUT",
            violations=["metric_name cannot be empty"],
            telemetry={},
        )

    violations: List[str] = []
    for k, v in spec.labels.items():
        # Reject forbidden keys directly
        if k in FORBIDDEN_LABEL_KEYS:
            violations.append(
                f"Label key '{k}' is forbidden (high-cardinality hazard). Use traces/logs instead."
            )
            continue

        # Reject keys not in strict allowlist
        if k not in ALLOWED_METRIC_LABEL_KEYS:
            violations.append(
                f"Label key '{k}' is not in allowed enum keys: {sorted(ALLOWED_METRIC_LABEL_KEYS)}"
            )
            continue

        # Reject excessively long values (cardinality / memory hazard)
        if len(str(v)) > spec.max_allowed_cardinality_value_len:
            violations.append(
                f"Label '{k}' value exceeds length limit ({len(str(v))} > {spec.max_allowed_cardinality_value_len})"
            )

    if violations:
        return RuntimeGuardReceipt(
            pillar_name="Pillar 17: High-Cardinality Metric Label Guardrail",
            passed=False,
            exit_code=1,
            decision="CARDINALITY_BREACH",
            violations=violations,
            telemetry={"metric_name": spec.metric_name, "labels": spec.labels},
        )

    return RuntimeGuardReceipt(
        pillar_name="Pillar 17: High-Cardinality Metric Label Guardrail",
        passed=True,
        exit_code=0,
        decision="LABELS_COMPLIANT",
        violations=[],
        telemetry={"metric_name": spec.metric_name, "labels": spec.labels},
    )


# ---------------------------------------------------------------------------
# Combined Evaluation Engine
# ---------------------------------------------------------------------------
def evaluate_runtime_guards_suite(
    payload: Dict[str, Any],
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Runs all provided Group C runtime guardrail specifications."""
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    elif now_utc.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware (+00:00 UTC)")

    receipts: List[RuntimeGuardReceipt] = []

    # 1. Queue spec
    if "queue" in payload:
        q_raw = payload["queue"]
        try:
            q_spec = QueueCapacitySpec(
                max_queue_depth=int(q_raw["max_queue_depth"]),
                max_in_flight=int(q_raw["max_in_flight"]),
                current_queue_depth=int(q_raw.get("current_queue_depth", 0)),
                current_in_flight=int(q_raw.get("current_in_flight", 0)),
            )
            receipts.append(evaluate_queue_capacity(q_spec))
        except (KeyError, TypeError, ValueError) as e:
            receipts.append(
                RuntimeGuardReceipt(
                    pillar_name="Pillar 14: Bounded Queues & Concurrency Caps",
                    passed=False,
                    exit_code=2,
                    decision="INVALID_INPUT",
                    violations=[f"Corrupt queue spec: {e}"],
                )
            )

    # 2. Deadline spec
    if "deadline" in payload:
        d_raw = payload["deadline"]
        try:
            d_time_raw = d_raw["deadline_utc"]
            d_time = datetime.fromisoformat(str(d_time_raw).replace("Z", "+00:00"))
            d_spec = DeadlineHopSpec(
                hop_name=str(d_raw.get("hop_name", "hop-0")),
                deadline_utc=d_time,
                timeout_ms=float(d_raw["timeout_ms"]) if "timeout_ms" in d_raw else None,
            )
            elapsed_ns = int(d_raw.get("elapsed_ns", 0)) if "elapsed_ns" in d_raw else None
            receipts.append(evaluate_deadline_hop(d_spec, now_utc=now_utc, elapsed_ns=elapsed_ns))
        except (KeyError, TypeError, ValueError) as e:
            receipts.append(
                RuntimeGuardReceipt(
                    pillar_name="Pillar 15: Per-Hop Deadlines & Cancellation",
                    passed=False,
                    exit_code=2,
                    decision="INVALID_INPUT",
                    violations=[f"Corrupt deadline spec: {e}"],
                )
            )

    # 3. Lock order spec
    if "locks" in payload:
        l_raw = payload["locks"]
        try:
            l_spec = LockOrderSpec(
                canonical_order=list(l_raw["canonical_order"]),
                acquired_locks=list(l_raw["acquired_locks"]),
                acquisition_durations_ns={
                    k: int(v) for k, v in l_raw.get("acquisition_durations_ns", {}).items()
                },
                max_lock_timeout_ns=int(l_raw.get("max_lock_timeout_ns", 5_000_000_000)),
            )
            receipts.append(evaluate_lock_ordering(l_spec))
        except (KeyError, TypeError, ValueError) as e:
            receipts.append(
                RuntimeGuardReceipt(
                    pillar_name="Pillar 16: Canonical Lock Ordering & Timeout Guard",
                    passed=False,
                    exit_code=2,
                    decision="INVALID_INPUT",
                    violations=[f"Corrupt lock spec: {e}"],
                )
            )

    # 4. Metric labels spec
    if "metrics" in payload:
        m_raw = payload["metrics"]
        try:
            m_spec = MetricLabelsSpec(
                metric_name=str(m_raw["metric_name"]),
                labels=dict(m_raw.get("labels", {})),
                max_allowed_cardinality_value_len=int(
                    m_raw.get("max_allowed_cardinality_value_len", 128)
                ),
            )
            receipts.append(evaluate_metric_labels(m_spec))
        except (KeyError, TypeError, ValueError) as e:
            receipts.append(
                RuntimeGuardReceipt(
                    pillar_name="Pillar 17: High-Cardinality Metric Label Guardrail",
                    passed=False,
                    exit_code=2,
                    decision="INVALID_INPUT",
                    violations=[f"Corrupt metric spec: {e}"],
                )
            )

    # 5. Anti-drift lineage, Kythe, BUILD/OWNERS, and test coverage spec (Pillar 18)
    if "drift" in payload:
        dr_raw = payload["drift"]
        try:
            dr_spec = DriftGuardSpec(
                repo_root=str(dr_raw["repo_root"]),
                edited_files=list(dr_raw.get("edited_files", [])),
                lineage_artifact=dr_raw.get("lineage_artifact"),
                require_test_coverage=bool(dr_raw.get("require_test_coverage", True)),
                pre_coverage_pct=float(dr_raw["pre_coverage_pct"]) if "pre_coverage_pct" in dr_raw else None,
                post_coverage_pct=float(dr_raw["post_coverage_pct"]) if "post_coverage_pct" in dr_raw else None,
            )
            receipts.append(evaluate_anti_drift_guard(dr_spec))
        except (KeyError, TypeError, ValueError) as e:
            receipts.append(
                RuntimeGuardReceipt(
                    pillar_name="Pillar 18: Anti-Drift Lineage, Kythe & Coverage Guard",
                    passed=False,
                    exit_code=2,
                    decision="INVALID_INPUT",
                    violations=[f"Corrupt drift spec: {e}"],
                )
            )

    # 6. G3doc Runbook-to-Code Drift Guard
    if "runbook_drift" in payload:
        rb_raw = payload["runbook_drift"]
        try:
            rb_root = rb_raw.get("repo_root") if isinstance(rb_raw, dict) else rb_raw
            receipts.append(evaluate_runbook_code_drift(rb_root))
        except (TypeError, ValueError) as e:
            receipts.append(
                RuntimeGuardReceipt(
                    pillar_name="Pillar 18: G3doc Runbook-to-Code Drift Guard",
                    passed=False,
                    exit_code=2,
                    decision="INVALID_INPUT",
                    violations=[f"Corrupt runbook_drift spec: {e}"],
                )
            )

    # 7. Schema & Wire Breaking Gate (Pillar 19)
    if "schema_wire" in payload:
        sw_raw = payload["schema_wire"]
        try:
            sw_spec = SchemaWireSpec(
                repo_root=sw_raw.get("repo_root"),
                base_ref=str(sw_raw.get("base_ref", "HEAD")),
                schema_pairs=list(sw_raw.get("schema_pairs", [])),
            )
            receipts.append(evaluate_schema_wire_guard(sw_spec))
        except (TypeError, ValueError, AttributeError) as e:
            receipts.append(
                RuntimeGuardReceipt(
                    pillar_name="Pillar 19: Schema & Wire Breaking Gate",
                    passed=False,
                    exit_code=2,
                    decision="INVALID_INPUT",
                    violations=[f"Corrupt schema_wire spec: {e}"],
                )
            )

    if not receipts:
        return {
            "passed": False,
            "exit_code": 2,
            "decision": "EMPTY_SPEC",
            "receipts": [],
            "violations": ["Payload contained no recognizable runtime guard specs"],
        }

    overall_exit_code = 0
    all_passed = True
    combined_violations: List[str] = []

    for r in receipts:
        if not r.passed:
            all_passed = False
            overall_exit_code = max(overall_exit_code, r.exit_code)
            combined_violations.extend(r.violations)

    return {
        "passed": all_passed,
        "exit_code": overall_exit_code,
        "decision": "COMPLIANT" if all_passed else ("POLICY_BREACH" if overall_exit_code == 1 else "FAIL_CLOSED"),
        "receipts": [r.to_dict() for r in receipts],
        "violations": combined_violations,
    }


# ---------------------------------------------------------------------------
# Pillar 18: Anti-Drift Lineage, Kythe & Coverage Guard
# ---------------------------------------------------------------------------
def evaluate_anti_drift_guard(spec: DriftGuardSpec) -> RuntimeGuardReceipt:
    """Enforces Kythe graph sync, lineage freshness, BUILD/OWNERS, and test coverage."""
    pillar = "Pillar 18: Anti-Drift Lineage, Kythe & Coverage Guard"
    root = Path(spec.repo_root).resolve()
    if not root.is_dir():
        return RuntimeGuardReceipt(
            pillar_name=pillar,
            passed=False,
            exit_code=2,
            decision="INVALID_INPUT",
            violations=[f"repo_root does not exist: {root}"],
            telemetry={"repo_root": str(root)},
        )

    violations: List[str] = []

    # 1. Kythe AST connectivity + BUILD.bazel / OWNERS completeness
    from util.kythe import audit_graph_connectivity
    from util.lineage_compiler import verify_lineage_sync

    kythe_audit = audit_graph_connectivity(root, edited_files=spec.edited_files)
    for err in kythe_audit.get("broken_imports", []):
        violations.append(f"KYTHE_BROKEN_IMPORT: {err}")
    for err in kythe_audit.get("missing_owners", []):
        violations.append(f"OWNERS_MISSING: {err}")
    for err in kythe_audit.get("missing_build", []):
        violations.append(f"BUILD_MISSING: {err}")
    for err in kythe_audit.get("unlisted_build_files", []):
        violations.append(f"BUILD_ORPHAN_FILE: {err}")

    # 2. Living lineage artifact freshness check
    artifact = Path(spec.lineage_artifact) if spec.lineage_artifact else None
    lineage_ok, lineage_errs = verify_lineage_sync(root, artifact_path=artifact)
    if not lineage_ok:
        for err in lineage_errs:
            if err not in violations:
                violations.append(err)

    # 3. Test coverage presence & non-regression check
    if spec.require_test_coverage:
        check_targets = spec.edited_files or []
        for rel in check_targets:
            norm = rel.strip().lstrip("./")
            if not norm.endswith(".py") or norm.endswith("_test.py") or Path(norm).name.startswith("test_") or Path(norm).name == "__init__.py":
                continue
            target_p = root / norm
            if not target_p.is_file():
                continue
            stem_test = target_p.with_name(f"{target_p.stem}_test.py")
            pkg_tests = list(target_p.parent.glob("*_test.py")) + list(target_p.parent.glob("test_*.py"))
            if not stem_test.is_file() and not pkg_tests:
                violations.append(f"TEST_COVERAGE_MISSING: No unit test found for {norm}")

    if spec.pre_coverage_pct is not None and spec.post_coverage_pct is not None:
        if spec.post_coverage_pct < (spec.pre_coverage_pct - 0.1):
            violations.append(
                f"TEST_COVERAGE_REGRESSION: {spec.post_coverage_pct:.2f}% < {spec.pre_coverage_pct:.2f}% - 0.1%"
            )

    if violations:
        return RuntimeGuardReceipt(
            pillar_name=pillar,
            passed=False,
            exit_code=1,
            decision="DRIFT_DETECTED",
            violations=violations,
            telemetry={
                "repo_root": str(root),
                "edited_files": spec.edited_files,
                "kythe_symbols": kythe_audit.get("total_symbols", 0),
                "kythe_imports": kythe_audit.get("total_imports", 0),
                "sha256": kythe_audit.get("sha256", ""),
            },
        )

    return RuntimeGuardReceipt(
        pillar_name=pillar,
        passed=True,
        exit_code=0,
        decision="ZERO_DRIFT_CERTIFIED",
        violations=[],
        telemetry={
            "repo_root": str(root),
            "edited_files": spec.edited_files,
            "kythe_symbols": kythe_audit.get("total_symbols", 0),
            "kythe_imports": kythe_audit.get("total_imports", 0),
            "sha256": kythe_audit.get("sha256", ""),
        },
    )


# ---------------------------------------------------------------------------
# G3doc Runbook-to-Code Drift Guard
# ---------------------------------------------------------------------------
_DRIVE_SYNC_BLOCK_RE = re.compile(
    r"<!--\s*NOTEBOOK_DRIVE_SYNC_START\s*-->.*?<!--\s*NOTEBOOK_DRIVE_SYNC_END\s*-->",
    re.DOTALL,
)
_URL_RE = re.compile(r"https?://[^\s)>\]\"'`]+")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_DECLARED_PKG_RE = re.compile(r">\s*\*\*(?:Package|Service):\*\*\s*`//([A-Za-z0-9_/-]+)`")
_BAZEL_TARGET_RE = re.compile(
    r"(?<![A-Za-z0-9_:])//((?:services|util|production|base|net|bin|scripts|g3doc|tools)(?:/[A-Za-z0-9_.:-]+)*)"
)
_REPO_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./~:-])((?:services|util|production|base|net|bin|scripts|g3doc|tools)/(?:[A-Za-z0-9_.*-]+(?:/[A-Za-z0-9_.*-]+)*)?/?)"
)
_DOTTED_MOD_RE = re.compile(
    r"(?<![A-Za-z0-9_./~:-])((?:services|util|production|base|net|tools)(?:\.[A-Za-z_][A-Za-z0-9_]*)+)(?![A-Za-z0-9_/-])"
)
_BACKTICK_PY_RE = re.compile(r"`([A-Za-z_][A-Za-z0-9_]*\.py)`")


def _verify_dotted_reference(
    dotted_ref: str,
    root: Path,
    graph: Any,
    rel_runbook: str,
    lineno: int,
) -> Optional[str]:
    """Verify a dotted Python module or symbol reference against disk and Kythe CodeGraph."""
    parts = dotted_ref.split(".")
    cand_py = Path(*parts).with_suffix(".py").as_posix()
    cand_init = Path(*parts, "__init__.py").as_posix()
    cand_dir = Path(*parts)
    if (root / cand_py).is_file() or (root / cand_init).is_file() or (len(parts) >= 2 and (root / cand_dir).is_dir()):
        return None

    parent_py = Path(*parts[:-1]).with_suffix(".py").as_posix()
    if (root / parent_py).is_file():
        sym = parts[-1]
        if sym in graph.file_symbols.get(parent_py, []):
            return None
        return (
            f"RUNBOOK_BROKEN_SYMBOL: {rel_runbook}:{lineno} -> "
            f"symbol '{sym}' not found in '{parent_py}' (Kythe)"
        )

    parent_init = Path(*parts[:-1], "__init__.py").as_posix()
    if (root / parent_init).is_file():
        sym = parts[-1]
        if sym in graph.file_symbols.get(parent_init, []):
            return None
        return (
            f"RUNBOOK_BROKEN_SYMBOL: {rel_runbook}:{lineno} -> "
            f"symbol '{sym}' not found in '{parent_init}' (Kythe)"
        )

    if len(parts) >= 3:
        gp_py = Path(*parts[:-2]).with_suffix(".py").as_posix()
        if (root / gp_py).is_file():
            cls_name, meth_name = parts[-2], parts[-1]
            syms = graph.file_symbols.get(gp_py, [])
            if cls_name in syms and meth_name in syms:
                return None
            return (
                f"RUNBOOK_BROKEN_SYMBOL: {rel_runbook}:{lineno} -> "
                f"symbol '{cls_name}.{meth_name}' not found in '{gp_py}' (Kythe)"
            )

    return (
        f"RUNBOOK_BROKEN_MODULE: {rel_runbook}:{lineno} -> "
        f"missing Python module/symbol '{dotted_ref}'"
    )


def evaluate_runbook_code_drift(
    repo_root: Optional[str | Path] = None,
    service: Optional[str] = None,
) -> RuntimeGuardReceipt:
    """Scan g3doc/*_master_runbook_sre_architecture.md for dead repo paths or broken Kythe symbols."""
    pillar = "Pillar 18: G3doc Runbook-to-Code Drift Guard"
    root = Path(repo_root).resolve() if repo_root else Path(__file__).resolve().parent.parent
    if not root.is_dir():
        return RuntimeGuardReceipt(
            pillar_name=pillar,
            passed=False,
            exit_code=2,
            decision="INVALID_INPUT",
            violations=[f"repo_root does not exist: {root}"],
            telemetry={"repo_root": str(root)},
        )

    g3doc_dir = root / "g3doc"
    if service:
        svc_clean = service.strip().replace("services/", "").strip("/")
        svc_rb = g3doc_dir / f"{svc_clean}_master_runbook_sre_architecture.md"
        if not svc_rb.is_file():
            return RuntimeGuardReceipt(
                pillar_name=pillar,
                passed=False,
                exit_code=1,
                decision="RUNBOOK_MISSING",
                violations=[f"RUNBOOK_MISSING: {svc_rb.relative_to(root).as_posix()}"],
                telemetry={"repo_root": str(root), "service": svc_clean},
            )
        runbooks = [svc_rb]
    else:
        runbooks = sorted(g3doc_dir.glob("*_master_runbook_sre_architecture.md")) if g3doc_dir.is_dir() else []
    if not runbooks:
        return RuntimeGuardReceipt(
            pillar_name=pillar,
            passed=True,
            exit_code=0,
            decision="ZERO_RUNBOOK_DRIFT",
            violations=[],
            telemetry={
                "repo_root": str(root),
                "runbooks_checked": 0,
                "paths_checked": 0,
                "symbols_checked": 0,
            },
        )

    from util.kythe import build_code_graph

    graph = build_code_graph(root)
    violations: List[str] = []
    seen_violations: Set[str] = set()
    paths_checked = 0
    symbols_checked = 0

    def _add_violation(msg: str) -> None:
        if msg not in seen_violations:
            seen_violations.add(msg)
            violations.append(msg)

    for rb in runbooks:
        rel_runbook = rb.relative_to(root).as_posix()
        raw_text = rb.read_text(encoding="utf-8", errors="ignore")
        pkg_match = _DECLARED_PKG_RE.search(raw_text)
        declared_pkg = pkg_match.group(1) if pkg_match else None

        masked_text = _DRIVE_SYNC_BLOCK_RE.sub(
            lambda m: re.sub(r"[^\n]", " ", m.group(0)),
            raw_text,
        )

        for lineno, raw_line in enumerate(masked_text.splitlines(), start=1):
            line = _URL_RE.sub(" ", raw_line)
            line = _EMAIL_RE.sub(" ", line)

            # 1. Bazel //pkg/path[:target] references
            for m in _BAZEL_TARGET_RE.finditer(line):
                target_spec = m.group(1).rstrip(".,:;)'\"`")
                if not target_spec or "<" in target_spec or ">" in target_spec:
                    continue
                paths_checked += 1
                if ":" in target_spec:
                    pkg_part, target_name = target_spec.split(":", 1)
                    if not (root / pkg_part).exists():
                        _add_violation(
                            f"RUNBOOK_DEAD_PATH: {rel_runbook}:{lineno} -> missing path '//{target_spec}'"
                        )
                    else:
                        build_f = root / pkg_part / "BUILD.bazel"
                        has_target = (
                            (build_f.is_file() and target_name in build_f.read_text(encoding="utf-8", errors="ignore"))
                            or (root / pkg_part / target_name).exists()
                        )
                        if not has_target:
                            _add_violation(
                                f"RUNBOOK_DEAD_PATH: {rel_runbook}:{lineno} -> missing Bazel target '//{target_spec}'"
                            )
                elif not (root / target_spec).exists():
                    _add_violation(
                        f"RUNBOOK_DEAD_PATH: {rel_runbook}:{lineno} -> missing path '//{target_spec}'"
                    )

            # 2. Standard repo-relative paths (services/..., util/..., production/..., etc.)
            for m in _REPO_PATH_RE.finditer(line):
                cand = m.group(1).rstrip(".,:;)'\"`")
                if not cand or "<" in cand or ">" in cand or "{" in cand or "}" in cand:
                    continue
                clean_cand = cand.rstrip("/")
                paths_checked += 1
                if "*" in clean_cand or "?" in clean_cand:
                    if not list(root.glob(clean_cand)):
                        _add_violation(
                            f"RUNBOOK_DEAD_PATH: {rel_runbook}:{lineno} -> glob matched no files '{cand}'"
                        )
                elif not (root / clean_cand).exists():
                    _add_violation(
                        f"RUNBOOK_DEAD_PATH: {rel_runbook}:{lineno} -> missing path '{cand}'"
                    )

            # 3. Backticked local .py filename references scoped to declared package
            if declared_pkg:
                for m in _BACKTICK_PY_RE.finditer(line):
                    py_name = m.group(1)
                    if py_name == "PRESUBMIT.py":
                        paths_checked += 1
                        if not (root / py_name).is_file():
                            _add_violation(
                                f"RUNBOOK_DEAD_PATH: {rel_runbook}:{lineno} -> missing path '{py_name}'"
                            )
                        continue
                    paths_checked += 1
                    if not (root / declared_pkg / py_name).is_file() and not (root / py_name).is_file():
                        _add_violation(
                            f"RUNBOOK_DEAD_PATH: {rel_runbook}:{lineno} -> missing file '{declared_pkg}/{py_name}'"
                        )

            # 4. Dotted Python module / symbol references verified against disk + Kythe CodeGraph
            for m in _DOTTED_MOD_RE.finditer(line):
                dotted_ref = m.group(1)
                symbols_checked += 1
                err = _verify_dotted_reference(dotted_ref, root, graph, rel_runbook, lineno)
                if err:
                    _add_violation(err)

    if violations:
        return RuntimeGuardReceipt(
            pillar_name=pillar,
            passed=False,
            exit_code=1,
            decision="FAILED",
            violations=violations,
            telemetry={
                "repo_root": str(root),
                "runbooks_checked": len(runbooks),
                "paths_checked": paths_checked,
                "symbols_checked": symbols_checked,
                "kythe_symbols": sum(len(v) for v in graph.symbols.values()),
            },
        )

    return RuntimeGuardReceipt(
        pillar_name=pillar,
        passed=True,
        exit_code=0,
        decision="ZERO_RUNBOOK_DRIFT",
        violations=[],
        telemetry={
            "repo_root": str(root),
            "runbooks_checked": len(runbooks),
            "paths_checked": paths_checked,
            "symbols_checked": symbols_checked,
            "kythe_symbols": sum(len(v) for v in graph.symbols.values()),
        },
    )


# ---------------------------------------------------------------------------
# Pillar 19: Schema & Wire Breaking Gate (.proto, .sql, dataclass/Pydantic)
# ---------------------------------------------------------------------------
_PROTO_MSG_START_RE = re.compile(r"^\s*message\s+([A-Za-z_][A-Za-z0-9_]*)\s*\{")
_PROTO_FIELD_RE = re.compile(
    r"^\s*(?:(repeated|optional|required)\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(\d+)\b"
)
_PROTO_RESERVED_RE = re.compile(r"^\s*reserved\s+([0-9,\s]+);")
_SQL_DESTRUCTIVE_RE = re.compile(
    r"\b(DROP\s+TABLE|DROP\s+COLUMN|ALTER\s+COLUMN\s+[A-Za-z0-9_\"`]+\s+TYPE|RENAME\s+COLUMN|MODIFY\s+COLUMN)\b",
    re.IGNORECASE,
)
_SQL_CREATE_TABLE_RE = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z0-9_.\"`]+)\s*\((.*?)\)\s*;",
    re.IGNORECASE | re.DOTALL,
)


def _parse_proto_messages(content: str) -> Dict[str, Dict[str, Any]]:
    """Extracts message field maps and reserved tags from .proto text."""
    messages: Dict[str, Dict[str, Any]] = {}
    stack: List[Tuple[str, int]] = []
    brace_depth = 0
    for raw_line in content.splitlines():
        line = raw_line.split("//", 1)[0].strip()
        if not line:
            continue
        msg_match = _PROTO_MSG_START_RE.match(line)
        if msg_match:
            msg_name = msg_match.group(1)
            full_name = ".".join([s[0] for s in stack] + [msg_name])
            messages.setdefault(full_name, {"fields": {}, "reserved": set()})
            brace_depth += line.count("{") - line.count("}")
            stack.append((msg_name, brace_depth))
            continue

        if stack:
            current_name = ".".join(s[0] for s in stack)
            res_match = _PROTO_RESERVED_RE.match(line)
            if res_match:
                for tok in res_match.group(1).split(","):
                    tok = tok.strip()
                    if tok.isdigit():
                        messages[current_name]["reserved"].add(int(tok))
            else:
                f_match = _PROTO_FIELD_RE.match(line)
                if f_match:
                    label = f_match.group(1) or "singular"
                    ftype = f_match.group(2)
                    fname = f_match.group(3)
                    fnum = int(f_match.group(4))
                    messages[current_name]["fields"][fnum] = (label, ftype, fname)

        brace_depth += line.count("{") - line.count("}")
        while stack and brace_depth < stack[-1][1]:
            stack.pop()
    return messages


def _parse_sql_tables(content: str) -> Dict[str, Dict[str, str]]:
    """Extracts CREATE TABLE column -> type mappings from SQL DDL."""
    tables: Dict[str, Dict[str, str]] = {}
    for m in _SQL_CREATE_TABLE_RE.finditer(content):
        tbl_name = m.group(1).strip('"`').lower()
        body = m.group(2)
        cols: Dict[str, str] = {}
        for part in body.split(","):
            line = part.strip()
            if not line:
                continue
            upper = line.upper()
            if upper.startswith(("PRIMARY KEY", "FOREIGN KEY", "UNIQUE", "CONSTRAINT", "CHECK", "INDEX")):
                continue
            tokens = line.split()
            if len(tokens) >= 2:
                col_name = tokens[0].strip('"`').lower()
                col_type = tokens[1].split("(")[0].upper()
                cols[col_name] = col_type
        tables[tbl_name] = cols
    return tables


def _is_schema_class(node: ast.ClassDef) -> bool:
    for dec in node.decorator_list:
        dec_name = ast.unparse(dec)
        if "dataclass" in dec_name:
            return True
    for base in node.bases:
        base_name = ast.unparse(base).split(".")[-1]
        if base_name in {"BaseModel", "TypedDict", "NamedTuple"}:
            return True
    return False


def _parse_python_schemas(content: str) -> Dict[str, Dict[str, str]]:
    """Extracts dataclass / BaseModel / TypedDict class -> {field: type} mappings."""
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return {}
    schemas: Dict[str, Dict[str, str]] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and _is_schema_class(node):
            fields_map: Dict[str, str] = {}
            for stmt in node.body:
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    fields_map[stmt.target.id] = ast.unparse(stmt.annotation)
            schemas[node.name] = fields_map
    return schemas


def check_schema_wire_compatibility(
    old_content: str,
    new_content: str,
    path: str,
) -> List[str]:
    """Detects backward-incompatible deletions or type changes in .proto, .sql, or .py schemas."""
    violations: List[str] = []
    suffix = Path(path).suffix.lower()

    if suffix == ".proto":
        old_msgs = _parse_proto_messages(old_content)
        new_msgs = _parse_proto_messages(new_content)
        for msg_name, old_info in old_msgs.items():
            if msg_name not in new_msgs:
                violations.append(f"PROTO_MESSAGE_DELETED: {path}:{msg_name}")
                continue
            new_info = new_msgs[msg_name]
            new_fields = new_info["fields"]
            new_reserved = new_info["reserved"]
            for tag, (old_label, old_type, old_name) in old_info["fields"].items():
                if tag not in new_fields:
                    if tag not in new_reserved:
                        violations.append(
                            f"PROTO_FIELD_DELETED: {path}:{msg_name}.{old_name} (tag={tag}) deleted without reserved"
                        )
                    continue
                new_label, new_type, new_name = new_fields[tag]
                if new_type != old_type:
                    violations.append(
                        f"PROTO_TYPE_CHANGED: {path}:{msg_name} tag={tag} ({old_type} -> {new_type})"
                    )
                if new_name != old_name:
                    violations.append(
                        f"PROTO_FIELD_RENAMED: {path}:{msg_name} tag={tag} ({old_name} -> {new_name})"
                    )
                if (old_label == "repeated") != (new_label == "repeated"):
                    violations.append(
                        f"PROTO_LABEL_CHANGED: {path}:{msg_name}.{old_name} tag={tag} ({old_label} -> {new_label})"
                    )

    elif suffix == ".sql":
        for m in _SQL_DESTRUCTIVE_RE.finditer(new_content):
            violations.append(f"SQL_DESTRUCTIVE_DDL: {path} -> '{m.group(1)}'")
        old_tables = _parse_sql_tables(old_content)
        new_tables = _parse_sql_tables(new_content)
        for tbl, old_cols in old_tables.items():
            if tbl not in new_tables:
                violations.append(f"SQL_TABLE_DELETED: {path}:{tbl}")
                continue
            new_cols = new_tables[tbl]
            for col, old_type in old_cols.items():
                if col not in new_cols:
                    violations.append(f"SQL_COLUMN_DELETED: {path}:{tbl}.{col}")
                elif new_cols[col] != old_type:
                    violations.append(
                        f"SQL_COLUMN_TYPE_CHANGED: {path}:{tbl}.{col} ({old_type} -> {new_cols[col]})"
                    )

    elif suffix == ".py" and not Path(path).name.endswith("_test.py"):
        old_schemas = _parse_python_schemas(old_content)
        new_schemas = _parse_python_schemas(new_content)
        for cls_name, old_fields in old_schemas.items():
            if cls_name not in new_schemas:
                violations.append(f"SCHEMA_CLASS_DELETED: {path}:{cls_name}")
                continue
            new_fields = new_schemas[cls_name]
            for fname, old_type in old_fields.items():
                if fname not in new_fields:
                    violations.append(f"SCHEMA_FIELD_DELETED: {path}:{cls_name}.{fname}")
                elif new_fields[fname] != old_type:
                    violations.append(
                        f"SCHEMA_FIELD_TYPE_CHANGED: {path}:{cls_name}.{fname} ({old_type} -> {new_fields[fname]})"
                    )

    return violations


def _clean_git_env_dict() -> Dict[str, str]:
    env = os.environ.copy()
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_PREFIX"):
        env.pop(var, None)
    return env


def scan_repo_schema_wire_changes(
    repo_root: str | Path,
    base_ref: str = "HEAD",
) -> RuntimeGuardReceipt:
    """Scans working-tree/staged changes against base_ref for breaking schema/wire mutations."""
    pillar = "Pillar 19: Schema & Wire Breaking Gate"
    root = Path(repo_root).resolve()
    if not (root / ".git").exists():
        return RuntimeGuardReceipt(
            pillar_name=pillar,
            passed=True,
            exit_code=0,
            decision="NO_GIT_SKIPPED",
            violations=[],
            telemetry={"repo_root": str(root), "checked_files": 0},
        )

    env = _clean_git_env_dict()
    diff_res = subprocess.run(
        ["git", "diff", "--name-only", base_ref],
        cwd=str(root),
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if diff_res.returncode != 0:
        return RuntimeGuardReceipt(
            pillar_name=pillar,
            passed=True,
            exit_code=0,
            decision="NO_BASE_REF_SKIPPED",
            violations=[],
            telemetry={"repo_root": str(root), "checked_files": 0},
        )

    changed_paths = [
        p.strip()
        for p in diff_res.stdout.splitlines()
        if p.strip()
        and Path(p.strip()).suffix.lower() in {".proto", ".sql", ".py"}
        and not Path(p.strip()).name.endswith("_test.py")
    ]
    violations: List[str] = []
    checked = 0

    for rel_path in changed_paths:
        old_res = subprocess.run(
            ["git", "show", f"{base_ref}:{rel_path}"],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
        if old_res.returncode != 0:
            # Newly added file in working tree cannot break prior wire contract unless destructive SQL DDL
            target_file = root / rel_path
            if target_file.is_file() and Path(rel_path).suffix.lower() == ".sql":
                checked += 1
                violations.extend(
                    check_schema_wire_compatibility("", target_file.read_text(encoding="utf-8"), rel_path)
                )
            continue

        target_file = root / rel_path
        if not target_file.is_file():
            if Path(rel_path).suffix.lower() in {".proto", ".sql"}:
                violations.append(f"SCHEMA_FILE_DELETED: {rel_path}")
            continue

        checked += 1
        new_content = target_file.read_text(encoding="utf-8")
        violations.extend(check_schema_wire_compatibility(old_res.stdout, new_content, rel_path))

    passed = len(violations) == 0
    return RuntimeGuardReceipt(
        pillar_name=pillar,
        passed=passed,
        exit_code=0 if passed else 1,
        decision="SCHEMA_WIRE_COMPATIBLE" if passed else "BREAKING_SCHEMA_CHANGE",
        violations=violations,
        telemetry={"repo_root": str(root), "checked_files": checked},
    )


def evaluate_schema_wire_guard(spec: SchemaWireSpec) -> RuntimeGuardReceipt:
    """Evaluates Pillar 19 Schema & Wire Breaking Gate on explicit pairs and/or repo diff."""
    pillar = "Pillar 19: Schema & Wire Breaking Gate"
    violations: List[str] = []
    pairs_checked = 0

    for pair in spec.schema_pairs:
        path = str(pair.get("path", "")).strip()
        if not path:
            return RuntimeGuardReceipt(
                pillar_name=pillar,
                passed=False,
                exit_code=2,
                decision="INVALID_INPUT",
                violations=["schema_pairs entry missing 'path'"],
            )
        old_c = str(pair.get("old_content", ""))
        new_c = str(pair.get("new_content", ""))
        pairs_checked += 1
        violations.extend(check_schema_wire_compatibility(old_c, new_c, path))

    if spec.repo_root and not spec.schema_pairs:
        repo_rec = scan_repo_schema_wire_changes(spec.repo_root, base_ref=spec.base_ref)
        violations.extend(repo_rec.violations)
        pairs_checked += int(repo_rec.telemetry.get("checked_files", 0))

    passed = len(violations) == 0
    return RuntimeGuardReceipt(
        pillar_name=pillar,
        passed=passed,
        exit_code=0 if passed else 1,
        decision="SCHEMA_WIRE_COMPATIBLE" if passed else "BREAKING_SCHEMA_CHANGE",
        violations=violations,
        telemetry={"pairs_checked": pairs_checked},
    )


# ---------------------------------------------------------------------------
# Pillar 20: Human-Owner Lock Boundaries & Service Guard Evaluator
# ---------------------------------------------------------------------------
DEFAULT_HUMAN_OWNER_LOCK_PATTERNS: Tuple[str, ...] = (
    "services/idfc_dispute/case_facts.json",
    "services/idfc_dispute/gotchas.json",
    "services/idfc_dispute/research_dossier.json",
    "services/idfc_dispute/*_gate.py",
)

_BOUNDARY_HEADER_RE = re.compile(r"#\s*AI Agent Mutation Boundaries:", re.IGNORECASE)
_BOUNDARY_ITEM_RE = re.compile(r"^\s*#\s*-\s*([^\s(]+)")


def extract_human_owner_boundaries(
    repo_root: Optional[str | Path] = None,
) -> List[str]:
    """Extracts AI Agent Mutation Boundaries from g3doc/*_master_runbook_sre_architecture.md."""
    patterns: List[str] = list(DEFAULT_HUMAN_OWNER_LOCK_PATTERNS)
    root = Path(repo_root).resolve() if repo_root else Path(__file__).resolve().parent.parent
    g3doc_dir = root / "g3doc"
    if not g3doc_dir.is_dir():
        return sorted(set(patterns))

    for rb in sorted(g3doc_dir.glob("*_master_runbook_sre_architecture.md")):
        raw = rb.read_text(encoding="utf-8", errors="ignore")
        if not _BOUNDARY_HEADER_RE.search(raw):
            continue
        pkg_match = _DECLARED_PKG_RE.search(raw)
        if pkg_match:
            pkg_prefix = pkg_match.group(1).strip("/")
        else:
            stem = rb.name.removesuffix("_master_runbook_sre_architecture.md")
            pkg_prefix = f"services/{stem}"

        in_block = False
        for line in raw.splitlines():
            if _BOUNDARY_HEADER_RE.search(line):
                in_block = True
                continue
            if in_block:
                stripped = line.strip()
                if not stripped.startswith("#"):
                    in_block = False
                    continue
                m = _BOUNDARY_ITEM_RE.match(line)
                if m:
                    entry = m.group(1).strip().lstrip("./")
                    if entry.startswith("services/"):
                        patterns.append(entry)
                    else:
                        patterns.append(f"{pkg_prefix}/{entry}")

    return sorted(set(patterns))


def evaluate_human_owner_locks(
    modified_files: List[str],
    repo_root: Optional[str | Path] = None,
) -> RuntimeGuardReceipt:
    """Hard-blocks AI mutations to files protected by AI Agent Mutation Boundaries."""
    pillar = "Pillar 20: Human-Owner Lock Boundary Guard"
    patterns = extract_human_owner_boundaries(repo_root)
    violations: List[str] = []

    for rel_path in modified_files:
        norm = str(rel_path).strip().replace("\\", "/").lstrip("./")
        if not norm:
            continue
        for pat in patterns:
            if fnmatch.fnmatch(norm, pat):
                violations.append(
                    f"HUMAN_OWNER_LOCK_VIOLATION: '{norm}' is locked under AI Agent Mutation Boundaries ('{pat}')"
                )
                break

    passed = len(violations) == 0
    return RuntimeGuardReceipt(
        pillar_name=pillar,
        passed=passed,
        exit_code=0 if passed else 1,
        decision="HUMAN_OWNER_LOCKS_INTACT" if passed else "HUMAN_OWNER_LOCK_VIOLATION",
        violations=violations,
        telemetry={"checked_files": len(modified_files), "boundary_patterns": patterns},
    )


def _git_changed_files_for_service(root: Path, service: str) -> List[str]:
    if not (root / ".git").exists():
        return []
    svc_rel = f"services/{service}"
    env = os.environ.copy()
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_PREFIX"):
        env.pop(var, None)
    changed: Set[str] = set()
    for cmd in (
        ["git", "diff", "--name-only", "HEAD", "--", svc_rel],
        ["git", "diff", "--cached", "--name-only", "--", svc_rel],
        ["git", "ls-files", "--others", "--exclude-standard", "--", svc_rel],
    ):
        res = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, check=False, env=env)
        if res.returncode == 0 and res.stdout:
            for ln in res.stdout.splitlines():
                if ln.strip():
                    changed.add(ln.strip())
    return sorted(changed)


def evaluate_service_guards(
    service: str,
    repo_root: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Runs Pillar 18 (Runbook Drift), Pillar 19 (Schema Wire), and Pillar 20 (Owner Locks) for a service."""
    root = Path(repo_root).resolve() if repo_root else Path(__file__).resolve().parent.parent
    svc_clean = service.strip().replace("services/", "").strip("/")
    if not (root / "services" / svc_clean).is_dir():
        rec = RuntimeGuardReceipt(
            pillar_name="Pillar 20: Service Runtime Guard",
            passed=False,
            exit_code=2,
            decision="INVALID_INPUT",
            violations=[f"Unknown service directory: services/{svc_clean}"],
            telemetry={"service": svc_clean, "repo_root": str(root)},
        )
        return {
            "passed": False,
            "exit_code": 2,
            "decision": "INVALID_INPUT",
            "service": svc_clean,
            "violations": rec.violations,
            "receipts": [rec.to_dict()],
        }

    p18 = evaluate_runbook_code_drift(root, service=svc_clean)
    p19 = scan_repo_schema_wire_changes(root)
    dirty_files = _git_changed_files_for_service(root, svc_clean)
    p20 = evaluate_human_owner_locks(dirty_files, repo_root=root)

    receipts = [p18, p19, p20]
    violations = [v for r in receipts for v in r.violations]
    max_exit = max(r.exit_code for r in receipts)
    passed = max_exit == 0
    return {
        "passed": passed,
        "exit_code": max_exit,
        "decision": "SERVICE_GUARDS_COMPLIANT" if passed else ("FAIL_CLOSED_INPUT" if max_exit == 2 else "SERVICE_POLICY_BREACH"),
        "service": svc_clean,
        "violations": violations,
        "receipts": [r.to_dict() for r in receipts],
    }


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------
def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Pillar 14-20 Runtime Guardrails & SRE Production Invariant Engine"
    )
    parser.add_argument("--spec-file", help="Path to JSON file containing runtime guard specs")
    parser.add_argument("--spec-json", help="Inline JSON string containing runtime guard specs")
    parser.add_argument("--service", help="Run Pillar 18/19/20 guards for a canonical service (e.g. botmart)")
    parser.add_argument("--repo-root", default=None, help="Repository root override")
    parser.add_argument("--now", help="ISO-8601 UTC timestamp override (e.g. 2026-11-28T12:00:00+00:00)")
    parser.add_argument("--json", action="store_true", help="Emit full result in JSON format")

    if argv is None:
        argv = sys.argv[1:]

    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2

    if args.service:
        res = evaluate_service_guards(args.service, repo_root=args.repo_root)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            badge = "🟢 COMPLIANT" if res["passed"] else ("🚨 FAIL-CLOSED" if res["exit_code"] == 2 else "❌ POLICY BREACH")
            print(f"[RUNTIME-GUARDS] {badge} (service={res['service']}) · Exit Code: {res['exit_code']}")
            for rc in res["receipts"]:
                r_badge = "PASS" if rc["passed"] else "FAIL"
                print(f"  • {rc['pillar_name']}: [{r_badge}] {rc['decision']}")
                for v in rc["violations"]:
                    print(f"     ✗ {v}")
        return int(res["exit_code"])

    if not args.spec_file and not args.spec_json:
        print("[RUNTIME-GUARDS] Fail-closed: Must provide --service, --spec-file, or --spec-json", file=sys.stderr)
        return 2

    raw_data: str
    if args.spec_file:
        p = Path(args.spec_file)
        if not p.is_file():
            print(f"[RUNTIME-GUARDS] Fail-closed: Spec file not found: {p}", file=sys.stderr)
            return 2
        try:
            raw_data = p.read_text(encoding="utf-8")
        except Exception as e:
            print(f"[RUNTIME-GUARDS] Fail-closed: Failed to read spec file: {e}", file=sys.stderr)
            return 2
    else:
        raw_data = args.spec_json

    try:
        payload = json.loads(raw_data)
        if not isinstance(payload, dict):
            print("[RUNTIME-GUARDS] Fail-closed: Spec payload must be a JSON object", file=sys.stderr)
            return 2
    except Exception as e:
        print(f"[RUNTIME-GUARDS] Fail-closed: Corrupt JSON payload: {e}", file=sys.stderr)
        return 2

    now_utc = None
    if args.now:
        try:
            now_utc = datetime.fromisoformat(args.now.replace("Z", "+00:00"))
            if now_utc.tzinfo is None:
                print("[RUNTIME-GUARDS] Fail-closed: --now must be timezone-aware (+00:00 UTC)", file=sys.stderr)
                return 2
        except Exception as e:
            print(f"[RUNTIME-GUARDS] Fail-closed: Invalid --now format: {e}", file=sys.stderr)
            return 2

    try:
        res = evaluate_runtime_guards_suite(payload, now_utc=now_utc)
    except Exception as e:
        print(f"[RUNTIME-GUARDS] Fail-closed: Execution exception: {e}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(res, indent=2))
    else:
        badge = "🟢 COMPLIANT" if res["passed"] else ("🚨 FAIL-CLOSED" if res["exit_code"] == 2 else "❌ POLICY BREACH")
        print(f"[RUNTIME-GUARDS] {badge} · Exit Code: {res['exit_code']}")
        print(f"  • Decision: {res['decision']}")
        for rc in res["receipts"]:
            r_badge = "PASS" if rc["passed"] else "FAIL"
            print(f"  • {rc['pillar_name']}: [{r_badge}] {rc['decision']}")
            if rc["violations"]:
                for v in rc["violations"]:
                    print(f"     ✗ {v}")

    return int(res["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
