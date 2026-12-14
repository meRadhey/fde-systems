#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Continuous Production Drift Detection & Blackbox Prober (SRE Pillar 5).

Executes 5 deterministic probes against a monorepo trunk:
1. Trunk Seal Invariant (`TRUNK_UNSEALED_DRIFT`)
2. Clean Git Working Tree (`DIRTY_TRUNK_DRIFT`)
3. Living Architecture & Wire Parity (`LINEAGE_STALE`)
4. Kythe Graph & Bazel Visibility (`VISIBILITY_BOUNDARY_VIOLATION`)
5. Registered Daemon / Port Registry Health (`DAEMON_OFFLINE_DRIFT` when required)

Exit Codes:
  0: Clean (zero drift). Writes compact receipt to `.citc/drift_prober_last.json`.
  1: Drift detected. Auto-heals if bounded to `LINEAGE_STALE` and `auto_heal=True`;
     otherwise dispatches fail-safe MetaScuba Slack alert (when `notify_slack=True`).
  2: Fatal error (missing repo_root, corrupt registry, git failure).
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import plistlib
import socket
import stat
import subprocess
import sys
import time
from typing import Any, Optional


FALLBACK_RECEIPT_PATH = Path("/tmp/fde_drift_prober.json")
DEFAULT_LIGHTWEIGHT_CACHE_TTL_SEC = 3600
_PROTECTED_DIRS = ("services", "base", "net", "util", "production", "third_party")
_CORE_PACKAGES = (
    "base",
    "net",
    "util",
    "production",
    "scripts",
    "tools",
    "bin",
    "g3doc",
    ".agents",
)


@dataclass
class DriftProbeReport:
    """Structured result emitted by the Continuous Production Drift Prober."""

    exit_code: int
    repo_root: str
    timestamp_utc: str
    duration_ms: float
    drift_codes: list[str] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    probes: dict[str, dict[str, Any]] = field(default_factory=dict)
    auto_healed: bool = False
    healed_codes: list[str] = field(default_factory=list)
    slack_notified: bool = False
    slack_error: Optional[str] = None
    receipt_path: Optional[str] = None
    error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _atomic_write_json(target_path: Path, payload: dict[str, Any]) -> None:
    """Atomically writes compact JSON via temp file + fsync + os.replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f"{target_path.name}.tmp.{os.getpid()}")
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, separators=(",", ":"), sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, target_path)


def _persist_clean_receipt(root: Path, payload: dict[str, Any]) -> Optional[str]:
    """Persists clean probe receipt to `.citc/drift_prober_last.json` with `/tmp` fallback."""
    primary = root / ".citc" / "drift_prober_last.json"
    try:
        _atomic_write_json(primary, payload)
        return str(primary)
    except (PermissionError, OSError):
        try:
            _atomic_write_json(FALLBACK_RECEIPT_PATH, payload)
            return str(FALLBACK_RECEIPT_PATH)
        except OSError:
            return None


def _clean_git_env() -> dict[str, str]:
    return {
        k: v
        for k, v in os.environ.items()
        if k not in ("GIT_DIR", "GIT_WORK_TREE")
    }


def _is_trunk_sealed_fast(root: Path) -> bool:
    """Fast stdlib equivalent of `base.fuse_guard.is_trunk_sealed` for lightweight probes."""
    seal_file = root / ".agents" / "TRUNK_SEALED"
    if not seal_file.exists():
        return False
    for d in _PROTECTED_DIRS:
        target_dir = root / d
        if target_dir.exists():
            st = target_dir.stat()
            if not (st.st_mode & stat.S_IWUSR):
                return True
    return seal_file.exists()


def _query_launchctl_services() -> set[str]:
    """Returns active running `com.fde.*` launchd labels on macOS, or empty set if unavailable."""
    if sys.platform != "darwin":
        return set()
    try:
        proc = subprocess.run(
            ["launchctl", "list"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    if proc.returncode != 0:
        return set()

    labels: set[str] = set()
    for line in proc.stdout.splitlines():
        parts = line.split()
        if not parts:
            continue
        label = parts[-1].strip()
        if not label.startswith("com.fde."):
            continue
        # launchctl list columns: <pid_or_-> <last_exit_status> <label>
        if len(parts) >= 3 and parts[0] == "-" and parts[1] != "0":
            continue
        labels.add(label)
    return labels


def _is_pid_alive(raw_pid: Any) -> bool:
    """Returns True only if raw_pid is a positive integer and OS process exists."""
    try:
        pid = int(raw_pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _check_pid_file_alive(root: Path, pid_file_str: str) -> tuple[bool, str]:
    """Verifies a PID file exists, parses to a positive integer, and references a live process."""
    p = Path(pid_file_str)
    if not p.is_absolute():
        p = root / p
    if not p.is_file():
        return False, f"missing pid_file '{p}'"
    try:
        raw = p.read_text(encoding="utf-8").strip()
    except OSError as exc:
        return False, f"unreadable pid_file '{p}': {exc}"
    if not raw or not _is_pid_alive(raw):
        return False, f"dead/invalid PID {raw!r} in '{p}'"
    return True, "ok"


def _is_valid_iso8601(val: Any) -> bool:
    """Returns True only for timezone-aware or valid ISO-8601 timestamp strings (never Unix epochs)."""
    if not isinstance(val, str):
        return False
    s = val.strip()
    if not s or s.isdigit() or ("-" not in s and "T" not in s):
        return False
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.tzinfo is not None
    except ValueError:
        return False


def check_timestamp_skew(repo_root: Path) -> list[str]:
    """Flags mixed Unix minted_at without ISO-8601 timestamp_utc in .citc/active_session.json & ledgers."""
    root = Path(repo_root).resolve()
    citc_dir = root / ".citc"
    if not citc_dir.is_dir():
        return []

    errors: list[str] = []

    def _walk(obj: Any, rel_path: str, ctx: str) -> None:
        if isinstance(obj, dict):
            if "minted_at" in obj and not _is_valid_iso8601(obj.get("timestamp_utc")):
                errors.append(
                    f"TIMESTAMP_SKEW: {rel_path} ({ctx}) has Unix minted_at={obj.get('minted_at')!r} without ISO-8601 timestamp_utc"
                )
            elif "timestamp_utc" in obj and not _is_valid_iso8601(obj.get("timestamp_utc")):
                errors.append(
                    f"TIMESTAMP_SKEW: {rel_path} ({ctx}) has non-ISO-8601 timestamp_utc={obj.get('timestamp_utc')!r}"
                )
            for k, v in obj.items():
                if isinstance(v, (dict, list)):
                    _walk(v, rel_path, f"{ctx}.{k}")
        elif isinstance(obj, list):
            for idx, item in enumerate(obj):
                if isinstance(item, (dict, list)):
                    _walk(item, rel_path, f"{ctx}[{idx}]")

    ledger_files: list[Path] = []
    active_sess = citc_dir / "active_session.json"
    if active_sess.is_file():
        ledger_files.append(active_sess)
    for p in sorted(citc_dir.iterdir()):
        if not p.is_file() or p == active_sess:
            continue
        if p.suffix in (".json", ".jsonl"):
            ledger_files.append(p)

    for lf in ledger_files:
        rel = f".citc/{lf.name}"
        try:
            text = lf.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append(f"TIMESTAMP_SKEW_READ_ERROR: {rel}: {exc}")
            continue
        if lf.suffix == ".jsonl":
            for lineno, line in enumerate(text.splitlines(), start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    rec = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                _walk(rec, rel, f"line {lineno}")
        else:
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                continue
            _walk(data, rel, "root")

    return errors


def check_services_disk_git_parity(repo_root: Path) -> list[str]:
    """Asserts services/ disk directory count and names match git ls-files services/ package count."""
    root = Path(repo_root).resolve()
    services_dir = root / "services"
    has_git = (root / ".git").exists()
    if not has_git and not services_dir.is_dir():
        return []

    disk_pkgs = (
        sorted(
            p.name
            for p in services_dir.iterdir()
            if p.is_dir() and not p.name.startswith(".") and p.name != "__pycache__"
        )
        if services_dir.is_dir()
        else []
    )
    proc = subprocess.run(
        ["git", "ls-files", "services/"],
        cwd=str(root),
        env=_clean_git_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return [
            f"SERVICES_DISK_GIT_PARITY_ERROR: git ls-files services/ failed (exit {proc.returncode}): {proc.stderr.strip()}"
        ]

    git_pkg_set: set[str] = set()
    for raw in proc.stdout.splitlines():
        parts = Path(raw.strip()).parts
        if len(parts) >= 2 and parts[0] == "services" and not parts[1].startswith(".") and parts[1] != "__pycache__":
            git_pkg_set.add(parts[1])
    git_pkgs = sorted(git_pkg_set)

    if len(disk_pkgs) != len(git_pkgs) or disk_pkgs != git_pkgs:
        return [
            f"SERVICES_DISK_GIT_PARITY_DRIFT: services/ disk count ({len(disk_pkgs)}: {disk_pkgs}) != "
            f"git ls-files services/ package count ({len(git_pkgs)}: {git_pkgs})"
        ]
    return []


def check_daemon_liveness(
    repo_root: Path,
    daemons: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Checks daemon liveness from registry/PIDs/ports; missing or dead daemons return exit_code=1, ok=False."""
    root = Path(repo_root).resolve()
    dead_daemons: list[str] = []
    checked_count = 0
    active_labels: Optional[set[str]] = None

    def _get_active_labels() -> set[str]:
        nonlocal active_labels
        if active_labels is None:
            active_labels = _query_launchctl_services()
        return active_labels

    reg_path = root / "production" / "port_registry.json"
    registry: dict[str, Any] = {}
    if reg_path.is_file():
        try:
            loaded = json.loads(reg_path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                return {
                    "ok": False,
                    "exit_code": 1,
                    "checked_count": 0,
                    "dead_daemons": ["DAEMON_LIVENESS_FAIL: corrupt port_registry.json (non-object)"],
                }
            registry = loaded
        except (OSError, json.JSONDecodeError) as exc:
            return {
                "ok": False,
                "exit_code": 1,
                "checked_count": 0,
                "dead_daemons": [f"DAEMON_LIVENESS_FAIL: failed reading port_registry.json: {exc}"],
            }

    targets: list[dict[str, Any]] = []
    daemons_cfg = registry.get("daemons", {})
    if isinstance(daemons_cfg, dict):
        for lbl, cfg in sorted(daemons_cfg.items()):
            if isinstance(cfg, dict) and (
                cfg.get("required") is True or cfg.get("pid") is not None or cfg.get("pid_file")
            ):
                targets.append({"label": lbl, **cfg})

    ports_cfg = registry.get("ports", {})
    if isinstance(ports_cfg, dict):
        for port_str, pinfo in sorted(ports_cfg.items()):
            if isinstance(pinfo, dict) and pinfo.get("required") is True:
                targets.append({"port": port_str, "service": pinfo.get("service", port_str), "label": pinfo.get("label")})

    if daemons:
        targets.extend(daemons)

    for entry in targets:
        checked_count += 1
        name = str(entry.get("label") or entry.get("service") or entry.get("port") or "daemon")
        if entry.get("pid") is not None:
            if not _is_pid_alive(entry.get("pid")):
                dead_daemons.append(f"DAEMON_LIVENESS_FAIL: '{name}' PID {entry.get('pid')!r} is dead/missing")
                continue
        if entry.get("pid_file"):
            ok_pf, pf_err = _check_pid_file_alive(root, str(entry["pid_file"]))
            if not ok_pf:
                dead_daemons.append(f"DAEMON_LIVENESS_FAIL: '{name}' {pf_err}")
                continue
        if entry.get("port") is not None:
            try:
                pnum = int(entry["port"])
                with socket.create_connection(("127.0.0.1", pnum), timeout=0.2):
                    pass
            except (OSError, ValueError, TypeError) as exc:
                dead_daemons.append(f"DAEMON_LIVENESS_FAIL: '{name}' port {entry.get('port')} unreachable: {exc}")
                continue
        if entry.get("label") and entry.get("required") is True and entry.get("pid") is None and not entry.get("pid_file") and entry.get("port") is None:
            if str(entry["label"]) not in _get_active_labels():
                dead_daemons.append(f"DAEMON_LIVENESS_FAIL: required daemon '{entry['label']}' not running")

    ok = len(dead_daemons) == 0
    return {
        "ok": ok,
        "exit_code": 0 if ok else 1,
        "checked_count": checked_count,
        "dead_daemons": dead_daemons,
    }


def validate_and_prune_cl_unlock_leases(
    repo_root: Path,
    now_utc: Optional[datetime] = None,
    prune: bool = False,
) -> dict[str, Any]:
    """Detects expired cl_unlock_leases in .citc/active_session.json and optionally prunes them atomically."""
    root = Path(repo_root).resolve()
    sess_file = root / ".citc" / "active_session.json"
    if not sess_file.is_file():
        return {
            "ok": True,
            "exit_code": 0,
            "expired_leases": [],
            "pruned_leases": [],
            "active_leases": [],
            "violations": [],
        }

    try:
        data = json.loads(sess_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "ok": False,
            "exit_code": 1,
            "expired_leases": [],
            "pruned_leases": [],
            "active_leases": [],
            "violations": [f"EXPIRED_CL_UNLOCK_LEASE: corrupt active_session.json: {exc}"],
        }

    if not isinstance(data, dict) or "cl_unlock_leases" not in data:
        return {
            "ok": True,
            "exit_code": 0,
            "expired_leases": [],
            "pruned_leases": [],
            "active_leases": [],
            "violations": [],
        }

    leases = data.get("cl_unlock_leases")
    if not isinstance(leases, dict):
        return {
            "ok": False,
            "exit_code": 1,
            "expired_leases": [],
            "pruned_leases": [],
            "active_leases": [],
            "violations": ["EXPIRED_CL_UNLOCK_LEASE: cl_unlock_leases must be a JSON object"],
        }

    now_ts = (now_utc or datetime.now(timezone.utc)).timestamp()
    expired: list[str] = []
    active: list[str] = []
    violations: list[str] = []

    for cid, lease in sorted(leases.items()):
        if not isinstance(lease, dict):
            expired.append(cid)
            violations.append(f"EXPIRED_CL_UNLOCK_LEASE: '{cid}' malformed lease entry")
            continue
        try:
            minted = float(lease["minted_at"])
            ttl = float(lease["ttl_sec"])
        except (KeyError, TypeError, ValueError):
            expired.append(cid)
            violations.append(f"EXPIRED_CL_UNLOCK_LEASE: '{cid}' missing numeric minted_at/ttl_sec")
            continue
        if ttl <= 0 or (minted + ttl) < now_ts:
            expired.append(cid)
            violations.append(
                f"EXPIRED_CL_UNLOCK_LEASE: '{cid}' expired (minted_at={minted}, ttl_sec={ttl}, now={int(now_ts)})"
            )
        else:
            active.append(cid)

    pruned: list[str] = []
    if prune and expired:
        for cid in expired:
            leases.pop(cid, None)
            pruned.append(cid)
        data["cl_unlock_leases"] = leases
        _atomic_write_json(sess_file, data)

    ok = len(expired) == 0
    return {
        "ok": ok,
        "exit_code": 0 if ok else 1,
        "expired_leases": expired,
        "pruned_leases": pruned,
        "active_leases": active,
        "violations": violations,
    }


def run_blindspot_and_liveness_checks(
    repo_root: Path,
    *,
    prune_leases: bool = False,
    now_utc: Optional[datetime] = None,
    include_kythe_hash: bool = True,
) -> dict[str, Any]:
    """Runs all 5 deterministic blind-spot & liveness checks against repo_root."""
    from base.cl import check_cl_id_collisions
    from util.kythe import audit_graph_connectivity, validate_kythe_report_hash

    root = Path(repo_root).resolve()
    violations: list[str] = []

    violations.extend(check_timestamp_skew(root))
    violations.extend(check_services_disk_git_parity(root))

    kythe_sha = ""
    if include_kythe_hash:
        kythe_audit = audit_graph_connectivity(root)
        violations.extend(validate_kythe_report_hash(kythe_audit))
        kythe_sha = kythe_audit.get("sha256", "")

    violations.extend(check_cl_id_collisions(root))

    liveness_res = check_daemon_liveness(root)
    if liveness_res.get("exit_code", 1) != 0 or not liveness_res.get("ok"):
        violations.extend(liveness_res.get("dead_daemons") or ["DAEMON_LIVENESS_FAIL: daemon offline"])

    lease_res = validate_and_prune_cl_unlock_leases(root, now_utc=now_utc, prune=prune_leases)
    if lease_res.get("violations"):
        violations.extend(lease_res["violations"])

    ok = len(violations) == 0
    return {
        "ok": ok,
        "exit_code": 0 if ok else 1,
        "violations": violations,
        "kythe_sha256": kythe_sha,
        "liveness": liveness_res,
        "leases": lease_res,
    }


def _get_head_sha(root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(root),
            env=_clean_git_env(),
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return "UNKNOWN"


def _probe_trunk_seal(root: Path, lightweight: bool = False) -> tuple[bool, Optional[str]]:
    if lightweight:
        sealed = _is_trunk_sealed_fast(root)
    else:
        from base.fuse_guard import is_trunk_sealed

        sealed = is_trunk_sealed(root) is True
    if not sealed:
        return False, "TRUNK_UNSEALED_DRIFT: Trunk is not sealed read-only (.agents/TRUNK_SEALED inactive)."
    return True, None


def _probe_git_clean(root: Path) -> tuple[bool, list[str], Optional[str]]:
    """Runs `git status --porcelain` with GIT_DIR/GIT_WORK_TREE stripped.

    Returns:
        (ok, dirty_entries, fatal_error)
    """
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(root),
            env=_clean_git_env(),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, [], f"git status failed: {exc}"

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return False, [], f"git status failed ({err})"

    dirty = [line.rstrip() for line in proc.stdout.splitlines() if line.strip()]
    return len(dirty) == 0, dirty, None


def _probe_lineage_lightweight(root: Path) -> tuple[bool, list[str]]:
    """Fast (<5ms) lineage & service manifest parity check for SessionStart."""
    html_path = root / ".agents" / "fde_monorepo_master_architecture.html"
    if not html_path.is_file():
        return False, [f"LINEAGE_STALE: Missing compiled architecture HTML at {html_path}"]

    services_dir = root / "services"
    svc_names = (
        sorted(
            p.name
            for p in services_dir.iterdir()
            if p.is_dir() and not p.name.startswith(".") and p.name != "__pycache__"
        )
        if services_dir.is_dir()
        else []
    )
    if not svc_names:
        return False, ["LINEAGE_SYNC_FAIL: Zero services discovered under services/"]

    html_text = html_path.read_text(encoding="utf-8", errors="ignore")
    errors: list[str] = []
    expected_badge = f"{len(svc_names)} SERVICES DISCOVERED"
    if expected_badge not in html_text:
        errors.append(f"LINEAGE_STALE: Artifact {html_path} does not match '{expected_badge}'")
    expected_wires_badge = f"{23 + 5 * len(svc_names)} WIRES MAPPED"
    if expected_wires_badge not in html_text:
        errors.append(f"LINEAGE_WIRE_DRIFT: Artifact {html_path} missing '{expected_wires_badge}'")
    for svc in svc_names:
        if f"pod-{svc}" not in html_text:
            errors.append(f"LINEAGE_STALE: Service pod-{svc} missing in {html_path}")
    return len(errors) == 0, errors


def _probe_kythe_lightweight(root: Path) -> list[str]:
    """Fast (<5ms) OWNERS/BUILD.bazel manifest presence check for SessionStart."""
    errors: list[str] = []
    for pkg in _CORE_PACKAGES:
        pkg_dir = root / pkg
        if not pkg_dir.is_dir():
            continue
        if not (pkg_dir / "OWNERS").is_file():
            errors.append(f"OWNERS_MISSING: {pkg}/OWNERS")
        if not (pkg_dir / "BUILD.bazel").is_file():
            errors.append(f"BUILD_MISSING: {pkg}/BUILD.bazel")
    services_dir = root / "services"
    if services_dir.is_dir():
        for entry in sorted(services_dir.iterdir()):
            if entry.is_dir() and not entry.name.startswith(".") and entry.name != "__pycache__":
                if not (entry / "OWNERS").is_file():
                    errors.append(f"OWNERS_MISSING: services/{entry.name}/OWNERS")
                if not (entry / "BUILD.bazel").is_file():
                    errors.append(f"BUILD_MISSING: services/{entry.name}/BUILD.bazel")
    return errors


def _probe_daemon_registry(
    root: Path,
) -> tuple[bool, list[str], list[str], dict[str, Any], Optional[str]]:
    """Checks `production/port_registry.json` and `launchctl list` for `com.fde.*`.

    Returns:
        (ok, blocking_violations, warnings, details, fatal_error)
    """
    prod_dir = root / "production"
    reg_path = prod_dir / "port_registry.json"
    registry: dict[str, Any] = {}
    warnings: list[str] = []
    blocking: list[str] = []

    if reg_path.is_file():
        try:
            loaded = json.loads(reg_path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                return False, [], [], {}, f"Corrupt port_registry.json: root must be a JSON object"
            registry = loaded
        except (OSError, json.JSONDecodeError) as exc:
            return False, [], [], {}, f"Failed to parse port_registry.json: {exc}"
    else:
        warnings.append(f"port_registry.json not found at {reg_path}")

    plist_labels: set[str] = set()
    if prod_dir.is_dir():
        for plist_file in sorted(prod_dir.glob("com.fde.*.plist")):
            try:
                pdata = plistlib.loads(plist_file.read_bytes())
                lbl = str(pdata.get("Label", "")).strip()
                if lbl:
                    plist_labels.add(lbl)
            except Exception as exc:
                warnings.append(f"Invalid plist {plist_file.name}: {exc}")

    daemons_cfg = registry.get("daemons", {})
    if not isinstance(daemons_cfg, dict):
        daemons_cfg = {}

    active_labels = _query_launchctl_services()
    required_labels: set[str] = set()
    for lbl, cfg in daemons_cfg.items():
        if not isinstance(cfg, dict):
            continue
        if cfg.get("required") is True:
            required_labels.add(str(lbl))
        pid_val = cfg.get("pid")
        if pid_val is not None:
            if not _is_pid_alive(pid_val):
                blocking.append(f"DAEMON_OFFLINE_DRIFT: Daemon '{lbl}' PID {pid_val!r} is dead/unreachable.")
        pid_file_val = cfg.get("pid_file")
        if pid_file_val:
            ok_pf, pf_err = _check_pid_file_alive(root, str(pid_file_val))
            if not ok_pf:
                blocking.append(f"DAEMON_OFFLINE_DRIFT: Daemon '{lbl}' {pf_err}")

    ports_cfg = registry.get("ports", {})
    if not isinstance(ports_cfg, dict):
        ports_cfg = {}

    for port_str, pinfo in ports_cfg.items():
        if isinstance(pinfo, dict) and pinfo.get("required") is True:
            lbl = pinfo.get("label")
            if lbl:
                required_labels.add(str(lbl))
            try:
                port_num = int(port_str)
                with socket.create_connection(("127.0.0.1", port_num), timeout=0.2):
                    pass
            except OSError as exc:
                svc = pinfo.get("service", port_str)
                blocking.append(
                    f"DAEMON_OFFLINE_DRIFT: Required port {port_str} ({svc}) unreachable: {exc}"
                )

    all_labels = sorted(plist_labels | set(daemons_cfg.keys()))
    missing_labels = [lbl for lbl in all_labels if lbl not in active_labels]
    for lbl in missing_labels:
        if lbl in required_labels:
            blocking.append(f"DAEMON_OFFLINE_DRIFT: Required launchd daemon '{lbl}' not loaded.")
        else:
            warnings.append(f"Launchd daemon '{lbl}' not loaded in launchctl list (optional).")

    details = {
        "registered_ports": sorted(ports_cfg.keys()),
        "plist_labels": sorted(plist_labels),
        "active_launchctl_labels": sorted(active_labels),
        "missing_labels": missing_labels,
    }
    return len(blocking) == 0, blocking, warnings, details, None


def _dispatch_slack_alert(report: DriftProbeReport) -> tuple[bool, Optional[str]]:
    """Dispatches fail-safe MetaScuba Slack alert via `production.slack_notifier`."""
    try:
        from production.slack_notifier import send_slack_alert_with_receipt

        codes_str = ", ".join(report.drift_codes) or "UNKNOWN_DRIFT"
        severity = "WARN" if set(report.drift_codes) == {"LINEAGE_STALE"} else "CRITICAL"
        summary_lines = "\n".join(f"• {v}" for v in report.violations[:8])
        receipt = send_slack_alert_with_receipt(
            title=f"Production Drift Detected ({codes_str})",
            message=f"*Repo:* `{report.repo_root}`\n*Violations:*\n{summary_lines}",
            severity=severity,
            broken_path=report.repo_root,
            canonical_pillar="Pillar 5 (Continuous Production Drift Detection)",
            root_cause=codes_str,
            service="production",
            layer="production",
        )
        return bool(receipt.ok), receipt.error
    except Exception as exc:
        return False, str(exc)


def _execute_probes(
    root: Path,
    lightweight: bool = False,
) -> tuple[int, list[str], list[str], list[str], dict[str, dict[str, Any]], Optional[str]]:
    """Executes all 5 drift probes and returns aggregated status."""
    drift_codes: list[str] = []
    violations: list[str] = []
    warnings: list[str] = []
    probes: dict[str, dict[str, Any]] = {}

    def _add_code(code: str) -> None:
        if code not in drift_codes:
            drift_codes.append(code)

    def _add_violation(msg: str) -> None:
        if msg not in violations:
            violations.append(msg)

    # Probe 1: Trunk Seal Invariant
    seal_ok, seal_err = _probe_trunk_seal(root, lightweight=lightweight)
    probes["trunk_seal"] = {"ok": seal_ok}
    if not seal_ok and seal_err:
        _add_code("TRUNK_UNSEALED_DRIFT")
        _add_violation(seal_err)

    # Probe 2: Clean Git Working Tree
    git_ok, dirty_files, git_fatal = _probe_git_clean(root)
    if git_fatal:
        return 2, [], [], [], probes, git_fatal
    probes["git_clean"] = {"ok": git_ok, "dirty_count": len(dirty_files)}
    if not git_ok:
        _add_code("DIRTY_TRUNK_DRIFT")
        preview = ", ".join(dirty_files[:5])
        _add_violation(
            f"DIRTY_TRUNK_DRIFT: {len(dirty_files)} dirty/untracked file(s) on trunk ({preview})"
        )

    # Probe 3: Living Architecture & Wire Parity
    if lightweight:
        lineage_ok, lineage_errors = _probe_lineage_lightweight(root)
    else:
        from util.lineage_compiler import verify_lineage_sync

        lineage_ok, lineage_errors = verify_lineage_sync(root)

    lineage_only_errors: list[str] = []
    structural_from_lineage: list[str] = []
    for err in lineage_errors:
        if err.startswith("LINEAGE_"):
            lineage_only_errors.append(err)
        else:
            structural_from_lineage.append(err)

    probes["lineage_parity"] = {
        "ok": len(lineage_only_errors) == 0,
        "error_count": len(lineage_only_errors),
    }
    if lineage_only_errors:
        _add_code("LINEAGE_STALE")
        for err in lineage_only_errors:
            _add_violation(err)

    # Probe 4: Kythe Graph & Bazel Visibility
    vis_errors: list[str] = list(structural_from_lineage)
    if lightweight:
        vis_errors.extend(_probe_kythe_lightweight(root))
        kythe_summary: dict[str, Any] = {"mode": "lightweight"}
    else:
        from util.ast_visitor import scan_services_visibility
        from util.kythe import audit_graph_connectivity, validate_kythe_report_hash

        kythe_audit = audit_graph_connectivity(root)
        for bi in kythe_audit.get("broken_imports", []):
            vis_errors.append(f"KYTHE_BROKEN_IMPORT: {bi}")
        for mo in kythe_audit.get("missing_owners", []):
            vis_errors.append(f"OWNERS_MISSING: {mo}")
        for mb in kythe_audit.get("missing_build", []):
            vis_errors.append(f"BUILD_MISSING: {mb}")
        for ub in kythe_audit.get("unlisted_build_files", []):
            vis_errors.append(f"BUILD_ORPHAN_FILE: {ub}")
        vis_errors.extend(validate_kythe_report_hash(kythe_audit))
        vis_errors.extend(scan_services_visibility(root))
        kythe_summary = {
            "total_imports": kythe_audit.get("total_imports", 0),
            "total_symbols": kythe_audit.get("total_symbols", 0),
            "sha256": kythe_audit.get("sha256", ""),
        }
        vis_errors.extend(validate_kythe_report_hash(kythe_summary))

    # Deduplicate visibility errors preserving order
    dedup_vis = list(dict.fromkeys(vis_errors))
    probes["kythe_visibility"] = {
        "ok": len(dedup_vis) == 0,
        "violation_count": len(dedup_vis),
        **kythe_summary,
    }
    if dedup_vis:
        _add_code("VISIBILITY_BOUNDARY_VIOLATION")
        for err in dedup_vis:
            _add_violation(err)

    # Probe 5: Registered Daemon / Port Registry Health
    daemon_ok, daemon_blocking, daemon_warnings, daemon_details, daemon_fatal = (
        _probe_daemon_registry(root)
    )
    if daemon_fatal:
        return 2, [], [], [], probes, daemon_fatal
    warnings.extend(daemon_warnings)
    probes["daemon_registry"] = {
        "ok": daemon_ok and len(daemon_details.get("missing_labels", [])) == 0,
        **daemon_details,
    }
    if not daemon_ok:
        _add_code("DAEMON_OFFLINE_DRIFT")
        for err in daemon_blocking:
            _add_violation(err)

    exit_code = 1 if drift_codes else 0
    return exit_code, drift_codes, violations, warnings, probes, None


def run_drift_probe(
    repo_root: Path,
    auto_heal: bool = False,
    notify_slack: bool = True,
    lightweight: bool = False,
) -> DriftProbeReport:
    """Runs all 5 continuous drift probes against `repo_root` with optional bounded auto-heal."""
    t_start = time.perf_counter()
    now_iso = datetime.now(timezone.utc).isoformat()
    root = Path(repo_root).resolve()

    if not root.is_dir():
        return DriftProbeReport(
            exit_code=2,
            repo_root=str(root),
            timestamp_utc=now_iso,
            duration_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
            error=f"repo_root does not exist: {root}",
        )

    try:
        exit_code, drift_codes, violations, warnings, probes, fatal_err = _execute_probes(
            root,
            lightweight=lightweight,
        )
    except Exception as exc:
        return DriftProbeReport(
            exit_code=2,
            repo_root=str(root),
            timestamp_utc=now_iso,
            duration_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
            error=f"drift probe fatal error: {exc}",
        )

    if fatal_err is not None or exit_code == 2:
        return DriftProbeReport(
            exit_code=2,
            repo_root=str(root),
            timestamp_utc=now_iso,
            duration_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
            probes=probes,
            error=fatal_err or "fatal probe error",
        )

    auto_healed = False
    healed_codes: list[str] = []

    # Bounded auto-heal: LINEAGE_STALE inline or headless_healer for healable repo/build/daemon drift
    if exit_code == 1 and auto_heal and set(drift_codes) == {"LINEAGE_STALE"}:
        try:
            from util.lineage_compiler import compile_lineage_html
            from util.monarchy import safe_trunk_unseal_guard

            target_html = root / ".agents" / "fde_monorepo_master_architecture.html"
            with safe_trunk_unseal_guard(root):
                compile_lineage_html(root, target_html)

            re_code, re_codes, re_violations, re_warnings, re_probes, re_fatal = _execute_probes(
                root,
                lightweight=False,
            )
            if re_fatal is None and re_code == 0:
                exit_code = 0
                drift_codes = []
                violations = []
                warnings = re_warnings
                probes = re_probes
                auto_healed = True
                healed_codes = ["LINEAGE_STALE"]
            else:
                drift_codes = re_codes or drift_codes
                violations = re_violations or violations
                probes = re_probes
        except Exception as exc:
            violations.append(f"AUTO_HEAL_FAILED: {exc}")
    elif exit_code == 1 and auto_heal and drift_codes:
        tier2_money_targets = ("vqlake", "idfc_dispute")
        targets_tier2 = any(
            t in item.lower()
            for t in tier2_money_targets
            for item in [*violations, *drift_codes]
        )
        if targets_tier2:
            slack_ok = bool(os.environ.get("SLACK_WEBHOOK_URL") or os.environ.get("SLACK_BOT_TOKEN"))
            rollback_ok = (root / "production" / "rollback_controller.py").exists() and bool(
                os.environ.get("FDE_ROLLBACK_CMD")
            )
            if not (slack_ok and rollback_ok):
                warnings.append(
                    "TIER2_MONEY_GUARD_BLOCKED: autonomous heal blocked for vqlake/idfc_dispute "
                    "(Slack webhook and rollback command must both be verified; alert-only telemetry)"
                )
        if not targets_tier2 or (
            bool(os.environ.get("SLACK_WEBHOOK_URL") or os.environ.get("SLACK_BOT_TOKEN"))
            and (root / "production" / "rollback_controller.py").exists()
            and bool(os.environ.get("FDE_ROLLBACK_CMD"))
        ):
            try:
                from production import headless_healer

                cb = headless_healer._load_circuit_breaker(root)
                if cb.get("state") == "QUARANTINED":
                    warnings.append("HEALER_QUARANTINED: MAX_RETRIES=2 circuit breaker open")
                else:
                    heal_res = headless_healer.heal_monorepo(
                        repo_root=root,
                        dry_run=False,
                    )
                    if isinstance(heal_res, dict) and heal_res.get("status") in ("GREEN", "OK", "HEALED"):
                        re_code, re_codes, re_violations, re_warnings, re_probes, re_fatal = _execute_probes(
                            root,
                            lightweight=False,
                        )
                        if re_fatal is None and re_code == 0:
                            healed_codes = list(dict.fromkeys(drift_codes))
                            exit_code = 0
                            drift_codes = []
                            violations = []
                            warnings = re_warnings
                            probes = re_probes
                            auto_healed = True
                        else:
                            drift_codes = re_codes or drift_codes
                            violations = re_violations or violations
                            probes = re_probes
                    else:
                        warnings.append(
                            f"AUTO_HEAL_INCOMPLETE: {heal_res.get('reason', heal_res) if isinstance(heal_res, dict) else heal_res}"
                        )
            except Exception as exc:
                violations.append(f"AUTO_HEAL_FAILED: {exc}")

    report = DriftProbeReport(
        exit_code=exit_code,
        repo_root=str(root),
        timestamp_utc=now_iso,
        duration_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
        drift_codes=drift_codes,
        violations=violations,
        warnings=warnings,
        probes=probes,
        auto_healed=auto_healed,
        healed_codes=healed_codes,
    )

    if report.exit_code == 0:
        if not lightweight:
            receipt_payload = {
                "exit_code": 0,
                "timestamp_utc": report.timestamp_utc,
                "duration_ms": report.duration_ms,
                "git_sha": _get_head_sha(root),
                "auto_healed": report.auto_healed,
                "warnings_count": len(report.warnings),
            }
            report.receipt_path = _persist_clean_receipt(root, receipt_payload)
        return report

    if notify_slack:
        ok, err = _dispatch_slack_alert(report)
        report.slack_notified = ok
        report.slack_error = err

    return report


def _resolve_default_repo_root() -> Path:
    try:
        from base.cl import find_repo_root

        return find_repo_root()
    except Exception:
        return Path.cwd().resolve()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Continuous Production Drift Detection & Blackbox Prober",
    )
    parser.add_argument(
        "--repo",
        type=str,
        default=None,
        help="Path to target monorepo root (defaults to detected repo root)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON report to stdout",
    )
    parser.add_argument(
        "--auto-heal",
        action="store_true",
        help="Auto-heal bounded LINEAGE_STALE drift via safe_trunk_unseal_guard",
    )
    parser.add_argument(
        "--no-slack",
        action="store_true",
        help="Suppress Slack alert dispatch on drift detection",
    )
    args = parser.parse_args(argv)

    target_root = Path(args.repo).resolve() if args.repo else _resolve_default_repo_root()
    report = run_drift_probe(
        repo_root=target_root,
        auto_heal=args.auto_heal,
        notify_slack=not args.no_slack,
    )

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        status = "CLEAN" if report.exit_code == 0 else ("DRIFT" if report.exit_code == 1 else "FATAL")
        print(
            f"[{status}] exit={report.exit_code} codes={report.drift_codes} "
            f"auto_healed={report.auto_healed} duration_ms={report.duration_ms}"
        )
        for v in report.violations:
            print(f"  - {v}", file=sys.stderr)

    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
