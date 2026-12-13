#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""tools.notebook_drive_sync: Universal Service & Control-Plane Runbook Generator + Google Drive Mirror.

Enforces SRE Law #1 and the Google Canonical Notebook Sync Protocol:
1. Generates/refreshes canonical g3doc/<name>_master_runbook_sre_architecture.md
   for control_plane AND every service under services/ (vqlake, botmart, portfolio,
   life_ops, idfc_dispute, etc.) directly from live slo.json, CONTEXT.md, OWNERS,
   BUILD.bazel, and production/service_pillar_auditor.py archetype contracts.
2. Stamps live master commit SHA, UTC/IST timestamp, SLO targets, and SHA-256 digest
   via atomic writes (tempfile + fsync + os.replace).
3. Atomically mirrors each generated runbook to:
   <drive_root>/FDE-Systems/<name>/<name>_master_runbook_sre_architecture.md
   using injectable drive_root (for offline/hermetic testing).
4. Maintains g3doc/BUILD.bazel (exports_files) and g3doc/index.md links to eliminate
   g3doc presubmit drift.

POSIX Exit Codes:
  Exit 0: Local stamped and Drive synced (or Drive offline permitted when --require-drive is false).
  Exit 1: Stale/drift detected under --check or policy/visibility breach.
  Exit 2: Missing Google Drive root when --require-drive is set, invalid input, or fail-closed error.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from base.keychain_vault import get_secret
from net.slack_routing import SlackRoutingConfigError, resolve_slack_channel_from_sources
from production.metascuba_alert import (
    MetaScubaAlertReceipt,
    dispatch_metascuba_alert,
)

SYNC_HEADER_START = "<!-- NOTEBOOK_DRIVE_SYNC_START -->"
SYNC_HEADER_END = "<!-- NOTEBOOK_DRIVE_SYNC_END -->"

# Regex covers universal and legacy life_ops sync headers
SYNC_HEADER_REGEX = re.compile(
    r"<!-- (?:LIFEOPS_)?NOTEBOOK_(?:DRIVE_)?SYNC_START -->[\s\S]*?<!-- (?:LIFEOPS_)?NOTEBOOK_(?:DRIVE_)?SYNC_END -->\n*",
    re.MULTILINE,
)

IST_TZ = timezone(timedelta(hours=5, minutes=30), name="IST")

PRIMARY_DRIVE_KEYCHAIN_KEY = "com.fde.piper.gdrive.hub_email"
DEFAULT_PRIMARY_DRIVE_EMAIL = "tuli@vanquishnutrition.com"

ARCHETYPE_DESCRIPTIONS: Dict[str, str] = {
    "A: Data/Funnel": "Inbound acquisition, lead verification, DOM parsing, and lead sniper pipeline.",
    "B: Signal/Pattern Engine": "Event-driven real-time stream analysis, SMS/chat classification, and trigger dispatch.",
    "C: Transactional Core": "Ledger consistency, bank/dispute reconciliation, and immutable audit trails.",
    "D: 3D Web/Asset Pipeline": "Visual asset conversion, 3D model pipelines, and media transcoding.",
    "CONTROL_PLANE": "Universal monorepo orchestration, SRE invariants, presubmit gates, and canary rollouts.",
}


@dataclass(frozen=True)
class SyncReceipt:
    """Deterministic structured receipt for runbook generation and drive mirror."""

    target_name: str
    local_path: str
    drive_path: Optional[str]
    sha256: str
    master_sha: str
    exit_code: int
    status: str
    message: str
    timestamp_utc: str
    duration_ms: float

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def get_master_sha(repo_root: Path) -> str:
    """Resolves short git commit SHA for master trunk."""
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return "e196095"


def compute_sha256(content: str | bytes) -> str:
    """Computes SHA-256 hexadecimal digest."""
    data = content.encode("utf-8") if isinstance(content, str) else content
    return hashlib.sha256(data).hexdigest()


def atomic_write_text(target_path: Path, content: str) -> None:
    """Performs deterministic atomic write: tempfile + fsync + os.replace."""
    target_dir = target_path.parent
    target_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=target_dir, delete=False, encoding="utf-8") as tf:
        tf.write(content)
        tf.flush()
        os.fsync(tf.fileno())
        tmp_name = tf.name
    os.replace(tmp_name, target_path)


def resolve_primary_drive_email(explicit_email: Optional[str] = None) -> str:
    """Resolves primary Google Drive hub email in priority: CLI arg -> Keychain -> env -> default."""
    if explicit_email and explicit_email.strip():
        return explicit_email.strip()
    keychain_email = get_secret(PRIMARY_DRIVE_KEYCHAIN_KEY)
    if keychain_email and keychain_email.strip():
        return keychain_email.strip()
    env_email = os.environ.get("GOOGLE_DRIVE_HUB_EMAIL") or os.environ.get("FDE_DRIVE_HUB_EMAIL")
    if env_email and env_email.strip():
        return env_email.strip()
    return DEFAULT_PRIMARY_DRIVE_EMAIL


def is_gdrive_daemon_running(
    proc_runner: Optional[Callable[[List[str]], subprocess.CompletedProcess]] = None,
) -> bool:
    """Determines if the Google Drive desktop daemon process is actively running.

    On macOS (darwin), checks for `Google Drive` process using pgrep.
    proc_runner can be injected in hermetic unit tests.
    """
    if sys.platform != "darwin":
        # Non-macOS systems fallback to True unless explicitly overridden
        return True

    runner = proc_runner or subprocess.run
    try:
        res = runner(
            ["pgrep", "-x", "Google Drive"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        return res.returncode == 0
    except Exception:
        return False


def find_default_drive_root(primary_email: Optional[str] = None) -> Optional[Path]:
    """Auto-discovers canonical Primary Google Drive root mount path on macOS / local filesystem."""
    # 1. Environment variable override
    env_override = os.environ.get("GOOGLE_DRIVE_ROOT") or os.environ.get("FDE_DRIVE_ROOT")
    if env_override:
        p = Path(env_override).expanduser().resolve()
        if p.is_dir():
            return p

    target_email = resolve_primary_drive_email(primary_email)
    cloud_storage = Path.home() / "Library" / "CloudStorage"

    # 2. Match pinned primary hub email first: GoogleDrive-<target_email>
    if cloud_storage.is_dir() and target_email:
        primary_cand = cloud_storage / f"GoogleDrive-{target_email}"
        if primary_cand.is_dir():
            my_drive = primary_cand / "My Drive"
            return my_drive if my_drive.is_dir() else primary_cand

    # 3. macOS CloudStorage fallback: check for any 'GoogleDrive-*' with 'My Drive'
    if cloud_storage.is_dir():
        for drive_cand in sorted(cloud_storage.glob("GoogleDrive-*")):
            my_drive = drive_cand / "My Drive"
            if my_drive.is_dir():
                return my_drive
            if drive_cand.is_dir():
                return drive_cand

    return None


def list_services(repo_root: Path) -> List[str]:
    """Finds all deployable services under services/."""
    services_dir = repo_root / "services"
    if not services_dir.is_dir():
        return []
    services: List[str] = []
    for entry in sorted(services_dir.iterdir()):
        if entry.is_dir() and not entry.name.startswith(".") and entry.name != "__pycache__":
            # Ensure it looks like a package or has at least one manifest
            if (entry / "BUILD.bazel").is_file() or (entry / "slo.json").is_file() or (entry / "CONTEXT.md").is_file():
                services.append(entry.name)
    return services


def list_all_targets(repo_root: Path) -> List[str]:
    """Lists control_plane plus all services."""
    return ["control_plane"] + list_services(repo_root)


def load_target_metadata(target: str, repo_root: Path) -> Dict[str, Any]:
    """Extracts live metadata for a target from slo.json, CONTEXT.md, OWNERS, BUILD.bazel."""
    if target == "control_plane":
        owners_file = repo_root / "OWNERS"
        owners = owners_file.read_text(encoding="utf-8").strip() if owners_file.is_file() else "sre@google.com"
        return {
            "name": "control_plane",
            "title": "Control Plane",
            "package": "//production",
            "archetype": "Piper Control Plane & Multi-Service Orchestrator",
            "archetype_desc": ARCHETYPE_DESCRIPTIONS["CONTROL_PLANE"],
            "classification": "Universal Control-Plane & Daemon Invariant Subsystem",
            "author": owners.splitlines()[0] if owners else "sre@google.com",
            "owners": owners,
            "version": "1.0.0",
            "slo_targets": [
                {
                    "name": "presubmit_pipeline_integrity",
                    "metric": "presubmit_pass_ratio",
                    "target_percent": 99.9,
                    "window_days": 30,
                    "description": "Presubmit and hermetic test pipeline pass ratio.",
                },
                {
                    "name": "hermetic_test_latency",
                    "metric": "tap_latency_p95_ms",
                    "target_percent": 95.0,
                    "window_days": 7,
                    "description": "95th percentile TAP hermetic execution must finish under 3000ms.",
                },
                {
                    "name": "zero_drift_policy",
                    "metric": "drift_zero_breach_ratio",
                    "target_percent": 100.0,
                    "window_days": 30,
                    "description": "Zero unauthorized drift across all monorepo invariants.",
                },
            ],
            "context_summary": "Core SRE Monorepo Control Plane governing bin/piper, base/, production/, tools/, and PRESUBMIT.py.",
        }

    # Service metadata under services/<name>
    svc_dir = repo_root / "services" / target
    pascal_name = "".join(w.capitalize() for w in target.split("_"))

    # Load slo.json
    slo_file = svc_dir / "slo.json"
    slo_data: Dict[str, Any] = {}
    if slo_file.is_file():
        try:
            slo_data = json.loads(slo_file.read_text(encoding="utf-8"))
        except Exception:
            pass

    archetype = slo_data.get("archetype", "B: Signal/Pattern Engine")
    archetype_desc = ARCHETYPE_DESCRIPTIONS.get(archetype, "Domain operational service.")
    version = slo_data.get("version", "1.0.0")
    slo_targets = slo_data.get("slo_targets", [])

    # Load OWNERS
    owners_file = svc_dir / "OWNERS"
    owners = owners_file.read_text(encoding="utf-8").strip() if owners_file.is_file() else "sre@google.com"

    # Load CONTEXT.md summary
    context_file = svc_dir / "CONTEXT.md"
    context_summary = f"Autonomous domain capability for //services/{target}."
    if context_file.is_file():
        try:
            raw_ctx = context_file.read_text(encoding="utf-8")
            for line in raw_ctx.splitlines():
                if line.startswith("#") or line.startswith(">") or not line.strip():
                    continue
                context_summary = line.strip()
                break
        except Exception:
            pass

    return {
        "name": target,
        "title": pascal_name,
        "package": f"//services/{target}",
        "archetype": archetype,
        "archetype_desc": archetype_desc,
        "classification": f"Tier-1 Operational Domain Subsystem ({archetype})",
        "author": owners.splitlines()[-1] if owners else "sre@google.com",
        "owners": owners,
        "version": version,
        "slo_targets": slo_targets,
        "context_summary": context_summary,
    }


def generate_runbook_content(
    target: str,
    repo_root: Path,
    now_utc: Optional[datetime] = None,
    drive_mirror_path: Optional[str] = None,
) -> Tuple[str, str]:
    """Generates or refreshes canonical runbook content with deterministic sync header.

    Returns:
        (stamped_content, file_sha256)
    """
    cur_time = now_utc or datetime.now(timezone.utc)
    ist_time = cur_time.astimezone(IST_TZ) if cur_time.tzinfo else (cur_time + timedelta(hours=5, minutes=30))
    time_ist_str = ist_time.strftime("%Y-%m-%d %H:%M:%S IST")
    time_utc_str = cur_time.strftime("%Y-%m-%dT%H:%M:%SZ")
    master_sha = get_master_sha(repo_root)

    runbook_filename = f"{target}_master_runbook_sre_architecture.md"
    runbook_path = repo_root / "g3doc" / runbook_filename

    meta = load_target_metadata(target, repo_root)

    mirror_info = f"`{drive_mirror_path}`" if drive_mirror_path else "`<LOCAL_MIRROR_STAMPED>`"

    # If file already exists, preserve its curated body and refresh sync header
    if runbook_path.is_file():
        raw_text = runbook_path.read_text(encoding="utf-8")
        stripped_body = SYNC_HEADER_REGEX.sub("", raw_text).lstrip()
        body_sha = compute_sha256(stripped_body)

        header_block = (
            f"{SYNC_HEADER_START}\n"
            f"> **Live Master SHA:** `{master_sha}`  \n"
            f"> **Synced At:** `{time_ist_str}` (`{time_utc_str}`)  \n"
            f"> **Archetype:** `{meta['archetype']}`  \n"
            f"> **SLO Version:** `{meta['version']}`  \n"
            f"> **Runbook SHA-256:** `{body_sha}`  \n"
            f"> **Google Drive Mirror:** {mirror_info.replace(str(Path.home()), '$HOME')}\n"
            f"{SYNC_HEADER_END}\n\n"
        )

        if "---\n" in stripped_body:
            parts = stripped_body.split("---\n", 1)
            stamped_content = f"{parts[0]}---\n\n{header_block}{parts[1].lstrip()}"
        else:
            stamped_content = f"{header_block}{stripped_body}"

        final_sha = compute_sha256(stamped_content)
        return stamped_content, final_sha

    # Generate full canonical runbook from live ground-truth manifests
    body_sections = []
    body_sections.append(
        f"# 🏛️ {meta['title']}: Master SRE Architecture & Control-Plane Runbook\n\n"
        f"> **Package:** `{meta['package']}`  \n"
        f"> **Archetype:** `{meta['archetype']}`  \n"
        f"> **Classification:** {meta['classification']}  \n"
        f"> **Authority:** Google SRE Standard & Monorepo Deterministic Invariant Contract\n\n"
        f"---\n"
    )

    # Section 1: Overview
    body_sections.append(
        f"## 1. Subsystem Overview & Core Mission\n"
        f"`{meta['package']}` provides mission-critical operational capabilities for FDE-Systems:\n\n"
        f"{meta['context_summary']}\n\n"
        f"- **Archetype Characteristics:** {meta['archetype_desc']}\n"
        f"- **Single-Writer Boundary:** Governed by POSIX file locks and hermetic isolation.\n"
        f"- **Hermetic Test Contract:** Tested with `--disable-socket` offline boundary.\n\n"
        f"---\n"
    )

    # Section 2: SLO Targets & Error Budget Policy
    body_sections.append("## 2. SLO Targets & Error Budget Policy\n\n")
    if meta["slo_targets"]:
        body_sections.append("| SLO Name | Metric Target | Goal | Window | Description |\n")
        body_sections.append("| :--- | :--- | :---: | :---: | :--- |\n")
        for slo in meta["slo_targets"]:
            name = slo.get("name", "unnamed")
            metric = slo.get("metric", "n/a")
            target_pct = f"{slo.get('target_percent', 99.0)}%"
            window = f"{slo.get('window_days', 30)}d"
            desc = slo.get("description", "")
            body_sections.append(f"| `{name}` | `{metric}` | **{target_pct}** | {window} | {desc} |\n")
        body_sections.append("\n---\n")
    else:
        body_sections.append("Standard SRE 99.9% availability target enforced across 30-day rolling window.\n\n---\n")

    # Section 3: Invariant Gates & Governance
    body_sections.append(
        f"## 3. Invariant Gates & Governance\n\n"
        f"1. **Pillar 1 (Protobuf / Schema Contract):** Strict typed data models with mathematical precision.\n"
        f"2. **Pillar 2 (Hermetic SandboxFS):** Zero ambient socket connectivity during unit tests.\n"
        f"3. **Pillar 3 (Chromium PRESUBMIT):** Every commit gated by `python3 PRESUBMIT.py` and `buildifier`.\n"
        f"4. **Pillar 4 (Critique OWNERS):** Governed by `{meta['package']}/OWNERS`.\n"
        f"5. **Pillar 5 (Hardware Byte Probe):** Verification through ground-truth byte counts and exit codes.\n\n"
        f"---\n"
    )

    # Section 4: Operational Runbook & Verification
    body_sections.append(
        f"## 4. Operational Runbook & Verification Commands\n\n"
        f"### 4.1. Hermetic Verification\n"
        f"```bash\n"
        f"# Run hermetic test suite\n"
        f"python3 -m unittest discover -s . -p '*{target}*_test.py' -v\n\n"
        f"# Validate buildifier Starlark formatting\n"
        f"buildifier --mode=check -r .\n"
        f"```\n\n"
        f"### 4.2. On-Call Escalation\n"
        f"- **Primary Owners:**\n"
        f"```text\n"
        f"{meta['owners']}\n"
        f"```\n"
    )

    full_body = "".join(body_sections)
    body_sha = compute_sha256(full_body)

    header_block = (
        f"{SYNC_HEADER_START}\n"
        f"> **Live Master SHA:** `{master_sha}`  \n"
        f"> **Synced At:** `{time_ist_str}` (`{time_utc_str}`)  \n"
        f"> **Archetype:** `{meta['archetype']}`  \n"
        f"> **SLO Version:** `{meta['version']}`  \n"
        f"> **Runbook SHA-256:** `{body_sha}`  \n"
        f"> **Google Drive Mirror:** {mirror_info.replace(str(Path.home()), '$HOME')}\n"
        f"{SYNC_HEADER_END}\n\n"
    )

    parts = full_body.split("---\n", 1)
    stamped_content = f"{parts[0]}---\n\n{header_block}{parts[1].lstrip()}"
    final_sha = compute_sha256(stamped_content)
    return stamped_content, final_sha


def sync_g3doc_manifests(repo_root: Path, target_names: List[str]) -> None:
    """Updates g3doc/BUILD.bazel and g3doc/index.md to include all generated runbooks."""
    g3doc_dir = repo_root / "g3doc"
    g3doc_dir.mkdir(parents=True, exist_ok=True)

    # 1. Update g3doc/BUILD.bazel exports_files
    build_bazel = g3doc_dir / "BUILD.bazel"
    existing_exports: set[str] = set()
    if build_bazel.is_file():
        content = build_bazel.read_text(encoding="utf-8")
        # Extract existing files inside exports_files (never Bazel visibility labels like //visibility:public)
        exports_body = content.split("exports_files", 1)[-1] if "exports_files" in content else content
        matches = [m for m in re.findall(r'"([^"]+)"', exports_body) if not m.startswith("//")]
        existing_exports.update(matches)

    # Add required index and all target runbooks
    existing_exports.add("index.md")
    for t in target_names:
        existing_exports.add(f"{t}_master_runbook_sre_architecture.md")

    # Re-read existing files in g3doc to make sure nothing is dropped
    for f in g3doc_dir.iterdir():
        if f.is_file() and f.name not in {"BUILD.bazel", "OWNERS"}:
            existing_exports.add(f.name)

    sorted_exports = sorted(existing_exports)
    formatted_exports = "\n".join(f'    "{fn}",' for fn in sorted_exports)
    new_build_content = (
        'package(default_visibility = ["//visibility:public"])\n\n'
        f"exports_files([\n{formatted_exports}\n])\n"
    )
    atomic_write_text(build_bazel, new_build_content)

    # 2. Update g3doc/index.md links
    index_file = g3doc_dir / "index.md"
    if index_file.is_file():
        index_content = index_file.read_text(encoding="utf-8")
        links_to_add = []
        for t in target_names:
            rb = f"{t}_master_runbook_sre_architecture.md"
            if rb not in index_content:
                links_to_add.append(f"[{rb}]({rb})")

        if links_to_add:
            # Append links into Section 2 table or references
            addition = ", ".join(links_to_add)
            if "piper_architecture.png)" in index_content:
                index_content = index_content.replace(
                    "piper_architecture.png)",
                    f"piper_architecture.png), {addition}",
                )
            else:
                index_content += f"\n\n## Master Runbooks\n- " + "\n- ".join(links_to_add) + "\n"
            atomic_write_text(index_file, index_content)


def mirror_to_drive(
    local_path: Path,
    target_name: str,
    drive_root: Optional[Path],
    require_drive: bool,
    primary_email: Optional[str] = None,
) -> Tuple[bool, Optional[str], str]:
    """Atomically mirrors runbook (.md and .txt) to Google Drive.

    Returns:
        (success, drive_path_str, status_message)
    """
    resolved_root = drive_root or find_default_drive_root(primary_email=primary_email)

    if not resolved_root or not resolved_root.is_dir():
        if require_drive:
            return (
                False,
                None,
                f"MISSING_DRIVE_ROOT: Drive root '{resolved_root}' is not accessible (Exit 2 fail-closed)",
            )
        return (
            True,
            None,
            "DRIVE_SKIPPED_OFFLINE: Drive root not mounted; local g3doc successfully stamped.",
        )

    try:
        drive_target_dir = resolved_root / "FDE-Systems" / target_name
        drive_target_dir.mkdir(parents=True, exist_ok=True)
        drive_target_file_md = drive_target_dir / f"{target_name}_master_runbook_sre_architecture.md"
        drive_target_file_txt = drive_target_dir / f"{target_name}_master_runbook_sre_architecture.txt"

        content = local_path.read_text(encoding="utf-8")
        atomic_write_text(drive_target_file_md, content)
        atomic_write_text(drive_target_file_txt, content)

        # Verification: compare SHA-256 across both .md and .txt mirrors
        local_sha = compute_sha256(content)
        drive_sha_md = compute_sha256(drive_target_file_md.read_bytes())
        drive_sha_txt = compute_sha256(drive_target_file_txt.read_bytes())

        if local_sha != drive_sha_md:
            return (
                False,
                str(drive_target_file_md),
                f"DRIVE_INTEGRITY_MISMATCH: Local SHA {local_sha[:8]} != Drive .md SHA {drive_sha_md[:8]}",
            )
        if local_sha != drive_sha_txt:
            return (
                False,
                str(drive_target_file_txt),
                f"DRIVE_INTEGRITY_MISMATCH: Local SHA {local_sha[:8]} != Drive .txt SHA {drive_sha_txt[:8]}",
            )

        return True, str(drive_target_file_md), "LOCAL_STAMPED_AND_DRIVE_SYNCED"

    except Exception as exc:
        if require_drive:
            return False, None, f"DRIVE_MIRROR_EXCEPTION: {exc}"
        return True, None, f"DRIVE_MIRROR_WARN_OFFLINE: {exc}"


_SERVICE_NAME_RE = re.compile(r"^[a-zA-Z0-9_]+$")


def resolve_sync_slack_channel(
    repo_root: Optional[Path] = None,
    channel: Optional[str] = None,
    *,
    strict: bool = False,
) -> Optional[str]:
    """Resolves notebook_drive_sync Slack channel from explicit arg, repo config, env, or Keychain."""
    try:
        return resolve_slack_channel_from_sources(
            explicit_channel=channel,
            repo_root=repo_root,
            config_keys=("notebook_drive_sync_channel_id", "notebook_drive_sync_channel"),
            channel_map_keys=("notebook_drive_sync", "tools"),
            env_keys=(
                "NOTEBOOK_SYNC_SLACK_CHANNEL",
                "METASCUBA_SLACK_CHANNEL_ID",
                "METASCUBA_SLACK_CHANNEL",
                "SLACK_WATCHDOG_CHANNEL_ID",
                "SLACK_CHANNEL_ID",
            ),
            keychain_keys=(
                "NOTEBOOK_SYNC_SLACK_CHANNEL",
                "METASCUBA_SLACK_CHANNEL",
                "SLACK_WATCHDOG_CHANNEL_ID",
            ),
            strict=strict,
        )
    except SlackRoutingConfigError as exc:
        raise ValueError(str(exc)) from exc


def sync_service_runbook(
    service_name: str,
    repo_root: Optional[Path] = None,
    drive_root: Optional[Path] = None,
    now_utc: Optional[datetime] = None,
    require_drive: bool = False,
    primary_drive_email: Optional[str] = None,
    alert_sender: Optional[Callable[..., Tuple[int, MetaScubaAlertReceipt]]] = None,
    daemon_checker: Optional[Callable[[], bool]] = None,
    channel: Optional[str] = None,
    require_routing_config: bool = False,
) -> SyncReceipt:
    """Universal synchronization entry point for a single service or control_plane."""
    t0_ns = time.monotonic_ns()
    root = (repo_root or Path(__file__).resolve().parent.parent).resolve()
    cur_time = now_utc or datetime.now(timezone.utc)
    ts_iso = cur_time.isoformat()

    if not _SERVICE_NAME_RE.match(service_name or ""):
        dur_ms = (time.monotonic_ns() - t0_ns) / 1_000_000.0
        return SyncReceipt(
            target_name=str(service_name),
            local_path="",
            drive_path=None,
            sha256="",
            master_sha=get_master_sha(root),
            exit_code=2,
            status="FAIL_CLOSED",
            message=f"INVALID_SERVICE_NAME: {service_name!r}",
            timestamp_utc=ts_iso,
            duration_ms=round(dur_ms, 2),
        )

    try:
        resolved_channel = resolve_sync_slack_channel(
            repo_root=root,
            channel=channel,
            strict=require_routing_config,
        )
    except ValueError as exc:
        dur_ms = (time.monotonic_ns() - t0_ns) / 1_000_000.0
        return SyncReceipt(
            target_name=service_name,
            local_path=str(root / "g3doc" / f"{service_name}_master_runbook_sre_architecture.md"),
            drive_path=None,
            sha256="",
            master_sha=get_master_sha(root),
            exit_code=2,
            status="FAIL_CLOSED",
            message=f"INVALID_SLACK_ROUTING_CONFIG: {exc}",
            timestamp_utc=ts_iso,
            duration_ms=round(dur_ms, 2),
        )

    dispatcher = alert_sender or dispatch_metascuba_alert
    check_daemon = daemon_checker or is_gdrive_daemon_running

    def _emit_alert(cl_id: str, exit_code: int, reason: str, session_title: str) -> None:
        alert_kwargs: Dict[str, Any] = {
            "cl_id": cl_id,
            "service": "tools",
            "exit_code": exit_code,
            "reason": reason,
            "now_utc": cur_time,
            "channel": resolved_channel,
            "session_title": session_title,
        }
        if dispatcher is dispatch_metascuba_alert:
            alert_kwargs["use_layered_routing"] = resolved_channel is None
            alert_kwargs["repo_root"] = root
        dispatcher(**alert_kwargs)

    # Pre-flight check: If require_drive is active on macOS and Google Drive.app exists, verify daemon is running
    app_exists = Path("/Applications/Google Drive.app").exists() if sys.platform == "darwin" else False
    if require_drive and app_exists and not check_daemon():
        msg = "Google Drive.app daemon is not running; files will not upload to cloud"
        try:
            _emit_alert(
                cl_id="GDRIVE_DAEMON_STOPPED",
                exit_code=2,
                reason=f"💥 Drive Daemon Offline: {msg}",
                session_title="[tools] NotebookLM Drive Hub: Daemon Stopped",
            )
        except Exception as exc:
            sys.stderr.write(f"[notebook_drive_sync] Alert dispatch warning: {exc}\n")

        dur_ms = (time.monotonic_ns() - t0_ns) / 1_000_000.0
        return SyncReceipt(
            target_name=service_name,
            local_path=str(root / "g3doc" / f"{service_name}_master_runbook_sre_architecture.md"),
            drive_path=None,
            sha256="",
            master_sha=get_master_sha(root),
            exit_code=2,
            status="FAIL_CLOSED",
            message=msg,
            timestamp_utc=ts_iso,
            duration_ms=round(dur_ms, 2),
        )

    # Pre-calculate drive target path string for header stamping
    resolved_root = drive_root or find_default_drive_root(primary_email=primary_drive_email)
    drive_target_path_str: Optional[str] = None
    existing_drive_sha: Optional[str] = None
    if resolved_root and resolved_root.is_dir():
        drive_file_cand = resolved_root / "FDE-Systems" / service_name / f"{service_name}_master_runbook_sre_architecture.md"
        drive_target_path_str = str(drive_file_cand)
        if drive_file_cand.is_file():
            try:
                existing_drive_sha = compute_sha256(drive_file_cand.read_bytes())
            except Exception:
                pass

    # 1. Generate runbook content
    content, file_sha = generate_runbook_content(
        target=service_name,
        repo_root=root,
        now_utc=cur_time,
        drive_mirror_path=drive_target_path_str,
    )

    # 2. Atomic write to local g3doc
    local_file = root / "g3doc" / f"{service_name}_master_runbook_sre_architecture.md"
    atomic_write_text(local_file, content)

    # 3. Update g3doc manifests so presubmit passes
    sync_g3doc_manifests(root, [service_name])

    # 4. Mirror to Google Drive
    drive_ok, final_drive_path, status_msg = mirror_to_drive(
        local_path=local_file,
        target_name=service_name,
        drive_root=drive_root,
        require_drive=require_drive,
        primary_email=primary_drive_email,
    )

    # MetaScuba alerting on SHA-256 update or offline failure
    filename = f"{service_name}_master_runbook_sre_architecture.md"
    if drive_ok and final_drive_path:
        # Check if SHA changed or new file created
        if existing_drive_sha != file_sha:
            alert_msg = f'🔄 Drive Hub Synced: {filename} (sha256={file_sha[:12]}) — Click "Sync with Google Drive" in NotebookLM'
            try:
                _emit_alert(
                    cl_id="DRIVE_HUB_SYNCED",
                    exit_code=0,
                    reason=alert_msg,
                    session_title="[tools] NotebookLM Drive Hub Sync",
                )
            except Exception as exc:
                sys.stderr.write(f"[notebook_drive_sync] Alert dispatch warning: {exc}\n")
    elif not drive_ok and require_drive:
        alert_msg = f'💥 Drive Hub Offline Fail-Closed: {service_name} primary Drive mount inaccessible: {status_msg}'
        try:
            _emit_alert(
                cl_id="DRIVE_HUB_OFFLINE",
                exit_code=2,
                reason=alert_msg,
                session_title="[tools] NotebookLM Drive Hub Offline",
            )
        except Exception as exc:
            sys.stderr.write(f"[notebook_drive_sync] Alert dispatch warning: {exc}\n")

    dur_ms = (time.monotonic_ns() - t0_ns) / 1_000_000.0
    master_sha = get_master_sha(root)

    if not drive_ok:
        exit_code = 2 if require_drive else 1
        return SyncReceipt(
            target_name=service_name,
            local_path=str(local_file),
            drive_path=final_drive_path,
            sha256=file_sha,
            master_sha=master_sha,
            exit_code=exit_code,
            status="FAIL_CLOSED" if exit_code == 2 else "MIRROR_FAILED",
            message=status_msg,
            timestamp_utc=ts_iso,
            duration_ms=round(dur_ms, 2),
        )

    return SyncReceipt(
        target_name=service_name,
        local_path=str(local_file),
        drive_path=final_drive_path,
        sha256=file_sha,
        master_sha=master_sha,
        exit_code=0,
        status="LOCAL_STAMPED_AND_DRIVE_SYNCED" if final_drive_path else "LOCAL_STAMPED_READY",
        message=status_msg,
        timestamp_utc=ts_iso,
        duration_ms=round(dur_ms, 2),
    )


def check_drift(
    targets: List[str],
    repo_root: Path,
    drive_root: Optional[Path] = None,
    primary_email: Optional[str] = None,
) -> Tuple[bool, List[str]]:
    """Checks for stale or drifted runbooks against canonical manifests.

    Returns:
        (is_drifted, drift_messages)
    """
    drifts: List[str] = []
    resolved_drive = drive_root or find_default_drive_root(primary_email=primary_email)

    for target in targets:
        local_file = repo_root / "g3doc" / f"{target}_master_runbook_sre_architecture.md"
        if not local_file.is_file():
            drifts.append(f"MISSING_RUNBOOK: g3doc/{local_file.name} does not exist.")
            continue

        local_content = local_file.read_text(encoding="utf-8")
        if SYNC_HEADER_START not in local_content and "LIFEOPS_NOTEBOOK_SYNC_START" not in local_content:
            drifts.append(f"UNSTAMPED_RUNBOOK: g3doc/{local_file.name} is missing deterministic sync header.")

        # Check Drive mirror parity (.md and .txt) if drive root is available
        if resolved_drive and resolved_drive.is_dir():
            drive_file_md = resolved_drive / "FDE-Systems" / target / f"{target}_master_runbook_sre_architecture.md"
            drive_file_txt = resolved_drive / "FDE-Systems" / target / f"{target}_master_runbook_sre_architecture.txt"

            local_sha = compute_sha256(local_content)

            if not drive_file_md.is_file():
                drifts.append(f"MISSING_DRIVE_MIRROR: Drive .md mirror missing for {target} at '{drive_file_md}'.")
            else:
                drive_sha_md = compute_sha256(drive_file_md.read_bytes())
                if local_sha != drive_sha_md:
                    drifts.append(
                        f"CONTENT_DRIFT: {target} local SHA-256 ({local_sha[:8]}) differs from Drive .md ({drive_sha_md[:8]})."
                    )

            if not drive_file_txt.is_file():
                drifts.append(f"MISSING_DRIVE_MIRROR: Drive .txt mirror missing for {target} at '{drive_file_txt}'.")
            else:
                drive_sha_txt = compute_sha256(drive_file_txt.read_bytes())
                if local_sha != drive_sha_txt:
                    drifts.append(
                        f"CONTENT_DRIFT: {target} local SHA-256 ({local_sha[:8]}) differs from Drive .txt ({drive_sha_txt[:8]})."
                    )

    return bool(drifts), drifts


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entrypoint for notebook_drive_sync."""
    parser = argparse.ArgumentParser(
        prog="notebook_drive_sync",
        description="Universal Service & Control-Plane Runbook Generator + Google Drive Mirror.",
    )
    group = parser.add_mutually_exclusive_group(required=False)
    group.add_argument("--service", type=str, help="Specific service or 'control_plane' to sync.")
    group.add_argument("--all", action="store_true", help="Sync control_plane AND all services.")

    parser.add_argument("--drive-root", type=str, default=None, help="Explicit Google Drive root directory.")
    parser.add_argument(
        "--primary-drive-email",
        type=str,
        default=None,
        help="Canonical Primary Google Drive Hub email (defaults to Keychain com.fde.piper.gdrive.hub_email or tuli@vanquishnutrition.com)",
    )
    parser.add_argument(
        "--require-drive",
        action="store_true",
        help="Fail-closed with Exit 2 if Google Drive root is not accessible.",
    )
    parser.add_argument(
        "--check",
        "--verify-drift",
        action="store_true",
        help="Check for drift without writing (Exit 1 on drift, Exit 0 on clean).",
    )
    parser.add_argument("--repo-root", type=str, default=None, help="Root directory of the monorepo.")
    parser.add_argument("--channel", type=str, default=None, help="Explicit Slack alert channel.")
    parser.add_argument(
        "--require-routing-config",
        action="store_true",
        help="Fail closed (Exit 2) if Slack routing config or Keychain channel is missing.",
    )
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON receipt.")

    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root).resolve() if args.repo_root else Path(__file__).resolve().parent.parent
    drive_root = Path(args.drive_root).expanduser().resolve() if args.drive_root else None

    # Resolve target list
    if args.service:
        clean_service = args.service.strip()
        if not _SERVICE_NAME_RE.match(clean_service):
            err_msg = f"INVALID_SERVICE_NAME: {clean_service!r}"
            if args.json:
                print(json.dumps({"exit_code": 2, "status": "FAIL_CLOSED", "message": err_msg}, indent=2))
            else:
                print(f"SYNC_FAILED: {err_msg}", file=sys.stderr)
            return 2
        targets = [clean_service]
    elif args.all or not args.service:
        targets = list_all_targets(repo_root)

    # Drift check mode
    if getattr(args, "check", False):
        is_drifted, drift_msgs = check_drift(targets, repo_root, drive_root, primary_email=args.primary_drive_email)
        if is_drifted:
            if args.json:
                print(json.dumps({"drift_detected": True, "violations": drift_msgs}, indent=2))
            else:
                print(f"[NOTEBOOK_DRIVE_SYNC] ❌ Drift detected across {len(drift_msgs)} targets (Exit Code 1):")
                for msg in drift_msgs:
                    print(f"  • {msg}")
            return 1
        if args.json:
            print(json.dumps({"drift_detected": False, "targets_checked": targets}, indent=2))
        else:
            print(f"[NOTEBOOK_DRIVE_SYNC] 🟢 Zero drift detected across {len(targets)} targets (Exit Code 0).")
        return 0

    # Synchronization mode
    receipts: List[SyncReceipt] = []
    overall_exit = 0

    for target in targets:
        receipt = sync_service_runbook(
            service_name=target,
            repo_root=repo_root,
            drive_root=drive_root,
            require_drive=args.require_drive,
            primary_drive_email=args.primary_drive_email,
            channel=args.channel,
            require_routing_config=args.require_routing_config,
        )
        receipts.append(receipt)
        if receipt.exit_code != 0 and overall_exit == 0:
            overall_exit = receipt.exit_code

    if args.json:
        print(json.dumps([r.to_dict() for r in receipts], indent=2))
    else:
        for r in receipts:
            if r.exit_code == 0:
                print(f"LOCAL_STAMPED_AND_DRIVE_SYNCED: {r.target_name} (SHA-256: {r.sha256[:12]})")
                if r.drive_path:
                    print(f"  Drive Mirror: {r.drive_path}")
            else:
                print(f"SYNC_FAILED: {r.target_name} ({r.status}) - {r.message}", file=sys.stderr)

    return overall_exit


if __name__ == "__main__":
    sys.exit(main())
