#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""production/headless_healer.py · Bounded Autonomous Self-Healing Engine for FDE-Systems.

Deterministic invariants (Google SRE Standard):
1. Explicit allowlist: Only pre-approved repair actions are permitted.
2. Bounded hop cap: Healing sequence terminates deterministically within max_steps.
3. Zero self-approval authority: Must never sign off or self-approve changes;
   must delegate certification to independent judges (agent_sandbox_gate / gate_runner).
4. Atomic writes: Any state/ledger modification uses tempfile + fsync + os.replace.
5. Maker != Checker Separation: NEVER touches OWNERS, bin/piper, production/*_gate.py,
   .bazelrc, or FUSE_POSIX_RO (0o444) files.
6. Strict POSIX exit codes:
   Exit 0: Healing completed and verified by presubmit.
   Exit 1: Step-cap exceeded, policy breach, or presubmit failure.
   Exit 2: Corrupt input, missing secret, or fail-closed error.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import traceback
from typing import Any, Callable, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_MAX_STEPS = 5
MAX_RETRIES = 2
WATCHDOG_CHANNEL = "#meta-scuba-ui-watchdog"
PERMITTED_ACTIONS = frozenset({"buildifier", "presubmit"})

PROTECTED_PATHS: Tuple[str, ...] = (
    "OWNERS",
    "bin/piper",
    ".bazelrc",
    "production/headless_healer.py",
)


@dataclass(frozen=True)
class HealStepResult:
    step: int
    action: str
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: float


@dataclass(frozen=True)
class HealReceipt:
    success: bool
    exit_code: int  # 0: bounded pass, 1: policy/step-cap breach, 2: fail-closed
    steps_executed: int
    max_steps: int
    actions: List[str]
    step_results: List[HealStepResult]
    timestamp_utc: str
    reason: str


def is_protected_file(path_str: str, repo_root: Path) -> bool:
    """Checks whether a file path is strictly protected under Maker != Checker separation law."""
    p = Path(path_str)
    try:
        rel = p.relative_to(repo_root).as_posix()
    except ValueError:
        rel = path_str.replace("\\", "/")

    if rel in PROTECTED_PATHS or Path(rel).name == "OWNERS":
        return True
    if rel.startswith("production/") and (rel.endswith("_gate.py") or rel.endswith("_gates.py")):
        return True
    target = (repo_root / rel).resolve()
    if target.is_file():
        mode = target.stat().st_mode & 0o777
        if mode == 0o444:
            return True
    return False


def atomic_write_json(target_path: Path, data: Dict[str, Any]) -> None:
    """Performs deterministic atomic write: tempfile + fsync + os.replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    temp_dir = target_path.parent
    with tempfile.NamedTemporaryFile("w", dir=temp_dir, delete=False, encoding="utf-8") as tf:
        json.dump(data, tf, indent=2)
        tf.flush()
        os.fsync(tf.fileno())
        temp_name = tf.name
    os.replace(temp_name, target_path)


def run_cmd(cmd: list[str], cwd: Path, env: Optional[dict[str, str]] = None) -> tuple[int, str, str]:
    """Runs a shell command hermetically and returns (exit_code, stdout, stderr)."""
    sub_env = env if env is not None else os.environ.copy()
    res = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=sub_env)
    return res.returncode, res.stdout.strip(), res.stderr.strip()


REQUIRED_SERVICES: Tuple[str, ...] = (
    "botmart",
    "vqlake",
    "idfc_dispute",
    "portfolio",
    "life_ops",
)


def _probe_fde_gateway(repo_root: Path) -> Tuple[bool, str]:
    """Probe 1: Verify net.mcp_gateway stdio initialize + tools/list and server indexing."""
    try:
        from net.mcp_gateway import DEFAULT_CONFIG_PATH, EXPOSED_TOOL_NAMES, MCPGateway
    except Exception as exc:
        return False, f"Failed importing net.mcp_gateway: {exc}"

    rpc_input = "\n".join(
        [
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "headless-healer-probe", "version": "1.0.0"},
                    },
                }
            ),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
        ]
    ) + "\n"

    probe_env = os.environ.copy()
    existing_pp = probe_env.get("PYTHONPATH", "")
    pp_entries = [str(repo_root), str(REPO_ROOT)]
    if existing_pp:
        pp_entries.append(existing_pp)
    probe_env["PYTHONPATH"] = os.pathsep.join(pp_entries)

    try:
        proc = subprocess.run(
            [sys.executable, "-m", "net.mcp_gateway"],
            cwd=repo_root,
            input=rpc_input,
            capture_output=True,
            text=True,
            timeout=10,
            env=probe_env,
        )
    except Exception as exc:
        return False, f"net.mcp_gateway stdio execution failed: {exc}"

    if proc.returncode != 0:
        return False, f"net.mcp_gateway exited {proc.returncode}: {proc.stderr.strip() or proc.stdout.strip()}"

    responses: Dict[int, Dict[str, Any]] = {}
    for line in proc.stdout.splitlines():
        raw = line.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(msg, dict) and isinstance(msg.get("id"), int):
            responses[msg["id"]] = msg

    init_res = (responses.get(1) or {}).get("result")
    tools_res = (responses.get(2) or {}).get("result")
    if not isinstance(init_res, dict) or "serverInfo" not in init_res:
        return False, "net.mcp_gateway stdio initialize response missing serverInfo"
    tools_list = tools_res.get("tools") if isinstance(tools_res, dict) else None
    if not isinstance(tools_list, list):
        return False, "net.mcp_gateway stdio tools/list response missing tools"
    tool_names = {t.get("name") for t in tools_list if isinstance(t, dict)}
    if not set(EXPOSED_TOOL_NAMES).issubset(tool_names):
        return False, f"net.mcp_gateway missing expected tools {EXPOSED_TOOL_NAMES}, got {sorted(tool_names)}"

    try:
        gateway = MCPGateway()
        cfg_path = DEFAULT_CONFIG_PATH.expanduser()
        if cfg_path.is_file():
            raw_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            mcp_servers = raw_cfg.get("mcpServers") or {}
            if isinstance(mcp_servers, dict):
                configured = set(mcp_servers.keys())
                indexed = set(gateway._servers.keys())
                missing = sorted(configured - indexed)
                if missing:
                    return False, f"MCPGateway missing configured servers: {missing}"
    except Exception as exc:
        return False, f"MCPGateway indexing check failed: {exc}"

    return True, f"stdio ok; indexed {len(gateway._servers)} servers"


def _probe_services(repo_root: Path) -> Tuple[bool, str]:
    """Probe 2: Verify all 5 canonical services have valid slo.json and importable package."""
    failures: List[str] = []
    root_str = str(repo_root)
    added_sys_path = False
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
        added_sys_path = True

    try:
        for svc in REQUIRED_SERVICES:
            svc_dir = repo_root / "services" / svc
            if not svc_dir.is_dir():
                failures.append(f"services/{svc}: directory missing")
                continue

            slo_path = svc_dir / "slo.json"
            if not slo_path.is_file():
                failures.append(f"services/{svc}: missing slo.json")
                continue
            try:
                slo_data = json.loads(slo_path.read_text(encoding="utf-8"))
            except Exception as exc:
                failures.append(f"services/{svc}: invalid slo.json ({exc})")
                continue
            if (
                not isinstance(slo_data, dict)
                or not slo_data.get("service")
                or not isinstance(slo_data.get("slo_targets"), list)
                or len(slo_data["slo_targets"]) == 0
            ):
                failures.append(f"services/{svc}: slo.json missing service/slo_targets")
                continue

            has_pkg_marker = (svc_dir / "__init__.py").is_file() or (svc_dir / "BUILD.bazel").is_file()
            if not has_pkg_marker:
                failures.append(f"services/{svc}: missing __init__.py and BUILD.bazel")
                continue

            try:
                importlib.import_module(f"services.{svc}")
            except Exception as exc:
                failures.append(f"services/{svc}: import failed ({exc})")
    finally:
        if added_sys_path and root_str in sys.path:
            sys.path.remove(root_str)

    if failures:
        return False, "; ".join(failures)
    return True, f"verified {len(REQUIRED_SERVICES)} services"


def _probe_net_wiring(repo_root: Path) -> Tuple[bool, str]:
    """Probe 3: Verify net/slack_socket_listener.py & net/cdp_client.py import and config/port wiring offline."""
    root_str = str(repo_root)
    added_sys_path = False
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
        added_sys_path = True

    try:
        slack_mod = importlib.import_module("net.slack_socket_listener")
        cdp_mod = importlib.import_module("net.cdp_client")

        allowed_user = getattr(slack_mod, "ALLOWED_USER_ID", None)
        shout_channel = getattr(slack_mod, "EXIT_1_SHOUT_CHANNEL", None)
        has_dynamic_resolver = callable(getattr(slack_mod, "resolve_exit_1_shout_channel", None))
        if not allowed_user or (not shout_channel and not has_dynamic_resolver):
            return False, "net.slack_socket_listener missing ALLOWED_USER_ID or EXIT_1_SHOUT_CHANNEL"
        if not callable(getattr(slack_mod, "run_socket_mode", None)):
            return False, "net.slack_socket_listener.run_socket_mode is not callable"
        if not slack_mod.is_authorized_user(allowed_user) or slack_mod.is_authorized_user("U_INVALID"):
            return False, "net.slack_socket_listener.is_authorized_user check failed"

        cdp_cfg = cdp_mod.CdpGatewayConfig()
        if cdp_cfg.port != 9222 or str(cdp_cfg.port) not in cdp_cfg.http_version_url:
            return False, f"net.cdp_client invalid config/port wiring: {cdp_cfg.http_version_url}"
        if f"--remote-debugging-port={cdp_cfg.port}" not in cdp_cfg.headless_chrome_command():
            return False, "net.cdp_client headless_chrome_command missing remote-debugging-port"

        port_reg = repo_root / "production" / "port_registry.json"
        if port_reg.is_file():
            reg_data = json.loads(port_reg.read_text(encoding="utf-8"))
            ports = reg_data.get("ports") or {}
            if str(cdp_cfg.port) not in ports:
                return False, f"production/port_registry.json missing CDP port {cdp_cfg.port}"
    except Exception as exc:
        return False, f"net wiring probe failed: {exc}"
    finally:
        if added_sys_path and root_str in sys.path:
            sys.path.remove(root_str)

    return True, "slack_socket_listener + cdp_client wiring ok"


def _probe_daemon_liveness(repo_root: Path) -> Tuple[bool, str]:
    """Probe 4: Verify required and PID-backed daemons are alive (never ok=True when dead/missing)."""
    try:
        from production.drift_prober import check_daemon_liveness
        res = check_daemon_liveness(repo_root)
    except Exception as exc:
        return False, f"daemon liveness check failed: {exc}"
    if res.get("exit_code", 1) != 0 or not res.get("ok"):
        dead = res.get("dead_daemons") or []
        return False, "; ".join(str(d) for d in dead) or "daemon liveness check failed"
    return True, f"checked {res.get('checked_count', 0)} daemon(s) ok"


def run_live_probes(repo_root: Path, max_retries: int = 2) -> dict:
    """Runs bounded live probes (MAX_RETRIES=2 circuit breaker) with MetaScuba/Slack alert on Exit 1."""
    root = Path(repo_root).resolve()
    bounded_retries = max(1, min(int(max_retries), MAX_RETRIES))

    cb = _load_circuit_breaker(root)
    if cb.get("state") == "QUARANTINED":
        return {
            "ok": False,
            "success": False,
            "exit_code": 1,
            "attempts": 0,
            "max_retries": bounded_retries,
            "probes": {},
            "circuit_breaker": cb,
            "alert_triggered": False,
            "reason": "Circuit breaker QUARANTINED; reset .citc/healer_circuit_breaker.json to resume.",
        }

    probes_result: Dict[str, Dict[str, Any]] = {}
    fail_summary = ""
    manual_cmd = f"cd {root} && python3 -m production.headless_healer --repo-root {root}"

    for attempt in range(1, bounded_retries + 1):
        gw_ok, gw_detail = _probe_fde_gateway(root)
        svc_ok, svc_detail = _probe_services(root)
        net_ok, net_detail = _probe_net_wiring(root)
        daemon_ok, daemon_detail = _probe_daemon_liveness(root)

        probes_result = {
            "fde_gateway": {"ok": gw_ok, "detail": gw_detail},
            "services": {"ok": svc_ok, "detail": svc_detail},
            "net_wiring": {"ok": net_ok, "detail": net_detail},
            "daemon_liveness": {"ok": daemon_ok, "detail": daemon_detail},
        }

        if gw_ok and svc_ok and net_ok and daemon_ok:
            _reset_circuit_breaker(root)
            return {
                "ok": True,
                "success": True,
                "exit_code": 0,
                "attempts": attempt,
                "max_retries": bounded_retries,
                "probes": probes_result,
                "circuit_breaker": _load_circuit_breaker(root),
                "alert_triggered": False,
                "reason": "All live probes passed (Exit 0).",
            }

        fail_summary = "; ".join(
            f"{name}: {info['detail']}" for name, info in probes_result.items() if not info["ok"]
        )
        cb = _record_circuit_breaker_failure(
            root,
            tb_str=fail_summary,
            manual_cmd=manual_cmd,
        )

    if cb.get("state") != "QUARANTINED":
        _shout_watchdog_critical(
            title=f"CRITICAL: LIVE_PROBES_FAILED (MAX_RETRIES={bounded_retries})",
            reason=f"Live probes failed after {bounded_retries} attempts.\nManual recovery: `{manual_cmd}`\n```{fail_summary}```",
            repo_root=root,
        )

    return {
        "ok": False,
        "success": False,
        "exit_code": 1,
        "attempts": bounded_retries,
        "max_retries": bounded_retries,
        "probes": probes_result,
        "circuit_breaker": cb,
        "alert_triggered": True,
        "reason": fail_summary,
    }


def heal_monorepo(
    repo_root: Optional[Path] = None,
    max_steps: int = DEFAULT_MAX_STEPS,
    action_allowlist: Optional[frozenset[str]] = None,
    now_utc: Optional[datetime] = None,
    state_file: Optional[Path] = None,
    target_paths: Optional[List[str]] = None,
    estimated_cost_usd: float = 0.0,
    fix_value_usd: float = 1.0,
    dry_run: bool = False,
) -> HealReceipt:
    """Executes bounded self-healing sequence within explicit step cap and allowlist."""
    from production.error_budget import within_budget

    root = (repo_root or REPO_ROOT).resolve()
    current_time = now_utc or datetime.now(timezone.utc)
    now_iso = current_time.isoformat()

    if not within_budget(estimated_cost_usd, fix_value_usd):
        reason = (
            f"FREEZE_OVER_BUDGET: estimated_cost_usd={estimated_cost_usd} "
            f"exceeds fix_value_usd={fix_value_usd}"
        )
        receipt = HealReceipt(
            success=False,
            exit_code=1,
            steps_executed=0,
            max_steps=max_steps,
            actions=[],
            step_results=[],
            timestamp_utc=now_iso,
            reason=reason,
        )
        if state_file:
            atomic_write_json(state_file, {
                "success": receipt.success,
                "exit_code": receipt.exit_code,
                "steps_executed": receipt.steps_executed,
                "max_steps": receipt.max_steps,
                "actions": receipt.actions,
                "timestamp_utc": receipt.timestamp_utc,
                "reason": receipt.reason,
            })
        return receipt

    if not root.is_dir():
        return HealReceipt(
            success=False,
            exit_code=2,
            steps_executed=0,
            max_steps=max_steps,
            actions=[],
            step_results=[],
            timestamp_utc=now_iso,
            reason=f"Invalid repo root: {root}",
        )

    # Invariant: Maker != Checker Protected-Path Guard
    if target_paths:
        for tp in target_paths:
            if is_protected_file(tp, root):
                receipt = HealReceipt(
                    success=False,
                    exit_code=1,
                    steps_executed=0,
                    max_steps=max_steps,
                    actions=[],
                    step_results=[],
                    timestamp_utc=now_iso,
                    reason=f"Protected path mutation attempt blocked for '{tp}'. Maker != Checker separation law.",
                )
                if state_file:
                    atomic_write_json(state_file, {
                        "success": receipt.success,
                        "exit_code": receipt.exit_code,
                        "steps_executed": receipt.steps_executed,
                        "max_steps": receipt.max_steps,
                        "actions": receipt.actions,
                        "timestamp_utc": receipt.timestamp_utc,
                        "reason": receipt.reason,
                    })
                return receipt

    if max_steps < 1:
        return HealReceipt(
            success=False,
            exit_code=1,
            steps_executed=0,
            max_steps=max_steps,
            actions=[],
            step_results=[],
            timestamp_utc=now_iso,
            reason=f"Step cap breached: max_steps must be >= 1, got {max_steps}",
        )

    effective_allowlist = action_allowlist if action_allowlist is not None else PERMITTED_ACTIONS

    step_results: List[HealStepResult] = []
    actions_taken: List[str] = []

    # Step sequence plan
    planned_actions = ["buildifier", "presubmit"]

    for step_num, action in enumerate(planned_actions, start=1):
        if step_num > max_steps:
            receipt = HealReceipt(
                success=False,
                exit_code=1,
                steps_executed=len(step_results),
                max_steps=max_steps,
                actions=actions_taken,
                step_results=step_results,
                timestamp_utc=now_iso,
                reason=f"Step-cap breached: step {step_num} exceeds max_steps={max_steps}",
            )
            if state_file:
                atomic_write_json(state_file, {
                    "success": receipt.success,
                    "exit_code": receipt.exit_code,
                    "steps_executed": receipt.steps_executed,
                    "max_steps": receipt.max_steps,
                    "actions": receipt.actions,
                    "timestamp_utc": receipt.timestamp_utc,
                    "reason": receipt.reason,
                })
            return receipt

        if action not in effective_allowlist:
            receipt = HealReceipt(
                success=False,
                exit_code=1,
                steps_executed=len(step_results),
                max_steps=max_steps,
                actions=actions_taken,
                step_results=step_results,
                timestamp_utc=now_iso,
                reason=f"Action '{action}' is not in explicit allowlist: {sorted(effective_allowlist)}",
            )
            if state_file:
                atomic_write_json(state_file, {
                    "success": receipt.success,
                    "exit_code": receipt.exit_code,
                    "steps_executed": receipt.steps_executed,
                    "max_steps": receipt.max_steps,
                    "actions": receipt.actions,
                    "timestamp_utc": receipt.timestamp_utc,
                    "reason": receipt.reason,
                })
            return receipt

        actions_taken.append(action)

        if action == "buildifier":
            # Step 1: Run buildifier auto-format
            b_code, b_out, b_err = run_cmd(["/opt/homebrew/bin/buildifier", "-r", "."], cwd=root)
            step_results.append(
                HealStepResult(
                    step=step_num,
                    action=action,
                    exit_code=b_code,
                    stdout=b_out,
                    stderr=b_err,
                    duration_ms=0.0,
                )
            )
            if b_code != 0:
                receipt = HealReceipt(
                    success=False,
                    exit_code=1,
                    steps_executed=len(step_results),
                    max_steps=max_steps,
                    actions=actions_taken,
                    step_results=step_results,
                    timestamp_utc=now_iso,
                    reason=f"Buildifier failed with exit code {b_code}: {b_err or b_out}",
                )
                if state_file:
                    atomic_write_json(state_file, {
                        "success": receipt.success,
                        "exit_code": receipt.exit_code,
                        "steps_executed": receipt.steps_executed,
                        "max_steps": receipt.max_steps,
                        "actions": receipt.actions,
                        "timestamp_utc": receipt.timestamp_utc,
                        "reason": receipt.reason,
                    })
                return receipt

        elif action == "presubmit":
            # Step 2: Run PRESUBMIT.py to verify
            p_code, p_out, p_err = run_cmd([sys.executable, "PRESUBMIT.py"], cwd=root)
            step_results.append(
                HealStepResult(
                    step=step_num,
                    action=action,
                    exit_code=p_code,
                    stdout=p_out,
                    stderr=p_err,
                    duration_ms=0.0,
                )
            )
            if p_code != 0:
                receipt = HealReceipt(
                    success=False,
                    exit_code=1,
                    steps_executed=len(step_results),
                    max_steps=max_steps,
                    actions=actions_taken,
                    step_results=step_results,
                    timestamp_utc=now_iso,
                    reason=f"Presubmit failed with exit code {p_code}: {p_err or p_out}",
                )
                if state_file:
                    atomic_write_json(state_file, {
                        "success": receipt.success,
                        "exit_code": receipt.exit_code,
                        "steps_executed": receipt.steps_executed,
                        "max_steps": receipt.max_steps,
                        "actions": receipt.actions,
                        "timestamp_utc": receipt.timestamp_utc,
                        "reason": receipt.reason,
                    })
                return receipt

    probe_result = run_live_probes(root, max_retries=MAX_RETRIES)
    if probe_result.get("exit_code", 1) != 0:
        receipt = HealReceipt(
            success=False,
            exit_code=1,
            steps_executed=len(step_results),
            max_steps=max_steps,
            actions=actions_taken,
            step_results=step_results,
            timestamp_utc=now_iso,
            reason=f"Live probes failed after MAX_RETRIES={MAX_RETRIES}: {probe_result.get('reason', 'unknown failure')}",
        )
        if state_file:
            atomic_write_json(state_file, {
                "success": receipt.success,
                "exit_code": receipt.exit_code,
                "steps_executed": receipt.steps_executed,
                "max_steps": receipt.max_steps,
                "actions": receipt.actions,
                "timestamp_utc": receipt.timestamp_utc,
                "reason": receipt.reason,
                "live_probes": probe_result,
            })
        return receipt

    final_receipt = HealReceipt(
        success=True,
        exit_code=0,
        steps_executed=len(step_results),
        max_steps=max_steps,
        actions=actions_taken,
        step_results=step_results,
        timestamp_utc=now_iso,
        reason="Self-healing passes completed successfully and verified by presubmit.",
    )
    if state_file:
        atomic_write_json(state_file, {
            "success": final_receipt.success,
            "exit_code": final_receipt.exit_code,
            "steps_executed": final_receipt.steps_executed,
            "max_steps": final_receipt.max_steps,
            "actions": final_receipt.actions,
            "timestamp_utc": final_receipt.timestamp_utc,
            "reason": final_receipt.reason,
            "live_probes": probe_result,
        })
    return final_receipt


def _dispatch_healer_alert(
    cl_id: str,
    service_name: str,
    exit_code: int,
    reason: str,
    now_utc: datetime,
    channel: str,
    root: Path,
    alert_token: Optional[str] = None,
    alert_transport: Optional[Callable[[Any, float], Tuple[int, str]]] = None,
) -> None:
    """Dispatches healer recovery or escalation alert with zero cross-service bleed.

    When service in ('life_ops', 'services/life_ops'):
    - Bypass dispatch_metascuba_alert and C0CBC1TMQM7 completely (hard-blocked).
    - Route exclusively through services.life_ops.life_ops_notifier (#life-ops C0CMQFZNE4W
      with single-dedup @tuli U0AE2LJRVME failover DM).
    Non-life_ops services route to existing monorepo MetaScuba handler unchanged.
    """
    EXIT_1_SHOUT_CHANNEL = "C0AK4JKSM6K"  # #fde-piper-exit-1-shout
    is_life_ops = (
        service_name in ("life_ops", "services/life_ops")
        or service_name.endswith("life_ops")
    )
    if is_life_ops:
        try:
            from services.life_ops.life_ops_notifier import (
                LifeOpsNotifier,
                build_pattern_4_revival_pulse,
            )
            from production.metascuba_alert import resolve_slack_token
            tok = alert_token or os.getenv("LIFEOPS_SLACK_BOT_TOKEN") or resolve_slack_token() or ("test-token" if alert_transport else "")
            notifier = LifeOpsNotifier(bot_token=tok, channel_id="C0CMQFZNE4W", dm_user_id="U0AE2LJRVME")
            target_chan = "C0CMQFZNE4W"
            ts_ist = (
                now_utc.astimezone().strftime("%Y-%m-%d %H:%M:%S IST")
                if now_utc.tzinfo
                else now_utc.strftime("%Y-%m-%d %H:%M:%S UTC")
            )

            if exit_code == 0:
                blocks = build_pattern_4_revival_pulse(
                    attempt=1,
                    exit_code=0,
                    dm_sent=True,
                    timestamp_ist=ts_ist,
                )
                text = f"[LIFEOPS_HEAL_CONFIRMED] {reason}"
                notifier.dispatch_blocks(
                    blocks=blocks,
                    text_fallback=text,
                    target_channel=target_chan,
                    transport=alert_transport,
                )
                notifier.send_tuli_self_dm_failover(
                    incident_key=f"heal_confirmed_{cl_id}",
                    message=f"🟢 *LifeOps Self-Heal Confirmed (Exit 0)*\n• {reason}",
                    transport=alert_transport,
                )
            else:
                blocks = [
                    {
                        "type": "header",
                        "text": {
                            "type": "plain_text",
                            "text": "🚨 LIFEOPS HEALER ESCALATION · BREACH",
                            "emoji": True,
                        },
                    },
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": f"*CL ID:* `{cl_id}` · *Exit Code:* `{exit_code}`\n\n{reason}",
                        },
                    },
                ]
                text = f"[LIFEOPS_HEAL_ESCALATED] {reason}"
                notifier.dispatch_blocks(
                    blocks=blocks,
                    text_fallback=text,
                    target_channel=target_chan,
                    transport=alert_transport,
                )
                notifier.send_tuli_self_dm_failover(
                    incident_key=f"heal_escalated_{cl_id}",
                    message=f"🚨 *LifeOps Healer Breach Escalation (Exit {exit_code})*\n• {reason}",
                    transport=alert_transport,
                )
        except Exception as exc:
            sys.stderr.write(f"[LIFEOPS_ALERT_ERROR] Failed routing LifeOps healer alert: {exc}\n")
        return

    # Non-life_ops services route to existing MetaScuba handler
    try:
        from production.metascuba_alert import dispatch_metascuba_alert
        from production.metascuba_alert import resolve_slack_token
        tok = resolve_slack_token(alert_token) or ("test-token" if alert_transport else None)
        dispatch_metascuba_alert(
            cl_id=cl_id,
            service=service_name,
            exit_code=exit_code,
            reason=reason,
            now_utc=now_utc,
            channel=channel,
            repo_root=root,
            token=tok,
            transport=alert_transport,
            cooldown_seconds=0 if alert_transport else 300,
        )
    except Exception as exc:
        sys.stderr.write(f"[HEALER_ALERT_ERROR] Failed routing MetaScuba healer alert: {exc}\n")


def heal_service_parity(
    service_dir: Path,
    repo_root: Optional[Path] = None,
    max_attempts: int = 2,
    now_utc: Optional[datetime] = None,
    alert_transport: Optional[Callable[[Any, float], Tuple[int, str]]] = None,
    alert_token: Optional[str] = None,
    channel: str = "#metascuba-sre-alerts",
    target_paths: Optional[List[str]] = None,
) -> HealReceipt:
    """Bounded Autonomous Self-Healing for service-level governance, wiring, and parity."""
    root = (repo_root or REPO_ROOT).resolve()
    current_time = now_utc or datetime.now(timezone.utc)
    now_iso = current_time.isoformat()
    bounded_attempts = min(max_attempts, 2)
    cl_id = "CL_20261128_00000031"
    service_name = service_dir.name

    # Invariant: Maker != Checker Protected-Path Guard
    effective_targets = target_paths or [str(service_dir)]
    for tp in effective_targets:
        if is_protected_file(tp, root):
            reason = f"Protected path mutation attempt blocked for '{tp}'. Maker != Checker separation law."
            _dispatch_healer_alert(
                cl_id=cl_id,
                service_name=service_name,
                exit_code=1,
                reason=f"HEAL_ESCALATED: {reason}",
                now_utc=current_time,
                channel=channel,
                root=root,
                alert_token=alert_token,
                alert_transport=alert_transport,
            )
            return HealReceipt(
                success=False,
                exit_code=1,
                steps_executed=0,
                max_steps=bounded_attempts,
                actions=[],
                step_results=[],
                timestamp_utc=now_iso,
                reason=reason,
            )

    step_results: List[HealStepResult] = []
    actions_taken: List[str] = []

    # Step 1: Format with buildifier
    b_code, b_out, b_err = run_cmd(["/opt/homebrew/bin/buildifier", "-r", "."], cwd=root)
    actions_taken.append("buildifier")
    step_results.append(
        HealStepResult(
            step=1,
            action="buildifier",
            exit_code=b_code,
            stdout=b_out,
            stderr=b_err,
            duration_ms=0.0,
        )
    )

    # Step 2: Mandatory Post-Heal Re-Verification Gates:
    sub_env = os.environ.copy()
    sub_env["_HEADLESS_HEAL_ACTIVE"] = "1"
    # Gate A: buildifier --mode=check -r .
    chk_code, chk_out, chk_err = run_cmd(["/opt/homebrew/bin/buildifier", "--mode=check", "-r", "."], cwd=root, env=sub_env)
    # Gate B: python3 -m unittest discover -s <root> -t <root> -p "*_test.py"
    ut_code, ut_out, ut_err = run_cmd([sys.executable, "-m", "unittest", "discover", "-s", str(root), "-t", str(root), "-p", "*_test.py"], cwd=root, env=sub_env)
    # Gate C: python3 -m production.gate_runner
    gr_code, gr_out, gr_err = run_cmd([sys.executable, "-m", "production.gate_runner"], cwd=root, env=sub_env)

    actions_taken.append("re_verification_gates")
    re_verify_passed = (chk_code == 0 and ut_code == 0 and gr_code == 0)

    step_results.append(
        HealStepResult(
            step=2,
            action="re_verification_gates",
            exit_code=0 if re_verify_passed else 1,
            stdout=f"buildifier_chk={chk_code}, unittest={ut_code}, gate_runner={gr_code}",
            stderr=f"{chk_err} {ut_err} {gr_err}".strip(),
            duration_ms=0.0,
        )
    )

    if re_verify_passed:
        # Compute SHA-256 proof of service files
        hasher = hashlib.sha256()
        for f in sorted(service_dir.glob("*.py")):
            hasher.update(f.read_bytes())
        diff_sha = hasher.hexdigest()[:16]

        confirm_reason = (
            f"HEAL_CONFIRMED: Service '{service_name}' parity and wiring healed and certified Exit 0 "
            f"by buildifier, unittest ({ut_out[-60:].strip() if ut_out else 'OK'}), and gate_runner. "
            f"SHA-256 diff proof: {diff_sha}"
        )

        _dispatch_healer_alert(
            cl_id=cl_id,
            service_name=service_name,
            exit_code=0,
            reason=confirm_reason,
            now_utc=current_time,
            channel=channel,
            root=root,
            alert_token=alert_token,
            alert_transport=alert_transport,
        )

        return HealReceipt(
            success=True,
            exit_code=0,
            steps_executed=len(step_results),
            max_steps=bounded_attempts,
            actions=actions_taken,
            step_results=step_results,
            timestamp_utc=now_iso,
            reason=confirm_reason,
        )
    else:
        escalate_reason = (
            f"HEAL_ESCALATED: Post-heal re-verification gate failed. "
            f"buildifier={chk_code}, unittest={ut_code}, gate_runner={gr_code}."
        )
        _dispatch_healer_alert(
            cl_id=cl_id,
            service_name=service_name,
            exit_code=1,
            reason=escalate_reason,
            now_utc=current_time,
            channel=channel,
            root=root,
            alert_token=alert_token,
            alert_transport=alert_transport,
        )

        return HealReceipt(
            success=False,
            exit_code=1,
            steps_executed=len(step_results),
            max_steps=bounded_attempts,
            actions=actions_taken,
            step_results=step_results,
            timestamp_utc=now_iso,
            reason=escalate_reason,
        )


@dataclass(frozen=True)
class ClosedLoopHealReceipt:
    success: bool
    exit_code: int
    trace_id: str
    channel: str
    thread_ts: Optional[str]
    root_cause: str
    git_diff_stat: str
    reply_text: str
    reply_posted: bool
    status: str  # "FIXED_AND_VERIFIED", "ESCALATED_HUMAN_REQUIRED", or "FREEZE_OVER_BUDGET"
    monarchy_stdout: str = ""
    monarchy_stderr: str = ""
    error: Optional[str] = None


def execute_closed_loop_heal(
    intent: str,
    root_cause: str,
    service: Optional[str] = None,
    layer: Optional[str] = None,
    channel: Optional[str] = None,
    thread_ts: Optional[str] = None,
    trace_id: Optional[str] = None,
    broken_path: Optional[str] = None,
    severity: str = "CRITICAL",
    title: Optional[str] = None,
    message: Optional[str] = None,
    repo_root: Optional[Path] = None,
    token: Optional[str] = None,
    trace_file: Optional[Path] = None,
    monarchy_runner: Optional[Callable[[List[str], Path], Tuple[int, str, str]]] = None,
    git_diff_runner: Optional[Callable[[Path], Tuple[int, str, str]]] = None,
    slack_transport: Optional[Callable[[Any, float], Tuple[int, str]]] = None,
    estimated_cost_usd: float = 0.0,
    fix_value_usd: float = 1.0,
) -> ClosedLoopHealReceipt:
    """Executes closed-loop Slack alert -> Dapper trace -> bin/piper monarchy heal -> thread reply."""
    from production.error_budget import within_budget
    from production.slack_notifier import (
        post_thread_reply,
        resolve_slack_channel,
        send_slack_alert_with_receipt,
    )
    from util.dapper import SpanRecorder, TraceContext

    root = (repo_root or REPO_ROOT).resolve()
    recorder = SpanRecorder()
    root_ctx = TraceContext.root(
        service=service or layer or "production",
        operation="closed_loop_heal",
        trace_id=trace_id,
    )
    active_trace_id = root_ctx.trace_id
    target_channel = resolve_slack_channel(layer=layer, service=service, channel=channel)

    if not within_budget(estimated_cost_usd, fix_value_usd):
        reason = (
            f"FREEZE_OVER_BUDGET: estimated_cost_usd={estimated_cost_usd} "
            f"exceeds fix_value_usd={fix_value_usd}"
        )
        return ClosedLoopHealReceipt(
            success=False,
            exit_code=1,
            trace_id=active_trace_id,
            channel=target_channel,
            thread_ts=thread_ts,
            root_cause=root_cause,
            git_diff_stat="0 files changed",
            reply_text=f"[FREEZE_OVER_BUDGET] {active_trace_id} | {reason}",
            reply_posted=False,
            status="FREEZE_OVER_BUDGET",
            error=reason,
        )

    errors: List[str] = []

    captured_thread_ts = thread_ts
    if not captured_thread_ts:
        alert_title = title or f"Auto-Heal Triggered: {service or layer or 'monorepo'}"
        alert_msg = message or f"Closed-loop autonomous heal initiated for `{intent}`."
        init_receipt = send_slack_alert_with_receipt(
            title=alert_title,
            message=alert_msg,
            severity=severity,
            broken_path=broken_path,
            root_cause=root_cause,
            channel_id=target_channel,
            token=token,
            trace_id=active_trace_id,
            service=service,
            layer=layer,
            transport=slack_transport,
        )
        target_channel = init_receipt.channel
        captured_thread_ts = init_receipt.thread_ts
        if not init_receipt.ok:
            err_msg = f"Initial Slack alert failed: {init_receipt.error}"
            sys.stderr.write(f"[CLOSED_LOOP_HEAL_ERROR] {err_msg}\n")
            errors.append(err_msg)

    heal_exit_code = 1
    m_out = ""
    m_err = ""
    cleanup_trace_file = False
    active_trace_path = trace_file

    try:
        recorder.record_span(
            ctx=root_ctx,
            latency_ms=0.0,
            status="ERROR" if severity in ("WARN", "CRITICAL") else "OK",
            error=root_cause,
            tags={"intent": intent, "root_cause": root_cause},
        )
        if active_trace_path is None:
            with tempfile.NamedTemporaryFile(
                mode="w",
                suffix=".json",
                prefix=f"dapper_{active_trace_id[:8]}_",
                delete=False,
                encoding="utf-8",
            ) as tf:
                tf.write(recorder.to_json())
                tf.flush()
                active_trace_path = Path(tf.name)
            cleanup_trace_file = True
        else:
            active_trace_path.parent.mkdir(parents=True, exist_ok=True)
            active_trace_path.write_text(recorder.to_json(), encoding="utf-8")

        cmd = [
            sys.executable,
            str(root / "bin" / "piper"),
            "monarchy",
            intent,
            "--full-presubmit",
            "--json",
            "--trace-file",
            str(active_trace_path),
        ]
        if monarchy_runner is not None:
            heal_exit_code, m_out, m_err = monarchy_runner(cmd, root)
        else:
            res = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True)
            heal_exit_code = res.returncode
            m_out = res.stdout.strip()
            m_err = res.stderr.strip()
    except Exception as exc:
        heal_exit_code = 1
        m_err = str(exc)
        err_msg = f"Monarchy heal execution error: {exc}"
        sys.stderr.write(f"[CLOSED_LOOP_HEAL_ERROR] {err_msg}\n")
        errors.append(err_msg)
    finally:
        if cleanup_trace_file and active_trace_path is not None:
            try:
                active_trace_path.unlink(missing_ok=True)
            except Exception as exc:
                sys.stderr.write(f"[CLOSED_LOOP_HEAL_WARN] Failed to cleanup temp trace file: {exc}\n")

    git_diff_stat = "0 files changed"
    try:
        if git_diff_runner is not None:
            _, d_out, _ = git_diff_runner(root)
        else:
            _, d_out, _ = run_cmd(["git", "diff", "--stat"], cwd=root)
        if d_out and d_out.strip():
            git_diff_stat = "; ".join(line.strip() for line in d_out.splitlines() if line.strip())
    except Exception as exc:
        err_msg = f"git diff --stat error: {exc}"
        sys.stderr.write(f"[CLOSED_LOOP_HEAL_ERROR] {err_msg}\n")
        errors.append(err_msg)

    if heal_exit_code == 0:
        status = "FIXED_AND_VERIFIED"
        reply_text = f"[FIXED & VERIFIED] {active_trace_id} | {root_cause} | {git_diff_stat} | Exit Code 0"
    else:
        status = "ESCALATED_HUMAN_REQUIRED"
        reply_text = (
            f"[ESCALATED - HUMAN INTERVENTION REQUIRED] {active_trace_id} | "
            f"{root_cause} | {git_diff_stat} | Exit Code {heal_exit_code}"
        )

    reply_posted = False
    if captured_thread_ts:
        reply_receipt = post_thread_reply(
            channel=target_channel,
            thread_ts=captured_thread_ts,
            text=reply_text,
            token=token,
            trace_id=active_trace_id,
            transport=slack_transport,
        )
        reply_posted = reply_receipt.ok
        if not reply_posted:
            err_msg = f"Thread reply failed: {reply_receipt.error}"
            sys.stderr.write(f"[CLOSED_LOOP_HEAL_ERROR] {err_msg}\n")
            errors.append(err_msg)
    else:
        err_msg = "Missing thread_ts for closed-loop Slack thread reply"
        sys.stderr.write(f"[CLOSED_LOOP_HEAL_ERROR] {err_msg}\n")
        errors.append(err_msg)

    return ClosedLoopHealReceipt(
        success=(heal_exit_code == 0 and reply_posted and not errors),
        exit_code=heal_exit_code,
        trace_id=active_trace_id,
        channel=target_channel,
        thread_ts=captured_thread_ts,
        root_cause=root_cause,
        git_diff_stat=git_diff_stat,
        reply_text=reply_text,
        reply_posted=reply_posted,
        status=status,
        monarchy_stdout=m_out,
        monarchy_stderr=m_err,
        error="; ".join(errors) if errors else None,
    )


def _resolve_cl_id(repo_root: Path) -> str:
    """Resolves active CL ID from .citc/active_session.json or worktree directory name."""
    session_file = repo_root / ".citc" / "active_session.json"
    if session_file.is_file():
        try:
            data = json.loads(session_file.read_text(encoding="utf-8"))
            if data.get("cl_id"):
                return str(data["cl_id"])
        except Exception:
            pass
    name = repo_root.name
    if name.startswith("stream_"):
        return name.replace("stream_", "", 1).upper()
    return "UNKNOWN"


def _write_crash_audit_fallback(
    repo_root: Path,
    title: str,
    reason: str,
    cl_id: str,
    slack_error: str,
) -> None:
    """Appends a loud CRITICAL fallback record to .citc/healer_crash_audit.jsonl."""
    audit_path = repo_root / ".citc" / "healer_crash_audit.jsonl"
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "severity": "CRITICAL",
        "title": title,
        "cl_id": cl_id,
        "worktree": str(repo_root),
        "reason": reason,
        "slack_error": slack_error,
    }
    with open(audit_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")
    sys.stderr.write(f"[CRITICAL_AUDIT_FALLBACK] {title}: {reason} (slack_err={slack_error})\n")


def _shout_watchdog_critical(
    title: str,
    reason: str,
    repo_root: Path,
    thread_ts: Optional[str] = None,
    alert_transport: Optional[Callable[[Any, float], Tuple[int, str]]] = None,
    cl_id: Optional[str] = None,
) -> bool:
    """Shouts CRITICAL alert to #meta-scuba-ui-watchdog; writes JSONL fallback if Slack fails."""
    resolved_cl = cl_id or _resolve_cl_id(repo_root)
    full_reason = f"{title}\n{reason}"
    try:
        from production.metascuba_alert import dispatch_metascuba_alert
        from production.metascuba_alert import resolve_slack_token
        tok = resolve_slack_token() or ("test-token" if alert_transport else None)
        res = dispatch_metascuba_alert(
            cl_id=resolved_cl,
            service="headless_healer",
            exit_code=1,
            reason=full_reason,
            now_utc=datetime.now(timezone.utc),
            channel=WATCHDOG_CHANNEL,
            repo_root=repo_root,
            token=tok,
            transport=alert_transport,
            cooldown_seconds=0,
            thread_ts=thread_ts,
        )
        if isinstance(res, tuple) and len(res) >= 1 and res[0] != 0:
            raise RuntimeError(f"slack_dispatch_exit_{res[0]}")
        if isinstance(res, dict) and (res.get("ok") is False or res.get("sent") is False):
            raise RuntimeError(str(res.get("error", "slack_dispatch_failed")))
        if getattr(res, "sent", None) is False or getattr(res, "ok", None) is False:
            raise RuntimeError(str(getattr(res, "error", "slack_dispatch_failed")))
        return True
    except Exception as exc:
        _write_crash_audit_fallback(
            repo_root=repo_root,
            title=title,
            reason=reason,
            cl_id=resolved_cl,
            slack_error=str(exc),
        )
        return False


def assert_no_self_lobotomy(
    target_paths: Optional[List[str]],
    repo_root: Path,
    thread_ts: Optional[str] = None,
    alert_transport: Optional[Callable[[Any, float], Tuple[int, str]]] = None,
) -> None:
    """Hard-blocks any autonomous fix targeting production/headless_healer.py itself."""
    if not target_paths:
        return
    for raw in target_paths:
        norm = raw.replace("\\", "/")
        try:
            rel = Path(raw).resolve().relative_to(repo_root.resolve()).as_posix()
        except Exception:
            rel = norm
        if rel == "production/headless_healer.py" or norm.endswith("production/headless_healer.py"):
            _shout_watchdog_critical(
                title="CRITICAL: HEALER_SELF_EDIT_BLOCKED",
                reason=f"Refused autonomous self-edit targeting `{rel}`.",
                repo_root=repo_root,
                thread_ts=thread_ts,
                alert_transport=alert_transport,
            )
            raise PermissionError(f"CRITICAL: HEALER_SELF_EDIT_BLOCKED ({rel})")


def assert_isolated_worktree(
    repo_root: Path,
    thread_ts: Optional[str] = None,
    alert_transport: Optional[Callable[[Any, float], Tuple[int, str]]] = None,
) -> None:
    """Asserts execution is inside an isolated Pillar 20 worktree, NEVER on master/trunk."""
    git_entry = repo_root / ".git"
    is_trunk = git_entry.is_dir()
    branch = ""
    res = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if res.returncode == 0:
        branch = res.stdout.strip()
    if is_trunk or branch in ("master", "main"):
        _shout_watchdog_critical(
            title="CRITICAL: HEALER_TRUNK_MUTATION_BLOCKED",
            reason=f"Refused mutation on trunk/master (`{repo_root}`, branch=`{branch or 'unknown'}`).",
            repo_root=repo_root,
            thread_ts=thread_ts,
            alert_transport=alert_transport,
        )
        raise PermissionError(f"CRITICAL: HEALER_TRUNK_MUTATION_BLOCKED ({repo_root})")


def _circuit_breaker_path(repo_root: Path) -> Path:
    return repo_root / ".citc" / "healer_circuit_breaker.json"


def _load_circuit_breaker(repo_root: Path) -> Dict[str, Any]:
    cb_path = _circuit_breaker_path(repo_root)
    if cb_path.is_file():
        try:
            return json.loads(cb_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"state": "CLOSED", "consecutive_failures": 0, "max_retries": MAX_RETRIES}


def _reset_circuit_breaker(repo_root: Path) -> None:
    atomic_write_json(
        _circuit_breaker_path(repo_root),
        {
            "state": "CLOSED",
            "consecutive_failures": 0,
            "max_retries": MAX_RETRIES,
            "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        },
    )


def _record_circuit_breaker_failure(
    repo_root: Path,
    tb_str: str,
    manual_cmd: str,
    thread_ts: Optional[str] = None,
    alert_transport: Optional[Callable[[Any, float], Tuple[int, str]]] = None,
) -> Dict[str, Any]:
    cb = _load_circuit_breaker(repo_root)
    failures = int(cb.get("consecutive_failures", 0)) + 1
    state = "QUARANTINED" if failures >= MAX_RETRIES else "OPEN"
    updated = {
        "state": state,
        "consecutive_failures": failures,
        "max_retries": MAX_RETRIES,
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    atomic_write_json(_circuit_breaker_path(repo_root), updated)
    if state == "QUARANTINED":
        _shout_watchdog_critical(
            title="CRITICAL: HEALER_QUARANTINED (MAX_RETRIES=2)",
            reason=(
                f"Consecutive failures: {failures}/{MAX_RETRIES}.\n"
                f"Manual recovery: `{manual_cmd}`\n"
                f"```{tb_str[-800:]}```"
            ),
            repo_root=repo_root,
            thread_ts=thread_ts,
            alert_transport=alert_transport,
        )
    return updated


def _ensure_isolated_heal_worktree(repo_root: Path) -> Path:
    """Returns an isolated CitC/git worktree path if repo_root is trunk, never mutating master."""
    git_entry = repo_root / ".git"
    branch_res = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    branch = branch_res.stdout.strip() if branch_res.returncode == 0 else ""
    if git_entry.is_file() and branch not in ("", "master", "main"):
        return repo_root
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    heal_ws = repo_root / ".citc" / f"stream_heal_{ts}"
    heal_branch = f"heal_{ts}"
    subprocess.run(
        ["git", "worktree", "add", "-b", heal_branch, str(heal_ws), "master"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    return heal_ws if heal_ws.is_dir() else repo_root


def run_daemon_loop(
    repo_root: Path = REPO_ROOT,
    interval_sec: int = 300,
    max_cycles: int = 0,
) -> int:
    """24x7 bounded LaunchAgent supervisor loop for headless_healer."""
    import signal

    running = True

    def _stop(_signum: int, _frame: Any) -> None:
        nonlocal running
        running = False

    try:
        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)
    except ValueError:
        pass

    cycles = 0
    while running:
        cycles += 1
        cb = _load_circuit_breaker(repo_root)
        if cb.get("state") == "QUARANTINED":
            sys.stderr.write("[HEADLESS-HEALER-DAEMON] QUARANTINED; sleeping until reset.\n")
        else:
            probe_res = run_live_probes(repo_root, max_retries=MAX_RETRIES)
            if not probe_res.get("ok"):
                heal_ws = _ensure_isolated_heal_worktree(repo_root)
                if (heal_ws / ".git").is_file():
                    heal_monorepo(repo_root=heal_ws, max_steps=DEFAULT_MAX_STEPS)
        if max_cycles > 0 and cycles >= max_cycles:
            break
        if interval_sec > 0 and running:
            time.sleep(interval_sec)
    return 0


def _main_inner(
    argv: Optional[List[str]] = None,
    alert_transport: Optional[Callable[[Any, float], Tuple[int, str]]] = None,
) -> int:
    parser = argparse.ArgumentParser(description="Bounded Autonomous Self-Healing Engine.")
    parser.add_argument("--max-steps", type=int, default=DEFAULT_MAX_STEPS, help="Maximum healing steps permitted")
    parser.add_argument("--repo-root", type=str, default=None, help="Repository root directory")
    parser.add_argument("--state-file", type=str, default=None, help="Path to record atomic state receipt")
    parser.add_argument("--service", type=str, default=None, help="Target service to heal (e.g. life_ops)")
    parser.add_argument("--target", action="append", dest="targets", help="Target path to check against protected list")
    parser.add_argument("--thread-ts", type=str, default=None, help="Optional Slack thread_ts for watchdog alerts")
    parser.add_argument("--json", action="store_true", help="Emit JSON receipt to stdout")
    parser.add_argument("--daemon", action="store_true", help="Run 24x7 bounded headless healer supervisor loop")
    parser.add_argument("--interval", type=int, default=300, help="Seconds between daemon cycles (default: 300)")
    parser.add_argument("--max-cycles", type=int, default=0, help="Max daemon cycles (0 = unlimited 24x7)")
    parser.add_argument("--auto-worktree", action="store_true", help="Create isolated heal worktree if invoked on trunk")

    if argv is None:
        argv = sys.argv[1:]

    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2

    root = Path(args.repo_root).resolve() if args.repo_root else REPO_ROOT
    if args.daemon:
        return run_daemon_loop(
            repo_root=root,
            interval_sec=max(0, args.interval),
            max_cycles=max(0, args.max_cycles),
        )
    if args.auto_worktree:
        root = _ensure_isolated_heal_worktree(root)
    state_f = Path(args.state_file).resolve() if args.state_file else None
    thread_ts = args.thread_ts or os.getenv("HEALER_THREAD_TS")

    cb = _load_circuit_breaker(root)
    if cb.get("state") == "QUARANTINED":
        sys.stderr.write("[HEADLESS-HEALER] ❌ HEALER_QUARANTINED: Reset .citc/healer_circuit_breaker.json to resume.\n")
        return 1

    assert_no_self_lobotomy(args.targets, root, thread_ts=thread_ts, alert_transport=alert_transport)
    assert_isolated_worktree(root, thread_ts=thread_ts, alert_transport=alert_transport)

    if args.service:
        svc_name = args.service.strip()
        if svc_name.startswith("services/"):
            svc_dir = root / svc_name
        else:
            svc_dir = root / "services" / svc_name
        receipt = heal_service_parity(
            service_dir=svc_dir,
            repo_root=root,
            max_attempts=args.max_steps,
            target_paths=args.targets,
        )
    else:
        receipt = heal_monorepo(
            repo_root=root,
            max_steps=args.max_steps,
            state_file=state_f,
            target_paths=args.targets,
        )

    if args.json:
        print(json.dumps({
            "success": receipt.success,
            "exit_code": receipt.exit_code,
            "steps_executed": receipt.steps_executed,
            "max_steps": receipt.max_steps,
            "actions": receipt.actions,
            "timestamp_utc": receipt.timestamp_utc,
            "reason": receipt.reason,
        }, indent=2))
    else:
        badge = "🟢 HEALED" if receipt.success else "❌ HEAL_BLOCKED"
        print(f"[HEADLESS-HEALER] {badge} · Exit Code: {receipt.exit_code}")
        print(f"  • Steps: {receipt.steps_executed}/{receipt.max_steps} | Actions: {', '.join(receipt.actions)}")
        print(f"  • Reason: {receipt.reason}")

    if receipt.exit_code == 0:
        _reset_circuit_breaker(root)
    else:
        manual_cmd = f"cd {root} && python3 -m production.headless_healer --repo-root {root}"
        _record_circuit_breaker_failure(
            root,
            tb_str=receipt.reason,
            manual_cmd=manual_cmd,
            thread_ts=thread_ts,
            alert_transport=alert_transport,
        )

    return receipt.exit_code


def main(
    argv: Optional[List[str]] = None,
    alert_transport: Optional[Callable[[Any, float], Tuple[int, str]]] = None,
) -> int:
    t0 = time.monotonic()
    root = REPO_ROOT
    if argv:
        for i, tok in enumerate(argv):
            if tok == "--repo-root" and i + 1 < len(argv):
                root = Path(argv[i + 1]).resolve()
                break
            if tok.startswith("--repo-root="):
                root = Path(tok.split("=", 1)[1]).resolve()
                break
    thread_ts = os.getenv("HEALER_THREAD_TS")
    try:
        return _main_inner(argv, alert_transport=alert_transport)
    except BaseException as exc:
        tb_str = traceback.format_exc()[-1500:]
        cl_id = _resolve_cl_id(root)
        manual_cmd = f"cd {root} && python3 -m production.headless_healer --repo-root {root}"
        _shout_watchdog_critical(
            title=f"CRITICAL: HEALER_CRASH ({type(exc).__name__})",
            reason=(
                f"Error: `{type(exc).__name__}: {exc}` | CL: `{cl_id}` | Worktree: `{root}`\n"
                f"Manual recovery: `{manual_cmd}`\n"
                f"```{tb_str}```"
            ),
            repo_root=root,
            thread_ts=thread_ts,
            alert_transport=alert_transport,
            cl_id=cl_id,
        )
        _record_circuit_breaker_failure(
            root,
            tb_str=tb_str,
            manual_cmd=manual_cmd,
            thread_ts=thread_ts,
            alert_transport=alert_transport,
        )
        return 1
    finally:
        try:
            from tools.cost_receipt import latest_session_cost_receipt

            print(
                latest_session_cost_receipt(
                    REPO_ROOT / ".citc" / "session_usage.jsonl",
                    latency_ms=(time.monotonic() - t0) * 1000.0,
                )
            )
        except Exception as cost_exc:
            print(f"[COST_RECEIPT_WARN] {cost_exc}", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
