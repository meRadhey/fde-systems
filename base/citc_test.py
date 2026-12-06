#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit tests for CitC Workspace & Cloud Snapshotter."""

import os
from pathlib import Path
import subprocess
import tempfile
from unittest.mock import patch
import pytest

from base.citc import (
    create_workspace,
    list_workspaces,
    remove_workspace,
    snapshot_to_gcs,
)


@pytest.fixture
def temp_git_repo():
    """Initializes a temporary hermetic git repository."""
    clean_env = os.environ.copy()
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_PREFIX"):
        clean_env.pop(var, None)

    with tempfile.TemporaryDirectory() as tmpdir:
        repo_path = Path(tmpdir)
        subprocess.run(["git", "init", "-b", "master"], cwd=repo_path, check=True, capture_output=True, env=clean_env)
        subprocess.run(["git", "config", "user.name", "CitC Tester"], cwd=repo_path, check=True, capture_output=True, env=clean_env)
        subprocess.run(["git", "config", "user.email", "citc@local"], cwd=repo_path, check=True, capture_output=True, env=clean_env)

        readme = repo_path / "README.md"
        readme.write_text("# Piper Repo\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=repo_path, check=True, capture_output=True, env=clean_env)
        subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=repo_path, check=True, capture_output=True, env=clean_env)

        yield repo_path


def test_create_and_remove_workspace(temp_git_repo):
    stream = "stream_alpha"
    wt_path = create_workspace(stream, repo_root=temp_git_repo)
    assert wt_path.exists()
    assert (wt_path / "README.md").exists()

    workspaces = list_workspaces(repo_root=temp_git_repo)
    streams = [w["stream"] for w in workspaces]
    assert stream in streams

    # Test removing workspace
    removed = remove_workspace(stream, repo_root=temp_git_repo)
    assert removed is True
    assert not wt_path.exists()


def test_snapshot_to_gcs_offline_mode(temp_git_repo, monkeypatch):
    monkeypatch.setenv("CITC_OFFLINE_MODE", "1")
    receipt = snapshot_to_gcs("stream_beta", repo_root=temp_git_repo)
    assert receipt["exit_code"] == 0
    assert receipt["status"] == "SNAPSHOT_OFFLINE_MOCKED"
    assert "gs://fde-piper-citc-0538492463/citc/stream_beta/" in receipt["destination"]


def test_snapshot_to_gcs_mock_success(temp_git_repo, monkeypatch):
    monkeypatch.delenv("CITC_OFFLINE_MODE", raising=False)

    class MockCompletedProcess:
        returncode = 0
        stdout = "rsync completed"
        stderr = ""

    with patch("subprocess.run", return_value=MockCompletedProcess()):
        receipt = snapshot_to_gcs("stream_gamma", repo_root=temp_git_repo)
        assert receipt["exit_code"] == 0
        assert receipt["status"] == "SNAPSHOT_SUCCESS"
        assert receipt["destination"] == "gs://fde-piper-citc-0538492463/citc/stream_gamma/"
