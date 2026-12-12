"""Hermetic unit tests for tools/builder_gate.py."""

from __future__ import annotations

import subprocess
from unittest import mock

from tools import builder_gate


def test_main_returns_zero_when_presubmit_passes() -> None:
    with (
        mock.patch.object(builder_gate, "_changed_files", return_value=[]),
        mock.patch.object(builder_gate, "_run", return_value=0) as run_mock,
    ):
        assert builder_gate.main() == 0
        run_mock.assert_called_once_with(["python3", "PRESUBMIT.py"])


def test_main_returns_one_when_pytest_fails() -> None:
    with (
        mock.patch.object(
            builder_gate,
            "_changed_files",
            return_value=["tools/builder_gate_test.py"],
        ),
        mock.patch("pathlib.Path.is_file", return_value=True),
        mock.patch.object(builder_gate, "_run", return_value=1),
    ):
        assert builder_gate.main() == 1


def test_changed_files_handles_git_failure() -> None:
    failed = subprocess.CompletedProcess(args=[], returncode=1, stdout="")
    with mock.patch("subprocess.run", return_value=failed):
        assert builder_gate._changed_files() == []


def test_run_returns_exit_2_on_subprocess_fatal_error() -> None:
    with mock.patch(
        "subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd=["python3", "PRESUBMIT.py"], timeout=120),
    ):
        assert builder_gate._run(["python3", "PRESUBMIT.py"]) == 2

    with (
        mock.patch.object(builder_gate, "_changed_files", return_value=[]),
        mock.patch.object(builder_gate, "_run", return_value=2),
    ):
        assert builder_gate.main() == 2
