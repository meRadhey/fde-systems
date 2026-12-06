"""tools.agy_remote_run: Headless Remote AGY Runner & Tmux Orchestrator.

Enforces SRE Law #1 with deterministic POSIX exit codes:
- Exit 0: Success (headless agy execution or dry-run succeeded & receipt persisted)
- Exit 1: Policy / Prompt validation breach (empty prompt, invalid argument)
- Exit 2: Environmental / Dependency / Execution fail-closed (missing agy binary, corrupt receipt write, I/O error)
"""

from __future__ import annotations

import argparse
import base64
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Optional

DEFAULT_AGY_BIN = Path("$HOME/.local/bin/agy")
DEFAULT_RECEIPT_PATH = Path(".citc/last_remote_run.json")


@dataclass(frozen=True)
class AGYRunReceipt:
    prompt: str
    mode: str
    dry_run: bool
    exit_code: int
    duration_ms: float
    stdout: str
    stderr: str
    timestamp_utc: str
    agy_bin: str
    slack_alert_dispatched: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def get_default_now_utc() -> datetime:
    return datetime.now(timezone.utc)


def resolve_prompt(prompt: Optional[str], prompt_b64: Optional[str]) -> str:
    """Extracts and validates prompt content.

    Raises:
        ValueError: If both or neither provided, or if resolved prompt is empty.
    """
    if prompt is not None and prompt_b64 is not None:
        raise ValueError("Cannot specify both --prompt and --prompt-b64.")
    if prompt is None and prompt_b64 is None:
        raise ValueError("Prompt is empty or missing. Provide --prompt or --prompt-b64.")

    if prompt is not None:
        resolved = prompt.strip()
    else:
        try:
            assert prompt_b64 is not None
            decoded_bytes = base64.b64decode(prompt_b64.strip(), validate=True)
            resolved = decoded_bytes.decode("utf-8").strip()
        except Exception as e:
            raise ValueError(f"Invalid base64 encoding for prompt: {e}") from e

    if not resolved:
        raise ValueError("Resolved prompt is empty or whitespace-only.")
    return resolved


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(f".tmp.{os.getpid()}.{time.monotonic_ns()}")
    payload = json.dumps(data, indent=2, sort_keys=True)
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)


def execute_remote_run(
    prompt: Optional[str] = None,
    prompt_b64: Optional[str] = None,
    mode: str = "auto",
    dry_run: bool = False,
    now_utc: Optional[datetime] = None,
    agy_bin: Optional[Path] = None,
    receipt_path: Optional[Path] = None,
    repo_root: Optional[Path] = None,
    dispatch_slack: bool = True,
) -> tuple[int, AGYRunReceipt]:
    """Executes headless AGY run with deterministic POSIX exit codes."""
    if now_utc is None:
        now_utc = get_default_now_utc()
    if agy_bin is None:
        agy_bin = DEFAULT_AGY_BIN
    if repo_root is None:
        repo_root = Path.cwd()
    if receipt_path is None:
        receipt_path = repo_root / DEFAULT_RECEIPT_PATH

    # 1. Validate prompt (Exit 1 on failure)
    try:
        final_prompt = resolve_prompt(prompt=prompt, prompt_b64=prompt_b64)
    except ValueError as e:
        sys.stderr.write(f"ERROR: [Policy Breach] {e}\n")
        receipt = AGYRunReceipt(
            prompt="",
            mode=mode,
            dry_run=dry_run,
            exit_code=1,
            duration_ms=0.0,
            stdout="",
            stderr=str(e),
            timestamp_utc=now_utc.isoformat(),
            agy_bin=str(agy_bin),
            slack_alert_dispatched=False,
        )
        return 1, receipt

    if mode not in ("auto", "accept-edits"):
        sys.stderr.write(f"ERROR: [Policy Breach] Invalid mode: {mode}\n")
        receipt = AGYRunReceipt(
            prompt=final_prompt,
            mode=mode,
            dry_run=dry_run,
            exit_code=1,
            duration_ms=0.0,
            stdout="",
            stderr=f"Invalid mode: {mode}",
            timestamp_utc=now_utc.isoformat(),
            agy_bin=str(agy_bin),
            slack_alert_dispatched=False,
        )
        return 1, receipt

    # 2. Check binary existence (Exit 2 if missing)
    if not dry_run and not agy_bin.is_file():
        err_msg = f"Missing AGY binary at {agy_bin}"
        sys.stderr.write(f"FATAL: [Fail-Closed] {err_msg}\n")
        receipt = AGYRunReceipt(
            prompt=final_prompt,
            mode=mode,
            dry_run=dry_run,
            exit_code=2,
            duration_ms=0.0,
            stdout="",
            stderr=err_msg,
            timestamp_utc=now_utc.isoformat(),
            agy_bin=str(agy_bin),
            slack_alert_dispatched=False,
        )
        try:
            atomic_write_json(receipt_path, receipt.to_dict())
        except Exception:
            pass
        return 2, receipt

    # 3. Execution
    start_ns = time.monotonic_ns()
    if dry_run:
        ret_code = 0
        stdout = f"[DRY-RUN] Headless AGY execution simulated for prompt: {final_prompt[:80]}..."
        stderr = ""
    else:
        cmd = [
            str(agy_bin),
            "-p",
            final_prompt,
            "--mode",
            mode,
            "--output-format",
            "json",
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                cwd=str(repo_root),
                check=False,
            )
            ret_code = proc.returncode
            stdout = proc.stdout
            stderr = proc.stderr
        except Exception as e:
            ret_code = 2
            stdout = ""
            stderr = f"Subprocess launch failure: {e}"

    duration_ms = (time.monotonic_ns() - start_ns) / 1_000_000.0

    # 4. Slack notification via MetaScuba (non-blocking)
    slack_dispatched = False
    if dispatch_slack and not dry_run:
        try:
            from production.metascuba_alert import dispatch_metascuba_alert

            summary_reason = (
                f"Headless AGY Run Complete (Exit {ret_code}) in {duration_ms:.1f}ms. "
                f"Prompt: {final_prompt[:60]}..."
            )
            dispatch_metascuba_alert(
                cl_id="CL_HEADLESS_RUN",
                service="tools/agy_remote_run",
                exit_code=ret_code,
                reason=summary_reason,
                now_utc=now_utc,
                repo_root=repo_root,
                preserve_exit_code=False,
            )
            slack_dispatched = True
        except Exception as e:
            sys.stderr.write(f"WARNING: MetaScuba Slack notification failed: {e}\n")

    # 5. Persist receipt atomically (Exit 2 if write fails)
    receipt = AGYRunReceipt(
        prompt=final_prompt,
        mode=mode,
        dry_run=dry_run,
        exit_code=ret_code,
        duration_ms=duration_ms,
        stdout=stdout,
        stderr=stderr,
        timestamp_utc=now_utc.isoformat(),
        agy_bin=str(agy_bin),
        slack_alert_dispatched=slack_dispatched,
    )

    try:
        atomic_write_json(receipt_path, receipt.to_dict())
    except Exception as e:
        sys.stderr.write(f"FATAL: [Receipt I/O Failure] {e}\n")
        return 2, receipt

    return ret_code, receipt


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy_remote_run",
        description="Headless Remote AGY Runner & Tmux Wrapper (SRE POSIX Invariants)",
    )
    group = parser.add_mutually_exclusive_group(required=False)
    group.add_argument("--prompt", type=str, default=None, help="Plaintext prompt string")
    group.add_argument("--prompt-b64", type=str, default=None, help="Base64-encoded prompt string")

    parser.add_argument(
        "--mode",
        type=str,
        default="auto",
        choices=["auto", "accept-edits"],
        help="AGY execution mode (default: auto)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate execution without invoking agy binary",
    )
    parser.add_argument(
        "--now",
        type=str,
        default=None,
        help="Explicit ISO8601 UTC timestamp injection for hermetic verification",
    )
    parser.add_argument(
        "--agy-bin",
        type=str,
        default=str(DEFAULT_AGY_BIN),
        help=f"Path to agy binary (default: {DEFAULT_AGY_BIN})",
    )
    parser.add_argument(
        "--receipt-path",
        type=str,
        default=None,
        help="Target JSON path for run receipt (default: .citc/last_remote_run.json)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit full run receipt as JSON to stdout",
    )
    parser.add_argument(
        "--no-slack",
        action="store_true",
        help="Disable MetaScuba Slack completion dispatch",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    now_utc: Optional[datetime] = None
    if args.now:
        try:
            now_utc = datetime.fromisoformat(args.now)
            if now_utc.tzinfo is None:
                now_utc = now_utc.replace(tzinfo=timezone.utc)
        except Exception as e:
            sys.stderr.write(f"ERROR: [Policy Breach] Invalid ISO8601 timestamp: {e}\n")
            return 1

    code, receipt = execute_remote_run(
        prompt=args.prompt,
        prompt_b64=args.prompt_b64,
        mode=args.mode,
        dry_run=args.dry_run,
        now_utc=now_utc,
        agy_bin=Path(args.agy_bin),
        receipt_path=Path(args.receipt_path) if args.receipt_path else None,
        dispatch_slack=not args.no_slack,
    )

    if args.json:
        sys.stdout.write(json.dumps(receipt.to_dict(), indent=2) + "\n")
    else:
        if receipt.stdout:
            sys.stdout.write(receipt.stdout + ("\n" if not receipt.stdout.endswith("\n") else ""))
        if receipt.stderr:
            sys.stderr.write(receipt.stderr + ("\n" if not receipt.stderr.endswith("\n") else ""))

    return code


if __name__ == "__main__":
    sys.exit(main())
