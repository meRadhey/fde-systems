#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Google SRE Ch. 8 — Hermetic N-1 Compatibility & Auto-Rollback Gate.

Verifies before any production promotion (N -> N+1) that:
1. A verified immutable artifact digest (N-1 known-good release) exists in the release ledger.
2. Any schema/contract migration in N+1 satisfies Expand-and-Contract (N-1 backward compatibility),
   strictly blocking destructive mutations (DROP_COLUMN, DROP_TABLE, REMOVE_FIELD, TYPE_NARROWING,
   RENAME_FIELD) in the same single-step release.

CLI Contract:
  Exit 0: Promotion permitted (verified N-1 artifact + backward compatible schema).
  Exit 1: Promotion blocked (destructive schema mutation or missing N-1 release digest).
  Exit 2: Malformed JSON or invalid schema.
"""

from dataclasses import asdict, dataclass, field
from enum import Enum
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Set, Tuple


class SchemaMutationType(str, Enum):
    # Compatible (Expand phase)
    ADD_COLUMN = "ADD_COLUMN"
    ADD_FIELD = "ADD_FIELD"
    ADD_TABLE = "ADD_TABLE"
    WIDEN_TYPE = "WIDEN_TYPE"
    ADD_INDEX = "ADD_INDEX"

    # Destructive / Forbidden in N->N+1 (Contract violation)
    DROP_COLUMN = "DROP_COLUMN"
    DROP_TABLE = "DROP_TABLE"
    REMOVE_FIELD = "REMOVE_FIELD"
    TYPE_NARROWING = "TYPE_NARROWING"
    RENAME_FIELD = "RENAME_FIELD"


DESTRUCTIVE_MUTATIONS: Set[str] = {
    SchemaMutationType.DROP_COLUMN.value,
    SchemaMutationType.DROP_TABLE.value,
    SchemaMutationType.REMOVE_FIELD.value,
    SchemaMutationType.TYPE_NARROWING.value,
    SchemaMutationType.RENAME_FIELD.value,
}

VALID_N_MINUS_1_STATUSES = frozenset(
    {"VERIFIED_HEALTHY", "COMMITTED", "DEPLOYED", "HEALTHY", "CANARY_PASSED"}
)


@dataclass
class ReleaseRecord:
    release_id: str
    artifact_digest: str  # e.g. "sha256:abc..."
    status: str
    deployed_at_utc: Optional[str] = None


@dataclass
class MigrationStep:
    operation: str
    target: str
    details: Optional[str] = None


@dataclass
class RollbackGateReport:
    service: str
    current_release: str
    target_release: str
    passed: bool
    exit_code: int
    decision: str
    n_minus_1_verified: bool
    n_minus_1_digest: Optional[str]
    backward_compatible: bool
    destructive_operations: List[str] = field(default_factory=list)
    details: List[str] = field(default_factory=list)


def evaluate_rollback_gate(spec_dict: Dict[str, Any]) -> RollbackGateReport:
    """Evaluates N-1 artifact availability and Expand-and-Contract schema compatibility."""
    service = spec_dict.get("service", "unknown_service")
    current_release = spec_dict.get("current_release_n", "unknown_current")
    target_release = spec_dict.get("target_release_n_plus_1", "unknown_target")

    details: List[str] = []
    destructive_ops: List[str] = []

    # 1. Verify immutable N-1 release artifact digest exists in ledger
    ledger_raw = spec_dict.get("release_ledger", [])
    if not isinstance(ledger_raw, list):
        raise ValueError("release_ledger must be a list of release records")

    n_minus_1_verified = False
    n_minus_1_digest = None

    for entry in ledger_raw:
        if not isinstance(entry, dict):
            continue
        rel_id = entry.get("release_id")
        digest = entry.get("artifact_digest", "").strip()
        status = entry.get("status", "").upper()

        if rel_id == current_release:
            # Check digest validity (must start with sha256: or be 64-char hex)
            is_valid_digest = (
                (digest.startswith("sha256:") and len(digest) >= 71)
                or (len(digest) == 64 and all(c in "0123456789abcdefABCDEF" for c in digest))
            )
            is_valid_status = status in VALID_N_MINUS_1_STATUSES

            if is_valid_digest and is_valid_status:
                n_minus_1_verified = True
                n_minus_1_digest = digest
                details.append(
                    f"N-1 release '{rel_id}' verified healthy in ledger with immutable digest: {digest[:24]}..."
                )
                break
            elif not is_valid_digest:
                details.append(f"N-1 release '{rel_id}' has invalid/missing artifact digest: '{digest}'")
            elif not is_valid_status:
                details.append(f"N-1 release '{rel_id}' status '{status}' is not verified healthy")

    if not n_minus_1_verified:
        details.append(
            f"Blocking Invariant: No verified immutable artifact digest found for N-1 release '{current_release}'."
        )

    # 2. Verify Expand-and-Contract (N-1 backward compatibility)
    migrations_raw = spec_dict.get("schema_migrations", [])
    if not isinstance(migrations_raw, list):
        raise ValueError("schema_migrations must be a list of migration operations")

    for mig in migrations_raw:
        if not isinstance(mig, dict):
            continue
        op = mig.get("operation", "").strip().upper()
        target = mig.get("target", "").strip()

        if op in DESTRUCTIVE_MUTATIONS:
            destructive_ops.append(f"{op} on {target}")
            details.append(
                f"Destructive mutation '{op}' on target '{target}' violates Expand-and-Contract law. "
                "Immediate drops/renames in N->N+1 cause instant rollback failures. "
                "Must use two-phase rollout (Phase 1: Expand/Add, Phase 2: Contract/Drop after N drained)."
            )

    backward_compatible = len(destructive_ops) == 0
    if backward_compatible:
        details.append(
            f"Expand-and-Contract verified: {len(migrations_raw)} migration operation(s) are non-destructive."
        )

    # 3. Overall Gate Verdict
    passed = n_minus_1_verified and backward_compatible
    exit_code = 0 if passed else 1

    if not n_minus_1_verified and not backward_compatible:
        decision = "BLOCKED_MISSING_N_MINUS_1_AND_DESTRUCTIVE_SCHEMA"
    elif not n_minus_1_verified:
        decision = "BLOCKED_MISSING_N_MINUS_1_DIGEST"
    elif not backward_compatible:
        decision = "BLOCKED_DESTRUCTIVE_SCHEMA_MUTATION"
    else:
        decision = "PROMOTION_PERMITTED"

    return RollbackGateReport(
        service=service,
        current_release=current_release,
        target_release=target_release,
        passed=passed,
        exit_code=exit_code,
        decision=decision,
        n_minus_1_verified=n_minus_1_verified,
        n_minus_1_digest=n_minus_1_digest,
        backward_compatible=backward_compatible,
        destructive_operations=destructive_ops,
        details=details,
    )


def main(argv: Optional[List[str]] = None) -> int:
    """CLI contract runner for Google SRE Hermetic N-1 Compatibility & Rollback Gate:

    Exit 0: Promotion permitted.
    Exit 1: Promotion blocked by destructive schema change or missing N-1 artifact.
    Exit 2: Bad input / invalid JSON / schema error.
    """
    import argparse

    parser = argparse.ArgumentParser(
        description="Google SRE Ch. 8 Hermetic N-1 Compatibility & Auto-Rollback Gate."
    )
    parser.add_argument("--spec", required=True, help="Path to rollback spec JSON file or inline JSON string")
    parser.add_argument("--json", action="store_true", help="Output structured JSON verdict")

    if argv is None:
        argv = sys.argv[1:]

    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2

    try:
        s_str = args.spec.strip()
        if s_str.startswith("{"):
            raw_s = s_str
        else:
            raw_s = Path(args.spec).read_text(encoding="utf-8")
        data = json.loads(raw_s)
        if not isinstance(data, dict):
            raise ValueError("Rollback spec must be a JSON object")

        report = evaluate_rollback_gate(data)
    except Exception as exc:
        sys.stderr.write(f"Error loading --spec: {exc}\n")
        return 2

    out_dict = asdict(report)
    if args.json:
        print(json.dumps(out_dict, indent=2))
    else:
        badge = "🟢 PROMOTION PERMITTED" if report.passed else "❌ PROMOTION BLOCKED"
        print(f"[ROLLBACK-CONTROLLER] {badge} · Exit Code: {report.exit_code}")
        print(
            f"  • Service: {report.service} | Promotion: {report.current_release} -> {report.target_release} | "
            f"Decision: {report.decision}"
        )
        print(
            f"  • Invariants: N-1 Artifact={'VERIFIED' if report.n_minus_1_verified else 'MISSING'} | "
            f"Backward Compatible={'YES' if report.backward_compatible else 'NO'}"
        )
        if report.destructive_operations:
            print("  • Destructive Mutations Blocked:")
            for op in report.destructive_operations:
                print(f"     - {op}")
        if report.details:
            print("  • Diagnostic Details:")
            for d in report.details:
                print(f"     - {d}")

    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
