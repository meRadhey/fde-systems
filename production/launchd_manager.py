#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Production launchd agent management and SRE synchronization CLI.

Automates deterministic validation, atomic installation, bootstrap loading,
and status monitoring for FDE system daemons:
- com.fde.life_ops.pulse.plist (Pipe 1: Calendar 08:30 IST & WatchPaths chat.db)
- com.fde.remote_trigger.plist (Pipe 3: Port 9230 Tailscale trigger & Slack HMAC router)
- com.fde.piper.watchdog.plist (SRE watchdog daemon)
- com.fde.portfolio.pulse.plist (IndMoney portfolio valuation pulse)
- com.fde.life_ops.standby.plist (Passive standby failover probe)

Enforces:
- Atomic deployment via tmp + fsync + os.replace.
- Strict XML validation via plistlib.loads.
- Python 3.11+ standard library only.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

REGISTERED_PLISTS: list[str] = [
    "com.fde.life_ops.pulse.plist",
    "com.fde.remote_trigger.plist",
    "com.fde.piper.watchdog.plist",
    "com.fde.portfolio.pulse.plist",
    "com.fde.life_ops.standby.plist",
    "com.fde.slack.socket.listener.plist",
]

DEFAULT_LAUNCH_AGENTS_DIR = Path.home() / "Library/LaunchAgents"


def load_port_registry(registry_path: str) -> dict:
    """Loads and validates the SRE port registry JSON."""
    if not os.path.exists(registry_path):
        raise FileNotFoundError(f"Port registry not found: {registry_path}")
    with open(registry_path, "r", encoding="utf-8") as f:
        return json.load(f)


def validate_plist(plist_path: Path) -> dict[str, Any]:
    """Validates XML structure and mandatory keys of a launchd plist."""
    if not plist_path.is_file():
        raise FileNotFoundError(f"Plist file not found: {plist_path}")
    raw_bytes = plist_path.read_bytes()
    try:
        data = plistlib.loads(raw_bytes)
    except Exception as exc:
        raise ValueError(f"Corrupt or invalid plist XML at {plist_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Plist root must be a dict: {plist_path}")
    if "Label" not in data or not str(data["Label"]).strip():
        raise ValueError(f"Missing mandatory 'Label' in {plist_path}")
    if "ProgramArguments" not in data and "Program" not in data:
        raise ValueError(f"Missing 'ProgramArguments' or 'Program' in {plist_path}")
    return data


def atomic_install_plist(
    src_plist: Path,
    dest_dir: Optional[Path] = None,
) -> Path:
    """Atomically validates and installs a plist into ~/Library/LaunchAgents/."""
    validate_plist(src_plist)
    target_dir = dest_dir or DEFAULT_LAUNCH_AGENTS_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    target_file = target_dir / src_plist.name

    tmp_file = target_dir / f"{src_plist.name}.tmp.{os.getpid()}"
    raw_bytes = src_plist.read_bytes()
    with open(tmp_file, "wb") as f:
        f.write(raw_bytes)
        f.flush()
        os.fsync(f.fileno())

    os.replace(tmp_file, target_file)
    try:
        os.chmod(target_file, 0o644)
    except OSError:
        pass
    return target_file


def load_launchd_job(plist_path: Path) -> tuple[int, str]:
    """Loads or reloads a launchd job via launchctl bootstrap or load."""
    data = validate_plist(plist_path)
    label = data["Label"]
    uid = str(os.getuid())
    domain = f"gui/{uid}"

    # First attempt bootout if already active to ensure fresh configuration
    subprocess.run(
        ["launchctl", "bootout", f"{domain}/{label}"],
        capture_output=True,
        text=True,
        check=False,
    )

    # Attempt launchctl bootstrap gui/<uid>
    bootstrap_res = subprocess.run(
        ["launchctl", "bootstrap", domain, str(plist_path.resolve())],
        capture_output=True,
        text=True,
        check=False,
    )
    if bootstrap_res.returncode == 0:
        return (0, f"Bootstrapped {label} into {domain}")

    # Fallback to launchctl load -w
    load_res = subprocess.run(
        ["launchctl", "load", "-w", str(plist_path.resolve())],
        capture_output=True,
        text=True,
        check=False,
    )
    if load_res.returncode == 0:
        return (0, f"Loaded {label} via launchctl load -w")

    err = (bootstrap_res.stderr or load_res.stderr).strip()
    # Check if already running or bootstrapped
    if "already bootstrapped" in err.lower() or "already loaded" in err.lower() or bootstrap_res.returncode in (133, 17):
        return (0, f"{label} already active ({err})")

    return (1, f"Failed to load {label}: {err}")


def sync_launchd_services(
    repo_root: Optional[Path] = None,
    load: bool = True,
    target_plists: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Installs registered plists to ~/Library/LaunchAgents and optionally loads them."""
    root = repo_root or Path.cwd().resolve()
    prod_dir = root / "production"
    names = target_plists or [
        "com.fde.life_ops.pulse.plist",
        "com.fde.remote_trigger.plist",
    ]
    receipts: dict[str, Any] = {}
    for name in names:
        src = prod_dir / name
        if not src.is_file():
            receipts[name] = {"status": "MISSING_SOURCE", "exit_code": 2, "error": f"File not found: {src}"}
            continue
        try:
            installed = atomic_install_plist(src)
            load_code, load_msg = (0, "installed (load skipped)")
            if load and sys.platform == "darwin":
                load_code, load_msg = load_launchd_job(installed)
            receipts[name] = {
                "status": "LOADED" if load_code == 0 else "LOAD_FAILED",
                "installed_path": str(installed),
                "exit_code": load_code,
                "message": load_msg,
            }
        except Exception as exc:
            receipts[name] = {"status": "ERROR", "exit_code": 2, "error": str(exc)}
    return receipts


def list_launchd_status(filter_pattern: str = "fde|piper|life_ops|tailscale") -> list[dict[str, Any]]:
    """Inspects live launchctl list and extracts matching jobs."""
    try:
        res = subprocess.run(["launchctl", "list"], capture_output=True, text=True, check=True)
    except Exception as exc:
        return [{"error": str(exc)}]

    regex = re.compile(filter_pattern, re.IGNORECASE)
    results: list[dict[str, Any]] = []
    for line in res.stdout.strip().splitlines():
        parts = line.split()
        if len(parts) >= 3:
            label = parts[2]
            if regex.search(label):
                results.append({
                    "pid": parts[0],
                    "status": parts[1],
                    "label": label,
                })
    return results


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="launchd_manager",
        description="FDE launchd Agent Management and Sync CLI",
    )
    parser.add_argument("--sync", action="store_true", help="Sync and load registered plists into ~/Library/LaunchAgents")
    parser.add_argument("--validate", type=str, nargs="?", const="all", default=None, help="Validate plist syntax ('all' or path)")
    parser.add_argument("--status", action="store_true", help="List active FDE and mesh launchd jobs")
    parser.add_argument("--repo-root", type=str, default=None, help="Explicit repository root")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")

    args = parser.parse_args(argv)
    root = Path(args.repo_root).resolve() if args.repo_root else Path.cwd().resolve()

    if args.validate:
        if args.validate == "all":
            prod_dir = root / "production"
            all_valid = True
            val_results = {}
            for name in REGISTERED_PLISTS:
                p = prod_dir / name
                if p.is_file():
                    try:
                        d = validate_plist(p)
                        val_results[name] = {"valid": True, "label": d.get("Label")}
                    except Exception as e:
                        all_valid = False
                        val_results[name] = {"valid": False, "error": str(e)}
            if args.json:
                print(json.dumps(val_results, indent=2))
            else:
                for n, r in val_results.items():
                    status_icon = "🟢" if r.get("valid") else "❌"
                    print(f"  {status_icon} {n}: {r.get('label') or r.get('error')}")
            return 0 if all_valid else 1
        else:
            try:
                d = validate_plist(Path(args.validate))
                if args.json:
                    print(json.dumps({"valid": True, "label": d.get("Label")}))
                else:
                    print(f"🟢 Valid plist: {args.validate} (Label: {d.get('Label')})")
                return 0
            except Exception as e:
                if args.json:
                    print(json.dumps({"valid": False, "error": str(e)}))
                else:
                    print(f"❌ Invalid plist: {args.validate} ({e})", file=sys.stderr)
                return 1

    if args.status:
        jobs = list_launchd_status()
        if args.json:
            print(json.dumps(jobs, indent=2))
        else:
            print("=" * 80)
            print("       🚀 FDE & PIPER LIVE LAUNCHD JOBS")
            print("=" * 80)
            print(f"{'PID':<10} {'STATUS':<10} {'LABEL'}")
            print("-" * 80)
            for j in jobs:
                if "error" in j:
                    print(f"Error: {j['error']}")
                else:
                    print(f"{j['pid']:<10} {j['status']:<10} {j['label']}")
        return 0

    if args.sync:
        res = sync_launchd_services(repo_root=root, load=True)
        all_ok = all(v.get("exit_code") == 0 for v in res.values())
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print("=" * 80)
            print("       🚀 FDE LAUNCHD SYNCHRONIZATION RECEIPT")
            print("=" * 80)
            for name, r in res.items():
                icon = "🟢" if r.get("exit_code") == 0 else "❌"
                print(f"  {icon} {name}: {r.get('status')} · {r.get('message', r.get('error', ''))}")
        return 0 if all_ok else 1

    # Default action: status
    jobs = list_launchd_status()
    print(f"Active FDE launchd jobs: {len(jobs)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
