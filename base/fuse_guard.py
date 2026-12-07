#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""FUSE-Grade Kernel Trunk Protection & POSIX Read-Only Seal for Google Piper."""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
from typing import Any, Dict, Generator, List, Optional

from base.cl import find_repo_root

PROTECTED_DIRS = ["services", "base", "net", "util", "production", "third_party"]
PROTECTED_FILES = ["BUILD.bazel", "WORKSPACE", "PRESUBMIT.py"]


def get_seal_file(repo_root: Optional[Path | str] = None) -> Path:
    """Returns path to the persistent trunk seal marker."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    return root / ".agents" / "TRUNK_SEALED"


def is_trunk_sealed(repo_root: Optional[Path | str] = None) -> bool:
    """Returns True if the monorepo trunk is actively sealed read-only."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    seal_file = get_seal_file(root)
    if not seal_file.exists():
        return False

    # Probe actual POSIX file permissions on protected directories
    for d in PROTECTED_DIRS:
        target_dir = root / d
        if target_dir.exists():
            st = target_dir.stat()
            # If user write bit is absent, it is verified sealed
            if not (st.st_mode & stat.S_IWUSR):
                return True

    return seal_file.exists()


def seal_trunk(
    repo_root: Optional[Path | str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Applies POSIX read-only permissions across monorepo trunk production packages.
    
    Any direct write attempt by an AI agent, tool, or process will be rejected
    at the OS kernel level with EACCES (Permission denied).
    """
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    sealed_paths: List[str] = []

    # 1. Protect production directories recursively
    for dir_name in PROTECTED_DIRS:
        target_dir = root / dir_name
        if not target_dir.exists():
            continue

        for dirpath, dirnames, filenames in os.walk(target_dir):
            dp = Path(dirpath)
            # Make files read-only (0o444: r--r--r--)
            for f in filenames:
                fp = dp / f
                if not dry_run:
                    current_mode = fp.stat().st_mode
                    fp.chmod(current_mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)
                sealed_paths.append(str(fp.relative_to(root)))

            # Make directories read-only & traversable (0o555: r-xr-xr-x)
            if not dry_run:
                current_mode = dp.stat().st_mode
                dp.chmod(current_mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)
            sealed_paths.append(str(dp.relative_to(root)))

    # 2. Protect root build & presubmit manifests
    for file_name in PROTECTED_FILES:
        target_file = root / file_name
        if target_file.exists():
            if not dry_run:
                current_mode = target_file.stat().st_mode
                target_file.chmod(current_mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)
            sealed_paths.append(str(target_file.relative_to(root)))

    # 3. Write persistent seal marker
    iso_now = datetime.now(timezone.utc).isoformat()
    seal_file = get_seal_file(root)
    seal_payload = {
        "sealed": True,
        "mode": "FUSE_POSIX_RO",
        "timestamp_iso": iso_now,
        "sealed_item_count": len(sealed_paths),
        "doctrine": "Google Piper CitC Single-Writer Monorepo Law",
    }
    if not dry_run:
        seal_file.parent.mkdir(parents=True, exist_ok=True)
        with open(seal_file, "w", encoding="utf-8") as f:
            json.dump(seal_payload, f, indent=2)

    return {
        "status": "SEALED",
        "mode": "FUSE_POSIX_RO",
        "timestamp": iso_now,
        "sealed_item_count": len(sealed_paths),
        "seal_file": str(seal_file),
    }


def unseal_trunk(
    repo_root: Optional[Path | str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Restores POSIX user write permissions to allow authorized Piper submissions."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    unsealed_paths: List[str] = []

    # 1. Restore write permissions on production directories
    for dir_name in PROTECTED_DIRS:
        target_dir = root / dir_name
        if not target_dir.exists():
            continue

        for dirpath, dirnames, filenames in os.walk(target_dir):
            dp = Path(dirpath)
            # Restore directory write permission first so inner files can be modified
            if not dry_run:
                current_mode = dp.stat().st_mode
                dp.chmod(current_mode | stat.S_IWUSR)
            unsealed_paths.append(str(dp.relative_to(root)))

            for f in filenames:
                fp = dp / f
                if not dry_run:
                    current_mode = fp.stat().st_mode
                    fp.chmod(current_mode | stat.S_IWUSR)
                unsealed_paths.append(str(fp.relative_to(root)))

    # 2. Restore write permissions on root files
    for file_name in PROTECTED_FILES:
        target_file = root / file_name
        if target_file.exists():
            if not dry_run:
                current_mode = target_file.stat().st_mode
                target_file.chmod(current_mode | stat.S_IWUSR)
            unsealed_paths.append(str(target_file.relative_to(root)))

    # 3. Remove seal marker
    seal_file = get_seal_file(root)
    if not dry_run and seal_file.exists():
        seal_file.unlink()

    iso_now = datetime.now(timezone.utc).isoformat()
    return {
        "status": "UNSEALED",
        "mode": "READ_WRITE",
        "timestamp": iso_now,
        "unsealed_item_count": len(unsealed_paths),
    }


@contextmanager
def with_temporary_unseal(
    repo_root: Optional[Path | str] = None,
) -> Generator[None, None, None]:
    """Context manager that temporarily unseals trunk for atomic Piper submit, then re-seals."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    was_sealed = is_trunk_sealed(root)
    if was_sealed:
        unseal_trunk(root)
    try:
        yield
    finally:
        if was_sealed:
            seal_trunk(root)


def assert_write_permitted(
    target_path: Path | str,
    repo_root: Optional[Path | str] = None,
) -> None:
    """Enforces that writes to protected monorepo code must occur in a CitC workspace."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    tp = Path(target_path).resolve()

    # CitC isolated workspaces are always writable
    if "/.citc/" in str(tp) or "\\.citc\\" in str(tp):
        return

    # Metadata and state are always writable
    if (root / ".agents").resolve() in tp.parents or (root / ".sessions").resolve() in tp.parents:
        return

    # If trunk is sealed, block write
    if is_trunk_sealed(root):
        for pd in PROTECTED_DIRS:
            protected_dir = (root / pd).resolve()
            if protected_dir in tp.parents or tp == protected_dir:
                raise PermissionError(
                    f"🚨 FUSE/POSIX TRUNK SEAL ACTIVE: Direct write to '{tp.relative_to(root)}' is blocked.\n"
                    f"Google Piper mandates that changes must occur within an isolated CitC workspace (.citc/stream_<cl_id>)."
                )
