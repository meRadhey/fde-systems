#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit tests for Google Critique & OWNERS file gatekeeper."""

import os
from pathlib import Path
import subprocess
import tempfile
import pytest

from base.cl import create_cl
from util.critique import (
    find_owners_file,
    parse_owners,
    run_critique,
    verify_cl_owners,
)


@pytest.fixture
def temp_repo_with_owners():
    """Initializes a temporary hermetic repository with structured OWNERS files."""
    clean_env = os.environ.copy()
    for v in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_PREFIX"):
        clean_env.pop(v, None)

    with tempfile.TemporaryDirectory() as tmpdir:
        repo_path = Path(tmpdir)
        subprocess.run(["git", "init", "-b", "master"], cwd=repo_path, check=True, capture_output=True, env=clean_env)
        subprocess.run(["git", "config", "user.name", "Critique Tester"], cwd=repo_path, check=True, capture_output=True, env=clean_env)
        subprocess.run(["git", "config", "user.email", "alice@local"], cwd=repo_path, check=True, capture_output=True, env=clean_env)

        # Root OWNERS
        root_owners = repo_path / "OWNERS"
        root_owners.write_text("set noparent\nalice@local\nper-file *.bazel=bob@local\n", encoding="utf-8")

        # Subpackage pkg_a with OWNERS
        pkg_a = repo_path / "pkg_a"
        pkg_a.mkdir(parents=True)
        pkg_a_owners = pkg_a / "OWNERS"
        pkg_a_owners.write_text("charlie@local\n", encoding="utf-8")

        # Subpackage pkg_b with set noparent
        pkg_b = repo_path / "pkg_b"
        pkg_b.mkdir(parents=True)
        pkg_b_owners = pkg_b / "OWNERS"
        pkg_b_owners.write_text("set noparent\ndave@local\n", encoding="utf-8")

        file_a = pkg_a / "module_a.py"
        file_a.write_text("def a(): return 1\n", encoding="utf-8")

        subprocess.run(["git", "add", "."], cwd=repo_path, check=True, capture_output=True, env=clean_env)
        subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=repo_path, check=True, capture_output=True, env=clean_env)

        yield repo_path


def test_parse_owners(temp_repo_with_owners):
    root_owners = temp_repo_with_owners / "OWNERS"
    parsed = parse_owners(root_owners)
    assert parsed["noparent"] is True
    assert "alice@local" in parsed["owners"]
    assert "*.bazel" in parsed["per_file"]
    assert "bob@local" in parsed["per_file"]["*.bazel"]


def test_find_owners_file(temp_repo_with_owners):
    file_a = temp_repo_with_owners / "pkg_a" / "module_a.py"
    found = find_owners_file(file_a, temp_repo_with_owners)
    assert found == temp_repo_with_owners / "pkg_a" / "OWNERS"

    nested_file = temp_repo_with_owners / "pkg_a" / "sub" / "deep.py"
    nested_file.parent.mkdir(parents=True, exist_ok=True)
    nested_file.write_text("x = 1\n", encoding="utf-8")
    found_nested = find_owners_file(nested_file, temp_repo_with_owners)
    assert found_nested == temp_repo_with_owners / "pkg_a" / "OWNERS"


def test_verify_cl_owners(temp_repo_with_owners):
    # alice owns root, pkg_a inherits root because pkg_a doesn't set noparent
    ok, missing = verify_cl_owners(["pkg_a/module_a.py"], "alice@local", temp_repo_with_owners)
    assert ok is True
    assert len(missing) == 0

    # charlie owns pkg_a
    ok_c, missing_c = verify_cl_owners(["pkg_a/module_a.py"], "charlie@local", temp_repo_with_owners)
    assert ok_c is True
    assert len(missing_c) == 0

    # unauthorized user
    ok_u, missing_u = verify_cl_owners(["pkg_a/module_a.py"], "eve@local", temp_repo_with_owners)
    assert ok_u is False
    assert "pkg_a/module_a.py" in missing_u

    # pkg_b has set noparent dave@local. alice should not have permission in pkg_b
    ok_b, missing_b = verify_cl_owners(["pkg_b/something.py"], "alice@local", temp_repo_with_owners)
    assert ok_b is False
    assert "pkg_b/something.py" in missing_b


def test_run_critique_success_and_syntax_error(temp_repo_with_owners):
    cl_meta = create_cl("Valid change", repo_root=temp_repo_with_owners, author="alice@local")
    cl_id = cl_meta["cl_id"]

    # Modify file with valid syntax
    f = temp_repo_with_owners / "pkg_a" / "module_a.py"
    f.write_text("def a(): return 2\n", encoding="utf-8")

    receipt = run_critique(cl_id, repo_root=temp_repo_with_owners)
    assert receipt.exit_code == 0
    assert receipt.status == "APPROVED"
    assert len(receipt.syntax_errors) == 0

    # Introduce syntax error
    f.write_text("def bad_syntax(:\n", encoding="utf-8")
    receipt_err = run_critique(cl_id, repo_root=temp_repo_with_owners)
    assert receipt_err.exit_code == 1
    assert receipt_err.status == "CHANGES_REQUESTED"
    assert len(receipt_err.syntax_errors) > 0
