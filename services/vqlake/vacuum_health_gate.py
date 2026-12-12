#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""services/vqlake/vacuum_health_gate.py
0/1 Vacuum Health Gate for VQLake WhatsApp/Zoho/Pincode pipeline.

Exit 0: Live Zoho credentials/creator verified + local pincode_directory cache healthy.
Exit 1: Any drift, missing Zoho org_id/token, or unknown pincode -> fails closed and
        dispatches bounded production/headless_healer.py (MAX_RETRIES=2) ONLY when
        Tier-2 Money Slack channel (resolve_vqlake_slack_channel) and rollback
        (`git revert HEAD`) are both verified.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import json
import logging
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field

from base.trace import traced
from services.vqlake.pincode_resolver import PincodeResolver
from services.vqlake.slo_budget import _find_repo_root, resolve_vqlake_slack_channel
from services.vqlake.ssot_store import SSOTStore
from services.vqlake.zoho_invoice_engine import (
    _build_live_zoho_creator,
    load_zoho_runtime_config,
)

logger = logging.getLogger("vqlake.vacuum_health_gate")

MAX_RETRIES = 2
ROLLBACK_COMMAND = "git revert HEAD"


class VacuumHealthReport(BaseModel):
    """Deterministic 0/1 health receipt for VQLake Phase 1 Vacuum."""

    exit_code: Literal[0, 1]
    status: Literal["HEALTHY", "UNHEALTHY_HEAL_DISPATCHED", "FAIL_CLOSED_HEAL_BLOCKED"]
    zoho_credentials_ok: bool
    zoho_creator_live: bool
    pincode_cache_ok: bool
    pincode_latency_ms: Decimal = Field(default=Decimal("0.000"))
    tier2_money_slack_channel: str = Field(default="")
    slack_channel_verified: bool = Field(default=False)
    rollback_cmd: str = Field(default=ROLLBACK_COMMAND)
    rollback_verified: bool = Field(default=False)
    heal_dispatched: bool = Field(default=False)
    heal_blocked: bool = Field(default=False)
    heal_attempts: int = Field(default=0, ge=0, le=MAX_RETRIES)
    max_retries: int = Field(default=MAX_RETRIES)
    heal_exit_code: Optional[int] = None
    blocked_reason: Optional[str] = None
    errors: List[str] = Field(default_factory=list)
    timestamp_utc: str


def verify_tier2_money_slack_channel(
    repo_root: Path,
    channel: Optional[str] = None,
) -> Tuple[bool, str]:
    """Verifies Tier-2 Money Slack channel via resolve_vqlake_slack_channel (fail-closed if empty)."""
    try:
        resolved = resolve_vqlake_slack_channel(repo_root=repo_root, channel=channel)
    except Exception as exc:
        logger.warning("Tier-2 Money Slack channel resolution failed: %s", exc)
        return False, ""
    clean = str(resolved or "").strip()
    if not clean or clean.lower() in ("none", "null", "unknown"):
        return False, ""
    return True, clean


def verify_git_rollback_ready(
    repo_root: Path,
    rollback_verifier: Optional[Callable[[Path], bool]] = None,
) -> Tuple[bool, str]:
    """Verifies `git revert HEAD` rollback readiness without mutating working tree."""
    if rollback_verifier is not None:
        try:
            return bool(rollback_verifier(repo_root)), ROLLBACK_COMMAND
        except Exception as exc:
            logger.warning("Custom rollback verifier failed: %s", exc)
            return False, ROLLBACK_COMMAND

    try:
        head_res = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if head_res.returncode != 0 or not head_res.stdout.strip():
            return False, ROLLBACK_COMMAND
        type_res = subprocess.run(
            ["git", "cat-file", "-t", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if type_res.returncode != 0 or type_res.stdout.strip() != "commit":
            return False, ROLLBACK_COMMAND
        parent_res = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD~1"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        return (parent_res.returncode == 0), ROLLBACK_COMMAND
    except Exception as exc:
        logger.warning("Git rollback verification failed: %s", exc)
        return False, ROLLBACK_COMMAND


def _default_healer_dispatcher(
    *,
    repo_root: Path,
    channel: str,
    max_retries: int,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Dispatches bounded production/headless_healer.py (MAX_RETRIES=2) in isolated worktree."""
    from production import headless_healer

    bounded = max(1, min(int(max_retries), MAX_RETRIES))
    cb = headless_healer._load_circuit_breaker(repo_root)
    if cb.get("state") == "QUARANTINED":
        return {"exit_code": 1, "attempts": 0, "reason": "HEALER_QUARANTINED"}

    if dry_run:
        return {"exit_code": 0, "attempts": 1, "reason": "DRY_RUN_SIMULATED_HEAL"}

    heal_root = headless_healer._ensure_isolated_heal_worktree(repo_root)
    last_code = 1
    attempts = 0
    for _ in range(bounded):
        attempts += 1
        receipt = headless_healer.heal_service_parity(
            service_dir=heal_root / "services" / "vqlake",
            repo_root=heal_root,
            max_attempts=bounded,
            channel=channel,
        )
        last_code = int(receipt.exit_code)
        if last_code == 0:
            break
    return {"exit_code": last_code, "attempts": attempts}


@traced("vqlake.vacuum_health_gate")
def evaluate_vacuum_health_gate(
    *,
    repo_root: Optional[Path] = None,
    db_path: Optional[Path] = None,
    store: Optional[SSOTStore] = None,
    pincode: str = "500088",
    channel: Optional[str] = None,
    secret_getter: Optional[Callable[[str], str]] = None,
    rollback_verifier: Optional[Callable[[Path], bool]] = None,
    healer_dispatcher: Optional[Callable[..., Any]] = None,
    drift_reason: Optional[str] = None,
    dry_run: bool = False,
) -> VacuumHealthReport:
    """Evaluates live Zoho creator + SQLite pincode cache; guards autonomous heal with Tier-2 Money & rollback."""
    root = Path(repo_root).resolve() if repo_root else _find_repo_root()
    now_iso = datetime.now(timezone.utc).isoformat()
    errors: List[str] = []

    if store is not None:
        logger.debug("Evaluating vacuum health gate with SSOTStore db=%s", store.db_path)

    # 1. Verify Zoho organization_id, token, and live creator (never None)
    zoho_credentials_ok = False
    zoho_creator_live = False
    try:
        zoho_cfg = load_zoho_runtime_config(repo_root=root, secret_getter=secret_getter)
        creator = _build_live_zoho_creator(
            api_base=zoho_cfg["api_base"],
            organization_id=zoho_cfg["organization_id"],
            access_token=zoho_cfg["access_token"],
        )
        zoho_credentials_ok = True
        zoho_creator_live = callable(creator)
    except Exception as exc:
        errors.append(f"ZOHO_CREDENTIALS_FAIL: {exc}")

    # 2. Verify SQLite pincode_directory cache offline
    t0_ns = time.perf_counter_ns()
    pin_res = PincodeResolver.resolve(
        pincode=pincode,
        db_path=db_path,
        allow_online_fallback=False,
    )
    elapsed_ns = max(0, time.perf_counter_ns() - t0_ns)
    latency_ms = (Decimal(elapsed_ns) / Decimal(1_000_000)).quantize(
        Decimal("0.001"), rounding=ROUND_HALF_UP
    )
    pincode_cache_ok = int(pin_res.get("exit_code", 1)) == 0 and not bool(pin_res.get("hold"))
    if not pincode_cache_ok:
        errors.append(f"PINCODE_HOLD_EXIT_1: pincode={pincode!r} status={pin_res.get('status')}")

    if drift_reason and str(drift_reason).strip():
        errors.append(str(drift_reason).strip())

    # 3. Verify Tier-2 Money Slack channel & git revert HEAD rollback readiness
    slack_ok, resolved_channel = verify_tier2_money_slack_channel(root, channel=channel)
    rollback_ok, rollback_cmd = verify_git_rollback_ready(root, rollback_verifier=rollback_verifier)

    if not errors:
        return VacuumHealthReport(
            exit_code=0,
            status="HEALTHY",
            zoho_credentials_ok=zoho_credentials_ok,
            zoho_creator_live=zoho_creator_live,
            pincode_cache_ok=pincode_cache_ok,
            pincode_latency_ms=latency_ms,
            tier2_money_slack_channel=resolved_channel,
            slack_channel_verified=slack_ok,
            rollback_cmd=rollback_cmd,
            rollback_verified=rollback_ok,
            heal_dispatched=False,
            heal_blocked=False,
            heal_attempts=0,
            max_retries=MAX_RETRIES,
            errors=[],
            timestamp_utc=now_iso,
        )

    # 4. Exit 1 -> Fail-closed guard before bounded headless_healer (MAX_RETRIES=2)
    blocked_reasons: List[str] = []
    if not slack_ok:
        blocked_reasons.append("MISSING_TIER2_MONEY_SLACK_CHANNEL")
    if not rollback_ok:
        blocked_reasons.append("UNVERIFIED_GIT_REVERT_HEAD")

    if blocked_reasons:
        return VacuumHealthReport(
            exit_code=1,
            status="FAIL_CLOSED_HEAL_BLOCKED",
            zoho_credentials_ok=zoho_credentials_ok,
            zoho_creator_live=zoho_creator_live,
            pincode_cache_ok=pincode_cache_ok,
            pincode_latency_ms=latency_ms,
            tier2_money_slack_channel=resolved_channel,
            slack_channel_verified=slack_ok,
            rollback_cmd=rollback_cmd,
            rollback_verified=rollback_ok,
            heal_dispatched=False,
            heal_blocked=True,
            heal_attempts=0,
            max_retries=MAX_RETRIES,
            blocked_reason=",".join(blocked_reasons),
            errors=errors,
            timestamp_utc=now_iso,
        )

    dispatch_fn = healer_dispatcher or _default_healer_dispatcher
    heal_res = dispatch_fn(
        repo_root=root,
        channel=resolved_channel,
        max_retries=MAX_RETRIES,
        dry_run=dry_run,
    )
    heal_exit = int(heal_res.get("exit_code", 1)) if isinstance(heal_res, dict) else 1
    heal_attempts = min(
        MAX_RETRIES,
        max(1, int(heal_res.get("attempts", 1))) if isinstance(heal_res, dict) else 1,
    )

    return VacuumHealthReport(
        exit_code=1,
        status="UNHEALTHY_HEAL_DISPATCHED",
        zoho_credentials_ok=zoho_credentials_ok,
        zoho_creator_live=zoho_creator_live,
        pincode_cache_ok=pincode_cache_ok,
        pincode_latency_ms=latency_ms,
        tier2_money_slack_channel=resolved_channel,
        slack_channel_verified=slack_ok,
        rollback_cmd=rollback_cmd,
        rollback_verified=rollback_ok,
        heal_dispatched=True,
        heal_blocked=False,
        heal_attempts=heal_attempts,
        max_retries=MAX_RETRIES,
        heal_exit_code=heal_exit,
        errors=errors,
        timestamp_utc=now_iso,
    )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="VQLake Phase 1 Vacuum Health Gate")
    parser.add_argument("--repo-root", type=Path, default=None, help="Repository root path")
    parser.add_argument("--db-path", type=Path, default=None, help="Pincode SQLite directory path")
    parser.add_argument("--pincode", type=str, default="500088", help="Probe pincode")
    parser.add_argument("--channel", type=str, default=None, help="Tier-2 Money Slack channel override")
    parser.add_argument("--drift-reason", type=str, default=None, help="Explicit drift/exception reason")
    parser.add_argument("--dry-run", action="store_true", help="Dry-run healer dispatch")
    parser.add_argument("--json", action="store_true", help="Emit JSON report to stdout")
    args = parser.parse_args(argv)

    report = evaluate_vacuum_health_gate(
        repo_root=args.repo_root,
        db_path=args.db_path,
        pincode=args.pincode,
        channel=args.channel,
        drift_reason=args.drift_reason,
        dry_run=args.dry_run,
    )
    if args.json:
        print(json.dumps(report.model_dump(mode="json"), indent=2))
    else:
        print(f"[VACUUM_HEALTH_GATE] {report.status} (exit_code={report.exit_code})")
        if report.errors:
            print("Errors:", "; ".join(report.errors))
    return int(report.exit_code)


if __name__ == "__main__":
    sys.exit(main())
