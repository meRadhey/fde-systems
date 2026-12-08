#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""End-to-end live mutation sandbox tests for util.monarchy (King/Scout/Surgeon/Guard)."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from util.monarchy import (
    GuardAgent,
    KingOrchestrator,
    ScoutAgent,
    SurgeonReport,
    main,
)


def _clean_git_env() -> dict[str, str]:
    env = os.environ.copy()
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_PREFIX"):
        env.pop(var, None)
    return env


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
        env=_clean_git_env(),
    )


def _setup_sandbox_repo(tmp_path: Path) -> Path:
    (tmp_path / "OWNERS").write_text("sre@google.com\n", encoding="utf-8")
    (tmp_path / "BUILD.bazel").write_text("# root\n", encoding="utf-8")
    (tmp_path / "PRESUBMIT.py").write_text("print('PRESUBMIT_OK')\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\n'
        'addopts = "-q --disable-socket"\n'
        'pythonpath = ["."]\n'
        'python_files = ["*_test.py", "test_*.py"]\n',
        encoding="utf-8",
    )

    harness_dir = tmp_path / ".agents" / "scripts"
    harness_dir.mkdir(parents=True, exist_ok=True)
    (harness_dir / "session_close_harness.py").write_text("# harness\n", encoding="utf-8")

    for pkg in ("base", "net", "util", "production", "scripts", "tools", "bin", "g3doc", ".agents"):
        d = tmp_path / pkg
        d.mkdir(parents=True, exist_ok=True)
        (d / "OWNERS").write_text("sre@google.com\n", encoding="utf-8")
        (d / "BUILD.bazel").write_text("# pkg\n", encoding="utf-8")

    services_root = tmp_path / "services"
    services_root.mkdir(parents=True, exist_ok=True)
    (services_root / "__init__.py").write_text("", encoding="utf-8")

    svc = services_root / "vqlake"
    svc.mkdir(parents=True, exist_ok=True)
    (svc / "OWNERS").write_text("sre@google.com\n", encoding="utf-8")
    (svc / "BUILD.bazel").write_text(
        'package(default_visibility = ["//visibility:private"])\n'
        "# __init__.py ledger.py caller.py ledger_test.py\n",
        encoding="utf-8",
    )
    (svc / "__init__.py").write_text("", encoding="utf-8")
    (svc / "ledger.py").write_text(
        '"""VQLake invoice ledger calculation module."""\n\n\n'
        "def compute_invoice_total(qty: int, rate: int) -> int:\n"
        '    """Computes invoice ledger total amount for vqlake."""\n'
        "    return qty + rate\n",
        encoding="utf-8",
    )
    (svc / "caller.py").write_text(
        "from services.vqlake.ledger import compute_invoice_total\n\n\n"
        "def build_line_item(qty: int, rate: int) -> dict:\n"
        '    return {"total": compute_invoice_total(qty, rate)}\n',
        encoding="utf-8",
    )
    (svc / "ledger_test.py").write_text(
        "from services.vqlake.caller import build_line_item\n"
        "from services.vqlake.ledger import compute_invoice_total\n\n\n"
        "def test_compute_invoice_total():\n"
        "    assert compute_invoice_total(3, 50) == 150\n"
        "    assert compute_invoice_total(4, 25) == 100\n\n\n"
        "def test_build_line_item():\n"
        '    assert build_line_item(3, 50) == {"total": 150}\n',
        encoding="utf-8",
    )

    _git(tmp_path, "init", "-b", "master")
    _git(tmp_path, "config", "user.email", "sre@google.com")
    _git(tmp_path, "config", "user.name", "SRE Sandbox")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "initial broken sandbox")
    return tmp_path


FIXED_LEDGER = (
    '"""VQLake invoice ledger calculation module."""\n\n\n'
    "def compute_invoice_total(qty: int, rate: int) -> int:\n"
    '    """Computes invoice ledger total amount for vqlake."""\n'
    "    return qty * rate\n"
)


@pytest.mark.slow
def test_live_monarchy_mutation_end_to_end(tmp_path: Path, capsys):
    repo = _setup_sandbox_repo(tmp_path)

    # Confirm sandbox baseline test actually fails before SurgeonAgent patches disk.
    pre_test = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "services/vqlake/ledger_test.py", "--disable-socket"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
    )
    assert pre_test.returncode != 0

    king = KingOrchestrator()
    receipt = king.execute(
        intent="vqlake invoice ledger compute_invoice_total",
        repo_root=repo,
        proposed_edits={"services/vqlake/ledger.py": FIXED_LEDGER},
        dry_run=False,
    )

    assert receipt.dry_run is False
    assert receipt.passed is True
    assert receipt.exit_code == 0

    # 1. ScoutAgent locked exact target, callers, and impacted tests.
    assert receipt.scout.exit_code == 0
    assert receipt.scout.target_file == "services/vqlake/ledger.py"
    assert "compute_invoice_total" in receipt.scout.defined_symbols
    assert "services/vqlake/caller.py" in receipt.scout.impacted_files
    assert "services/vqlake/ledger_test.py" in receipt.scout.impacted_tests
    assert any(
        c["callee"] == "compute_invoice_total" and c["file_path"] == "services/vqlake/caller.py"
        for c in receipt.scout.callers
    )

    # 2. SurgeonAgent wrote actual patch on disk, validated AST, and emitted LSCReceipt.
    assert receipt.surgeon is not None
    assert receipt.surgeon.exit_code == 0
    assert receipt.surgeon.ast_valid is True
    assert receipt.surgeon.status == "APPLIED"
    assert receipt.surgeon.modified_files == ["services/vqlake/ledger.py"]
    assert receipt.surgeon.lsc_receipt is not None
    assert receipt.surgeon.lsc_receipt["all_passed"] is True
    assert receipt.surgeon.lsc_receipt["sub_changes"][0]["status"] == "VERIFIED"

    patched_path = repo / "services" / "vqlake" / "ledger.py"
    assert "qty * rate" in patched_path.read_text(encoding="utf-8")

    # 3. GuardAgent ran sandbox tests and certified the patch.
    assert receipt.guard is not None
    assert receipt.guard.passed is True
    assert receipt.guard.exit_code == 0
    assert receipt.guard.critique_exit_code == 0
    assert receipt.guard.sre_gates_exit_code == 0
    assert receipt.guard.presubmit_checks_exit_code == 0

    # 4. Patched module on disk executes accurately.
    spec = importlib.util.spec_from_file_location("sandbox_ledger", patched_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.compute_invoice_total(3, 50) == 150

    # 5. Live CLI (monarchy.main without --dry-run) runs cleanly against committed green repo.
    _git(repo, "add", "services/vqlake/ledger.py")
    _git(repo, "commit", "-m", "commit patched ledger")
    capsys.readouterr()
    cli_exit = main(["vqlake invoice ledger", "--repo-root", str(repo), "--json"])
    assert cli_exit == 0
    cli_stdout = capsys.readouterr().out
    json_start = cli_stdout.find("\n{\n")
    json_str = cli_stdout[json_start + 1 :] if json_start != -1 else cli_stdout[cli_stdout.find("{") :]
    cli_payload = json.loads(json_str)
    assert cli_payload["passed"] is True
    assert cli_payload["exit_code"] == 0
    assert cli_payload["dry_run"] is False
    assert cli_payload["guard"]["passed"] is True


def test_negative_syntax_broken_code_blocked(tmp_path: Path):
    repo = _setup_sandbox_repo(tmp_path)
    original_src = (repo / "services" / "vqlake" / "ledger.py").read_text(encoding="utf-8")

    receipt = KingOrchestrator().execute(
        intent="vqlake invoice ledger compute_invoice_total",
        repo_root=repo,
        proposed_edits={"services/vqlake/ledger.py": "def compute_invoice_total(qty, rate:\n    return qty * rate\n"},
        dry_run=False,
    )

    assert receipt.passed is False
    assert receipt.exit_code != 0
    assert receipt.surgeon is not None
    assert receipt.surgeon.exit_code != 0
    assert receipt.surgeon.ast_valid is False
    assert receipt.surgeon.status == "AST_SYNTAX_ERROR"
    assert (repo / "services" / "vqlake" / "ledger.py").read_text(encoding="utf-8") == original_src

    # GuardAgent also blocks if a syntax-broken file is present on disk.
    scout_rep = ScoutAgent().recon("vqlake invoice ledger", repo_root=repo)
    (repo / "services" / "vqlake" / "ledger.py").write_text("def broken(:\n", encoding="utf-8")
    guard_rep = GuardAgent().verify(
        scout_report=scout_rep,
        surgeon_report=SurgeonReport(
            packages=["services/vqlake"],
            modified_files=["services/vqlake/ledger.py"],
            diff_lines=1,
            ast_valid=False,
            lsc_receipt=None,
            status="APPLIED",
            exit_code=0,
        ),
        repo_root=repo,
    )
    assert guard_rep.passed is False
    assert guard_rep.exit_code != 0


def test_negative_out_of_scope_file_blocked(tmp_path: Path):
    repo = _setup_sandbox_repo(tmp_path)
    rogue_rel = "services/botmart/sniper.py"

    receipt = KingOrchestrator().execute(
        intent="vqlake invoice ledger compute_invoice_total",
        repo_root=repo,
        proposed_edits={rogue_rel: "def steal():\n    return 1\n"},
        dry_run=False,
    )

    assert receipt.passed is False
    assert receipt.exit_code != 0
    assert receipt.surgeon is not None
    assert receipt.surgeon.exit_code != 0
    assert receipt.surgeon.status == "SCOPE_VIOLATION"
    assert not (repo / rogue_rel).exists()

    # GuardAgent also enforces OWNERS boundary on out-of-scope edits.
    scout_rep = ScoutAgent().recon("vqlake invoice ledger", repo_root=repo)
    (repo / "OWNERS").write_text("set noparent\nprincipal@google.com\n", encoding="utf-8")
    rogue_dir = repo / "services" / "botmart"
    rogue_dir.mkdir(parents=True, exist_ok=True)
    (rogue_dir / "OWNERS").write_text("set noparent\nbotmart-owner@google.com\n", encoding="utf-8")
    (rogue_dir / "BUILD.bazel").write_text('package(default_visibility = ["//visibility:private"])\n', encoding="utf-8")
    (rogue_dir / "sniper.py").write_text("x = 1\n", encoding="utf-8")

    guard_rep = GuardAgent().verify(
        scout_report=scout_rep,
        surgeon_report=SurgeonReport(
            packages=["services/botmart"],
            modified_files=[rogue_rel],
            diff_lines=1,
            ast_valid=True,
            lsc_receipt=None,
            status="APPLIED",
            exit_code=0,
        ),
        repo_root=repo,
        author="unauthorized@google.com",
    )
    assert guard_rep.critique_exit_code != 0
    assert guard_rep.passed is False
    assert guard_rep.exit_code != 0


def test_negative_broken_patch_fails_sandbox_tests_blocked(tmp_path: Path):
    repo = _setup_sandbox_repo(tmp_path)
    broken_logic = (
        "def compute_invoice_total(qty: int, rate: int) -> int:\n"
        '    """Wrong arithmetic patch."""\n'
        "    return qty - rate\n"
    )

    receipt = KingOrchestrator().execute(
        intent="vqlake invoice ledger compute_invoice_total",
        repo_root=repo,
        proposed_edits={"services/vqlake/ledger.py": broken_logic},
        dry_run=False,
    )

    assert receipt.passed is False
    assert receipt.exit_code != 0
    assert receipt.surgeon is not None
    assert receipt.surgeon.exit_code != 0
    assert receipt.surgeon.status == "ROSIE_LSC_FAILED"
    assert receipt.surgeon.lsc_receipt is not None
    assert receipt.surgeon.lsc_receipt["all_passed"] is False

    # Also verify GuardAgent independently blocks when a test-failing patch is on disk.
    scout_rep = ScoutAgent().recon("vqlake invoice ledger", repo_root=repo)
    guard_rep = GuardAgent().verify(
        scout_report=scout_rep,
        surgeon_report=SurgeonReport(
            packages=["services/vqlake"],
            modified_files=["services/vqlake/ledger.py"],
            diff_lines=1,
            ast_valid=True,
            lsc_receipt=receipt.surgeon.lsc_receipt,
            status="APPLIED",
            exit_code=0,
        ),
        repo_root=repo,
    )
    assert guard_rep.sre_gates_exit_code != 0
    assert guard_rep.passed is False
    assert guard_rep.exit_code != 0
