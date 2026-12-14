#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic 0/1 unit tests for bin/piper doctor --changed-only and Exit-1 auto-heal."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
PIPER_BIN = WORKTREE_ROOT / "bin" / "piper"


def _load_piper_module():
    loader = importlib.machinery.SourceFileLoader("piper_cli_mod", str(PIPER_BIN))
    spec = importlib.util.spec_from_loader("piper_cli_mod", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def test_piper_doctor_changed_only_uses_kythe_and_runs_fast(tmp_path: Path) -> None:
    import subprocess as _real_subprocess

    piper_mod = _load_piper_module()
    args = SimpleNamespace(changed_only=True, json=True)
    orig_run = _real_subprocess.run

    def _selective_run(cmd, *a, **kw):
        if any("pytest" in str(part) for part in cmd):
            return SimpleNamespace(returncode=0, stdout="1 passed\n", stderr="")
        return orig_run(cmd, *a, **kw)

    with (
        patch.object(piper_mod, "_get_changed_files", return_value=["production/gate_runner.py"]),
        patch.object(
            piper_mod,
            "blast_radius",
            return_value={
                "impacted_tests": ["production/gate_runner_test.py"],
                "impacted_services": ["production"],
            },
        ) as mock_br,
        patch.object(piper_mod, "build_code_graph", return_value=object()) as mock_bg,
        patch.object(
            piper_mod.subprocess,
            "run",
            side_effect=_selective_run,
        ) as mock_run,
        patch.object(piper_mod, "_probe_fde_gateway", return_value=0),
    ):
        rc = piper_mod.cmd_doctor(args)
        assert rc == 0
        mock_bg.assert_called_once()
        mock_br.assert_called_once()
        pytest_calls = [
            call.args[0]
            for call in mock_run.call_args_list
            if any("pytest" in str(part) for part in call.args[0])
        ]
        assert len(pytest_calls) == 1
        assert "production/gate_runner_test.py" in pytest_calls[0]


def test_piper_main_triggers_auto_heal_on_exit_1() -> None:
    piper_mod = _load_piper_module()
    with (
        patch.object(piper_mod, "cmd_tap", return_value=1),
        patch.object(piper_mod, "_trigger_auto_heal_on_exit_1") as mock_heal,
        patch.object(sys, "argv", ["piper", "tap"]),
    ):
        rc = piper_mod.main()
        assert rc == 1
        mock_heal.assert_called_once()


def test_piper_doctor_changed_only_fails_closed_on_zero_tests_collected(tmp_path: Path) -> None:
    import subprocess as _real_subprocess

    piper_mod = _load_piper_module()
    args = SimpleNamespace(changed_only=True, json=True)
    orig_run = _real_subprocess.run

    for fake_rc, fake_out in (
        (5, "collected 0 items\n\nno tests ran in 0.01s\n"),
        (0, "collected 0 items\n\nno tests ran in 0.01s\n"),
    ):
        def _selective_run(cmd, *a, _rc=fake_rc, _out=fake_out, **kw):
            if any("pytest" in str(part) for part in cmd):
                return SimpleNamespace(returncode=_rc, stdout=_out, stderr="")
            return orig_run(cmd, *a, **kw)

        with (
            patch.object(piper_mod, "_get_changed_files", return_value=["production/gate_runner.py"]),
            patch.object(
                piper_mod,
                "blast_radius",
                return_value={
                    "impacted_tests": ["production/gate_runner_test.py"],
                    "impacted_services": ["production"],
                },
            ),
            patch.object(piper_mod, "build_code_graph", return_value=object()),
            patch.object(piper_mod.subprocess, "run", side_effect=_selective_run),
            patch.object(piper_mod, "_probe_fde_gateway", return_value=0),
        ):
            rc = piper_mod.cmd_doctor(args)
            assert rc == 1


def test_piper_test_subcommand_fails_closed_on_empty_test_dir(tmp_path: Path) -> None:
    import subprocess as _real_subprocess

    empty_dir = tmp_path / "empty_tests"
    empty_dir.mkdir()
    res = _real_subprocess.run(
        [sys.executable, str(PIPER_BIN), "test", str(empty_dir)],
        cwd=str(WORKTREE_ROOT),
        capture_output=True,
        text=True,
    )
    assert res.returncode == 1


def test_piper_postmortem_or_roi_regex_rejects_incomplete_or_fake_tokens() -> None:
    piper_mod = _load_piper_module()
    assert piper_mod._validate_breakglass_justification("POSTMORTEM-INC_1 emergency") is True
    assert piper_mod._validate_breakglass_justification("ROI:4h/1h hotfix") is True
    assert piper_mod._validate_breakglass_justification("ROI:2.5h/0.5h hotfix") is True
    assert piper_mod._validate_breakglass_justification("ROI:4") is False
    assert piper_mod._validate_breakglass_justification("POSTMORTEM-_") is False
    assert piper_mod._validate_breakglass_justification("FAKEPOSTMORTEM-123") is False


def test_piper_test_dotted_target_resolver_handles_module_class_and_function() -> None:
    piper_mod = _load_piper_module()
    assert (
        piper_mod._resolve_dotted_pytest_target("tests.piper_doctor_changed_only_test.test_fn", WORKTREE_ROOT)
        == "tests/piper_doctor_changed_only_test.py::test_fn"
    )
    assert (
        piper_mod._resolve_dotted_pytest_target("tests.piper_doctor_changed_only_test", WORKTREE_ROOT)
        == "tests/piper_doctor_changed_only_test.py"
    )
    assert (
        piper_mod._resolve_dotted_pytest_target("tests.test_hermetic_airgap.Cls.method", WORKTREE_ROOT)
        == "tests/test_hermetic_airgap.py::Cls::method"
    )

