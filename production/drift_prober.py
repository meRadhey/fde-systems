#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Continuous Production Drift Detection & Blackbox Prober (SRE Pillar 5).

Executes 5 deterministic probes against a monorepo trunk:
1. Trunk Seal Invariant (`TRUNK_UNSEALED_DRIFT`)
2. Clean Git Working Tree (`DIRTY_TRUNK_DRIFT`)
3. Living Architecture & Wire Parity (`LINEAGE_STALE`)
4. Kythe Graph & Bazel Visibility (`VISIBILITY_BOUNDARY_VIOLATION`)
5. Registered Daemon / Port Registry Health (`DAEMON_OFFLINE_DRIFT` when required)

Exit Codes:
  0: Clean (zero drift). Writes compact receipt to `.citc/drift_prober_last.json`.
  1: Drift detected. Auto-heals if bounded to `LINEAGE_STALE` and `auto_heal=True`;
     otherwise dispatches fail-safe MetaScuba Slack alert (when `notify_slack=True`).
  2: Fatal error (missing repo_root, corrupt registry, git failure).
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import plistlib
import socket
import stat
import subprocess
import sys
import time
from typing import Any, Optional


FALLBACK_RECEIPT_PATH = Path("/tmp/fde_drift_prober.json")
DEFAULT_LIGHTWEIGHT_CACHE_TTL_SEC = 3600
_PROTECTED_DIRS = ("services", "base", "net", "util", "production", "third_party")
_CORE_PACKAGES = (
    "base",
    "net",
    "util",
    "production",
    "scripts",
    "tools",
    "bin",
    "g3doc",
    ".agents",
)


@dataclass
class DriftProbeReport:
    """Structured result emitted by the Continuous Production Drift Prober."""

    exit_code: int
    repo_root: str
    timestamp_utc: str
    duration_ms: float
    drift_codes: list[str] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    probes: dict[str, dict[str, Any]] = field(default_factory=dict)
    auto_healed: bool = False
    healed_codes: list[str] = field(default_factory=list)
    slack_notified: bool = False
    slack_error: Optional[str] = None
    receipt_path: Optional[str] = None
    error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _atomic_write_json(target_path: Path, payload: dict[str, Any]) -> None:
    """Atomically writes compact JSON via temp file + fsync + os.replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f"{target_path.name}.tmp.{os.getpid()}")
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, separators=(",", ":"), sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, target_path)


def _persist_clean_receipt(root: Path, payload: dict[str, Any]) -> Optional[str]:
    """Persists clean probe receipt to `.citc/drift_prober_last.json` with `/tmp` fallback."""
    primary = root / ".citc" / "drift_prober_last.json"
    try:
        _atomic_write_json(primary, payload)
        return str(primary)
    except (PermissionError, OSError):
        try:
            _atomic_write_json(FALLBACK_RECEIPT_PATH, payload)
            return str(FALLBACK_RECEIPT_PATH)
        except OSError:
            return None


def _clean_git_env() -> dict[str, str]:
    return {
        k: v
        for k, v in os.environ.items()
        if k not in ("GIT_DIR", "GIT_WORK_TREE")
    }


def _is_trunk_sealed_fast(root: Path) -> bool:
    """Fast stdlib equivalent of `base.fuse_guard.is_trunk_sealed` for lightweight probes."""
    seal_file = root / ".agents" / "TRUNK_SEALED"
    if not seal_file.exists():
        return False
    for d in _PROTECTED_DIRS:
        target_dir = root / d
        if target_dir.exists():
            st = target_dir.stat()
            if not (st.st_mode & stat.S_IWUSR):
                return True
    return seal_file.exists()


def _query_launchctl_services() -> set[str]:
    """Returns active `com.fde.*` launchd labels on macOS, or empty set if unavailable."""
    if sys.platform != "darwin":
        return set()
    try:
        proc = subprocess.run(
            ["launchctl", "list"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    if proc.returncode != 0:
        return set()

    labels: set[str] = set()
    for line in proc.stdout.splitlines():
        parts = line.split()
        if parts:
            label = parts[-1].strip()
            if label.startswith("com.fde."):
                labels.add(label)
    return labels


def _get_head_sha(root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(root),
            env=_clean_git_env(),
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return "UNKNOWN"


def _probe_trunk_seal(root: Path, lightweight: bool = False) -> tuple[bool, Optional[str]]:
    if lightweight:
        sealed = _is_trunk_sealed_fast(root)
    else:
        from base.fuse_guard import is_trunk_sealed

        sealed = is_trunk_sealed(root) is True
    if not sealed:
        return False, "TRUNK_UNSEALED_DRIFT: Trunk is not sealed read-only (.agents/TRUNK_SEALED inactive)."
    return True, None


def _probe_git_clean(root: Path) -> tuple[bool, list[str], Optional[str]]:
    """Runs `git status --porcelain` with GIT_DIR/GIT_WORK_TREE stripped.

    Returns:
        (ok, dirty_entries, fatal_error)
    """
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(root),
            env=_clean_git_env(),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, [], f"git status failed: {exc}"

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return False, [], f"git status failed ({err})"

    dirty = [line.rstrip() for line in proc.stdout.splitlines() if line.strip()]
    return len(dirty) == 0, dirty, None


def _probe_lineage_lightweight(root: Path) -> tuple[bool, list[str]]:
    """Fast (<5ms) lineage & service manifest parity check for SessionStart."""
    html_path = root / ".agents" / "fde_monorepo_master_architecture.html"
    if not html_path.is_file():
        return False, [f"LINEAGE_STALE: Missing compiled architecture HTML at {html_path}"]

    services_dir = root / "services"
    svc_names = (
        sorted(
            p.name
            for p in services_dir.iterdir()
            if p.is_dir() and not p.name.startswith(".") and p.name != "__pycache__"
        )
        if services_dir.is_dir()
        else []
    )
    if not svc_names:
        return False, ["LINEAGE_SYNC_FAIL: Zero services discovered under services/"]

    html_text = html_path.read_text(encoding="utf-8", errors="ignore")
    errors: list[str] = []
    expected_badge = f"{len(svc_names)} SERVICES DISCOVERED"
    if expected_badge not in html_text:
        errors.append(f"LINEAGE_STALE: Artifact {html_path} does not match '{expected_badge}'")
    expected_wires_badge = f"{23 + 5 * len(svc_names)} WIRES MAPPED"
    if expected_wires_badge not in html_text:
        errors.append(f"LINEAGE_WIRE_DRIFT: Artifact {html_path} missing '{expected_wires_badge}'")
    for svc in svc_names:
        if f"pod-{svc}" not in html_text:
            errors.append(f"LINEAGE_STALE: Service pod-{svc} missing in {html_path}")
    return len(errors) == 0, errors


def _probe_kythe_lightweight(root: Path) -> list[str]:
    """Fast (<5ms) OWNERS/BUILD.bazel manifest presence check for SessionStart."""
    errors: list[str] = []
    for pkg in _CORE_PACKAGES:
        pkg_dir = root / pkg
        if not pkg_dir.is_dir():
            continue
        if not (pkg_dir / "OWNERS").is_file():
            errors.append(f"OWNERS_MISSING: {pkg}/OWNERS")
        if not (pkg_dir / "BUILD.bazel").is_file():
            errors.append(f"BUILD_MISSING: {pkg}/BUILD.bazel")
    services_dir = root / "services"
    if services_dir.is_dir():
        for entry in sorted(services_dir.iterdir()):
            if entry.is_dir() and not entry.name.startswith(".") and entry.name != "__pycache__":
                if not (entry / "OWNERS").is_file():
                    errors.append(f"OWNERS_MISSING: services/{entry.name}/OWNERS")
                if not (entry / "BUILD.bazel").is_file():
                    errors.append(f"BUILD_MISSING: services/{entry.name}/BUILD.bazel")
    return errors


def _probe_daemon_registry(
    root: Path,
) -> tuple[bool, list[str], list[str], dict[str, Any], Optional[str]]:
    """Checks `production/port_registry.json` and `launchctl list` for `com.fde.*`.

    Returns:
        (ok, blocking_violations, warnings, details, fatal_error)
    """
    prod_dir = root / "production"
    reg_path = prod_dir / "port_registry.json"
    registry: dict[str, Any] = {}
    warnings: list[str] = []
    blocking: list[str] = []

    if reg_path.is_file():
        try:
            loaded = json.loads(reg_path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                return False, [], [], {}, f"Corrupt port_registry.json: root must be a JSON object"
            registry = loaded
        except (OSError, json.JSONDecodeError) as exc:
            return False, [], [], {}, f"Failed to parse port_registry.json: {exc}"
    else:
        warnings.append(f"port_registry.json not found at {reg_path}")

    plist_labels: set[str] = set()
    if prod_dir.is_dir():
        for plist_file in sorted(prod_dir.glob("com.fde.*.plist")):
            try:
                pdata = plistlib.loads(plist_file.read_bytes())
                lbl = str(pdata.get("Label", "")).strip()
                if lbl:
                    plist_labels.add(lbl)
            except Exception as exc:
                warnings.append(f"Invalid plist {plist_file.name}: {exc}")

    daemons_cfg = registry.get("daemons", {})
    if not isinstance(daemons_cfg, dict):
        daemons_cfg = {}

    active_labels = _query_launchctl_services()
    required_labels: set[str] = set()
    for lbl, cfg in daemons_cfg.items():
        if isinstance(cfg, dict) and cfg.get("required") is True:
            required_labels.add(str(lbl))

    ports_cfg = registry.get("ports", {})
    if not isinstance(ports_cfg, dict):
        ports_cfg = {}

    for port_str, pinfo in ports_cfg.items():
        if isinstance(pinfo, dict) and pinfo.get("required") is True:
            lbl = pinfo.get("label")
            if lbl:
                required_labels.add(str(lbl))
            try:
                port_num = int(port_str)
                with socket.create_connection(("127.0.0.1", port_num), timeout=0.2):
                    pass
            except OSError as exc:
                svc = pinfo.get("service", port_str)
                blocking.append(
                    f"DAEMON_OFFLINE_DRIFT: Required port {port_str} ({svc}) unreachable: {exc}"
                )

    all_labels = sorted(plist_labels | set(daemons_cfg.keys()))
    missing_labels = [lbl for lbl in all_labels if lbl not in active_labels]
    for lbl in missing_labels:
        if lbl in required_labels:
            blocking.append(f"DAEMON_OFFLINE_DRIFT: Required launchd daemon '{lbl}' not loaded.")
        else:
            warnings.append(f"Launchd daemon '{lbl}' not loaded in launchctl list (optional).")

    details = {
        "registered_ports": sorted(ports_cfg.keys()),
        "plist_labels": sorted(plist_labels),
        "active_launchctl_labels": sorted(active_labels),
        "missing_labels": missing_labels,
    }
    return len(blocking) == 0, blocking, warnings, details, None


def _dispatch_slack_alert(report: DriftProbeReport) -> tuple[bool, Optional[str]]:
    """Dispatches fail-safe MetaScuba Slack alert via `production.slack_notifier`."""
    try:
        from production.slack_notifier import send_slack_alert_with_receipt

        codes_str = ", ".join(report.drift_codes) or "UNKNOWN_DRIFT"
        severity = "WARN" if set(report.drift_codes) == {"LINEAGE_STALE"} else "CRITICAL"
        summary_lines = "\n".join(f"• {v}" for v in report.violations[:8])
        receipt = send_slack_alert_with_receipt(
            title=f"Production Drift Detected ({codes_str})",
            message=f"*Repo:* `{report.repo_root}`\n*Violations:*\n{summary_lines}",
            severity=severity,
            broken_path=report.repo_root,
            canonical_pillar="Pillar 5 (Continuous Production Drift Detection)",
            root_cause=codes_str,
            service="production",
            layer="production",
        )
        return bool(receipt.ok), receipt.error
    except Exception as exc:
        return False, str(exc)


def _execute_probes(
    root: Path,
    lightweight: bool = False,
) -> tuple[int, list[str], list[str], list[str], dict[str, dict[str, Any]], Optional[str]]:
    """Executes all 5 drift probes and returns aggregated status."""
    drift_codes: list[str] = []
    violations: list[str] = []
    warnings: list[str] = []
    probes: dict[str, dict[str, Any]] = {}

    def _add_code(code: str) -> None:
        if code not in drift_codes:
            drift_codes.append(code)

    def _add_violation(msg: str) -> None:
        if msg not in violations:
            violations.append(msg)

    # Probe 1: Trunk Seal Invariant
    seal_ok, seal_err = _probe_trunk_seal(root, lightweight=lightweight)
    probes["trunk_seal"] = {"ok": seal_ok}
    if not seal_ok and seal_err:
        _add_code("TRUNK_UNSEALED_DRIFT")
        _add_violation(seal_err)

    # Probe 2: Clean Git Working Tree
    git_ok, dirty_files, git_fatal = _probe_git_clean(root)
    if git_fatal:
        return 2, [], [], [], probes, git_fatal
    probes["git_clean"] = {"ok": git_ok, "dirty_count": len(dirty_files)}
    if not git_ok:
        _add_code("DIRTY_TRUNK_DRIFT")
        preview = ", ".join(dirty_files[:5])
        _add_violation(
            f"DIRTY_TRUNK_DRIFT: {len(dirty_files)} dirty/untracked file(s) on trunk ({preview})"
        )

    # Probe 3: Living Architecture & Wire Parity
    if lightweight:
        lineage_ok, lineage_errors = _probe_lineage_lightweight(root)
    else:
        from util.lineage_compiler import verify_lineage_sync

        lineage_ok, lineage_errors = verify_lineage_sync(root)

    lineage_only_errors: list[str] = []
    structural_from_lineage: list[str] = []
    for err in lineage_errors:
        if err.startswith("LINEAGE_"):
            lineage_only_errors.append(err)
        else:
            structural_from_lineage.append(err)

    probes["lineage_parity"] = {
        "ok": len(lineage_only_errors) == 0,
        "error_count": len(lineage_only_errors),
    }
    if lineage_only_errors:
        _add_code("LINEAGE_STALE")
        for err in lineage_only_errors:
            _add_violation(err)

    # Probe 4: Kythe Graph & Bazel Visibility
    vis_errors: list[str] = list(structural_from_lineage)
    if lightweight:
        vis_errors.extend(_probe_kythe_lightweight(root))
        kythe_summary: dict[str, Any] = {"mode": "lightweight"}
    else:
        from util.ast_visitor import scan_services_visibility
        from util.kythe import audit_graph_connectivity

        kythe_audit = audit_graph_connectivity(root)
        for bi in kythe_audit.get("broken_imports", []):
            vis_errors.append(f"KYTHE_BROKEN_IMPORT: {bi}")
        for mo in kythe_audit.get("missing_owners", []):
            vis_errors.append(f"OWNERS_MISSING: {mo}")
        for mb in kythe_audit.get("missing_build", []):
            vis_errors.append(f"BUILD_MISSING: {mb}")
        for ub in kythe_audit.get("unlisted_build_files", []):
            vis_errors.append(f"BUILD_ORPHAN_FILE: {ub}")
        vis_errors.extend(scan_services_visibility(root))
        kythe_summary = {
            "total_imports": kythe_audit.get("total_imports", 0),
            "total_symbols": kythe_audit.get("total_symbols", 0),
        }

    # Deduplicate visibility errors preserving order
    dedup_vis = list(dict.fromkeys(vis_errors))
    probes["kythe_visibility"] = {
        "ok": len(dedup_vis) == 0,
        "violation_count": len(dedup_vis),
        **kythe_summary,
    }
    if dedup_vis:
        _add_code("VISIBILITY_BOUNDARY_VIOLATION")
        for err in dedup_vis:
            _add_violation(err)

    # Probe 5: Registered Daemon / Port Registry Health
    daemon_ok, daemon_blocking, daemon_warnings, daemon_details, daemon_fatal = (
        _probe_daemon_registry(root)
    )
    if daemon_fatal:
        return 2, [], [], [], probes, daemon_fatal
    warnings.extend(daemon_warnings)
    probes["daemon_registry"] = {"ok": daemon_ok, **daemon_details}
    if not daemon_ok:
        _add_code("DAEMON_OFFLINE_DRIFT")
        for err in daemon_blocking:
            _add_violation(err)

    exit_code = 1 if drift_codes else 0
    return exit_code, drift_codes, violations, warnings, probes, None


def run_drift_probe(
    repo_root: Path,
    auto_heal: bool = False,
    notify_slack: bool = True,
    lightweight: bool = False,
) -> DriftProbeReport:
    """Runs all 5 continuous drift probes against `repo_root` with optional bounded auto-heal."""
    t_start = time.perf_counter()
    now_iso = datetime.now(timezone.utc).isoformat()
    root = Path(repo_root).resolve()

    if not root.is_dir():
        return DriftProbeReport(
            exit_code=2,
            repo_root=str(root),
            timestamp_utc=now_iso,
            duration_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
            error=f"repo_root does not exist: {root}",
        )

    try:
        exit_code, drift_codes, violations, warnings, probes, fatal_err = _execute_probes(
            root,
            lightweight=lightweight,
        )
    except Exception as exc:
        return DriftProbeReport(
            exit_code=2,
            repo_root=str(root),
            timestamp_utc=now_iso,
            duration_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
            error=f"drift probe fatal error: {exc}",
        )

    if fatal_err is not None or exit_code == 2:
        return DriftProbeReport(
            exit_code=2,
            repo_root=str(root),
            timestamp_utc=now_iso,
            duration_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
            probes=probes,
            error=fatal_err or "fatal probe error",
        )

    auto_healed = False
    healed_codes: list[str] = []

    # Bounded auto-heal: LINEAGE_STALE inline or headless_healer for healable repo/build/daemon drift
    if exit_code == 1 and auto_heal and set(drift_codes) == {"LINEAGE_STALE"}:
        try:
            from util.lineage_compiler import compile_lineage_html
            from util.monarchy import safe_trunk_unseal_guard

            target_html = root / ".agents" / "fde_monorepo_master_architecture.html"
            with safe_trunk_unseal_guard(root):
                compile_lineage_html(root, target_html)

            re_code, re_codes, re_violations, re_warnings, re_probes, re_fatal = _execute_probes(
                root,
                lightweight=False,
            )
            if re_fatal is None and re_code == 0:
                exit_code = 0
                drift_codes = []
                violations = []
                warnings = re_warnings
                probes = re_probes
                auto_healed = True
                healed_codes = ["LINEAGE_STALE"]
            else:
                drift_codes = re_codes or drift_codes
                violations = re_violations or violations
                probes = re_probes
        except Exception as exc:
            violations.append(f"AUTO_HEAL_FAILED: {exc}")
    elif exit_code == 1 and auto_heal and drift_codes:
        tier2_money_targets = ("vqlake", "idfc_dispute")
        targets_tier2 = any(
            t in item.lower()
            for t in tier2_money_targets
            for item in [*violations, *drift_codes]
        )
        if targets_tier2:
            slack_ok = bool(os.environ.get("SLACK_WEBHOOK_URL") or os.environ.get("SLACK_BOT_TOKEN"))
            rollback_ok = (root / "production" / "rollback_controller.py").exists() and bool(
                os.environ.get("FDE_ROLLBACK_CMD")
            )
            if not (slack_ok and rollback_ok):
                warnings.append(
                    "TIER2_MONEY_GUARD_BLOCKED: autonomous heal blocked for vqlake/idfc_dispute "
                    "(Slack webhook and rollback command must both be verified; alert-only telemetry)"
                )
        if not targets_tier2 or (
            bool(os.environ.get("SLACK_WEBHOOK_URL") or os.environ.get("SLACK_BOT_TOKEN"))
            and (root / "production" / "rollback_controller.py").exists()
            and bool(os.environ.get("FDE_ROLLBACK_CMD"))
        ):
            try:
                from production import headless_healer

                cb = headless_healer._load_circuit_breaker(root)
                if cb.get("state") == "QUARANTINED":
                    warnings.append("HEALER_QUARANTINED: MAX_RETRIES=2 circuit breaker open")
                else:
                    heal_res = headless_healer.heal_monorepo(
                        repo_root=root,
                        dry_run=False,
                    )
                    if isinstance(heal_res, dict) and heal_res.get("status") in ("GREEN", "OK", "HEALED"):
                        re_code, re_codes, re_violations, re_warnings, re_probes, re_fatal = _execute_probes(
                            root,
                            lightweight=False,
                        )
                        if re_fatal is None and re_code == 0:
                            healed_codes = list(dict.fromkeys(drift_codes))
                            exit_code = 0
                            drift_codes = []
                            violations = []
                            warnings = re_warnings
                            probes = re_probes
                            auto_healed = True
                        else:
                            drift_codes = re_codes or drift_codes
                            violations = re_violations or violations
                            probes = re_probes
                    else:
                        warnings.append(
                            f"AUTO_HEAL_INCOMPLETE: {heal_res.get('reason', heal_res) if isinstance(heal_res, dict) else heal_res}"
                        )
            except Exception as exc:
                violations.append(f"AUTO_HEAL_FAILED: {exc}")

    report = DriftProbeReport(
        exit_code=exit_code,
        repo_root=str(root),
        timestamp_utc=now_iso,
        duration_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
        drift_codes=drift_codes,
        violations=violations,
        warnings=warnings,
        probes=probes,
        auto_healed=auto_healed,
        healed_codes=healed_codes,
    )

    if report.exit_code == 0:
        if not lightweight:
            receipt_payload = {
                "exit_code": 0,
                "timestamp_utc": report.timestamp_utc,
                "duration_ms": report.duration_ms,
                "git_sha": _get_head_sha(root),
                "auto_healed": report.auto_healed,
                "warnings_count": len(report.warnings),
            }
            report.receipt_path = _persist_clean_receipt(root, receipt_payload)
        return report

    if notify_slack:
        ok, err = _dispatch_slack_alert(report)
        report.slack_notified = ok
        report.slack_error = err

    return report


def _resolve_default_repo_root() -> Path:
    try:
        from base.cl import find_repo_root

        return find_repo_root()
    except Exception:
        return Path.cwd().resolve()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Continuous Production Drift Detection & Blackbox Prober",
    )
    parser.add_argument(
        "--repo",
        type=str,
        default=None,
        help="Path to target monorepo root (defaults to detected repo root)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON report to stdout",
    )
    parser.add_argument(
        "--auto-heal",
        action="store_true",
        help="Auto-heal bounded LINEAGE_STALE drift via safe_trunk_unseal_guard",
    )
    parser.add_argument(
        "--no-slack",
        action="store_true",
        help="Suppress Slack alert dispatch on drift detection",
    )
    args = parser.parse_args(argv)

    target_root = Path(args.repo).resolve() if args.repo else _resolve_default_repo_root()
    report = run_drift_probe(
        repo_root=target_root,
        auto_heal=args.auto_heal,
        notify_slack=not args.no_slack,
    )

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        status = "CLEAN" if report.exit_code == 0 else ("DRIFT" if report.exit_code == 1 else "FATAL")
        print(
            f"[{status}] exit={report.exit_code} codes={report.drift_codes} "
            f"auto_healed={report.auto_healed} duration_ms={report.duration_ms}"
        )
        for v in report.violations:
            print(f"  - {v}", file=sys.stderr)

    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
