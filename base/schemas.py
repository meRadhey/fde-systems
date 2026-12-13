"""Strict Pydantic v2 schemas for the 24-Lock Hermetic Air-Gap Control Plane."""
from __future__ import annotations

import ast
import fcntl
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class IntentContract(_StrictModel):
    cl_id: str
    service: str = "infra"
    change_type: Literal["FEAT", "FIX", "HARDEN", "HOTFIX", "PERF", "AUDIT", "DOCS"] = "HARDEN"
    allowed_paths: list[str] = Field(default_factory=list)
    target_paths: list[str] = Field(default_factory=list)
    test_paths: list[str] = Field(default_factory=list)
    tier2_human_gate: bool = False

    @property
    def intent_sha256(self) -> str:
        payload = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class RedProofContract(_StrictModel):
    cl_id: str
    test_file: str
    test_sha256: str
    exit_code: Literal[1]
    summary: str = ""


class GateReceipt(_StrictModel):
    gate: str
    exit_code: Literal[0, 1, 2]
    result: Literal["PASSED", "FAILED", "FATAL_ABORT"]
    details: dict[str, Any] = Field(default_factory=dict)


class CostMatrix(_StrictModel):
    max_heal_budget_usd: float = 2.0
    spent_usd: float = 0.0

    def is_exhausted(self) -> bool:
        return self.spent_usd >= self.max_heal_budget_usd

    def exit_code_on_breach(self) -> Literal[0, 2]:
        return 2 if self.is_exhausted() else 0


class TopoNode(_StrictModel):
    layer: int
    path: str
    bytes: int
    sha256: str


class TopoAttestation(_StrictModel):
    cl_id: str = "CL_20261213_airgap24"
    root_sha256: str
    nodes: list[TopoNode]


class RedProofReceipt(_StrictModel):
    cl_id: str
    intent_sha256: str
    test_path: str
    assertion_ast_hashes: list[str]
    exit_code: Literal[1]
    receipt_sha256: str


class GreenSealReceipt(_StrictModel):
    cl_id: str
    prev_receipt_sha256: str
    tree_sha256: str
    exit_code: Literal[0]
    receipt_sha256: str


def validate_scope_paths(contract: IntentContract, paths: list[str]) -> int:
    allowed = set(contract.allowed_paths) | set(contract.target_paths) | set(contract.test_paths)
    for p in paths:
        if p not in allowed:
            return 2
    return 0


def compute_tree_sha256(root: Path, rel_paths: list[str]) -> str:
    h = hashlib.sha256()
    for rel in sorted(rel_paths):
        p = root / rel
        h.update(rel.encode("utf-8"))
        if p.exists():
            h.update(p.read_bytes())
    return h.hexdigest()


def extract_assertion_ast_hashes(source: str) -> list[str]:
    tree = ast.parse(source)
    hashes: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            dumped = ast.dump(node, include_attributes=False)
            hashes.append(hashlib.sha256(dumped.encode("utf-8")).hexdigest())
    return hashes


def verify_assertion_ast_lock(source: str, pinned_hashes: list[str]) -> int:
    current = set(extract_assertion_ast_hashes(source))
    return 0 if all(h in current for h in pinned_hashes) else 1


def acquire_single_writer_lock(lock_path: Path) -> int:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise
    return fd


def is_valid_red_failure(output: str) -> bool:
    blocked_markers = ("SocketBlockedError", "ambient network blocked", "SyntaxError", "0 tests collected")
    return not any(marker in output for marker in blocked_markers)


def verify_idempotency_hash(pre_sha256: str, post_sha256: str) -> int:
    return 0 if pre_sha256 == post_sha256 else 1
