#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""production.watchdog_probe: SRE Watchdog Sensor for Account Pool & Google Drive Hub Parity.

Enforces:
1. Account pool readiness & 5h rolling cooldown inspection.
2. Single canonical Primary Drive Hub mount accessibility & runbook drift inspection.
3. Posix Exit Codes:
   - Exit 0: Active account ready & canonical Drive hub verified (zero drift).
   - Exit 1: Active account cooling down / exhausted, or Drive mirror drift detected (alerts MetaScuba).
   - Exit 2: Corrupt account registry, unmounted primary Drive hub, or fail-closed error (alerts MetaScuba).
4. Dispatches deduplicated MetaScuba Slack alerts via production.metascuba_alert.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from base.cl import find_repo_root
from production.metascuba_alert import (
    DEFAULT_METASCUBA_CHANNEL,
    MetaScubaAlertReceipt,
    dispatch_metascuba_alert,
)
from tools.account_pool import (
    AccountPoolReceipt,
    get_default_state_file,
    parse_iso_or_now,
    pool_status,
)
from tools.notebook_drive_sync import (
    check_drift,
    find_default_drive_root,
    is_gdrive_daemon_running,
    list_all_targets,
    resolve_primary_drive_email,
    sync_service_runbook,
)


@dataclass
class WatchdogProbeReceipt:
    exit_code: int
    account_pool: Dict[str, Any]
    drive_hub: Dict[str, Any]
    auto_heal_applied: bool
    meta_alert_status: Optional[str] = None
    message: str = ""
    timestamp_utc: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def check_account_pool_and_drive_hub(
    repo_root: Optional[Path] = None,
    now_utc: Optional[datetime] = None,
    primary_drive_email: Optional[str] = None,
    drive_root: Optional[Path] = None,
    auto_heal: bool = True,
    alert_sender: Optional[Callable[..., Tuple[int, MetaScubaAlertReceipt]]] = None,
    channel: Optional[str] = None,
    daemon_checker: Optional[Callable[[], bool]] = None,
) -> Tuple[int, WatchdogProbeReceipt]:
    """Inspects account pool health and Drive hub parity, dispatching MetaScuba alerts on breach.

    Returns:
        (exit_code, receipt)
        Exit 0: Healthy
        Exit 1: Cooldown rotation or drift detected
        Exit 2: Offline primary Drive hub, corrupt registry, or fail-closed failure
    """
    root = (repo_root or find_repo_root()).resolve()
    cur_time = now_utc or datetime.now(timezone.utc)
    target_channel = channel or DEFAULT_METASCUBA_CHANNEL
    dispatcher = alert_sender or dispatch_metascuba_alert
    check_daemon = daemon_checker or is_gdrive_daemon_running

    # 1. Probe Account Pool
    state_file = get_default_state_file(root)
    pool_receipt = pool_status(state_file=state_file, now_utc=cur_time)

    # 2. Probe Single Primary Drive Hub
    hub_email = resolve_primary_drive_email(primary_drive_email)
    resolved_drive = drive_root or find_default_drive_root(primary_email=hub_email)

    # Check 2A-0: Google Drive desktop daemon running check on macOS
    app_exists = Path("/Applications/Google Drive.app").exists() if sys.platform == "darwin" else False
    daemon_running = check_daemon() if app_exists else True

    drive_info: Dict[str, Any] = {
        "primary_email": hub_email,
        "mount_path": str(resolved_drive) if resolved_drive else None,
        "mounted": bool(resolved_drive and resolved_drive.is_dir()),
        "daemon_running": daemon_running,
        "drift_detected": False,
        "drift_violations": [],
    }

    meta_alert_status: Optional[str] = None

    if app_exists and not daemon_running:
        exit_code = 2
        msg = f"💥 Google Drive.app daemon is not running; files will not upload to cloud"
        try:
            _, alert_receipt = dispatcher(
                cl_id="GDRIVE_DAEMON_STOPPED",
                service="production",
                exit_code=2,
                reason=msg,
                now_utc=cur_time,
                channel=target_channel,
                session_title="[production] SRE Watchdog: Google Drive Daemon Stopped",
            )
            meta_alert_status = alert_receipt.status
        except Exception as exc:
            meta_alert_status = f"DISPATCH_ERROR: {exc}"

        receipt = WatchdogProbeReceipt(
            exit_code=2,
            account_pool=pool_receipt.to_dict(),
            drive_hub=drive_info,
            auto_heal_applied=False,
            meta_alert_status=meta_alert_status,
            message=msg,
            timestamp_utc=cur_time.isoformat(),
        )
        return 2, receipt

    # Check 2A: Primary Drive Hub Mount Offline -> Fail-Closed Exit 2
    if not drive_info["mounted"]:
        exit_code = 2
        msg = f"💥 Primary Google Drive Hub offline: Mount for '{hub_email}' not accessible at '{resolved_drive}'"
        try:
            _, alert_receipt = dispatcher(
                cl_id="WATCHDOG_DRIVE_OFFLINE",
                service="production",
                exit_code=2,
                reason=msg,
                now_utc=cur_time,
                channel=target_channel,
                session_title="[production] SRE Watchdog: Primary Drive Hub Offline",
            )
            meta_alert_status = alert_receipt.status
        except Exception as exc:
            meta_alert_status = f"DISPATCH_ERROR: {exc}"

        receipt = WatchdogProbeReceipt(
            exit_code=2,
            account_pool=pool_receipt.to_dict(),
            drive_hub=drive_info,
            auto_heal_applied=False,
            meta_alert_status=meta_alert_status,
            message=msg,
            timestamp_utc=cur_time.isoformat(),
        )
        return 2, receipt

    # Check 2B: Account Pool Fail-Closed (Corrupt JSON) -> Exit 2
    if pool_receipt.exit_code == 2:
        exit_code = 2
        msg = f"💥 Account Pool Registry Corrupt / Inaccessible: {pool_receipt.message}"
        try:
            _, alert_receipt = dispatcher(
                cl_id="WATCHDOG_POOL_CORRUPT",
                service="production",
                exit_code=2,
                reason=msg,
                now_utc=cur_time,
                channel=target_channel,
                session_title="[production] SRE Watchdog: Account Pool Registry Corrupt",
            )
            meta_alert_status = alert_receipt.status
        except Exception as exc:
            meta_alert_status = f"DISPATCH_ERROR: {exc}"

        receipt = WatchdogProbeReceipt(
            exit_code=2,
            account_pool=pool_receipt.to_dict(),
            drive_hub=drive_info,
            auto_heal_applied=False,
            meta_alert_status=meta_alert_status,
            message=msg,
            timestamp_utc=cur_time.isoformat(),
        )
        return 2, receipt

    # Check 2C: Drive Runbook Drift
    targets = list_all_targets(root)
    is_drifted, drift_violations = check_drift(
        targets=targets,
        repo_root=root,
        drive_root=resolved_drive,
        primary_email=hub_email,
    )
    drive_info["drift_detected"] = is_drifted
    drive_info["drift_violations"] = drift_violations

    auto_heal_applied = False
    if is_drifted:
        msg = f"⚠️ Drive Hub mirror drift detected across {len(drift_violations)} targets: {drift_violations[:2]}"
        try:
            _, alert_receipt = dispatcher(
                cl_id="WATCHDOG_DRIVE_DRIFT",
                service="production",
                exit_code=1,
                reason=msg,
                now_utc=cur_time,
                channel=target_channel,
                session_title="[production] SRE Watchdog: Drive Hub Drift",
            )
            meta_alert_status = alert_receipt.status
        except Exception as exc:
            meta_alert_status = f"DISPATCH_ERROR: {exc}"

        if auto_heal:
            # Auto-heal: re-sync all runbooks to Drive
            for t in targets:
                try:
                    sync_service_runbook(
                        service_name=t,
                        repo_root=root,
                        drive_root=resolved_drive,
                        now_utc=cur_time,
                        require_drive=True,
                        primary_drive_email=hub_email,
                        alert_sender=alert_sender,
                    )
                except Exception:
                    pass
            auto_heal_applied = True

        receipt = WatchdogProbeReceipt(
            exit_code=1,
            account_pool=pool_receipt.to_dict(),
            drive_hub=drive_info,
            auto_heal_applied=auto_heal_applied,
            meta_alert_status=meta_alert_status,
            message=f"{msg} (Auto-heal applied: {auto_heal_applied})",
            timestamp_utc=cur_time.isoformat(),
        )
        return 1, receipt

    # Check 2D: Account Pool Cooldown Rotation
    if pool_receipt.exit_code == 1:
        receipt = WatchdogProbeReceipt(
            exit_code=1,
            account_pool=pool_receipt.to_dict(),
            drive_hub=drive_info,
            auto_heal_applied=False,
            meta_alert_status="ACCOUNT_COOLDOWN_ACTIVE",
            message=f"Account pool rotation notice: {pool_receipt.message}",
            timestamp_utc=cur_time.isoformat(),
        )
        return 1, receipt

    # All Clear -> Exit 0
    receipt = WatchdogProbeReceipt(
        exit_code=0,
        account_pool=pool_receipt.to_dict(),
        drive_hub=drive_info,
        auto_heal_applied=False,
        meta_alert_status="HEALTHY_NO_ALERT",
        message="🟢 Active account operational & Primary Drive Hub verified with zero drift.",
        timestamp_utc=cur_time.isoformat(),
    )
    return 0, receipt


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entrypoint for SRE Watchdog probe."""
    parser = argparse.ArgumentParser(
        prog="watchdog_probe",
        description="SRE Watchdog Sensor for Account Pool & Google Drive Hub Parity",
    )
    parser.add_argument("--repo-root", default=None, help="Monorepo root")
    parser.add_argument("--now", default=None, help="Explicit ISO-8601 UTC timestamp")
    parser.add_argument("--primary-drive-email", default=None, help="Primary Google Drive email")
    parser.add_argument("--drive-root", default=None, help="Explicit Drive root")
    parser.add_argument("--no-auto-heal", action="store_true", help="Disable automatic drift repair")
    parser.add_argument("--channel", default=None, help="Slack alert channel")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    args = parser.parse_args(argv)

    try:
        now_utc = parse_iso_or_now(args.now)
    except Exception as exc:
        sys.stderr.write(f"Error: Invalid --now timestamp: {exc}\n")
        return 2

    repo_root = Path(args.repo_root).resolve() if args.repo_root else None
    drive_root = Path(args.drive_root).expanduser().resolve() if args.drive_root else None

    exit_code, receipt = check_account_pool_and_drive_hub(
        repo_root=repo_root,
        now_utc=now_utc,
        primary_drive_email=args.primary_drive_email,
        drive_root=drive_root,
        auto_heal=not args.no_auto_heal,
        channel=args.channel,
    )

    if args.json:
        print(json.dumps(receipt.to_dict(), indent=2))
    else:
        badge = "🟢 VERIFIED" if exit_code == 0 else ("🟡 DRIFT/COOLDOWN" if exit_code == 1 else "🔴 FAIL_CLOSED")
        print(f"[WATCHDOG_PROBE] {badge} · Exit Code: {exit_code}")
        print(f"  • Message: {receipt.message}")
        print(f"  • Drive Hub: {receipt.drive_hub.get('primary_email')} (mounted={receipt.drive_hub.get('mounted')})")
        print(f"  • Auto-Heal: {receipt.auto_heal_applied}")
        if receipt.meta_alert_status:
            print(f"  • MetaScuba Alert: {receipt.meta_alert_status}")

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
