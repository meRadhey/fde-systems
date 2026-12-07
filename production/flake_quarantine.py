#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Google Sponge Flaky Test Auto-Quarantine with 7-Day Expiry SLA.

Calculates test adjacent flip rates across sliding execution windows,
classifies deterministic vs flaky failures, and enforces a strict 7-day
quarantine expiration SLA to prevent dead test accumulation.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_WINDOW_SIZE = 50
DEFAULT_FLIP_THRESHOLD = 0.05
QUARANTINE_SLA_DAYS = 7


def parse_utc_timestamp(ts: str) -> datetime:
    """Parses ISO-8601 UTC timestamp string into timezone-aware datetime."""
    if not isinstance(ts, str) or not ts.strip():
        raise ValueError(f"Invalid timestamp string: {ts!r}")
    normalized = ts.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class TestRunRecord:
    """Individual test execution record."""

    __test__ = False

    test_id: str
    status: str  # "PASS" or "FAIL"
    timestamp_utc: datetime
    commit_sha: str = ""

    def __post_init__(self) -> None:
        if not self.test_id or not isinstance(self.test_id, str):
            raise ValueError(f"Invalid test_id: {self.test_id!r}")
        normalized_status = self.status.upper()
        if normalized_status not in ("PASS", "FAIL", "PASSED", "FAILED"):
            raise ValueError(f"Invalid status: {self.status!r}; expected PASS|FAIL")


@dataclass
class QuarantineManifestEntry:
    """Quarantine registry entry with mandatory timestamp and SLA tracking."""

    test_id: str
    quarantined_at_utc: datetime
    reason: str = "Automated quarantine: flip rate exceeded threshold"
    owner: str = "sre-quarantine@google.com"


@dataclass
class QuarantineAnalysisReport:
    """Comprehensive evaluation report for all analyzed tests."""

    total_tests_analyzed: int
    healthy_count: int
    flaky_active_count: int
    quarantined_valid_count: int
    quarantine_expired_count: int
    deterministic_fail_count: int
    passed: bool
    exit_code: int
    test_evaluations: Dict[str, Dict[str, Any]]
    action_items: List[str]


def calculate_adjacent_flip_rate(statuses: List[str]) -> float:
    """Calculates status flip rate F = flips / max(1, N - 1).

    Statuses must be ordered chronologically ascending.
    """
    if len(statuses) <= 1:
        return 0.0
    flips = sum(
        1
        for i in range(len(statuses) - 1)
        if statuses[i] != statuses[i + 1]
    )
    return flips / float(len(statuses) - 1)


def evaluate_test_flakiness(
    history: List[TestRunRecord],
    quarantine_manifest: Dict[str, QuarantineManifestEntry],
    now_utc: datetime,
    window_size: int = DEFAULT_WINDOW_SIZE,
    flip_threshold: float = DEFAULT_FLIP_THRESHOLD,
    deterministic_k: int = 3,
) -> QuarantineAnalysisReport:
    """Evaluates test suite history against Sponge Flake Quarantine contracts."""
    grouped: Dict[str, List[TestRunRecord]] = {}
    for r in history:
        grouped.setdefault(r.test_id, []).append(r)

    healthy_count = 0
    flaky_active_count = 0
    quarantined_valid_count = 0
    quarantine_expired_count = 0
    deterministic_fail_count = 0
    evaluations: Dict[str, Dict[str, Any]] = {}
    action_items: List[str] = []

    # Include any tests in quarantine manifest even if not in current history
    all_test_ids = set(grouped.keys()).union(quarantine_manifest.keys())

    for test_id in sorted(all_test_ids):
        runs = grouped.get(test_id, [])
        # Sort chronologically ascending
        runs_sorted = sorted(runs, key=lambda x: x.timestamp_utc)
        # Take last window_size runs
        window_runs = runs_sorted[-window_size:] if runs_sorted else []
        statuses = [
            "FAIL" if r.status.upper() in ("FAIL", "FAILED") else "PASS"
            for r in window_runs
        ]

        flip_rate = calculate_adjacent_flip_rate(statuses)
        is_quarantined = test_id in quarantine_manifest
        classification: str
        days_quarantined: Optional[float] = None
        quarantined_at_iso: Optional[str] = None

        if is_quarantined:
            entry = quarantine_manifest[test_id]
            quarantined_at_iso = entry.quarantined_at_utc.isoformat()
            duration = now_utc - entry.quarantined_at_utc
            days_quarantined = duration.total_seconds() / 86400.0

            if days_quarantined > QUARANTINE_SLA_DAYS:
                classification = "QUARANTINE_EXPIRED"
                quarantine_expired_count += 1
                action_items.append(
                    f"Test '{test_id}' quarantine expired ({days_quarantined:.1f} days > {QUARANTINE_SLA_DAYS} days SLA). Must fix or delete."
                )
            else:
                classification = "QUARANTINED_VALID"
                quarantined_valid_count += 1
        else:
            # Not in quarantine manifest
            latest_k_statuses = statuses[-deterministic_k:] if len(statuses) >= deterministic_k else []
            is_deterministic_fail = (
                len(latest_k_statuses) == deterministic_k
                and all(s == "FAIL" for s in latest_k_statuses)
                and flip_rate == 0.0
            )

            if is_deterministic_fail:
                classification = "DETERMINISTIC_FAIL"
                deterministic_fail_count += 1
                action_items.append(
                    f"Test '{test_id}' has {deterministic_k}+ consecutive failures (F={flip_rate:.2f}). Hard blocker."
                )
            elif flip_rate >= flip_threshold:
                classification = "FLAKY_ACTIVE"
                flaky_active_count += 1
                action_items.append(
                    f"Test '{test_id}' is flaky with flip rate {flip_rate:.3f} >= {flip_threshold}. Requires quarantine or fix."
                )
            elif statuses and statuses[-1] == "FAIL":
                # Single or double failure not yet deterministic
                classification = "DETERMINISTIC_FAIL" if all(s == "FAIL" for s in statuses) else "RECENT_FAIL"
                if classification == "DETERMINISTIC_FAIL":
                    deterministic_fail_count += 1
                    action_items.append(f"Test '{test_id}' failed with zero passes.")
                else:
                    # Flake under threshold but latest failed
                    flaky_active_count += 1
                    action_items.append(f"Test '{test_id}' latest run failed.")
            else:
                classification = "HEALTHY_PASS"
                healthy_count += 1

        evaluations[test_id] = {
            "test_id": test_id,
            "total_runs_in_window": len(statuses),
            "flip_rate": round(flip_rate, 4),
            "classification": classification,
            "quarantined": is_quarantined,
            "days_quarantined": round(days_quarantined, 2) if days_quarantined is not None else None,
            "quarantined_at_utc": quarantined_at_iso,
        }

    # Binary Gate: Exit 0 only if zero deterministic failures, zero unquarantined flaky, zero expired
    has_blocking_violations = (
        deterministic_fail_count > 0
        or flaky_active_count > 0
        or quarantine_expired_count > 0
    )
    passed = not has_blocking_violations
    exit_code = 0 if passed else 1

    return QuarantineAnalysisReport(
        total_tests_analyzed=len(all_test_ids),
        healthy_count=healthy_count,
        flaky_active_count=flaky_active_count,
        quarantined_valid_count=quarantined_valid_count,
        quarantine_expired_count=quarantine_expired_count,
        deterministic_fail_count=deterministic_fail_count,
        passed=passed,
        exit_code=exit_code,
        test_evaluations=evaluations,
        action_items=action_items,
    )


def load_history_json(raw: str) -> List[TestRunRecord]:
    """Parses JSON history array from raw string or file content."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Corrupt JSON history: {exc}") from exc

    if not isinstance(data, list):
        raise ValueError(f"History payload must be a JSON array, got {type(data).__name__}")

    records: List[TestRunRecord] = []
    for idx, item in enumerate(data):
        if not isinstance(item, dict):
            raise ValueError(f"History entry #{idx} is not an object: {item}")
        test_id = item.get("test_id") or item.get("test_name")
        status = item.get("status")
        ts_str = item.get("timestamp_utc") or item.get("timestamp_iso")
        if not test_id or not status or not ts_str:
            raise ValueError(
                f"History entry #{idx} missing required fields (test_id, status, timestamp_utc): {item}"
            )
        dt = parse_utc_timestamp(ts_str)
        records.append(
            TestRunRecord(
                test_id=test_id,
                status=status,
                timestamp_utc=dt,
                commit_sha=item.get("commit_sha", ""),
            )
        )
    return records


def load_manifest_json(raw: str) -> Dict[str, QuarantineManifestEntry]:
    """Parses quarantine manifest JSON."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Corrupt JSON manifest: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(f"Manifest payload must be a JSON object, got {type(data).__name__}")

    quarantined = data.get("quarantined_tests", {})
    if isinstance(quarantined, list):
        # Support list format: [{"test_id": "...", "quarantined_at_utc": "..."}]
        manifest_map: Dict[str, QuarantineManifestEntry] = {}
        for item in quarantined:
            tid = item.get("test_id")
            ts = item.get("quarantined_at_utc")
            if tid and ts:
                manifest_map[tid] = QuarantineManifestEntry(
                    test_id=tid,
                    quarantined_at_utc=parse_utc_timestamp(ts),
                    reason=item.get("reason", "Automated quarantine"),
                    owner=item.get("owner", "sre-quarantine@google.com"),
                )
        return manifest_map

    if not isinstance(quarantined, dict):
        raise ValueError(f"quarantined_tests must be a dict or list, got {type(quarantined).__name__}")

    manifest_map = {}
    for tid, meta in quarantined.items():
        if isinstance(meta, dict):
            ts = meta.get("quarantined_at_utc")
            if not ts:
                raise ValueError(f"Manifest test '{tid}' missing 'quarantined_at_utc'")
            manifest_map[tid] = QuarantineManifestEntry(
                test_id=tid,
                quarantined_at_utc=parse_utc_timestamp(ts),
                reason=meta.get("reason", "Automated quarantine"),
                owner=meta.get("owner", "sre-quarantine@google.com"),
            )
        elif isinstance(meta, str):
            manifest_map[tid] = QuarantineManifestEntry(
                test_id=tid,
                quarantined_at_utc=parse_utc_timestamp(meta),
            )
    return manifest_map


def auto_quarantine_flaky_tests(
    report: QuarantineAnalysisReport,
    manifest: Dict[str, QuarantineManifestEntry],
    now_utc: datetime,
    manifest_path: Optional[Path] = None,
) -> int:
    """Adds all FLAKY_ACTIVE tests into manifest and persists if path provided."""
    added = 0
    for tid, ev in report.test_evaluations.items():
        if ev["classification"] == "FLAKY_ACTIVE":
            manifest[tid] = QuarantineManifestEntry(
                test_id=tid,
                quarantined_at_utc=now_utc,
                reason=f"Auto-quarantined: flip rate {ev['flip_rate']:.3f} >= threshold",
            )
            added += 1

    if added > 0 and manifest_path:
        out_dict = {
            "quarantined_tests": {
                k: {
                    "test_id": v.test_id,
                    "quarantined_at_utc": v.quarantined_at_utc.isoformat(),
                    "reason": v.reason,
                    "owner": v.owner,
                }
                for k, v in sorted(manifest.items())
            }
        }
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps(out_dict, indent=2) + "\n", encoding="utf-8")

    return added


def main(argv: Optional[List[str]] = None) -> int:
    """CLI contract runner for Sponge Flaky Test Auto-Quarantine:

    Exit 0: All tests healthy or within valid <=7-day quarantine SLA.
    Exit 1: Deterministic fail, active unquarantined flake, or expired quarantine.
    Exit 2: Malformed JSON / missing arguments / schema error.
    """
    parser = argparse.ArgumentParser(
        description="Google Sponge Flaky Test Auto-Quarantine & 7-Day SLA Enforcer."
    )
    parser.add_argument(
        "--history",
        required=True,
        help="Path to test history JSON file or inline JSON array",
    )
    parser.add_argument(
        "--manifest",
        required=True,
        help="Path to quarantine manifest JSON file or inline JSON object",
    )
    parser.add_argument(
        "--now",
        required=True,
        help="Explicit UTC timestamp ISO-8601 string (e.g. 2026-11-27T12:00:00Z)",
    )
    parser.add_argument(
        "--window",
        type=int,
        default=DEFAULT_WINDOW_SIZE,
        help=f"Sliding window of test runs to analyze (default: {DEFAULT_WINDOW_SIZE})",
    )
    parser.add_argument(
        "--flip-threshold",
        type=float,
        default=DEFAULT_FLIP_THRESHOLD,
        help=f"Flip rate threshold for flake classification (default: {DEFAULT_FLIP_THRESHOLD})",
    )
    parser.add_argument(
        "--auto-quarantine",
        action="store_true",
        help="Autonomously quarantine active flaky tests to prevent presubmit block",
    )
    parser.add_argument(
        "--quarantine-file",
        help="Path to manifest file to persist when --auto-quarantine is enabled",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output structured JSON analysis report",
    )

    if argv is None:
        argv = sys.argv[1:]

    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2

    # Parse --now
    try:
        now_utc = parse_utc_timestamp(args.now)
    except ValueError as exc:
        sys.stderr.write(f"Error: Invalid --now timestamp: {exc}\n")
        return 2

    # Load history
    try:
        h_str = args.history.strip()
        if h_str.startswith("[") or h_str.startswith("{"):
            raw_history = h_str
        else:
            raw_history = Path(args.history).read_text(encoding="utf-8")
        history = load_history_json(raw_history)
    except Exception as exc:
        sys.stderr.write(f"Error loading --history: {exc}\n")
        return 2

    # Load manifest
    try:
        m_str = args.manifest.strip()
        manifest_path = None if m_str.startswith("{") else Path(args.manifest)
        if m_str.startswith("{"):
            raw_manifest = m_str
        else:
            p = Path(args.manifest)
            raw_manifest = p.read_text(encoding="utf-8") if p.is_file() else '{"quarantined_tests": {}}'
        manifest = load_manifest_json(raw_manifest)
    except Exception as exc:
        sys.stderr.write(f"Error loading --manifest: {exc}\n")
        return 2

    # Initial evaluation
    report = evaluate_test_flakiness(
        history=history,
        quarantine_manifest=manifest,
        now_utc=now_utc,
        window_size=args.window,
        flip_threshold=args.flip_threshold,
    )

    # Auto-quarantine if requested
    if args.auto_quarantine and report.flaky_active_count > 0:
        target_path = Path(args.quarantine_file) if args.quarantine_file else manifest_path
        auto_quarantine_flaky_tests(report, manifest, now_utc, manifest_path=target_path)
        # Re-evaluate
        report = evaluate_test_flakiness(
            history=history,
            quarantine_manifest=manifest,
            now_utc=now_utc,
            window_size=args.window,
            flip_threshold=args.flip_threshold,
        )

    # Output formatting
    report_dict = {
        "passed": report.passed,
        "exit_code": report.exit_code,
        "summary": {
            "total_tests": report.total_tests_analyzed,
            "healthy": report.healthy_count,
            "flaky_active": report.flaky_active_count,
            "quarantined_valid": report.quarantined_valid_count,
            "quarantine_expired": report.quarantine_expired_count,
            "deterministic_fail": report.deterministic_fail_count,
        },
        "action_items": report.action_items,
        "evaluations": report.test_evaluations,
    }

    if args.json:
        print(json.dumps(report_dict, indent=2))
    else:
        status_symbol = "🟢 PASSED" if report.passed else "❌ BLOCKED"
        print(f"[SPONGE-QUARANTINE] {status_symbol} · Exit Code: {report.exit_code}")
        print(
            f"  • Analyzed: {report.total_tests_analyzed} | Healthy: {report.healthy_count} | "
            f"Flaky Active: {report.flaky_active_count} | Valid Quarantine: {report.quarantined_valid_count} | "
            f"Expired SLA: {report.quarantine_expired_count} | Deterministic Fail: {report.deterministic_fail_count}"
        )
        if report.action_items:
            print("  • Blocking Invariants:")
            for ai in report.action_items:
                print(f"     - {ai}")

    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
