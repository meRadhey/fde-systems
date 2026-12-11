#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Deterministic GCP Billing & Quota Watchdog (₹500 Warn / ₹1,500 Hard Cap)."""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from decimal import Decimal
import json
import subprocess
import sys
from typing import Any, Dict, List, Mapping, Sequence, Tuple

WARN_INR = Decimal("500")
HARD_CAP_INR = Decimal("1500")
YEARLY_MULTIPLIER = Decimal("12")
DEFAULT_BILLING_ACCOUNT = "Vanquish Nutrition India"
FREE_TIER_MAX_SECRETS = 6
FREE_TIER_MAX_SCHEDULERS = 3
FREE_TIER_MAX_ARTIFACT_REGISTRY_GB = Decimal("0.5")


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
    billing_account: str = DEFAULT_BILLING_ACCOUNT
    secret_count: int = 0
    scheduler_count: int = 0
    artifact_registry_gb: str = "0.0"
    unchecked_services: List[str] = field(default_factory=list)
    permission_denied: bool = False
    projects: List[str] = field(default_factory=list)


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
    billing_account: str = DEFAULT_BILLING_ACCOUNT,
    secret_count: int = 0,
    scheduler_count: int = 0,
    artifact_registry_gb: Decimal = Decimal("0.0"),
    unchecked_services: List[str] | None = None,
    permission_denied: bool = False,
    projects: List[str] | None = None,
) -> WatchdogReport:
    """Evaluate GCP spend, shared quotas, infra leaks, and SILENT_EXIT_BAN."""
    leaks = list(min_scale_leaks or [])
    unchecked = [svc.strip() for svc in (unchecked_services or []) if svc.strip()]
    project_list = list(projects) if projects is not None else [project_id]
    yearly = (spend_inr * YEARLY_MULTIPLIER).quantize(Decimal("1"))

    breaches: List[str] = []
    if permission_denied or unchecked:
        breaches.append(
            "SILENT_EXIT_BAN: "
            f"PERMISSION_DENIED={permission_denied}, unchecked_services={unchecked}"
        )
    if vm_count > 0 or sql_count > 0 or leaks:
        breaches.append(
            f"Infra leak: vm={vm_count}, sql={sql_count}, minScale>0={leaks}"
        )
    if secret_count > FREE_TIER_MAX_SECRETS:
        breaches.append(
            f"Secret Manager quota breach: secrets={secret_count}>{FREE_TIER_MAX_SECRETS}"
        )
    if scheduler_count > FREE_TIER_MAX_SCHEDULERS:
        breaches.append(
            f"Cloud Scheduler quota breach: schedulers={scheduler_count}>{FREE_TIER_MAX_SCHEDULERS}"
        )
    if artifact_registry_gb > FREE_TIER_MAX_ARTIFACT_REGISTRY_GB:
        breaches.append(
            "Cloud Build / Artifact Registry breach: "
            f"{artifact_registry_gb}GB>{FREE_TIER_MAX_ARTIFACT_REGISTRY_GB}GB"
        )

    if breaches:
        status = "CRITICAL"
        exit_code = 1
        if spend_inr >= HARD_CAP_INR:
            breaches.append(reason or "Hard cap ₹1,500 breached")
        effective_reason = "; ".join(breaches)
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
        billing_account=billing_account,
        secret_count=secret_count,
        scheduler_count=scheduler_count,
        artifact_registry_gb=str(artifact_registry_gb),
        unchecked_services=unchecked,
        permission_denied=permission_denied,
        projects=project_list,
    )


def aggregate_billing_projects(
    project_snapshots: Sequence[Mapping[str, Any]],
    billing_account: str = DEFAULT_BILLING_ACCOUNT,
) -> WatchdogReport:
    """Aggregate usage across all GCP projects sharing a billing account free tier."""
    if not project_snapshots:
        return evaluate_billing(
            project_id="none",
            spend_inr=Decimal("0"),
            billing_account=billing_account,
            unchecked_services=["all_projects"],
            projects=[],
        )

    project_ids: List[str] = []
    total_spend = Decimal("0")
    total_vm = 0
    total_sql = 0
    total_cloud_run = 0
    total_gcs_mib = Decimal("0")
    total_secrets = 0
    total_schedulers = 0
    total_ar_gb = Decimal("0.0")
    all_leaks: List[str] = []
    all_unchecked: List[str] = []
    any_permission_denied = False
    top_culprit = "none"
    max_spend = Decimal("-1")

    for snap in project_snapshots:
        pid = str(snap.get("project_id", "unknown"))
        project_ids.append(pid)

        proj_spend = Decimal(str(snap.get("spend_inr", "0")))
        total_spend += proj_spend
        if proj_spend > max_spend:
            max_spend = proj_spend
            snap_culprit = str(snap.get("top_culprit", "none"))
            if snap_culprit != "none":
                top_culprit = snap_culprit
            elif proj_spend > Decimal("0"):
                top_culprit = pid

        total_vm += int(snap.get("vm_count", 0))
        total_sql += int(snap.get("sql_count", 0))
        total_cloud_run += int(snap.get("cloud_run_count", 0))
        total_gcs_mib += Decimal(str(snap.get("gcs_mib", "0")))
        total_secrets += int(snap.get("secret_count", 0))
        total_schedulers += int(snap.get("scheduler_count", 0))
        total_ar_gb += Decimal(str(snap.get("artifact_registry_gb", "0.0")))

        for leak in snap.get("min_scale_leaks") or []:
            all_leaks.append(f"{pid}:{leak}")
        for svc in snap.get("unchecked_services") or []:
            svc_str = str(svc).strip()
            if svc_str:
                all_unchecked.append(f"{pid}:{svc_str}")
        if bool(snap.get("permission_denied", False)):
            any_permission_denied = True

    return evaluate_billing(
        project_id=",".join(project_ids),
        spend_inr=total_spend,
        top_culprit=top_culprit,
        vm_count=total_vm,
        sql_count=total_sql,
        cloud_run_count=total_cloud_run,
        min_scale_leaks=all_leaks,
        gcs_mib=total_gcs_mib,
        billing_account=billing_account,
        secret_count=total_secrets,
        scheduler_count=total_schedulers,
        artifact_registry_gb=total_ar_gb,
        unchecked_services=all_unchecked,
        permission_denied=any_permission_denied,
        projects=project_ids,
    )


def _run_gcloud_json(cmd: List[str]) -> Tuple[List[Any] | None, bool]:
    """Run a gcloud JSON command safely and return (items_or_none, permission_denied)."""
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None, False

    stderr_upper = str(res.stderr or "").upper()
    perm_denied = "PERMISSION_DENIED" in stderr_upper or "PERMISSION DENIED" in stderr_upper
    if res.returncode != 0:
        return None, perm_denied

    try:
        parsed = json.loads(res.stdout or "[]")
    except ValueError:
        return None, False
    if not isinstance(parsed, list):
        return None, False
    return parsed, False


def _probe_project_resource_count(
    cmd: List[str],
    service_name: str,
    unchecked: List[str],
) -> Tuple[int, bool]:
    """Probe a per-project gcloud list endpoint and record unchecked service on failure."""
    items, perm_denied = _run_gcloud_json(cmd)
    if items is None:
        unchecked.append(service_name)
        return 0, perm_denied
    return len(items), False


def probe_live_projects(
    billing_account: str = DEFAULT_BILLING_ACCOUNT,
) -> WatchdogReport:
    """Discover GCP projects via gcloud and aggregate shared Secret Manager & Scheduler quotas."""
    projects_data, root_perm_denied = _run_gcloud_json(
        ["gcloud", "projects", "list", "--format=json"]
    )
    if projects_data is None:
        return evaluate_billing(
            project_id="none",
            spend_inr=Decimal("0"),
            billing_account=billing_account,
            permission_denied=root_perm_denied,
            unchecked_services=["projects_list"],
            projects=[],
        )

    project_ids = [
        str(item.get("projectId") or item.get("project_id") or "").strip()
        for item in projects_data
        if isinstance(item, Mapping)
    ]
    project_ids = [pid for pid in project_ids if pid]
    if not project_ids:
        return aggregate_billing_projects([], billing_account=billing_account)

    snapshots: List[Dict[str, Any]] = []
    for pid in project_ids:
        unchecked: List[str] = []
        secret_count, sec_perm = _probe_project_resource_count(
            ["gcloud", "secrets", "list", f"--project={pid}", "--format=json"],
            "secretmanager",
            unchecked,
        )
        scheduler_count, sched_perm = _probe_project_resource_count(
            ["gcloud", "scheduler", "jobs", "list", f"--project={pid}", "--format=json"],
            "cloudscheduler",
            unchecked,
        )
        snapshots.append(
            {
                "project_id": pid,
                "spend_inr": "0",
                "secret_count": secret_count,
                "scheduler_count": scheduler_count,
                "unchecked_services": unchecked,
                "permission_denied": sec_perm or sched_perm,
            }
        )

    return aggregate_billing_projects(snapshots, billing_account=billing_account)


def format_slack_alert(report: WatchdogReport) -> str:
    """Format a 2-second scannable Slack alert for #meta-scuba-ui-watchdog."""
    icon = {"GREEN": "✅", "WARN": "⚠️", "CRITICAL": "🚨"}[report.status]
    shout = "<!channel>  |  " if report.status == "CRITICAL" else ""
    return (
        f"{icon} *[GCP BILLING WATCHDOG] {report.status}* — "
        f"₹{report.spend_inr} / ₹{HARD_CAP_INR} (Yearly: ₹{report.yearly_projection_inr})\n"
        f"{shout}Billing Account: `{report.billing_account}`  |  "
        f"Project: `{report.project_id}`  |  Exit: `{report.exit_code}`\n"
        f"• *Top Culprit:* `{report.top_culprit}`\n"
        f"• *Reason:* {report.reason}\n"
        f"• *Infra:* `{report.vm_count} VMs` | `{report.sql_count} SQL` | "
        f"`{report.cloud_run_count} Cloud Run` | `GCS {report.gcs_mib} MiB`\n"
        f"• *Quotas:* `Secrets {report.secret_count}/{FREE_TIER_MAX_SECRETS}` | "
        f"`Schedulers {report.scheduler_count}/{FREE_TIER_MAX_SCHEDULERS}` | "
        f"`Artifact Registry {report.artifact_registry_gb}/{FREE_TIER_MAX_ARTIFACT_REGISTRY_GB} GB` | "
        f"`PERMISSION_DENIED: {report.permission_denied}` | "
        f"`Unchecked: {len(report.unchecked_services)}`"
    )


def _parse_csv_tokens(raw_values: List[str]) -> List[str]:
    tokens: List[str] = []
    for item in raw_values:
        for part in item.split(","):
            cleaned = part.strip()
            if cleaned:
                tokens.append(cleaned)
    return tokens


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GCP Billing & Quota Watchdog")
    parser.add_argument("--project", default="gen-lang-client-0538492463")
    parser.add_argument("--billing-account", default=DEFAULT_BILLING_ACCOUNT)
    parser.add_argument("--spend-inr", type=Decimal, default=Decimal("0"))
    parser.add_argument("--top-culprit", default="none")
    parser.add_argument("--reason", default="Within free tier")
    parser.add_argument("--vm-count", type=int, default=0)
    parser.add_argument("--sql-count", type=int, default=0)
    parser.add_argument("--cloud-run-count", type=int, default=6)
    parser.add_argument("--min-scale-leaks", nargs="*", default=[])
    parser.add_argument("--gcs-mib", type=Decimal, default=Decimal("13.0"))
    parser.add_argument("--secret-count", type=int, default=0)
    parser.add_argument("--scheduler-count", type=int, default=0)
    parser.add_argument("--artifact-registry-gb", type=Decimal, default=Decimal("0.0"))
    parser.add_argument("--permission-denied", action="store_true")
    parser.add_argument("--unchecked-services", nargs="*", default=[])
    parser.add_argument(
        "--live",
        action="store_true",
        help="Auto-probe live GCP projects, Secret Manager secrets, and Cloud Scheduler jobs via gcloud",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.live:
        report = probe_live_projects(billing_account=args.billing_account)
    else:
        report = evaluate_billing(
            project_id=args.project,
            spend_inr=args.spend_inr,
            top_culprit=args.top_culprit,
            reason=args.reason,
            vm_count=args.vm_count,
            sql_count=args.sql_count,
            cloud_run_count=args.cloud_run_count,
            min_scale_leaks=_parse_csv_tokens(args.min_scale_leaks),
            gcs_mib=args.gcs_mib,
            billing_account=args.billing_account,
            secret_count=args.secret_count,
            scheduler_count=args.scheduler_count,
            artifact_registry_gb=args.artifact_registry_gb,
            unchecked_services=_parse_csv_tokens(args.unchecked_services),
            permission_denied=args.permission_denied,
        )
    if args.json:
        print(json.dumps(asdict(report), indent=2))
    else:
        print(format_slack_alert(report))
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
