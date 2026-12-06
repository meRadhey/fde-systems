"""production.rto_rpo_drill: SRE Pillar 19 Deterministic RTO & RPO Recovery & Replay Engine.

Pillar 19 Invariants:
  • Snapshots ledger/state file in an isolated temporary location.
  • Performs simulated replay and recovery.
  • Cryptographically verifies SHA-256 state digest integrity.
  • Asserts data loss within Recovery Point Objective: data_loss_seconds <= max_rpo_seconds.
  • Asserts recovery duration within Recovery Time Objective: elapsed_ms <= max_rto_ms.
  • Enforces atomic write pattern (temp file + fsync + os.replace).

Deterministic POSIX Exit Codes:
  • 0: PASS / COMPLIANT (within all RTO, RPO, and hash integrity bounds)
  • 1: SRE BREACH (RTO breach, RPO data loss breach, or SHA-256 corruption)
  • 2: CORRUPT SCHEMA / MISSING INPUT / FAIL-CLOSED
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class RtoRpoSpec:
    """Specification for RTO and RPO recovery targets."""

    source_state_file: str
    max_rto_ms: float
    max_rpo_seconds: float
    last_checkpoint_utc: datetime
    replay_event_log_file: Optional[str] = None

    def validate(self) -> Tuple[bool, List[str]]:
        violations: List[str] = []
        if self.max_rto_ms <= 0:
            violations.append(f"max_rto_ms must be > 0, got {self.max_rto_ms}")
        if self.max_rpo_seconds < 0:
            violations.append(f"max_rpo_seconds cannot be negative, got {self.max_rpo_seconds}")
        if self.last_checkpoint_utc.tzinfo is None:
            violations.append("last_checkpoint_utc must be timezone-aware (+00:00 UTC)")
        return len(violations) == 0, violations


@dataclass
class RtoRpoReceipt:
    """Receipt summarizing recovery drill metrics and invariant checks."""

    drill_id: str
    passed: bool
    exit_code: int
    decision: str
    source_sha256: str
    restored_sha256: str
    elapsed_rto_ms: float
    max_rto_ms: float
    data_loss_seconds: float
    max_rpo_seconds: float
    replayed_events_count: int = 0
    violations: List[str] = field(default_factory=list)
    details: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def compute_sha256(path: Path) -> str:
    """Computes hex SHA-256 digest of a file in 64KB chunks."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def atomic_write(target_path: Path, content: bytes) -> None:
    """Atomically writes content using temp file, fsync, and atomic os.replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = target_path.with_name(f"{target_path.name}.tmp.{os.getpid()}.{time.monotonic_ns()}")
    with temp_path.open("wb") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp_path, target_path)


def run_rto_rpo_drill(
    spec: RtoRpoSpec,
    now_utc: Optional[datetime] = None,
) -> RtoRpoReceipt:
    """Executes hermetic RTO/RPO recovery and replay drill."""
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    elif now_utc.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware (+00:00 UTC)")

    valid, errors = spec.validate()
    if not valid:
        return RtoRpoReceipt(
            drill_id="drill-invalid",
            passed=False,
            exit_code=2,
            decision="INVALID_SPEC",
            source_sha256="",
            restored_sha256="",
            elapsed_rto_ms=0.0,
            max_rto_ms=spec.max_rto_ms,
            data_loss_seconds=0.0,
            max_rpo_seconds=spec.max_rpo_seconds,
            violations=errors,
        )

    src_p = Path(spec.source_state_file)
    if not src_p.is_file():
        return RtoRpoReceipt(
            drill_id="drill-missing-src",
            passed=False,
            exit_code=2,
            decision="FILE_NOT_FOUND",
            source_sha256="",
            restored_sha256="",
            elapsed_rto_ms=0.0,
            max_rto_ms=spec.max_rto_ms,
            data_loss_seconds=0.0,
            max_rpo_seconds=spec.max_rpo_seconds,
            violations=[f"Source state file not found: {src_p}"],
        )

    # Calculate data loss duration (RPO)
    if now_utc < spec.last_checkpoint_utc:
        return RtoRpoReceipt(
            drill_id="drill-clock-skew",
            passed=False,
            exit_code=2,
            decision="INVALID_TIMESTAMP",
            source_sha256="",
            restored_sha256="",
            elapsed_rto_ms=0.0,
            max_rto_ms=spec.max_rto_ms,
            data_loss_seconds=0.0,
            max_rpo_seconds=spec.max_rpo_seconds,
            violations=[f"now_utc {now_utc.isoformat()} is before last_checkpoint_utc {spec.last_checkpoint_utc.isoformat()}"],
        )

    data_loss_seconds = (now_utc - spec.last_checkpoint_utc).total_seconds()

    # Read and hash source state
    try:
        src_bytes = src_p.read_bytes()
        src_hash = compute_sha256(src_p)
    except Exception as e:
        return RtoRpoReceipt(
            drill_id="drill-read-err",
            passed=False,
            exit_code=2,
            decision="READ_ERROR",
            source_sha256="",
            restored_sha256="",
            elapsed_rto_ms=0.0,
            max_rto_ms=spec.max_rto_ms,
            data_loss_seconds=data_loss_seconds,
            max_rpo_seconds=spec.max_rpo_seconds,
            violations=[f"Failed to read source file: {e}"],
        )

    # Perform isolated snapshot and recovery measurement (RTO)
    t_start_ns = time.monotonic_ns()
    temp_dir = Path(tempfile.mkdtemp(prefix="rto_rpo_drill_"))
    replayed_events = 0
    try:
        snapshot_dest = temp_dir / "snapshot_recovery.dat"
        # Atomic snapshot write
        atomic_write(snapshot_dest, src_bytes)

        # Optional event log replay simulation
        if spec.replay_event_log_file:
            log_p = Path(spec.replay_event_log_file)
            if not log_p.is_file():
                return RtoRpoReceipt(
                    drill_id="drill-missing-log",
                    passed=False,
                    exit_code=2,
                    decision="REPLAY_LOG_NOT_FOUND",
                    source_sha256=src_hash,
                    restored_sha256="",
                    elapsed_rto_ms=0.0,
                    max_rto_ms=spec.max_rto_ms,
                    data_loss_seconds=data_loss_seconds,
                    max_rpo_seconds=spec.max_rpo_seconds,
                    violations=[f"Replay log file not found: {log_p}"],
                )
            # Replay lines
            with log_p.open("rb") as lf:
                for line in lf:
                    if line.strip():
                        replayed_events += 1

        restored_hash = compute_sha256(snapshot_dest)
        elapsed_ns = time.monotonic_ns() - t_start_ns
        elapsed_rto_ms = round(elapsed_ns / 1_000_000.0, 3)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    violations: List[str] = []

    # Invariant 1: Cryptographic state integrity (SHA-256 match)
    if src_hash != restored_hash:
        violations.append(
            f"SHA-256 mismatch: source {src_hash} != restored {restored_hash}. State corruption detected."
        )

    # Invariant 2: Recovery Point Objective (RPO)
    if data_loss_seconds > spec.max_rpo_seconds:
        violations.append(
            f"RPO breach: data loss duration {data_loss_seconds:.2f}s exceeds max allowed {spec.max_rpo_seconds:.2f}s."
        )

    # Invariant 3: Recovery Time Objective (RTO)
    if elapsed_rto_ms > spec.max_rto_ms:
        violations.append(
            f"RTO breach: recovery duration {elapsed_rto_ms:.2f}ms exceeds max allowed {spec.max_rto_ms:.2f}ms."
        )

    drill_id = f"drill-{hashlib.sha256(f'{src_hash}:{now_utc.isoformat()}'.encode()).hexdigest()[:12]}"

    if violations:
        return RtoRpoReceipt(
            drill_id=drill_id,
            passed=False,
            exit_code=1,
            decision="RTO_RPO_BREACH",
            source_sha256=src_hash,
            restored_sha256=restored_hash,
            elapsed_rto_ms=elapsed_rto_ms,
            max_rto_ms=spec.max_rto_ms,
            data_loss_seconds=data_loss_seconds,
            max_rpo_seconds=spec.max_rpo_seconds,
            replayed_events_count=replayed_events,
            violations=violations,
            details={
                "source_file": str(src_p),
                "now_utc": now_utc.isoformat(),
                "last_checkpoint_utc": spec.last_checkpoint_utc.isoformat(),
            },
        )

    return RtoRpoReceipt(
        drill_id=drill_id,
        passed=True,
        exit_code=0,
        decision="RTO_RPO_COMPLIANT",
        source_sha256=src_hash,
        restored_sha256=restored_hash,
        elapsed_rto_ms=elapsed_rto_ms,
        max_rto_ms=spec.max_rto_ms,
        data_loss_seconds=data_loss_seconds,
        max_rpo_seconds=spec.max_rpo_seconds,
        replayed_events_count=replayed_events,
        violations=[],
        details={
            "source_file": str(src_p),
            "now_utc": now_utc.isoformat(),
            "last_checkpoint_utc": spec.last_checkpoint_utc.isoformat(),
        },
    )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Pillar 19 RTO/RPO Recovery & Replay Drill Engine"
    )
    parser.add_argument("--spec-file", help="Path to JSON file with RTO/RPO spec")
    parser.add_argument("--spec-json", help="Inline JSON with RTO/RPO spec")
    parser.add_argument("--source-file", help="Direct path to state/ledger file")
    parser.add_argument("--max-rto-ms", type=float, default=500.0, help="Max allowed RTO in ms (default: 500ms)")
    parser.add_argument("--max-rpo-seconds", type=float, default=300.0, help="Max allowed RPO in seconds (default: 300s)")
    parser.add_argument("--last-checkpoint", help="ISO-8601 UTC timestamp of last checkpoint")
    parser.add_argument("--replay-log", help="Path to event log file for replay")
    parser.add_argument("--now", help="ISO-8601 UTC timestamp override")
    parser.add_argument("--json", action="store_true", help="Emit full JSON output")

    if argv is None:
        argv = sys.argv[1:]

    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2

    now_utc = None
    if args.now:
        try:
            now_utc = datetime.fromisoformat(args.now.replace("Z", "+00:00"))
            if now_utc.tzinfo is None:
                print("[RTO-RPO-DRILL] Fail-closed: --now must be timezone-aware (+00:00 UTC)", file=sys.stderr)
                return 2
        except Exception as e:
            print(f"[RTO-RPO-DRILL] Fail-closed: Invalid --now format: {e}", file=sys.stderr)
            return 2
    else:
        now_utc = datetime.now(timezone.utc)

    # Build spec
    spec: RtoRpoSpec
    if args.spec_file or args.spec_json:
        raw_json: str
        if args.spec_file:
            p = Path(args.spec_file)
            if not p.is_file():
                print(f"[RTO-RPO-DRILL] Fail-closed: Spec file not found: {p}", file=sys.stderr)
                return 2
            try:
                raw_json = p.read_text(encoding="utf-8")
            except Exception as e:
                print(f"[RTO-RPO-DRILL] Fail-closed: Failed to read spec file: {e}", file=sys.stderr)
                return 2
        else:
            raw_json = args.spec_json

        try:
            payload = json.loads(raw_json)
            if not isinstance(payload, dict):
                print("[RTO-RPO-DRILL] Fail-closed: Spec must be a JSON object", file=sys.stderr)
                return 2
            last_cp = datetime.fromisoformat(str(payload["last_checkpoint_utc"]).replace("Z", "+00:00"))
            spec = RtoRpoSpec(
                source_state_file=str(payload["source_state_file"]),
                max_rto_ms=float(payload.get("max_rto_ms", 500.0)),
                max_rpo_seconds=float(payload.get("max_rpo_seconds", 300.0)),
                last_checkpoint_utc=last_cp,
                replay_event_log_file=payload.get("replay_event_log_file"),
            )
        except Exception as e:
            print(f"[RTO-RPO-DRILL] Fail-closed: Corrupt spec JSON: {e}", file=sys.stderr)
            return 2
    elif args.source_file:
        if not args.last_checkpoint:
            print("[RTO-RPO-DRILL] Fail-closed: Must provide --last-checkpoint when using --source-file", file=sys.stderr)
            return 2
        try:
            last_cp = datetime.fromisoformat(args.last_checkpoint.replace("Z", "+00:00"))
            if last_cp.tzinfo is None:
                print("[RTO-RPO-DRILL] Fail-closed: --last-checkpoint must be timezone-aware (+00:00 UTC)", file=sys.stderr)
                return 2
            spec = RtoRpoSpec(
                source_state_file=args.source_file,
                max_rto_ms=args.max_rto_ms,
                max_rpo_seconds=args.max_rpo_seconds,
                last_checkpoint_utc=last_cp,
                replay_event_log_file=args.replay_log,
            )
        except Exception as e:
            print(f"[RTO-RPO-DRILL] Fail-closed: Invalid parameters: {e}", file=sys.stderr)
            return 2
    else:
        print("[RTO-RPO-DRILL] Fail-closed: Must provide --spec-file, --spec-json, or --source-file", file=sys.stderr)
        return 2

    try:
        receipt = run_rto_rpo_drill(spec, now_utc=now_utc)
    except Exception as e:
        print(f"[RTO-RPO-DRILL] Fail-closed: Execution exception: {e}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(receipt.to_dict(), indent=2))
    else:
        badge = "🟢 COMPLIANT" if receipt.passed else ("🚨 FAIL-CLOSED" if receipt.exit_code == 2 else "❌ SRE BREACH")
        print(f"[RTO-RPO-DRILL] {badge} · Exit Code: {receipt.exit_code}")
        print(f"  • Drill ID: {receipt.drill_id} | Decision: {receipt.decision}")
        print(f"  • RTO: {receipt.elapsed_rto_ms:.2f}ms / max {receipt.max_rto_ms:.2f}ms")
        print(f"  • RPO (Data Loss): {receipt.data_loss_seconds:.2f}s / max {receipt.max_rpo_seconds:.2f}s")
        print(f"  • SHA-256 Integrity: {'MATCH' if receipt.source_sha256 == receipt.restored_sha256 and receipt.source_sha256 else 'MISMATCH'}")
        if receipt.violations:
            print("  • Violations:")
            for v in receipt.violations:
                print(f"     ✗ {v}")

    return int(receipt.exit_code)


if __name__ == "__main__":
    sys.exit(main())
