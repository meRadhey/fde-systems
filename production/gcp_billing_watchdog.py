#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Deterministic GCP Billing & Quota Watchdog (₹500 Warn / ₹1,500 Hard Cap)."""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from decimal import Decimal
import json
import sys
from typing import List

WARN_INR = Decimal("500")
HARD_CAP_INR = Decimal("1500")
YEARLY_MULTIPLIER = Decimal("12")


@dataclass(frozen=True)
class WatchdogReport:
    """Immutable billing and infrastructure watchdog evaluation."""

    project_id: str
    spend_inr: str
    yearly_projection_inr: str
    status: str  # GREEN | WARN | CRITICAL
    exit_code: int
    top_culprit: str
    reason: str
    vm_count: int
    sql_count: int
    cloud_run_count: int
    min_scale_leaks: List[str]
    gcs_mib: str


def evaluate_billing(
    project_id: str,
    spend_inr: Decimal,
    top_culprit: str = "none",
    reason: str = "Within free tier",
    vm_count: int = 0,
    sql_count: int = 0,
    cloud_run_count: int = 6,
    min_scale_leaks: List[str] | None = None,
    gcs_mib: Decimal = Decimal("13.0"),
) -> WatchdogReport:
    """Evaluate GCP spend and infra leaks against ₹500 Warn / ₹1,500 Hard Cap."""
    leaks = list(min_scale_leaks or [])
    yearly = (spend_inr * YEARLY_MULTIPLIER).quantize(Decimal("1"))

    if vm_count > 0 or sql_count > 0 or leaks:
        status = "CRITICAL"
        exit_code = 1
        effective_reason = (
            f"Infra leak: vm={vm_count}, sql={sql_count}, minScale>0={leaks}"
        )
    elif spend_inr >= HARD_CAP_INR:
        status = "CRITICAL"
        exit_code = 1
        effective_reason = reason or "Hard cap ₹1,500 breached"
    elif spend_inr >= WARN_INR:
        status = "WARN"
        exit_code = 0
        effective_reason = reason or "Free tier surpassed (₹500+)"
    else:
        status = "GREEN"
        exit_code = 0
        effective_reason = reason

    return WatchdogReport(
        project_id=project_id,
        spend_inr=str(spend_inr.quantize(Decimal("1"))),
        yearly_projection_inr=str(yearly),
        status=status,
        exit_code=exit_code,
        top_culprit=top_culprit,
        reason=effective_reason,
        vm_count=vm_count,
        sql_count=sql_count,
        cloud_run_count=cloud_run_count,
        min_scale_leaks=leaks,
        gcs_mib=str(gcs_mib),
    )


def format_slack_alert(report: WatchdogReport) -> str:
    """Format a 2-second scannable Slack alert for #meta-scuba-ui-watchdog."""
    icon = {"GREEN": "✅", "WARN": "⚠️", "CRITICAL": "🚨"}[report.status]
    shout = "<!channel>  |  " if report.status == "CRITICAL" else ""
    return (
        f"{icon} *[GCP BILLING WATCHDOG] {report.status}* — "
        f"₹{report.spend_inr} / ₹{HARD_CAP_INR} (Yearly: ₹{report.yearly_projection_inr})\n"
        f"{shout}Project: `{report.project_id}`  |  Exit: `{report.exit_code}`\n"
        f"• *Top Culprit:* `{report.top_culprit}`\n"
        f"• *Reason:* {report.reason}\n"
        f"• *Infra:* `{report.vm_count} VMs` | `{report.sql_count} SQL` | "
        f"`{report.cloud_run_count} Cloud Run` | `GCS {report.gcs_mib} MiB`"
    )


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GCP Billing & Quota Watchdog")
    parser.add_argument("--project", default="gen-lang-client-0538492463")
    parser.add_argument("--spend-inr", type=Decimal, default=Decimal("0"))
    parser.add_argument("--top-culprit", default="none")
    parser.add_argument("--reason", default="Within free tier")
    parser.add_argument("--vm-count", type=int, default=0)
    parser.add_argument("--sql-count", type=int, default=0)
    parser.add_argument("--cloud-run-count", type=int, default=6)
    parser.add_argument("--gcs-mib", type=Decimal, default=Decimal("13.0"))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    report = evaluate_billing(
        project_id=args.project,
        spend_inr=args.spend_inr,
        top_culprit=args.top_culprit,
        reason=args.reason,
        vm_count=args.vm_count,
        sql_count=args.sql_count,
        cloud_run_count=args.cloud_run_count,
        gcs_mib=args.gcs_mib,
    )
    if args.json:
        print(json.dumps(asdict(report), indent=2))
    else:
        print(format_slack_alert(report))
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
