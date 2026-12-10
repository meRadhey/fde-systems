#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""production/post_boot_watchdog.py · Post-Boot 0/1 Watchdog for Mac Mini.

Checks after boot / LaunchAgent load:
1. DisplayLinkUserAgent (`pgrep -x DisplayLinkUserAgent`); if down, attempts
   `open -a "DisplayLink Manager"` and re-checks (bounded by MAX_RETRIES=2).
2. Tailscale daemon (`tailscale status --peers=false`, exit 0); if down, attempts
   `open -a Tailscale` and `tailscale up` and re-checks (bounded by MAX_RETRIES=2).
3. Termius / SSH listener (`127.0.0.1:22` TCP reachability).

If all pass -> Exit 0.
If any fail after revive attempt -> shouts to `#meta-scuba-ui-watchdog` via
`production.metascuba_alert.dispatch_metascuba_alert`, triggers
`production/headless_healer.py` in an isolated worktree, and exits 1.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import socket
import subprocess
import sys
import time
from typing import Any, Callable, List, Optional, Tuple

from pydantic import BaseModel, Field

from production.metascuba_alert import dispatch_metascuba_alert
from util.dapper import SpanRecorder, TraceContext

REPO_ROOT = Path(__file__).resolve().parent.parent
MAX_RETRIES = 2
WATCHDOG_CHANNEL = "#meta-scuba-ui-watchdog"
DEFAULT_SSH_HOST = "127.0.0.1"
DEFAULT_SSH_PORT = 22
DEFAULT_SSH_TIMEOUT_SECONDS = 2.0
DEFAULT_REVIVE_WAIT_SECONDS = 1.0


class CheckResult(BaseModel):
    """Pydantic V2 schema for an individual post-boot probe result."""

    name: str = Field(..., description="Canonical probe identifier")
    ok: bool = Field(..., description="True when probe passed")
    revived: bool = Field(default=False, description="True if auto-revive succeeded")
    detail: str = Field(default="", description="Diagnostic detail or error reason")


class PostBootWatchdogReceipt(BaseModel):
    """Pydantic V2 schema for the overall post-boot watchdog execution."""

    exit_code: int = Field(..., description="0 on full pass, 1 on failure")
    checks: List[CheckResult] = Field(default_factory=list)
    failures: List[str] = Field(default_factory=list)
    alert_dispatched: bool = Field(default=False)
    healer_triggered: bool = Field(default=False)
    trace_id: str = Field(..., description="Dapper trace identifier")
    timestamp_utc: str = Field(..., description="ISO-8601 UTC completion timestamp")


def _run_subprocess(cmd: List[str], cwd: Optional[Path] = None, timeout: float = 10.0) -> Any:
    return subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def _resolve_cl_id(repo_root: Path) -> str:
    session_file = repo_root / ".citc" / "active_session.json"
    if session_file.is_file():
        try:
            data = json.loads(session_file.read_text(encoding="utf-8"))
            cl_id = str(data.get("cl_id") or "").strip()
            if cl_id:
                return cl_id
        except (OSError, json.JSONDecodeError) as exc:
            sys.stderr.write(f"[POST_BOOT_WATCHDOG_WARN] Failed reading {session_file}: {exc}\n")
    return "POST_BOOT_WATCHDOG"


def check_displaylink(
    cmd_runner: Optional[Callable[..., Any]] = None,
    revive_wait_seconds: float = DEFAULT_REVIVE_WAIT_SECONDS,
) -> CheckResult:
    """Checks DisplayLinkUserAgent and attempts DisplayLink Manager revive if down."""
    runner = cmd_runner or _run_subprocess
    try:
        probe = runner(["pgrep", "-x", "DisplayLinkUserAgent"])
    except OSError as exc:
        return CheckResult(name="displaylink", ok=False, detail=f"pgrep failed: {exc}")

    if probe.returncode == 0:
        return CheckResult(name="displaylink", ok=True, revived=False, detail="DisplayLinkUserAgent running")

    for _ in range(MAX_RETRIES):
        try:
            runner(["open", "-a", "DisplayLink Manager"])
        except OSError as exc:
            return CheckResult(name="displaylink", ok=False, detail=f"open DisplayLink Manager failed: {exc}")

        if revive_wait_seconds > 0:
            time.sleep(revive_wait_seconds)

        try:
            recheck = runner(["pgrep", "-x", "DisplayLinkUserAgent"])
        except OSError as exc:
            return CheckResult(name="displaylink", ok=False, detail=f"pgrep recheck failed: {exc}")

        if recheck.returncode == 0:
            return CheckResult(
                name="displaylink",
                ok=True,
                revived=True,
                detail="DisplayLinkUserAgent auto-revived via DisplayLink Manager",
            )

    return CheckResult(
        name="displaylink",
        ok=False,
        revived=False,
        detail="DisplayLinkUserAgent not running after revive attempt",
    )


def check_tailscale(
    cmd_runner: Optional[Callable[..., Any]] = None,
    revive_wait_seconds: float = DEFAULT_REVIVE_WAIT_SECONDS,
) -> CheckResult:
    """Checks Tailscale daemon readiness and attempts auto-revive if down."""
    runner = cmd_runner or _run_subprocess
    try:
        res = runner(["tailscale", "status", "--peers=false"])
    except OSError as exc:
        return CheckResult(name="tailscale", ok=False, detail=f"tailscale invocation failed: {exc}")

    if res.returncode == 0:
        return CheckResult(name="tailscale", ok=True, revived=False, detail="tailscale status exit 0")

    err_msg = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
    for _ in range(MAX_RETRIES):
        try:
            runner(["open", "-a", "Tailscale"])
            runner(["tailscale", "up"])
        except OSError as exc:
            return CheckResult(name="tailscale", ok=False, detail=f"tailscale revive failed: {exc}")

        if revive_wait_seconds > 0:
            time.sleep(revive_wait_seconds)

        try:
            recheck = runner(["tailscale", "status", "--peers=false"])
        except OSError as exc:
            return CheckResult(name="tailscale", ok=False, detail=f"tailscale recheck failed: {exc}")

        if recheck.returncode == 0:
            return CheckResult(
                name="tailscale",
                ok=True,
                revived=True,
                detail="Tailscale auto-revived via open -a Tailscale && tailscale up",
            )
        err_msg = (recheck.stderr or recheck.stdout or f"exit {recheck.returncode}").strip()

    return CheckResult(
        name="tailscale",
        ok=False,
        revived=False,
        detail=f"tailscale status failed after revive attempt: {err_msg}",
    )


def check_termius_ssh(
    host: str = DEFAULT_SSH_HOST,
    port: int = DEFAULT_SSH_PORT,
    timeout_seconds: float = DEFAULT_SSH_TIMEOUT_SECONDS,
    socket_factory: Optional[Callable[..., Any]] = None,
) -> CheckResult:
    """Checks Termius / local SSH listener reachability on 127.0.0.1:22."""
    connector = socket_factory or socket.create_connection
    try:
        with connector((host, port), timeout=timeout_seconds):
            return CheckResult(name="termius_ssh", ok=True, detail=f"TCP {host}:{port} reachable")
    except OSError as exc:
        return CheckResult(name="termius_ssh", ok=False, detail=f"TCP {host}:{port} unreachable: {exc}")


def _ensure_isolated_worktree(
    repo_root: Path,
    cmd_runner: Callable[..., Any],
) -> Path:
    """Returns an isolated CitC/git worktree path, creating one if repo_root is trunk."""
    git_entry = repo_root / ".git"
    if git_entry.is_file():
        branch_res = cmd_runner(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_root)
        branch = (getattr(branch_res, "stdout", "") or "").strip()
        if getattr(branch_res, "returncode", 1) == 0 and branch not in ("", "master", "main"):
            return repo_root

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    heal_ws = repo_root / ".citc" / f"stream_heal_postboot_{ts}"
    heal_branch = f"heal_postboot_{ts}"
    cmd_runner(
        ["git", "worktree", "add", "-b", heal_branch, str(heal_ws), "master"],
        cwd=repo_root,
    )
    return heal_ws


def shout_watchdog_alert(
    failures: List[str],
    trace_id: str,
    repo_root: Path,
    alert_sender: Optional[Callable[..., Any]] = None,
) -> bool:
    """Dispatches a critical Slack alert to #meta-scuba-ui-watchdog."""
    reason = f"Post-boot watchdog failure(s) [trace={trace_id}]: {'; '.join(failures)}"
    if alert_sender is not None:
        res = alert_sender(
            channel=WATCHDOG_CHANNEL,
            reason=reason,
            trace_id=trace_id,
        )
        return bool(res)

    cl_id = _resolve_cl_id(repo_root)
    try:
        rc, receipt = dispatch_metascuba_alert(
            cl_id=cl_id,
            service="production",
            exit_code=1,
            reason=reason,
            now_utc=datetime.now(timezone.utc),
            channel=WATCHDOG_CHANNEL,
            repo_root=repo_root,
            trace_id=trace_id,
            preserve_exit_code=True,
        )
        return rc in (0, 1) and getattr(receipt, "status", "") in ("SENT", "SUPPRESSED")
    except Exception as exc:
        sys.stderr.write(f"[POST_BOOT_WATCHDOG_ALERT_ERROR] {exc}\n")
        return False


def trigger_isolated_headless_healer(
    repo_root: Path,
    cmd_runner: Optional[Callable[..., Any]] = None,
    healer_runner: Optional[Callable[..., Any]] = None,
) -> bool:
    """Triggers production/headless_healer.py inside an isolated worktree."""
    if healer_runner is not None:
        return bool(healer_runner(repo_root=repo_root))

    runner = cmd_runner or _run_subprocess
    try:
        heal_ws = _ensure_isolated_worktree(repo_root, runner)
        healer_script = repo_root / "production" / "headless_healer.py"
        if cmd_runner is None:
            res = subprocess.run(
                [sys.executable, str(healer_script), "--repo-root", str(heal_ws)],
                cwd=heal_ws if heal_ws.is_dir() else repo_root,
                capture_output=True,
                text=True,
                check=False,
                timeout=120.0,
            )
        else:
            res = runner(
                [sys.executable, str(healer_script), "--repo-root", str(heal_ws)],
                cwd=heal_ws if heal_ws.is_dir() else repo_root,
            )
        return getattr(res, "returncode", 1) == 0
    except Exception as exc:
        sys.stderr.write(f"[POST_BOOT_WATCHDOG_HEALER_ERROR] {exc}\n")
        return False


def run_post_boot_watchdog(
    repo_root: Optional[Path] = None,
    cmd_runner: Optional[Callable[..., Any]] = None,
    socket_factory: Optional[Callable[..., Any]] = None,
    alert_sender: Optional[Callable[..., Any]] = None,
    healer_runner: Optional[Callable[..., Any]] = None,
    revive_wait_seconds: float = DEFAULT_REVIVE_WAIT_SECONDS,
) -> Tuple[int, PostBootWatchdogReceipt]:
    """Executes all 3 post-boot checks and escalates on failure."""
    root = (repo_root or REPO_ROOT).resolve()
    t0 = time.monotonic()
    recorder = SpanRecorder()
    root_ctx = TraceContext.root(service="production", operation="post_boot_watchdog")

    checks = [
        check_displaylink(cmd_runner=cmd_runner, revive_wait_seconds=revive_wait_seconds),
        check_tailscale(cmd_runner=cmd_runner, revive_wait_seconds=revive_wait_seconds),
        check_termius_ssh(socket_factory=socket_factory),
    ]
    for chk in checks:
        recorder.record_span(
            ctx=root_ctx.child_context(service="production", operation=f"probe_{chk.name}"),
            latency_ms=0.0,
            status="OK" if chk.ok else "ERROR",
            error=None if chk.ok else chk.detail,
            tags={"revived": chk.revived},
        )

    failures = [f"{chk.name}: {chk.detail}" for chk in checks if not chk.ok]
    alert_dispatched = False
    healer_triggered = False
    exit_code = 0 if not failures else 1

    if failures:
        alert_dispatched = shout_watchdog_alert(
            failures=failures,
            trace_id=root_ctx.trace_id,
            repo_root=root,
            alert_sender=alert_sender,
        )
        healer_triggered = trigger_isolated_headless_healer(
            repo_root=root,
            cmd_runner=cmd_runner,
            healer_runner=healer_runner,
        )

    recorder.record_span(
        ctx=root_ctx,
        latency_ms=(time.monotonic() - t0) * 1000.0,
        status="OK" if exit_code == 0 else "ERROR",
        error="; ".join(failures) if failures else None,
        tags={
            "alert_dispatched": alert_dispatched,
            "healer_triggered": healer_triggered,
        },
    )

    receipt = PostBootWatchdogReceipt(
        exit_code=exit_code,
        checks=checks,
        failures=failures,
        alert_dispatched=alert_dispatched,
        healer_triggered=healer_triggered,
        trace_id=root_ctx.trace_id,
        timestamp_utc=datetime.now(timezone.utc).isoformat(),
    )
    return exit_code, receipt


def main(
    argv: Optional[List[str]] = None,
    cmd_runner: Optional[Callable[..., Any]] = None,
    socket_factory: Optional[Callable[..., Any]] = None,
) -> int:
    parser = argparse.ArgumentParser(description="Post-Boot 0/1 Watchdog for Mac Mini.")
    parser.add_argument("--repo-root", type=str, default=None, help="Repository root path")
    parser.add_argument(
        "--revive-wait",
        type=float,
        default=DEFAULT_REVIVE_WAIT_SECONDS,
        help="Seconds to wait after revive command before re-checking",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON receipt to stdout")
    args = parser.parse_args(argv)

    root = Path(args.repo_root).resolve() if args.repo_root else REPO_ROOT
    exit_code, receipt = run_post_boot_watchdog(
        repo_root=root,
        cmd_runner=cmd_runner,
        socket_factory=socket_factory,
        revive_wait_seconds=args.revive_wait,
    )
    if args.json:
        print(receipt.model_dump_json(indent=2))
    else:
        badge = "PASS" if exit_code == 0 else "FAIL"
        print(f"[POST_BOOT_WATCHDOG] {badge} (exit={exit_code}) trace={receipt.trace_id}")
        for chk in receipt.checks:
            status = "OK" if chk.ok else "FAIL"
            print(f"  - {chk.name}: {status} ({chk.detail})")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
