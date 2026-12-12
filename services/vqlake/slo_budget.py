"""VQLake Archetype B slo.json budget enforcer and net.slack_master alert bridge."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from base.slo_budget import (
    SLOBudgetEnforcer as _BaseSLOBudgetEnforcer,
    SLOBudgetExceededError,
    SLOBudgetReport,
    SLOSpec,
    SLOTarget,
    SLOTargetEvaluation,
    load_slo_spec as _base_load_slo_spec,
)
from net import slack_master
from production.slack_notifier import (
    _read_repo_slack_config,
    resolve_slack_channel,
    resolve_watchdog_channel_id,
)

DEFAULT_SLO_PATH = Path(__file__).resolve().parent / "slo.json"

METRIC_DOUBLE_ENTRY_EQUALITY = "vqlake_double_entry_equality_ratio"
METRIC_ZERO_FLOAT_AST = "vqlake_zero_float_ast_compliance"
METRIC_ZOHO_RECON = "vqlake_zoho_invoice_recon_ratio"

__all__ = [
    "DEFAULT_SLO_PATH",
    "METRIC_DOUBLE_ENTRY_EQUALITY",
    "METRIC_ZERO_FLOAT_AST",
    "METRIC_ZOHO_RECON",
    "SLOTarget",
    "SLOSpec",
    "SLOTargetEvaluation",
    "SLOBudgetReport",
    "SLOBudgetExceededError",
    "load_slo_spec",
    "resolve_vqlake_slack_channel",
    "dispatch_vqlake_slo_alert",
    "VQLakeSLOBudgetEnforcer",
]


def _find_repo_root(start_path: Optional[Path] = None) -> Path:
    curr = (start_path or Path(__file__)).resolve()
    for parent in [curr] + list(curr.parents):
        if (parent / ".citc").is_dir() or (parent / "WORKSPACE").is_file() or (parent / ".git").is_dir():
            return parent
    return curr


def load_slo_spec(slo_path: Optional[str | Path] = None) -> SLOSpec:
    path = Path(slo_path) if slo_path is not None else DEFAULT_SLO_PATH
    return _base_load_slo_spec(path)


def resolve_vqlake_slack_channel(
    repo_root: Optional[Path] = None,
    channel: Optional[str] = None,
) -> str:
    """Resolves VQLake Slack channel dynamically from repo config, env, or service map."""
    if channel and str(channel).strip():
        return str(channel).strip()
    root = repo_root or _find_repo_root()
    cfg = _read_repo_slack_config(root)
    channel_ids = cfg.get("channel_ids") if isinstance(cfg.get("channel_ids"), dict) else {}
    if isinstance(channel_ids.get("vqlake"), str) and channel_ids["vqlake"].strip():
        return channel_ids["vqlake"].strip()
    for cfg_key in ("watchdog_channel_id", "default_channel_id"):
        val = cfg.get(cfg_key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    resolved = resolve_slack_channel(service="vqlake", repo_root=root)
    if resolved == "#vq-orders-watchdog":
        env_override = resolve_watchdog_channel_id(repo_root=root, preferred_channel="vqlake")
        if env_override and env_override != "C0CBC1TMQM7":
            return env_override
    return resolved


def dispatch_vqlake_slo_alert(
    title: str,
    report: SLOBudgetReport,
    *,
    severity: str = "DANGER",
    now_utc: Optional[datetime] = None,
    mode: str = "dry_run",
    repo_root: Optional[Path] = None,
    channel: Optional[str] = None,
    slack_client: Optional[Any] = None,
    http_post: Optional[Callable[[str, Dict[str, Any], Dict[str, str]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Dispatches VQLake SLO breach alert via net.slack_master + repo config (zero hardcoded tokens)."""
    effective_now = now_utc or datetime.now(timezone.utc)
    root = repo_root or _find_repo_root()
    target_channel = resolve_vqlake_slack_channel(repo_root=root, channel=channel)

    breach_details = [
        f"{ev.name}: {ev.achieved_percent}% < {ev.target_percent}% (bad={ev.bad_events}/{ev.total_events})"
        for ev in report.evaluations
        if not ev.within_budget
    ]
    alert_text = (
        f"🚨 *[VQLAKE SLO BREACH · Exit 1]* {title}\n"
        f"• *Breached SLOs:* {', '.join(report.breached_slos) or 'unknown'}\n"
        + ("\n".join(f"• {line}" for line in breach_details) if breach_details else "")
    )

    outbox_dir = root / ".citc"
    outbox_dir.mkdir(parents=True, exist_ok=True)
    outbox_file = outbox_dir / "slack_outbox.jsonl"
    payload = {
        "timestamp_iso": effective_now.isoformat(),
        "service": "vqlake",
        "severity": severity,
        "title": title,
        "channel": target_channel,
        "mode": mode,
        "breached_slos": list(report.breached_slos),
        "text": alert_text,
    }
    with open(outbox_file, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, sort_keys=True) + "\n")

    delivered = False
    delivery_error: Optional[str] = None
    if mode != "dry_run":
        try:
            if slack_client is not None:
                res = slack_client.post_message(target_channel, alert_text)
                delivered = bool(res.get("ok"))
            else:
                bot_token = slack_master.get_master_tokens().get("bot_token", "")
                if bot_token:
                    client = slack_master.SlackMasterClient(
                        bot_token=bot_token,
                        http_post=http_post,
                    )
                    res = client.post_message(target_channel, alert_text)
                    delivered = bool(res.get("ok"))
                else:
                    delivery_error = "missing_master_bot_token"
        except Exception as exc:
            delivery_error = str(exc)

    receipt: Dict[str, Any] = {
        "status": "DISPATCHED" if delivered else "QUEUED_HERMETIC",
        "severity": severity,
        "channel": target_channel,
        "outbox_path": str(outbox_file),
        "timestamp_iso": effective_now.isoformat(),
        "breached_slos": list(report.breached_slos),
    }
    if delivery_error:
        receipt["delivery_error"] = delivery_error
    return receipt


class VQLakeSLOBudgetEnforcer(_BaseSLOBudgetEnforcer):
    """Enforces services/vqlake/slo.json double-entry, zero-float, and Zoho recon budgets."""

    def __init__(
        self,
        slo_path: Optional[str | Path] = None,
        spec: Optional[SLOSpec] = None,
    ) -> None:
        resolved_spec = spec if spec is not None else load_slo_spec(slo_path)
        super().__init__(spec=resolved_spec)

    def record_double_entry_equality(self, balanced: bool) -> None:
        self.record_event(METRIC_DOUBLE_ENTRY_EQUALITY, bool(balanced))

    def record_zero_float_compliance(self, compliant: bool) -> None:
        self.record_event(METRIC_ZERO_FLOAT_AST, bool(compliant))

    def record_zoho_reconciliation(self, reconciled: bool) -> None:
        self.record_event(METRIC_ZOHO_RECON, bool(reconciled))
