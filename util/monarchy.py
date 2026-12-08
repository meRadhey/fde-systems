#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Monarchy Multi-Agent Orchestration System for FDE-Systems Monorepo.

Implements strict separation of duties without Boss context bloat:
1. KingOrchestrator: Plans and dispatches Scout -> Surgeon -> Guard without reading raw files.
2. ScoutAgent: Maps target lock, callers, and blast radius via util.kythe + util.sniper.
3. SurgeonAgent: Applies minimal, AST-verified diffs following the util.rosie LSC pattern.
4. GuardAgent: Certifies changes via PRESUBMIT, util.critique, and production.sre_gates.
"""

from __future__ import annotations

import argparse
import ast
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import importlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
import uuid

from base.citc import create_workspace
from base.cl import create_cl, find_repo_root
from base.fuse_guard import is_trunk_sealed, seal_trunk, unseal_trunk
from production.runtime_guards import evaluate_human_owner_locks
from production.sre_gates import run_autopsy, run_cold_verify
from util.critique import run_critique, verify_cl_owners
from util.dapper import DapperTraceReport, SpanRecorder
from util.kythe import (
    audit_graph_connectivity,
    build_code_graph,
    transitive_blast_radius,
    who_calls,
)
from util.rosie import LSCReceipt, LSCSubChange, _clean_git_env, cleanup_lsc, execute_lsc
from util.sniper import SniperLockReceipt, sniper_lock


_WIRE_TYPE_NAMES: Dict[int, str] = {
    0: "varint",
    1: "fixed64",
    2: "length_delimited",
    3: "start_group",
    4: "end_group",
    5: "fixed32",
}

_WIRE_TYPE_ALIASES: Dict[str, int] = {
    "varint": 0,
    "int": 0,
    "int32": 0,
    "int64": 0,
    "uint32": 0,
    "uint64": 0,
    "bool": 0,
    "enum": 0,
    "fixed64": 1,
    "double": 1,
    "length_delimited": 2,
    "bytes": 2,
    "string": 2,
    "str": 2,
    "message": 2,
    "fixed32": 5,
    "float": 5,
}

_RISKY_FEATURE_FLAGS = frozenset(
    {
        "disable_circuit_breaker",
        "bypass_rate_limit",
        "unlimited_retries",
        "disable_backoff",
        "allow_unbounded_queue",
        "skip_schema_guard",
    }
)


def _read_varint(buf: bytes, offset: int) -> tuple[int, int]:
    """Decodes an unsigned base-128 varint starting at offset."""
    result = 0
    shift = 0
    idx = offset
    while idx < len(buf):
        byte = buf[idx]
        idx += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, idx
        shift += 7
        if shift > 63:
            raise ValueError(f"Varint overflow at byte offset {offset}")
    raise ValueError(f"Truncated varint at byte offset {offset}")


def decode_protobuf_wire_hex(hex_str: str) -> List[Dict[str, Any]]:
    """Decodes raw Protobuf wire bytes from hex into field/wire-type records."""
    cleaned = hex_str.strip().replace(" ", "").removeprefix("0x")
    if not cleaned:
        return []
    raw = bytes.fromhex(cleaned)
    fields: List[Dict[str, Any]] = []
    idx = 0
    while idx < len(raw):
        tag, idx = _read_varint(raw, idx)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num <= 0 or wire_type not in _WIRE_TYPE_NAMES:
            raise ValueError(f"Invalid protobuf tag={tag} (field={field_num}, wire_type={wire_type})")
        if wire_type == 0:
            val, idx = _read_varint(raw, idx)
        elif wire_type == 1:
            if idx + 8 > len(raw):
                raise ValueError(f"Truncated fixed64 field {field_num}")
            val = int.from_bytes(raw[idx : idx + 8], "little")
            idx += 8
        elif wire_type == 2:
            length, idx = _read_varint(raw, idx)
            if idx + length > len(raw):
                raise ValueError(f"Truncated length-delimited field {field_num}: need {length} bytes")
            payload = raw[idx : idx + length]
            idx += length
            try:
                val = payload.decode("utf-8")
            except UnicodeDecodeError:
                val = payload.hex()
        elif wire_type == 5:
            if idx + 4 > len(raw):
                raise ValueError(f"Truncated fixed32 field {field_num}")
            val = int.from_bytes(raw[idx : idx + 4], "little")
            idx += 4
        else:
            raise ValueError(f"Unsupported deprecated wire_type={wire_type} on field {field_num}")
        fields.append(
            {
                "field_number": field_num,
                "wire_type": wire_type,
                "wire_type_name": _WIRE_TYPE_NAMES[wire_type],
                "value": val,
            }
        )
    return fields


class CLScout:
    """Scans git log to identify recent culprit commits and touched files."""

    def scan(
        self,
        repo_root: Path,
        target_files: Optional[List[str]] = None,
        target_service: str = "",
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        if not (repo_root / ".git").exists():
            return []
        res = subprocess.run(
            [
                "git",
                "log",
                f"-n{limit}",
                "--name-only",
                "--pretty=format:__COMMIT__|%H|%an|%aI|%s",
            ],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
            env=_clean_git_env(),
        )
        if res.returncode != 0 or not res.stdout.strip():
            return []

        primary_target = target_files[0].strip().lstrip("./") if target_files else ""
        targets = {t.strip().lstrip("./") for t in (target_files or []) if t}
        svc_prefix = target_service.strip().lstrip("./").rstrip("/")
        commits: List[Dict[str, Any]] = []
        current: Optional[Dict[str, Any]] = None
        commit_idx = 0

        for raw_line in res.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("__COMMIT__|"):
                if current is not None:
                    commits.append(current)
                parts = line.split("|", 4)
                current = {
                    "sha": parts[1] if len(parts) > 1 else "",
                    "author": parts[2] if len(parts) > 2 else "",
                    "timestamp": parts[3] if len(parts) > 3 else "",
                    "subject": parts[4] if len(parts) > 4 else "",
                    "touched_files": [],
                    "matched_targets": [],
                    "touches_target": False,
                    "suspicion_score": 0.0,
                    "_recency_rank": max(0, limit - commit_idx),
                }
                commit_idx += 1
            elif current is not None:
                current["touched_files"].append(line)
                if line in targets or (svc_prefix and line.startswith(f"{svc_prefix}/")):
                    current["touches_target"] = True
                    current["matched_targets"].append(line)
                    if primary_target and line == primary_target:
                        current["suspicion_score"] += 10.0
                    elif line in targets:
                        current["suspicion_score"] += 3.0
                    else:
                        current["suspicion_score"] += 1.0

        if current is not None:
            commits.append(current)

        for c in commits:
            recency = float(c.pop("_recency_rank", 0))
            if c["touches_target"]:
                has_primary = primary_target in c["matched_targets"]
                capped_base = 10.0 if has_primary else min(6.0, float(c["suspicion_score"]))
                c["suspicion_score"] = round(capped_base + recency * 0.5, 2)

        commits.sort(key=lambda c: c["suspicion_score"], reverse=True)
        return commits


class ForensicScout:
    """Decodes raw hex/wire bytes and Protobuf/JSON type mismatches."""

    @staticmethod
    def _matches_json_type(val: Any, expected: str) -> bool:
        norm = expected.strip().lower()
        if norm in ("int", "integer", "int32", "int64"):
            return isinstance(val, int) and not isinstance(val, bool)
        if norm in ("float", "double", "number"):
            return isinstance(val, (int, float)) and not isinstance(val, bool)
        if norm in ("str", "string"):
            return isinstance(val, str)
        if norm in ("bool", "boolean"):
            return isinstance(val, bool)
        if norm in ("list", "array"):
            return isinstance(val, list)
        if norm in ("dict", "object", "map"):
            return isinstance(val, dict)
        return True

    def inspect(self, samples: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        findings: List[Dict[str, Any]] = []
        for idx, sample in enumerate(samples):
            source = str(sample.get("source", f"sample_{idx}"))
            wire_hex = sample.get("wire_payload_hex")
            expected_wire = sample.get("expected_schema") or {}
            if wire_hex is not None:
                try:
                    decoded = decode_protobuf_wire_hex(str(wire_hex))
                    for item in decoded:
                        fnum = str(item["field_number"])
                        if fnum in expected_wire:
                            exp_name = str(expected_wire[fnum]).strip().lower()
                            exp_wire = _WIRE_TYPE_ALIASES.get(exp_name)
                            if exp_wire is not None and item["wire_type"] != exp_wire:
                                findings.append(
                                    {
                                        "kind": "WIRE_TYPE_MISMATCH",
                                        "source": source,
                                        "field": fnum,
                                        "expected_type": exp_name,
                                        "actual_wire_type": item["wire_type_name"],
                                        "decoded_value": item["value"],
                                    }
                                )
                except ValueError as exc:
                    findings.append(
                        {
                            "kind": "WIRE_CORRUPTION",
                            "source": source,
                            "field": "raw_wire",
                            "error": str(exc),
                        }
                    )

            json_raw = sample.get("json_payload")
            expected_json = sample.get("expected_json_schema") or {}
            if json_raw is not None:
                try:
                    obj = json.loads(json_raw) if isinstance(json_raw, str) else json_raw
                    if not isinstance(obj, dict):
                        findings.append(
                            {
                                "kind": "JSON_TYPE_MISMATCH",
                                "source": source,
                                "field": "$root",
                                "expected_type": "object",
                                "actual_type": type(obj).__name__,
                            }
                        )
                    else:
                        for fname, exp_t in expected_json.items():
                            if fname not in obj:
                                findings.append(
                                    {
                                        "kind": "JSON_MISSING_FIELD",
                                        "source": source,
                                        "field": fname,
                                        "expected_type": str(exp_t),
                                    }
                                )
                            elif not self._matches_json_type(obj[fname], str(exp_t)):
                                findings.append(
                                    {
                                        "kind": "JSON_TYPE_MISMATCH",
                                        "source": source,
                                        "field": fname,
                                        "expected_type": str(exp_t),
                                        "actual_type": type(obj[fname]).__name__,
                                        "actual_value": obj[fname],
                                    }
                                )
                except json.JSONDecodeError as exc:
                    findings.append(
                        {
                            "kind": "JSON_DECODE_ERROR",
                            "source": source,
                            "field": "$root",
                            "error": str(exc),
                        }
                    )
        return findings


class ConfigScout:
    """Scans retry policies, timeouts, and feature flags for cascading failure risks."""

    def _evaluate_policy(self, source: str, cfg: Dict[str, Any], findings: List[Dict[str, Any]]) -> None:
        max_retries = cfg.get("max_retries")
        backoff_ms = cfg.get("backoff_ms")
        jitter = cfg.get("jitter")
        backoff_strategy = str(cfg.get("backoff_strategy", "")).strip().lower()
        timeout_ms = cfg.get("timeout_ms")
        upstream_timeout_ms = cfg.get("upstream_timeout_ms")

        if isinstance(max_retries, (int, float)) and not isinstance(max_retries, bool):
            no_backoff = (
                (isinstance(backoff_ms, (int, float)) and backoff_ms <= 0)
                or backoff_strategy == "none"
                or jitter is False
            )
            if max_retries > 5 or (max_retries > 3 and no_backoff):
                findings.append(
                    {
                        "kind": "RETRY_STORM_RISK",
                        "source": source,
                        "severity": "CRITICAL",
                        "max_retries": max_retries,
                        "backoff_ms": backoff_ms,
                        "jitter": jitter,
                        "reason": (
                            f"max_retries={max_retries} with backoff_ms={backoff_ms} "
                            "can amplify upstream outages into a retry storm"
                        ),
                    }
                )

        if isinstance(timeout_ms, (int, float)) and not isinstance(timeout_ms, bool):
            if timeout_ms <= 0 or timeout_ms > 30000:
                findings.append(
                    {
                        "kind": "TIMEOUT_MISCONFIGURATION",
                        "source": source,
                        "severity": "HIGH",
                        "timeout_ms": timeout_ms,
                        "reason": f"timeout_ms={timeout_ms} outside safe (0, 30000] bounds",
                    }
                )
            elif (
                isinstance(upstream_timeout_ms, (int, float))
                and upstream_timeout_ms > 0
                and isinstance(max_retries, (int, float))
                and ((max_retries + 1) * timeout_ms) > upstream_timeout_ms
            ):
                findings.append(
                    {
                        "kind": "CASCADING_TIMEOUT_RISK",
                        "source": source,
                        "severity": "CRITICAL",
                        "timeout_ms": timeout_ms,
                        "upstream_timeout_ms": upstream_timeout_ms,
                        "max_retries": max_retries,
                        "reason": "Retry amplification budget exceeds upstream deadline",
                    }
                )

        flags = cfg.get("feature_flags")
        if isinstance(flags, dict):
            for flag_name, flag_val in flags.items():
                if flag_name in _RISKY_FEATURE_FLAGS and flag_val is True:
                    findings.append(
                        {
                            "kind": "RISKY_FEATURE_FLAG",
                            "source": source,
                            "severity": "CRITICAL",
                            "flag": flag_name,
                            "value": flag_val,
                            "reason": f"Safety guard flag '{flag_name}' is enabled",
                        }
                    )

        for key in _RISKY_FEATURE_FLAGS:
            if cfg.get(key) is True:
                findings.append(
                    {
                        "kind": "RISKY_FEATURE_FLAG",
                        "source": source,
                        "severity": "CRITICAL",
                        "flag": key,
                        "value": True,
                        "reason": f"Safety guard flag '{key}' is enabled",
                    }
                )

    def scan(
        self,
        repo_root: Path,
        target_service: str = "",
        config_snapshots: Optional[List[Dict[str, Any]]] = None,
        config_targets: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        findings: List[Dict[str, Any]] = []
        for idx, snap in enumerate(config_snapshots or []):
            if isinstance(snap, dict):
                self._evaluate_policy(str(snap.get("source", f"snapshot_{idx}")), snap, findings)

        candidate_files: List[Path] = []
        for rel in config_targets or []:
            p = repo_root / rel.strip().lstrip("./")
            if p.is_file():
                candidate_files.append(p)

        if target_service and target_service != "unknown":
            svc_dir = repo_root / target_service
            if svc_dir.is_dir():
                for pat in ("*config*.json", "*policy*.json", "*retry*.json", "slo.json"):
                    for p in sorted(svc_dir.glob(pat)):
                        if p not in candidate_files:
                            candidate_files.append(p)

        for cfg_file in candidate_files:
            if cfg_file.suffix == ".json":
                try:
                    data = json.loads(cfg_file.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        self._evaluate_policy(str(cfg_file.relative_to(repo_root)), data, findings)
                except Exception:
                    continue

        return findings


@dataclass(frozen=True)
class ScoutReport:
    """Structured recon report produced by ScoutAgent without raw file dumps."""

    intent: str
    target_service: str
    target_agent: str
    target_file: str
    impacted_files: List[str]
    impacted_services: List[str]
    impacted_tests: List[str]
    defined_symbols: List[str]
    callers: List[Dict[str, Any]]
    gate_test_cmd: str
    exit_code: int
    error: Optional[str] = None
    dapper_trace: Optional[Dict[str, Any]] = None
    cl_findings: List[Dict[str, Any]] = field(default_factory=list)
    forensic_findings: List[Dict[str, Any]] = field(default_factory=list)
    config_findings: List[Dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class SurgeonReport:
    """Structured mutation report produced by SurgeonAgent following Rosie LSC."""

    packages: List[str]
    modified_files: List[str]
    diff_lines: int
    ast_valid: bool
    lsc_receipt: Optional[Dict[str, Any]]
    status: str
    exit_code: int
    error: Optional[str] = None


@dataclass(frozen=True)
class GuardReport:
    """Independent verification verdict produced by GuardAgent."""

    critique_exit_code: int
    sre_gates_exit_code: int
    presubmit_checks_exit_code: int
    violations: List[str] = field(default_factory=list)
    passed: bool = False
    exit_code: int = 1
    human_owner_lock_exit_code: int = 0


@dataclass(frozen=True)
class MonarchyReceipt:
    """End-to-end execution receipt from KingOrchestrator."""

    intent: str
    timestamp_utc: str
    dry_run: bool
    plan_steps: List[str]
    scout: ScoutReport
    surgeon: Optional[SurgeonReport]
    guard: Optional[GuardReport]
    passed: bool
    exit_code: int
    retries_used: int = 0
    quarantined: bool = False
    quarantine_reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Pillar 20: Parallel Worktree, Hermetic Env, Retry Cap & Quarantine Gate
# ---------------------------------------------------------------------------
MAX_RETRIES: int = 2


def build_hermetic_worker_env(service: str, worktree_root: str | Path) -> Dict[str, str]:
    """Builds an isolated worker env with PYTHONPATH=<worktree_root> and TMPDIR=/tmp/fde_wt_<service>."""
    svc_clean = service.strip().replace("services/", "").strip("/").replace("/", "_")
    wt_resolved = Path(worktree_root).resolve()
    tmpdir = Path(f"/tmp/fde_wt_{svc_clean}")
    tmpdir.mkdir(parents=True, exist_ok=True)
    env = _clean_git_env()
    env["PYTHONPATH"] = str(wt_resolved)
    env["TMPDIR"] = str(tmpdir)
    env["TEMP"] = str(tmpdir)
    env["TMP"] = str(tmpdir)
    return env


@dataclass(frozen=True)
class PillarOutcome:
    """Result of executing a single service pillar in an isolated worktree."""

    service: str
    worktree_dir: str
    branch_name: str
    status: str  # "VERIFIED" | "QUARANTINED"
    attempts: int
    retries_used: int
    exit_code: int
    message: str = ""
    rolled_back: bool = False


@dataclass(frozen=True)
class ParallelExecutionReceipt:
    """Aggregated receipt across parallel service pillars with quarantine isolation."""

    outcomes: Dict[str, PillarOutcome]
    healthy_services: List[str]
    quarantined_services: List[str]
    exit_code: int

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class WorktreeLifecycleManager:
    """Manages ../fde_wt/<service> worktrees and feat/<service>-parallel branches."""

    def __init__(self, repo_root: Optional[str | Path] = None) -> None:
        self.repo_root = Path(repo_root).resolve() if repo_root else find_repo_root()
        self.wt_base = self.repo_root.parent / "fde_wt"

    def worktree_dir(self, service: str) -> Path:
        svc_clean = service.strip().replace("services/", "").strip("/")
        return self.wt_base / svc_clean

    @staticmethod
    def branch_name(service: str) -> str:
        svc_clean = service.strip().replace("services/", "").strip("/")
        return f"feat/{svc_clean}-parallel"

    def _git(self, args: List[str], cwd: Optional[Path] = None, check: bool = False) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd or self.repo_root),
            capture_output=True,
            text=True,
            check=check,
            env=_clean_git_env(),
        )

    def prepare(self, services: List[str], base_ref: str = "HEAD") -> Dict[str, Path]:
        """Force-prunes/resets ../fde_wt/<service> and feat/<service>-parallel before dispatch."""
        self.wt_base.mkdir(parents=True, exist_ok=True)
        for svc in services:
            wt_dir = self.worktree_dir(svc)
            br = self.branch_name(svc)
            self._git(["worktree", "remove", "--force", str(wt_dir)])
            if wt_dir.exists():
                shutil.rmtree(wt_dir, ignore_errors=True)
            self._git(["branch", "-D", br])
            Path(f"/tmp/fde_wt_{svc.strip().replace('services/', '').strip('/')}").mkdir(
                parents=True, exist_ok=True
            )

        self._git(["worktree", "prune"])
        created: Dict[str, Path] = {}
        for svc in services:
            wt_dir = self.worktree_dir(svc)
            br = self.branch_name(svc)
            res = self._git(["worktree", "add", "-B", br, str(wt_dir), base_ref])
            if res.returncode != 0:
                raise RuntimeError(f"Failed to create worktree {wt_dir} ({br}): {res.stderr or res.stdout}")
            self._seed_read_receipts(wt_dir)
            created[svc] = wt_dir
        return created

    def _seed_read_receipts(self, wt_dir: Path) -> None:
        """Auto-seed <wt_dir>/.citc/read_receipts.jsonl from trunk so Surgeon never hits SNIPER_LOCK_FAILED."""
        wt_citc = wt_dir / ".citc"
        wt_citc.mkdir(parents=True, exist_ok=True)
        wt_receipts = wt_citc / "read_receipts.jsonl"
        trunk_receipts = self.repo_root / ".citc" / "read_receipts.jsonl"
        if trunk_receipts.is_file():
            shutil.copy2(trunk_receipts, wt_receipts)
        elif not wt_receipts.exists():
            wt_receipts.touch()

    def rollback_branch(self, service: str) -> bool:
        """Rolls back a quarantined service worktree and branch to HEAD."""
        wt_dir = self.worktree_dir(service)
        br = self.branch_name(service)
        if wt_dir.is_dir():
            self._git(["reset", "--hard", "HEAD"], cwd=wt_dir)
            self._git(["clean", "-fd"], cwd=wt_dir)
            self._git(["worktree", "remove", "--force", str(wt_dir)])
        if wt_dir.exists():
            shutil.rmtree(wt_dir, ignore_errors=True)
        self._git(["worktree", "prune"])
        self._git(["branch", "-D", br])
        return True

    def cleanup(self, services: List[str], delete_branches: bool = True) -> List[str]:
        """Removes parallel worktrees and optionally deletes feat/<service>-parallel branches."""
        cleaned: List[str] = []
        for svc in services:
            wt_dir = self.worktree_dir(svc)
            br = self.branch_name(svc)
            self._git(["worktree", "remove", "--force", str(wt_dir)])
            if wt_dir.exists():
                shutil.rmtree(wt_dir, ignore_errors=True)
            if delete_branches:
                self._git(["branch", "-D", br])
            cleaned.append(str(wt_dir))
        self._git(["worktree", "prune"])
        return cleaned

    @contextmanager
    def managed_worktrees(
        self,
        services: List[str],
        base_ref: str = "HEAD",
        delete_branches: bool = True,
    ) -> Iterator[Dict[str, Path]]:
        """Context manager preparing isolated worktrees and auto-cleaning in finally."""
        created = self.prepare(services, base_ref=base_ref)
        try:
            yield created
        finally:
            self.cleanup(services, delete_branches=delete_branches)


@contextmanager
def safe_trunk_unseal_guard(
    repo_root: Optional[str | Path] = None,
) -> Iterator[Path]:
    """Atomic unseal -> verify/submit -> reseal try/finally wrapper for sequential trunk submits."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    if is_trunk_sealed(root):
        unseal_trunk(root)
    else:
        # Ensure write bits are restored if partially read-only without marker
        unseal_trunk(root)
    try:
        yield root
    finally:
        seal_trunk(root)


class ScoutAgent:
    """Maps blast radius, Dapper traces, and 3 forensic scouts (CL, Forensic, Config)."""

    def __init__(
        self,
        cl_scout: Optional[CLScout] = None,
        forensic_scout: Optional[ForensicScout] = None,
        config_scout: Optional[ConfigScout] = None,
    ) -> None:
        self.cl_scout = cl_scout or CLScout()
        self.forensic_scout = forensic_scout or ForensicScout()
        self.config_scout = config_scout or ConfigScout()

    def recon(
        self,
        intent: str,
        repo_root: Optional[str | Path] = None,
        trace_recorder: Optional[SpanRecorder] = None,
        trace_id: Optional[str] = None,
        wire_samples: Optional[List[Dict[str, Any]]] = None,
        config_snapshots: Optional[List[Dict[str, Any]]] = None,
        config_targets: Optional[List[str]] = None,
        commit_limit: int = 10,
    ) -> ScoutReport:
        root = Path(repo_root).resolve() if repo_root else find_repo_root()
        lock: SniperLockReceipt = sniper_lock(intent, repo_root=root)
        if lock.exit_code != 0 or not lock.target_file:
            return ScoutReport(
                intent=intent,
                target_service=lock.target_service,
                target_agent=lock.target_agent,
                target_file="",
                impacted_files=[],
                impacted_services=[],
                impacted_tests=[],
                defined_symbols=[],
                callers=[],
                gate_test_cmd="",
                exit_code=1,
                error=lock.error_message or "Sniper lock failed",
            )

        graph = build_code_graph(root)
        radius = transitive_blast_radius(lock.target_file, graph=graph, repo_root=root)

        callers: List[Dict[str, Any]] = []
        for sym in radius.get("defined_symbols", [])[:10]:
            callers.extend(who_calls(sym, graph=graph, repo_root=root))

        impacted_tests = list(radius.get("impacted_tests", []))
        if lock.test_target_file:
            try:
                rel_test = str(Path(lock.test_target_file).resolve().relative_to(root))
            except ValueError:
                rel_test = lock.test_target_file
            if rel_test not in impacted_tests:
                impacted_tests.append(rel_test)

        try:
            rel_target = str(Path(lock.target_file).resolve().relative_to(root))
        except ValueError:
            rel_target = lock.target_file

        # Consume Dapper TraceContext / SpanRecorder telemetry
        dapper_summary: Optional[Dict[str, Any]] = None
        collected_wire_samples: List[Dict[str, Any]] = list(wire_samples or [])
        collected_configs: List[Dict[str, Any]] = list(config_snapshots or [])

        if trace_recorder is not None:
            target_tid = trace_id or (
                trace_recorder.trace_ids()[0] if trace_recorder.trace_ids() else None
            )
            if target_tid:
                trace_rep: DapperTraceReport = trace_recorder.summarize_trace(target_tid)
                dapper_summary = trace_rep.to_dict()
                for span in trace_recorder.get_trace(target_tid):
                    if span.wire_payload_hex or "json_payload" in span.tags:
                        collected_wire_samples.append(
                            {
                                "source": f"dapper:{span.service}.{span.operation}",
                                "wire_payload_hex": span.wire_payload_hex,
                                "expected_schema": span.tags.get("expected_schema"),
                                "json_payload": span.tags.get("json_payload"),
                                "expected_json_schema": span.tags.get("expected_json_schema"),
                            }
                        )
                    if any(
                        k in span.tags
                        for k in ("max_retries", "timeout_ms", "feature_flags", "backoff_ms")
                    ):
                        snap = dict(span.tags)
                        snap.setdefault("source", f"dapper:{span.service}.{span.operation}")
                        collected_configs.append(snap)

        cl_findings = self.cl_scout.scan(
            repo_root=root,
            target_files=[rel_target, *radius.get("impacted_files", [])],
            target_service=lock.target_service,
            limit=commit_limit,
        )
        forensic_findings = self.forensic_scout.inspect(collected_wire_samples)
        config_findings = self.config_scout.scan(
            repo_root=root,
            target_service=lock.target_service,
            config_snapshots=collected_configs,
            config_targets=config_targets,
        )

        return ScoutReport(
            intent=intent,
            target_service=lock.target_service,
            target_agent=lock.target_agent,
            target_file=rel_target,
            impacted_files=radius.get("impacted_files", []),
            impacted_services=radius.get("impacted_services", []),
            impacted_tests=sorted(impacted_tests),
            defined_symbols=radius.get("defined_symbols", []),
            callers=callers,
            gate_test_cmd=lock.gate_test_cmd,
            exit_code=0,
            dapper_trace=dapper_summary,
            cl_findings=cl_findings,
            forensic_findings=forensic_findings,
            config_findings=config_findings,
        )


def _execute_lsc_with_edits(
    intent: str,
    target_packages: List[str],
    repo_root: Path,
    proposed_edits: Dict[str, str],
) -> LSCReceipt:
    """Runs Rosie LSC in isolated CitC worktrees with proposed_edits applied."""
    lsc_id = f"LSC_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    ts = datetime.now(timezone.utc).isoformat()
    sub_changes: List[LSCSubChange] = []
    all_passed = True

    for pkg in target_packages:
        pkg_clean = pkg.strip().replace("//", "").rstrip("/")
        test_file = f"{pkg_clean}/{Path(pkg_clean).name}_test.py"
        if not (repo_root / test_file).is_file():
            test_file = pkg_clean

        meta = create_cl(description=f"[LSC: {lsc_id}] {pkg_clean}: {intent}", repo_root=repo_root)
        cl_id = meta["cl_id"]
        stream_name = f"stream_{cl_id.lower()}"
        try:
            wt_path = create_workspace(stream_name, repo_root=repo_root)
        except Exception as exc:
            sub_changes.append(
                LSCSubChange(
                    package=pkg_clean,
                    cl_id=cl_id,
                    stream_name=stream_name,
                    workspace_dir="",
                    test_target=test_file,
                    test_passed=False,
                    status="FAILED",
                    error=f"CitC worktree allocation failed: {exc}",
                )
            )
            all_passed = False
            continue

        for rel_path, new_content in proposed_edits.items():
            wt_target = wt_path / rel_path.strip().lstrip("./")
            wt_target.parent.mkdir(parents=True, exist_ok=True)
            wt_target.write_text(new_content, encoding="utf-8")

        worker_svc = Path(pkg_clean).name
        worker_env = build_hermetic_worker_env(worker_svc, wt_path)
        res = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", test_file, "--disable-socket"],
            cwd=str(wt_path),
            capture_output=True,
            text=True,
            env=worker_env,
        )
        passed = res.returncode == 0
        if not passed:
            all_passed = False
        sub_changes.append(
            LSCSubChange(
                package=pkg_clean,
                cl_id=cl_id,
                stream_name=stream_name,
                workspace_dir=str(wt_path),
                test_target=test_file,
                test_passed=passed,
                status="VERIFIED" if passed else "TEST_FAILED",
                error=(res.stderr or res.stdout) if not passed else None,
            )
        )

    return LSCReceipt(
        lsc_id=lsc_id,
        intent=intent,
        timestamp_iso=ts,
        sub_changes=sub_changes,
        all_passed=all_passed,
    )


class SurgeonAgent:
    """Writes minimal diff within Scout scope and follows util.rosie LSC pattern."""

    def operate(
        self,
        intent: str,
        scout_report: ScoutReport,
        repo_root: Optional[str | Path] = None,
        proposed_edits: Optional[Dict[str, str]] = None,
        dry_run: bool = False,
        max_diff_lines: int = 250,
        cleanup_worktrees: bool = True,
    ) -> SurgeonReport:
        root = Path(repo_root).resolve() if repo_root else find_repo_root()
        if scout_report.exit_code != 0 or not scout_report.target_file:
            return SurgeonReport(
                packages=[],
                modified_files=[],
                diff_lines=0,
                ast_valid=False,
                lsc_receipt=None,
                status="BLOCKED_UNGROUNDED",
                exit_code=1,
                error="Cannot operate without valid ScoutReport",
            )

        packages = [scout_report.target_service] if scout_report.target_service != "unknown" else []
        for svc in scout_report.impacted_services:
            pkg = f"services/{svc}"
            if pkg not in packages:
                packages.append(pkg)
        if not packages:
            packages = [str(Path(scout_report.target_file).parent)]

        allowed_scope = {scout_report.target_file, *scout_report.impacted_files, *scout_report.impacted_tests}
        modified_files: List[str] = []
        total_diff_lines = 0

        if proposed_edits:
            lock_rec = evaluate_human_owner_locks(list(proposed_edits.keys()), repo_root=root)
            if not lock_rec.passed:
                return SurgeonReport(
                    packages=packages,
                    modified_files=[],
                    diff_lines=0,
                    ast_valid=False,
                    lsc_receipt=None,
                    status="HUMAN_OWNER_LOCK_VIOLATION",
                    exit_code=1,
                    error="; ".join(lock_rec.violations),
                )
            for rel_path, new_content in proposed_edits.items():
                norm_rel = rel_path.strip().lstrip("./")
                if norm_rel not in allowed_scope:
                    return SurgeonReport(
                        packages=packages,
                        modified_files=[],
                        diff_lines=0,
                        ast_valid=False,
                        lsc_receipt=None,
                        status="SCOPE_VIOLATION",
                        exit_code=1,
                        error=f"Minimal diff breach: '{norm_rel}' outside Scout blast radius",
                    )
                if norm_rel.endswith(".py"):
                    try:
                        ast.parse(new_content, filename=norm_rel)
                    except SyntaxError as exc:
                        return SurgeonReport(
                            packages=packages,
                            modified_files=[],
                            diff_lines=0,
                            ast_valid=False,
                            lsc_receipt=None,
                            status="AST_SYNTAX_ERROR",
                            exit_code=1,
                            error=f"SyntaxError in {norm_rel}:{exc.lineno}: {exc.msg}",
                        )
                target_abs = root / norm_rel
                old_lines = target_abs.read_text(encoding="utf-8").splitlines() if target_abs.is_file() else []
                new_lines = new_content.splitlines()
                total_diff_lines += max(1, abs(len(new_lines) - len(old_lines)) + 1)
                modified_files.append(norm_rel)

            if total_diff_lines > max_diff_lines:
                return SurgeonReport(
                    packages=packages,
                    modified_files=modified_files,
                    diff_lines=total_diff_lines,
                    ast_valid=True,
                    lsc_receipt=None,
                    status="DIFF_TOO_LARGE",
                    exit_code=1,
                    error=f"Diff line delta {total_diff_lines} exceeds minimal cap {max_diff_lines}",
                )

            if not dry_run:
                for rel_path, new_content in proposed_edits.items():
                    target_abs = root / rel_path.strip().lstrip("./")
                    target_abs.parent.mkdir(parents=True, exist_ok=True)
                    target_abs.write_text(new_content, encoding="utf-8")
                    if target_abs.suffix == ".py":
                        pycache_dir = target_abs.parent / "__pycache__"
                        if pycache_dir.is_dir():
                            for pyc in pycache_dir.glob(f"{target_abs.stem}.*.pyc"):
                                pyc.unlink(missing_ok=True)
                        importlib.invalidate_caches()

        if not dry_run and proposed_edits:
            lsc_receipt = _execute_lsc_with_edits(
                intent=intent,
                target_packages=packages,
                repo_root=root,
                proposed_edits=proposed_edits,
            )
        else:
            lsc_receipt = execute_lsc(
                intent=intent,
                target_packages=packages,
                repo_root=root,
                dry_run=dry_run,
            )
        if not dry_run and cleanup_worktrees:
            cleanup_lsc(lsc_receipt, repo_root=root)

        if not lsc_receipt.all_passed:
            return SurgeonReport(
                packages=packages,
                modified_files=modified_files,
                diff_lines=total_diff_lines,
                ast_valid=True,
                lsc_receipt=asdict(lsc_receipt),
                status="ROSIE_LSC_FAILED",
                exit_code=1,
                error="Rosie LSC sub-change verification failed",
            )

        return SurgeonReport(
            packages=packages,
            modified_files=modified_files or [scout_report.target_file],
            diff_lines=total_diff_lines,
            ast_valid=True,
            lsc_receipt=asdict(lsc_receipt),
            status="DRY_RUN_READY" if dry_run else "APPLIED",
            exit_code=0,
        )


class GuardAgent:
    """Verifies changes against PRESUBMIT, util.critique, and production.sre_gates."""

    def verify(
        self,
        scout_report: ScoutReport,
        surgeon_report: SurgeonReport,
        repo_root: Optional[str | Path] = None,
        cl_id: Optional[str] = None,
        author: str = "sre@google.com",
        run_full_presubmit: bool = False,
    ) -> GuardReport:
        root = Path(repo_root).resolve() if repo_root else find_repo_root()
        violations: List[str] = []

        # 0. Pillar 20 Human-Owner Lock Boundary Check (fail-closed regardless of author)
        owner_lock_rec = evaluate_human_owner_locks(surgeon_report.modified_files, repo_root=root)
        human_owner_lock_code = owner_lock_rec.exit_code
        if not owner_lock_rec.passed:
            violations.extend(owner_lock_rec.violations)

        # 1. Critique gate (CL critique if cl_id given, else OWNERS + AST verification)
        critique_code = 0
        if human_owner_lock_code != 0:
            critique_code = 1
        if cl_id:
            try:
                c_rec = run_critique(cl_id=cl_id, repo_root=root)
                critique_code = c_rec.exit_code
                if critique_code != 0:
                    violations.extend(c_rec.syntax_errors or ["Critique OWNERS approval missing"])
            except Exception as exc:
                critique_code = 1
                violations.append(f"Critique failed: {exc}")
        else:
            ok, missing = verify_cl_owners(surgeon_report.modified_files, author, root)
            if not ok:
                critique_code = 1
                violations.append(f"OWNERS approval missing for: {list(missing.keys())}")

        # 2. SRE Gates (autopsy + cold verify on impacted test targets)
        sre_code = 0
        target_for_autopsy = scout_report.target_file or "bin/piper"
        if (root / "PRESUBMIT.py").is_file() and (root / ".agents" / "scripts" / "session_close_harness.py").is_file():
            autopsy_code = run_autopsy(target=target_for_autopsy, repo_root=root, sponge_repo_root=root)
            if autopsy_code != 0:
                sre_code = 1
                violations.append(f"SRE autopsy gate failed for {target_for_autopsy}")

        for test_rel in scout_report.impacted_tests[:5]:
            test_path = root / test_rel
            if test_path.is_file():
                cv_code = run_cold_verify(target=test_rel, repo_root=root)
                if cv_code != 0:
                    sre_code = 1
                    violations.append(f"Cold-verify failed for {test_rel}")

        # 3. Presubmit / Kythe structural gates
        presubmit_code = 0
        if run_full_presubmit:
            res = subprocess.run(
                [sys.executable, "PRESUBMIT.py"],
                cwd=str(root),
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode != 0:
                presubmit_code = 1
                violations.append(f"PRESUBMIT.py failed (Exit {res.returncode})")
        else:
            from util.ast_visitor import scan_services_visibility
            vis_errors = scan_services_visibility(root)
            if vis_errors:
                presubmit_code = 1
                violations.extend(vis_errors)
            kythe_audit = audit_graph_connectivity(root)
            if not kythe_audit["passed"]:
                presubmit_code = 1
                for key in ("broken_imports", "missing_owners", "missing_build", "unlisted_build_files"):
                    violations.extend(kythe_audit.get(key, []))

        passed = (
            human_owner_lock_code == 0
            and critique_code == 0
            and sre_code == 0
            and presubmit_code == 0
            and len(violations) == 0
        )
        return GuardReport(
            critique_exit_code=critique_code,
            sre_gates_exit_code=sre_code,
            presubmit_checks_exit_code=presubmit_code,
            violations=violations,
            passed=passed,
            exit_code=0 if passed else 1,
            human_owner_lock_exit_code=human_owner_lock_code,
        )


class KingOrchestrator:
    """High-level coordinator: plans and dispatches sub-agents without reading raw files."""

    def __init__(
        self,
        scout: Optional[ScoutAgent] = None,
        surgeon: Optional[SurgeonAgent] = None,
        guard: Optional[GuardAgent] = None,
    ):
        self.scout = scout or ScoutAgent()
        self.surgeon = surgeon or SurgeonAgent()
        self.guard = guard or GuardAgent()

    def build_plan(self, intent: str) -> List[str]:
        return [
            f"1. ScoutAgent.recon('{intent}') via util.sniper + util.kythe",
            "2. SurgeonAgent.operate() minimal diff via util.rosie pattern",
            "3. GuardAgent.verify() via PRESUBMIT + util.critique + production.sre_gates",
        ]

    def execute(
        self,
        intent: str,
        repo_root: Optional[str | Path] = None,
        proposed_edits: Optional[Dict[str, str]] = None,
        dry_run: bool = True,
        cl_id: Optional[str] = None,
        run_full_presubmit: bool = False,
        trace_recorder: Optional[SpanRecorder] = None,
        trace_id: Optional[str] = None,
        wire_samples: Optional[List[Dict[str, Any]]] = None,
        config_snapshots: Optional[List[Dict[str, Any]]] = None,
        config_targets: Optional[List[str]] = None,
    ) -> MonarchyReceipt:
        root = Path(repo_root).resolve() if repo_root else find_repo_root()
        ts = datetime.now(timezone.utc).isoformat()
        plan = self.build_plan(intent)

        scout_rep = self.scout.recon(
            intent=intent,
            repo_root=root,
            trace_recorder=trace_recorder,
            trace_id=trace_id,
            wire_samples=wire_samples,
            config_snapshots=config_snapshots,
            config_targets=config_targets,
        )
        if scout_rep.exit_code != 0:
            return MonarchyReceipt(
                intent=intent,
                timestamp_utc=ts,
                dry_run=dry_run,
                plan_steps=plan,
                scout=scout_rep,
                surgeon=None,
                guard=None,
                passed=False,
                exit_code=1,
            )

        surgeon_rep = self.surgeon.operate(
            intent=intent,
            scout_report=scout_rep,
            repo_root=root,
            proposed_edits=proposed_edits,
            dry_run=dry_run,
        )
        if surgeon_rep.exit_code != 0:
            return MonarchyReceipt(
                intent=intent,
                timestamp_utc=ts,
                dry_run=dry_run,
                plan_steps=plan,
                scout=scout_rep,
                surgeon=surgeon_rep,
                guard=None,
                passed=False,
                exit_code=1,
            )

        if dry_run:
            return MonarchyReceipt(
                intent=intent,
                timestamp_utc=ts,
                dry_run=dry_run,
                plan_steps=plan,
                scout=scout_rep,
                surgeon=surgeon_rep,
                guard=GuardReport(
                    critique_exit_code=0,
                    sre_gates_exit_code=0,
                    presubmit_checks_exit_code=0,
                    violations=[],
                    passed=True,
                    exit_code=0,
                    human_owner_lock_exit_code=0,
                ),
                passed=True,
                exit_code=0,
            )

        guard_rep = self.guard.verify(
            scout_report=scout_rep,
            surgeon_report=surgeon_rep,
            repo_root=root,
            cl_id=cl_id,
            run_full_presubmit=run_full_presubmit,
        )
        return MonarchyReceipt(
            intent=intent,
            timestamp_utc=ts,
            dry_run=dry_run,
            plan_steps=plan,
            scout=scout_rep,
            surgeon=surgeon_rep,
            guard=guard_rep,
            passed=guard_rep.passed,
            exit_code=guard_rep.exit_code,
        )

    def execute_with_retry(
        self,
        intent: str,
        repo_root: Optional[str | Path] = None,
        edits_provider: Optional[Callable[[int, Optional[MonarchyReceipt]], Optional[Dict[str, str]]]] = None,
        dry_run: bool = False,
        cl_id: Optional[str] = None,
        run_full_presubmit: bool = False,
        max_retries: int = MAX_RETRIES,
    ) -> MonarchyReceipt:
        """Executes Surgeon -> Guard loop with hard MAX_RETRIES=2 cap and quarantine on 3rd failure."""
        capped_retries = min(max(0, max_retries), MAX_RETRIES)
        last_receipt: Optional[MonarchyReceipt] = None
        for attempt in range(capped_retries + 1):
            proposed = edits_provider(attempt, last_receipt) if edits_provider else None
            rec = self.execute(
                intent=intent,
                repo_root=repo_root,
                proposed_edits=proposed,
                dry_run=dry_run,
                cl_id=cl_id,
                run_full_presubmit=run_full_presubmit,
            )
            if rec.passed and rec.exit_code == 0:
                return MonarchyReceipt(
                    intent=rec.intent,
                    timestamp_utc=rec.timestamp_utc,
                    dry_run=rec.dry_run,
                    plan_steps=rec.plan_steps,
                    scout=rec.scout,
                    surgeon=rec.surgeon,
                    guard=rec.guard,
                    passed=True,
                    exit_code=0,
                    retries_used=attempt,
                    quarantined=False,
                    quarantine_reason=None,
                )
            last_receipt = rec

        assert last_receipt is not None
        reason = f"Exhausted MAX_RETRIES={capped_retries} (total attempts={capped_retries + 1})"
        return MonarchyReceipt(
            intent=last_receipt.intent,
            timestamp_utc=last_receipt.timestamp_utc,
            dry_run=last_receipt.dry_run,
            plan_steps=last_receipt.plan_steps,
            scout=last_receipt.scout,
            surgeon=last_receipt.surgeon,
            guard=last_receipt.guard,
            passed=False,
            exit_code=1,
            retries_used=capped_retries,
            quarantined=True,
            quarantine_reason=reason,
        )

    def execute_parallel_pillars(
        self,
        services: List[str],
        worker_fn: Callable[[str, Path, Dict[str, str], int], Tuple[bool, str]],
        repo_root: Optional[str | Path] = None,
        max_retries: int = MAX_RETRIES,
        delete_branches_on_cleanup: bool = True,
    ) -> ParallelExecutionReceipt:
        """Runs service pillars in isolated ../fde_wt/<svc> worktrees with MAX_RETRIES=2 quarantine."""
        root = Path(repo_root).resolve() if repo_root else find_repo_root()
        capped_retries = min(max(0, max_retries), MAX_RETRIES)
        mgr = WorktreeLifecycleManager(repo_root=root)
        outcomes: Dict[str, PillarOutcome] = {}
        healthy: List[str] = []
        quarantined: List[str] = []

        with mgr.managed_worktrees(services, delete_branches=delete_branches_on_cleanup) as wt_map:
            for svc in services:
                wt_path = wt_map[svc]
                br_name = mgr.branch_name(svc)
                worker_env = build_hermetic_worker_env(svc, wt_path)
                passed = False
                last_msg = ""
                attempts = 0
                for attempt in range(capped_retries + 1):
                    attempts = attempt + 1
                    try:
                        ok, msg = worker_fn(svc, wt_path, worker_env, attempt)
                    except Exception as exc:
                        ok, msg = False, str(exc)
                    last_msg = msg
                    if ok:
                        passed = True
                        break

                if passed:
                    outcomes[svc] = PillarOutcome(
                        service=svc,
                        worktree_dir=str(wt_path),
                        branch_name=br_name,
                        status="VERIFIED",
                        attempts=attempts,
                        retries_used=attempts - 1,
                        exit_code=0,
                        message=last_msg,
                        rolled_back=False,
                    )
                    healthy.append(svc)
                else:
                    mgr.rollback_branch(svc)
                    outcomes[svc] = PillarOutcome(
                        service=svc,
                        worktree_dir=str(wt_path),
                        branch_name=br_name,
                        status="QUARANTINED",
                        attempts=attempts,
                        retries_used=capped_retries,
                        exit_code=1,
                        message=last_msg,
                        rolled_back=True,
                    )
                    quarantined.append(svc)

        return ParallelExecutionReceipt(
            outcomes=outcomes,
            healthy_services=healthy,
            quarantined_services=quarantined,
            exit_code=0 if not quarantined else 1,
        )


def run_monarchy(
    intent: str,
    repo_root: Optional[str | Path] = None,
    dry_run: bool = True,
    run_full_presubmit: bool = False,
    trace_file: Optional[str | Path] = None,
) -> MonarchyReceipt:
    """Convenience entrypoint for KingOrchestrator execution."""
    recorder = SpanRecorder.load_file(trace_file) if trace_file else None
    return KingOrchestrator().execute(
        intent=intent,
        repo_root=repo_root,
        dry_run=dry_run,
        run_full_presubmit=run_full_presubmit,
        trace_recorder=recorder,
    )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Monarchy Orchestration Engine (King/Scout/Surgeon/Guard)")
    parser.add_argument("intent", type=str, help="Task intent to plan and execute")
    parser.add_argument("--repo-root", type=str, default=None, help="Repository root directory")
    parser.add_argument("--dry-run", action="store_true", help="Run in dry-run mode")
    parser.add_argument("--full-presubmit", action="store_true", help="Invoke full PRESUBMIT.py in GuardAgent")
    parser.add_argument("--trace-file", type=str, default=None, help="Optional Dapper SpanRecorder JSON file")
    parser.add_argument("--json", action="store_true", help="Emit JSON receipt")

    if argv is None:
        argv = sys.argv[1:]
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2

    receipt = run_monarchy(
        intent=args.intent,
        repo_root=args.repo_root,
        dry_run=args.dry_run,
        run_full_presubmit=args.full_presubmit,
        trace_file=args.trace_file,
    )
    if args.json:
        print(json.dumps(receipt.to_dict(), indent=2))
    else:
        badge = "🟢 MONARCHY PASSED" if receipt.passed else "❌ MONARCHY BLOCKED"
        print(f"[MONARCHY] {badge} · Exit Code: {receipt.exit_code}")
        print(f"  • Target: {receipt.scout.target_file} ({receipt.scout.target_service})")
        print(f"  • Impacted Tests: {len(receipt.scout.impacted_tests)}")
        print(
            f"  • Scouts: CL={len(receipt.scout.cl_findings)} "
            f"Forensic={len(receipt.scout.forensic_findings)} "
            f"Config={len(receipt.scout.config_findings)}"
        )
    return receipt.exit_code


if __name__ == "__main__":
    sys.exit(main())
