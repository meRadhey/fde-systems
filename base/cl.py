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


def _collect_known_cl_ids(root: Path) -> set[str]:
    """Collects all CL IDs across active and submitted operations."""
    known: set[str] = set()
    cl_base = root / ".agents" / "cl"
    if cl_base.is_dir():
        for item in cl_base.iterdir():
            if item.is_dir():
                known.add(item.name)
                meta_p = item / "metadata.json"
                if meta_p.is_file():
                    try:
                        data = json.loads(meta_p.read_text(encoding="utf-8"))
                        if isinstance(data, dict) and data.get("cl_id"):
                            known.add(str(data["cl_id"]).strip())
                    except (OSError, json.JSONDecodeError):
                        pass

    sess_file = root / ".citc" / "active_session.json"
    if sess_file.is_file():
        try:
            sess = json.loads(sess_file.read_text(encoding="utf-8"))
            if isinstance(sess, dict):
                if sess.get("cl_id"):
                    known.add(str(sess["cl_id"]).strip())
                leases = sess.get("cl_unlock_leases")
                if isinstance(leases, dict):
                    for k in leases:
                        known.add(str(k).strip())
        except (OSError, json.JSONDecodeError):
            pass

    citc_dir = root / ".citc"
    if citc_dir.is_dir():
        for wt in citc_dir.iterdir():
            if wt.is_dir() and wt.name.startswith("stream_cl_"):
                known.add("CL_" + wt.name[len("stream_cl_"):])
    return known


def check_cl_id_collisions(repo_root: Optional[str | Path] = None) -> List[str]:
    """Detects duplicate or collided cl_id entries across active and submitted operations."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    errors: List[str] = []
    seen_cl_ids: Dict[str, str] = {}
    submitted_ids: set[str] = set()

    cl_base = root / ".agents" / "cl"
    if cl_base.is_dir():
        for item in sorted(cl_base.iterdir()):
            if not item.is_dir():
                continue
            meta_p = item / "metadata.json"
            if not meta_p.is_file():
                continue
            try:
                data = json.loads(meta_p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                errors.append(f"CL_METADATA_CORRUPT: {meta_p}: {exc}")
                continue
            if not isinstance(data, dict):
                continue
            cid = str(data.get("cl_id") or "").strip()
            if not cid:
                errors.append(f"CL_ID_COLLISION: missing cl_id in {meta_p}")
                continue
            if cid != item.name:
                errors.append(
                    f"CL_ID_COLLISION: directory '{item.name}' does not match metadata cl_id '{cid}'"
                )
            if cid in seen_cl_ids:
                errors.append(
                    f"CL_ID_COLLISION: duplicate cl_id '{cid}' in {item.name} and {seen_cl_ids[cid]}"
                )
            else:
                seen_cl_ids[cid] = item.name
            if data.get("status") == "SUBMITTED":
                submitted_ids.add(cid)

    sess_file = root / ".citc" / "active_session.json"
    if sess_file.is_file():
        try:
            sess = json.loads(sess_file.read_text(encoding="utf-8"))
            if isinstance(sess, dict):
                active_cid = str(sess.get("cl_id") or "").strip()
                if active_cid and sess.get("status") != "SUBMITTED" and active_cid in submitted_ids:
                    errors.append(
                        f"CL_ID_COLLISION: active session references already-SUBMITTED cl_id '{active_cid}'"
                    )
        except (OSError, json.JSONDecodeError):
            pass

    sessions_dir = root / ".citc" / "sessions"
    if sessions_dir.is_dir():
        session_cl_owners: Dict[str, str] = {}
        for s_file in sorted(sessions_dir.glob("*.json")):
            try:
                s_data = json.loads(s_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(s_data, dict):
                continue
            scid = str(s_data.get("cl_id") or "").strip()
            if not scid or s_data.get("status") == "SUBMITTED":
                continue
            if scid in submitted_ids:
                errors.append(
                    f"CL_ID_COLLISION: session '{s_file.name}' references already-SUBMITTED cl_id '{scid}'"
                )
            elif scid in session_cl_owners:
                errors.append(
                    f"CL_ID_COLLISION: duplicate active cl_id '{scid}' across {session_cl_owners[scid]} and {s_file.name}"
                )
            else:
                session_cl_owners[scid] = s_file.name

    citc_dir = root / ".citc"
    if citc_dir.is_dir():
        for wt in sorted(citc_dir.iterdir()):
            if wt.is_dir() and wt.name.startswith("stream_cl_"):
                wt_cid = "CL_" + wt.name[len("stream_cl_"):]
                if wt_cid in submitted_ids:
                    errors.append(
                        f"CL_ID_COLLISION: active worktree '{wt.name}' collides with SUBMITTED cl_id '{wt_cid}'"
                    )

    return errors


def create_cl(
    description: str,
    repo_root: Optional[str | Path] = None,
    author: Optional[str] = None,
    parent_sha: Optional[str] = None,
    workspace_dir: Optional[str] = None,
    stream_name: Optional[str] = None,
    cl_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Allocates an immutable CL ID and creates .agents/cl/<cl_id>/metadata.json."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    cl_date = datetime.now(timezone.utc).strftime("%Y%m%d")
    random_hash = uuid.uuid4().hex[:8]
    resolved_cl_id = (cl_id or f"CL_{cl_date}_{random_hash}").strip()

    known_ids = _collect_known_cl_ids(root)
    cl_dir = root / ".agents" / "cl" / resolved_cl_id
    if resolved_cl_id in known_ids or cl_dir.exists():
        raise ValueError(
            f"CL_ID_COLLISION: duplicate cl_id '{resolved_cl_id}' across active/submitted operations"
        )

    author = author or get_default_author(root)
    parent_sha = parent_sha or get_head_sha(root)

    cl_dir.mkdir(parents=True, exist_ok=True)

    metadata = CLMetadata(
        cl_id=resolved_cl_id,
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
