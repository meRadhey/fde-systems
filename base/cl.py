#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Immutable CL Allocator & Patchset Ledger for Google Canonical Piper Engine."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
from typing import Any, Dict, List, Optional
import uuid

from pydantic import BaseModel, Field

VALID_STATUSES = {"DRAFT", "TAP_PASSED", "CRITIQUE_APPROVED", "SUBMITTED", "REVERTED", "CANARY_FAILED"}


class PatchsetRecord(BaseModel):
    patchset_num: int
    diff_file: str
    sha256: str
    created_at: str
    files_changed: List[str] = Field(default_factory=list)
    insertions: int = 0
    deletions: int = 0


class CLMetadata(BaseModel):
    cl_id: str
    description: str
    author: str
    status: str
    created_at: str
    parent_sha: str
    workspace_dir: Optional[str] = None
    stream_name: Optional[str] = None
    patchsets: List[PatchsetRecord] = Field(default_factory=list)


def _clean_git_env() -> Dict[str, str]:
    """Sanitizes environment by removing leaked git hook environment variables."""
    env = os.environ.copy()
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_PREFIX"):
        env.pop(var, None)
    return env


def find_repo_root(start_path: Optional[str | Path] = None) -> Path:
    """Walks up from start_path to find repository root with .git directory.
    
    If invoked from inside a .citc worktree, canonical repo root is the parent of .citc.
    """
    current = Path(start_path or Path.cwd()).resolve()
    if ".citc" in current.parts:
        idx = current.parts.index(".citc")
        return Path(*current.parts[:idx])
    for p in [current, *current.parents]:
        if (p / ".git").exists():
            return p
    return current


def get_default_author(repo_root: Optional[Path] = None) -> str:
    """Gets default author from git config or fallback."""
    root = repo_root or find_repo_root()
    try:
        res = subprocess.run(
            ["git", "config", "user.email"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
            env=_clean_git_env(),
        )
        email = res.stdout.strip()
        if email:
            return email
    except Exception:
        pass
    return "vishaltuli@local"


def get_head_sha(repo_root: Optional[Path] = None) -> str:
    """Gets current HEAD commit SHA."""
    root = repo_root or find_repo_root()
    try:
        res = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
            env=_clean_git_env(),
        )
        return res.stdout.strip()
    except Exception:
        return "0000000000000000000000000000000000000000"


def create_cl(
    description: str,
    repo_root: Optional[str | Path] = None,
    author: Optional[str] = None,
    parent_sha: Optional[str] = None,
    workspace_dir: Optional[str] = None,
    stream_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Allocates an immutable CL ID and creates .agents/cl/<cl_id>/metadata.json."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    cl_date = datetime.now(timezone.utc).strftime("%Y%m%d")
    random_hash = uuid.uuid4().hex[:8]
    cl_id = f"CL_{cl_date}_{random_hash}"

    author = author or get_default_author(root)
    parent_sha = parent_sha or get_head_sha(root)

    cl_dir = root / ".agents" / "cl" / cl_id
    cl_dir.mkdir(parents=True, exist_ok=True)

    metadata = CLMetadata(
        cl_id=cl_id,
        description=description,
        author=author,
        status="DRAFT",
        created_at=datetime.now(timezone.utc).isoformat(),
        parent_sha=parent_sha,
        workspace_dir=str(workspace_dir) if workspace_dir else None,
        stream_name=stream_name,
        patchsets=[],
    )

    metadata_path = cl_dir / "metadata.json"
    with open(metadata_path, "w", encoding="utf-8") as f:
        f.write(metadata.model_dump_json(indent=2))

    return metadata.model_dump()


def record_patchset(cl_id: str, repo_root: Optional[str | Path] = None) -> Dict[str, Any]:
    """Captures git diff against parent_sha as patchset_<N>.diff with sha256 checksum."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    cl_dir = root / ".agents" / "cl" / cl_id
    metadata_path = cl_dir / "metadata.json"
    if not metadata_path.exists():
        canonical_root = find_repo_root(root)
        alt_dir = canonical_root / ".agents" / "cl" / cl_id
        if (alt_dir / "metadata.json").exists():
            cl_dir = alt_dir
            metadata_path = alt_dir / "metadata.json"
        else:
            raise FileNotFoundError(f"CL {cl_id} metadata not found at {metadata_path}")

    with open(metadata_path, "r", encoding="utf-8") as f:
        meta_dict = json.load(f)
    cl_meta = CLMetadata.model_validate(meta_dict)

    patchset_num = len(cl_meta.patchsets) + 1
    diff_filename = f"patchset_{patchset_num}.diff"
    diff_file_path = cl_dir / diff_filename

    # Capture diff against parent_sha (or stream range)
    diff_target = [f"{cl_meta.parent_sha}..{cl_meta.stream_name}"] if cl_meta.stream_name and cl_meta.stream_name != "master" else [cl_meta.parent_sha]
    cmd = ["git", "diff"] + diff_target
    diff_res = subprocess.run(cmd, cwd=root, capture_output=True, text=True, check=False, env=_clean_git_env())
    diff_content = diff_res.stdout

    diff_bytes = diff_content.encode("utf-8")
    sha256_hash = hashlib.sha256(diff_bytes).hexdigest()

    with open(diff_file_path, "wb") as f:
        f.write(diff_bytes)

    # Capture changed files
    name_cmd = ["git", "diff", "--name-only"] + diff_target
    name_res = subprocess.run(name_cmd, cwd=root, capture_output=True, text=True, check=False, env=_clean_git_env())
    files_changed = [line.strip() for line in name_res.stdout.splitlines() if line.strip()]

    # Parse insertions and deletions
    stat_cmd = ["git", "diff", "--numstat"] + diff_target
    stat_res = subprocess.run(stat_cmd, cwd=root, capture_output=True, text=True, check=False, env=_clean_git_env())
    insertions = 0
    deletions = 0
    for line in stat_res.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            try:
                insertions += int(parts[0]) if parts[0] != "-" else 0
                deletions += int(parts[1]) if parts[1] != "-" else 0
            except ValueError:
                pass

    patchset = PatchsetRecord(
        patchset_num=patchset_num,
        diff_file=diff_filename,
        sha256=sha256_hash,
        created_at=datetime.now(timezone.utc).isoformat(),
        files_changed=files_changed,
        insertions=insertions,
        deletions=deletions,
    )

    cl_meta.patchsets.append(patchset)

    with open(metadata_path, "w", encoding="utf-8") as f:
        f.write(cl_meta.model_dump_json(indent=2))

    return patchset.model_dump()


def get_cl(cl_id: str, repo_root: Optional[str | Path] = None) -> Dict[str, Any]:
    """Retrieves CL metadata dictionary."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    metadata_path = root / ".agents" / "cl" / cl_id / "metadata.json"
    if not metadata_path.exists():
        canonical_root = find_repo_root(root)
        alt_path = canonical_root / ".agents" / "cl" / cl_id / "metadata.json"
        if alt_path.exists():
            metadata_path = alt_path
        else:
            raise FileNotFoundError(f"CL {cl_id} not found at {metadata_path}")
    with open(metadata_path, "r", encoding="utf-8") as f:
        return json.load(f)


def list_cls(repo_root: Optional[str | Path] = None) -> List[Dict[str, Any]]:
    """Lists all registered CLs."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    cl_base_dir = root / ".agents" / "cl"
    if not cl_base_dir.exists():
        canonical_root = find_repo_root(root)
        cl_base_dir = canonical_root / ".agents" / "cl"
        if not cl_base_dir.exists():
            return []
    cls = []
    for item in sorted(cl_base_dir.iterdir()):
        if item.is_dir():
            meta_path = item / "metadata.json"
            if meta_path.exists():
                try:
                    with open(meta_path, "r", encoding="utf-8") as f:
                        cls.append(json.load(f))
                except Exception:
                    pass
    return sorted(cls, key=lambda x: x.get("created_at", ""))


def update_status(cl_id: str, new_status: str, repo_root: Optional[str | Path] = None) -> Dict[str, Any]:
    """Updates CL status to one of DRAFT, TAP_PASSED, CRITIQUE_APPROVED, SUBMITTED."""
    if new_status not in VALID_STATUSES:
        raise ValueError(f"Invalid status '{new_status}'. Allowed: {sorted(VALID_STATUSES)}")
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    cl_dir = root / ".agents" / "cl" / cl_id
    metadata_path = cl_dir / "metadata.json"
    if not metadata_path.exists():
        canonical_root = find_repo_root(root)
        alt_dir = canonical_root / ".agents" / "cl" / cl_id
        if (alt_dir / "metadata.json").exists():
            cl_dir = alt_dir
            metadata_path = alt_dir / "metadata.json"
        else:
            raise FileNotFoundError(f"CL {cl_id} not found at {metadata_path}")

    with open(metadata_path, "r", encoding="utf-8") as f:
        meta_dict = json.load(f)

    meta_dict["status"] = new_status
    validated = CLMetadata.model_validate(meta_dict)
    with open(metadata_path, "w", encoding="utf-8") as f:
        f.write(validated.model_dump_json(indent=2))

    return validated.model_dump()
