#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit tests for Immutable CL Allocator & Patchset Ledger."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import pytest

from base.cl import (
    create_cl,
    get_cl,
    list_cls,
    record_patchset,
    update_status,
)


@pytest.fixture
def temp_git_repo():
    """Initializes a temporary hermetic git repository."""
    clean_env = os.environ.copy()
    for v in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_PREFIX"):
        clean_env.pop(v, None)

    with tempfile.TemporaryDirectory() as tmpdir:
        repo_path = Path(tmpdir)
        subprocess.run(["git", "init", "-b", "master"], cwd=repo_path, check=True, capture_output=True, env=clean_env)
        subprocess.run(["git", "config", "user.name", "Test Author"], cwd=repo_path, check=True, capture_output=True, env=clean_env)
        subprocess.run(["git", "config", "user.email", "testauthor@local"], cwd=repo_path, check=True, capture_output=True, env=clean_env)

        # Initial commit
        initial_file = repo_path / "README.md"
        initial_file.write_text("# Initial Monorepo\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=repo_path, check=True, capture_output=True, env=clean_env)
        subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=repo_path, check=True, capture_output=True, env=clean_env)

        yield repo_path


def test_create_cl(temp_git_repo):
    cl_meta = create_cl(
        description="Add new feature",
        repo_root=temp_git_repo,
        author="testauthor@local",
    )

    cl_id = cl_meta["cl_id"]
    assert cl_id.startswith("CL_")
    assert cl_meta["description"] == "Add new feature"
    assert cl_meta["author"] == "testauthor@local"
    assert cl_meta["status"] == "DRAFT"
    assert cl_meta["patchsets"] == []

    meta_file = temp_git_repo / ".agents" / "cl" / cl_id / "metadata.json"
    assert meta_file.exists()


def test_record_patchset(temp_git_repo):
    cl_meta = create_cl(
        description="Feature with diff",
        repo_root=temp_git_repo,
        author="testauthor@local",
    )
    cl_id = cl_meta["cl_id"]

    # Modify file
    readme = temp_git_repo / "README.md"
    readme.write_text("# Initial Monorepo\nNew feature line added.\n", encoding="utf-8")

    patchset = record_patchset(cl_id, repo_root=temp_git_repo)
    assert patchset["patchset_num"] == 1
    assert patchset["diff_file"] == "patchset_1.diff"
    assert len(patchset["sha256"]) == 64
    assert "README.md" in patchset["files_changed"]
    assert patchset["insertions"] >= 1

    diff_path = temp_git_repo / ".agents" / "cl" / cl_id / "patchset_1.diff"
    assert diff_path.exists()
    assert b"New feature line added" in diff_path.read_bytes()

    # Record second patchset
    readme.write_text("# Initial Monorepo\nSecond edit line.\n", encoding="utf-8")
    ps2 = record_patchset(cl_id, repo_root=temp_git_repo)
    assert ps2["patchset_num"] == 2


def test_get_cl_and_list_cls(temp_git_repo):
    cl1 = create_cl("CL 1", repo_root=temp_git_repo)
    cl2 = create_cl("CL 2", repo_root=temp_git_repo)

    fetched = get_cl(cl1["cl_id"], repo_root=temp_git_repo)
    assert fetched["cl_id"] == cl1["cl_id"]
    assert fetched["description"] == "CL 1"

    all_cls = list_cls(repo_root=temp_git_repo)
    assert len(all_cls) == 2
    ids = [c["cl_id"] for c in all_cls]
    assert cl1["cl_id"] in ids
    assert cl2["cl_id"] in ids


def test_update_status(temp_git_repo):
    cl = create_cl("Status check", repo_root=temp_git_repo)
    cl_id = cl["cl_id"]

    updated = update_status(cl_id, "TAP_PASSED", repo_root=temp_git_repo)
    assert updated["status"] == "TAP_PASSED"

    updated = update_status(cl_id, "CRITIQUE_APPROVED", repo_root=temp_git_repo)
    assert updated["status"] == "CRITIQUE_APPROVED"

    updated = update_status(cl_id, "SUBMITTED", repo_root=temp_git_repo)
    assert updated["status"] == "SUBMITTED"

    updated = update_status(cl_id, "CANARY_FAILED", repo_root=temp_git_repo)
    assert updated["status"] == "CANARY_FAILED"

    updated = update_status(cl_id, "REVERTED", repo_root=temp_git_repo)
    assert updated["status"] == "REVERTED"

    with pytest.raises(ValueError, match="Invalid status"):
        update_status(cl_id, "NON_EXISTENT_STATUS", repo_root=temp_git_repo)


def test_create_cl_rejects_duplicate_cl_id_across_active_and_submitted(temp_git_repo):
    from unittest.mock import patch
    from base.cl import check_cl_id_collisions

    cl1 = create_cl("First active CL", repo_root=temp_git_repo)
    cid = cl1["cl_id"]

    # Explicit duplicate against active DRAFT CL
    with pytest.raises(ValueError, match="CL_ID_COLLISION"):
        create_cl("Duplicate active CL", repo_root=temp_git_repo, cl_id=cid)

    # Mark SUBMITTED and verify duplicate still rejected
    update_status(cid, "SUBMITTED", repo_root=temp_git_repo)
    with pytest.raises(ValueError, match="CL_ID_COLLISION"):
        create_cl("Duplicate submitted CL", repo_root=temp_git_repo, cl_id=cid)

    # Collision via mocked uuid.uuid4 hex suffix against submitted CL
    suffix = cid.rsplit("_", 1)[-1]
    with patch("base.cl.uuid.uuid4") as mock_uuid:
        mock_uuid.return_value.hex = suffix + "0" * 24
        with pytest.raises(ValueError, match="CL_ID_COLLISION"):
            create_cl("UUID collision CL", repo_root=temp_git_repo)

    # Collision detector catches active_session.json referencing SUBMITTED cl_id
    citc_dir = temp_git_repo / ".citc"
    citc_dir.mkdir(parents=True, exist_ok=True)
    (citc_dir / "active_session.json").write_text(
        json.dumps({"cl_id": cid, "status": "ACTIVE"}),
        encoding="utf-8",
    )
    errs = check_cl_id_collisions(temp_git_repo)
    assert any("CL_ID_COLLISION" in e and cid in e for e in errs)

    # Collision detector catches duplicate cl_id across metadata files
    other_dir = temp_git_repo / ".agents" / "cl" / "CL_20261214_other001"
    other_dir.mkdir(parents=True, exist_ok=True)
    (other_dir / "metadata.json").write_text(
        json.dumps({
            "cl_id": cid,
            "description": "spoof",
            "author": "a@b",
            "status": "DRAFT",
            "created_at": "2026-12-14T00:00:00+00:00",
            "parent_sha": "abc",
        }),
        encoding="utf-8",
    )
    errs2 = check_cl_id_collisions(temp_git_repo)
    assert any("CL_ID_COLLISION" in e for e in errs2)
