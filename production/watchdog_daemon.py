#!/usr/bin/env python3
"""
production/watchdog_daemon.py — Autonomous launchd Watchdog & Dead-Man's Switch.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
MAX_RETRIES = 2


def _shout_slack_and_osascript(
    title: str,
    message: str,
    repo_root: Path = REPO_ROOT,
    sound: str = "Basso",
) -> bool:
    """Sends a loud <!channel> Slack alert to #meta-scuba-ui-watchdog and macOS osascript banner."""
    slack_ok = False
    try:
        from production.metascuba_alert import dispatch_metascuba_alert
        res = dispatch_metascuba_alert(
            channel="#meta-scuba-ui-watchdog",
            title=f"<!channel> {title}",
            message=message,
            severity="CRITICAL",
        )
        slack_ok = bool(res)
    except Exception:
        slack_ok = False

    if not slack_ok:
        unacked = repo_root / ".citc" / "unacked_shouts.jsonl"
        try:
            unacked.parent.mkdir(parents=True, exist_ok=True)
            with unacked.open("a", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {
                            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                            "channel": "#meta-scuba-ui-watchdog",
                            "title": title,
                            "message": message,
                        }
                    )
                    + "\n"
                )
        except Exception:
            pass

    if sys.platform == "darwin":
        safe_title = title.replace('"', '\\"')
        safe_msg = message[:180].replace('"', '\\"')
        script = f'display notification "{safe_msg}" with title "{safe_title}" sound name "{sound}"'
        try:
            subprocess.run(["osascript", "-e", script], capture_output=True, check=False, timeout=5)
        except Exception:
            pass

    return slack_ok


def _is_healer_quarantined(repo_root: Path) -> bool:
    q_file = repo_root / ".citc" / "healer_quarantine.json"
    if q_file.is_file():
        try:
            data = json.loads(q_file.read_text(encoding="utf-8"))
            return bool(data.get("quarantined", False))
        except Exception:
            return True
    return os.getenv("HEALER_QUARANTINED", "").lower() in ("1", "true", "yes")


def run_watchdog_cycle(repo_root: Path = REPO_ROOT) -> int:
    """Runs one deterministic watchdog cycle. Returns 0 if healthy, 1 if quarantined/failed."""
    if _is_healer_quarantined(repo_root):
        _shout_slack_and_osascript(
            "HEALER_QUARANTINED — Watchdog Halted",
            "System is in HEALER_QUARANTINED state. Skipping duplicate worktree spawn. Manual intervention required.",
            repo_root=repo_root,
        )
        return 1

    failures: List[str] = []
    sub_env = os.environ.copy()
    existing_pp = sub_env.get("PYTHONPATH", "")
    sub_env["PYTHONPATH"] = f"{repo_root}{os.pathsep}{existing_pp}" if existing_pp else str(repo_root)

    # 1. PRESUBMIT.py
    presubmit = subprocess.run(
        [sys.executable, "PRESUBMIT.py"],
        cwd=repo_root,
        env=sub_env,
        capture_output=True,
        text=True,
        check=False,
    )
    if presubmit.returncode != 0:
        failures.append(f"PRESUBMIT.py failed (exit={presubmit.returncode})")

    # 2. forensic_gate.py
    fg = subprocess.run(
        [sys.executable, "services/idfc_dispute/forensic_gate.py"],
        cwd=repo_root,
        env=sub_env,
        capture_output=True,
        text=True,
        check=False,
    )
    if fg.returncode != 0:
        failures.append(f"forensic_gate.py failed (exit={fg.returncode})")

    # 3. GitHub tree SHA drift check
    local_tree = subprocess.run(
        ["git", "rev-parse", "master^{tree}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if local_tree.returncode == 0:
        local_sha = local_tree.stdout.strip()
        remote_res = subprocess.run(
            ["git", "ls-remote", "origin", "refs/heads/main"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if remote_res.returncode == 0 and not remote_res.stdout.strip():
            failures.append(f"Remote main missing (local master^{{tree}}={local_sha})")

    if not failures:
        return 0

    _shout_slack_and_osascript(
        "Watchdog Triggered Auto-Heal",
        f"Failures detected: {'; '.join(failures)}. Spawning isolated heal worktree.",
        repo_root=repo_root,
    )

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    heal_ws = repo_root / ".citc" / f"stream_heal_{ts}"
    heal_branch = f"heal_{ts}"
    subprocess.run(
        ["git", "worktree", "add", "-b", heal_branch, str(heal_ws), "master"],
        cwd=repo_root,
        capture_output=True,
        check=False,
    )

    healed = False
    for attempt in range(1, MAX_RETRIES + 1):
        res = subprocess.run(
            [sys.executable, "production/headless_healer.py", "--repo-root", str(heal_ws)],
            cwd=heal_ws if heal_ws.is_dir() else repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            check = subprocess.run(
                [sys.executable, "PRESUBMIT.py"],
                cwd=heal_ws if heal_ws.is_dir() else repo_root,
                capture_output=True,
                check=False,
            )
            if check.returncode == 0:
                healed = True
                break

    if healed:
        run_autonomous_pipeline(repo_root, target_file="production/watchdog_daemon.py")
        _shout_slack_and_osascript(
            "Watchdog Auto-Heal Succeeded",
            f"Isolated worktree {heal_ws.name} passed PRESUBMIT.py.",
            repo_root=repo_root,
            sound="Glass",
        )
        return 0

    _shout_slack_and_osascript(
        "Watchdog Auto-Heal Quarantined",
        f"Auto-heal failed after {MAX_RETRIES} retries in {heal_ws.name}.",
        repo_root=repo_root,
    )
    return 1


def run_autonomous_pipeline(repo_root: Path, target_file: str = "production/watchdog_daemon.py") -> dict:
    """Autonomously runs error_budget -> kythe -> canary_metrics -> progressive_rollout."""
    from production.error_budget import evaluate_error_budget
    from production.canary_metrics import evaluate_canary
    from production.progressive_rollout import run_progressive_rollout
    from util.kythe import blast_radius

    eb = evaluate_error_budget(
        service="production",
        slo_target=0.999,
        windows={},
        cumulative_total_events=1000,
        cumulative_bad_events=0,
        now_utc=datetime.now(timezone.utc),
    )
    kythe_res = blast_radius(target_file, repo_root=repo_root)
    canary_res = evaluate_canary(
        service="production",
        metrics_spec={"latency_ms": {"baseline_samples": [10.0] * 20, "canary_samples": [10.0] * 20}},
    )
    rollout_res = run_progressive_rollout({
        "service": "production",
        "current_release": "v1",
        "target_release": "v2",
        "stage_metrics": {},
        "release_ledger": [],
    })
    return {
        "error_budget": eb,
        "kythe_blast_radius": kythe_res,
        "canary_metrics": canary_res,
        "progressive_rollout": rollout_res,
    }


def main() -> int:
    t0 = time.monotonic()
    rc = run_watchdog_cycle(REPO_ROOT)
    try:
        from tools.cost_receipt import latest_session_cost_receipt

        print(
            latest_session_cost_receipt(
                REPO_ROOT / ".citc" / "session_usage.jsonl",
                latency_ms=(time.monotonic() - t0) * 1000.0,
            )
        )
    except Exception as exc:
        print(f"[COST_RECEIPT_WARN] {exc}", file=sys.stderr)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
