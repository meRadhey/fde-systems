#!/usr/bin/env python3
"""Unit tests for production/tap_runner.py."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from production.tap_runner import discover_affected_tests, run_tap


class TapRunnerTest(unittest.TestCase):
    def test_run_tap_passes_rootdir_and_pythonpath(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            (root / "base").mkdir()
            with patch("production.tap_runner.find_buildifier", return_value=None), \
                 patch("production.tap_runner.subprocess.run") as mock_run:
                mock_run.return_value = SimpleNamespace(returncode=0, stdout="1 passed", stderr="")
                res = run_tap(repo_root=root)
                self.assertEqual(res.exit_code, 0)
                cmd = mock_run.call_args[0][0]
                kwargs = mock_run.call_args[1]
                self.assertIn(f"--rootdir={root}", cmd)
                self.assertEqual(kwargs["env"]["PYTHONPATH"], str(root))

    def test_discover_affected_tests_maps_direct_and_test_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            (root / "production").mkdir()
            (root / "production" / "foo.py").write_text("x = 1\n", encoding="utf-8")
            (root / "production" / "foo_test.py").write_text("def test_ok(): pass\n", encoding="utf-8")
            (root / "services" / "vqlake").mkdir(parents=True)
            (root / "services" / "vqlake" / "bar_test.py").write_text("def test_ok(): pass\n", encoding="utf-8")

            def fake_git(cmd, **_kwargs):
                if cmd[:3] == ["git", "diff", "--name-only"]:
                    return SimpleNamespace(returncode=0, stdout="production/foo.py\n", stderr="")
                if cmd[:2] == ["git", "status"]:
                    return SimpleNamespace(returncode=0, stdout=" M services/vqlake/bar_test.py\n", stderr="")
                return SimpleNamespace(returncode=1, stdout="", stderr="")

            with patch("production.tap_runner.subprocess.run", side_effect=fake_git):
                affected = discover_affected_tests(root)
            self.assertEqual(
                affected,
                ["production/foo_test.py", "services/vqlake/bar_test.py"],
            )

    def test_discover_affected_tests_falls_back_to_package_tests(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            pkg = root / "services" / "botmart"
            pkg.mkdir(parents=True)
            (pkg / "helper.py").write_text("x = 1\n", encoding="utf-8")
            (pkg / "botmart_test.py").write_text("def test_a(): pass\n", encoding="utf-8")
            (pkg / "other_test.py").write_text("def test_b(): pass\n", encoding="utf-8")

            def fake_git(cmd, **_kwargs):
                if cmd[:3] == ["git", "diff", "--name-only"]:
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                if cmd[:2] == ["git", "status"]:
                    return SimpleNamespace(returncode=0, stdout="?? services/botmart/helper.py\n", stderr="")
                return SimpleNamespace(returncode=1, stdout="", stderr="")

            with patch("production.tap_runner.subprocess.run", side_effect=fake_git):
                affected = discover_affected_tests(root)
            self.assertEqual(
                affected,
                ["services/botmart/botmart_test.py", "services/botmart/other_test.py"],
            )

    def test_discover_affected_tests_empty_when_no_py_tests_affected(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            (root / ".agents" / "commands").mkdir(parents=True)
            (root / ".agents" / "commands" / "tap-fast.md").write_text("# tap-fast\n", encoding="utf-8")

            def fake_git(cmd, **_kwargs):
                if cmd[:3] == ["git", "diff", "--name-only"]:
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                if cmd[:2] == ["git", "status"]:
                    return SimpleNamespace(returncode=0, stdout="?? .agents/commands/tap-fast.md\n", stderr="")
                return SimpleNamespace(returncode=1, stdout="", stderr="")

            with patch("production.tap_runner.subprocess.run", side_effect=fake_git):
                affected = discover_affected_tests(root)
            self.assertEqual(affected, [])

    def test_run_tap_fast_returns_green_with_zero_tests_when_none_affected(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            with patch("production.tap_runner.discover_affected_tests", return_value=[]), \
                 patch("production.tap_runner.subprocess.run") as mock_run:
                res = run_tap(repo_root=root, fast=True)
                self.assertTrue(res.passed)
                self.assertEqual(res.exit_code, 0)
                self.assertEqual(res.tests_run, 0)
                self.assertTrue(res.buildifier_passed)
                self.assertTrue(res.pytest_passed)
                mock_run.assert_not_called()

    def test_run_tap_fast_runs_only_affected_tests_with_disable_socket(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            with patch("production.tap_runner.discover_affected_tests", return_value=["production/foo_test.py"]), \
                 patch("production.tap_runner.subprocess.run") as mock_run:
                mock_run.return_value = SimpleNamespace(returncode=0, stdout="3 passed", stderr="")
                res = run_tap(repo_root=root, fast=True)
                self.assertTrue(res.passed)
                self.assertEqual(res.exit_code, 0)
                self.assertEqual(res.tests_run, 3)
                cmd = mock_run.call_args[0][0]
                self.assertIn("pytest", cmd)
                self.assertIn("production/foo_test.py", cmd)
                self.assertIn("--disable-socket", cmd)
                self.assertNotIn("-n", cmd)

    def test_run_tap_fast_reports_failure_on_nonzero_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            with patch("production.tap_runner.discover_affected_tests", return_value=["production/foo_test.py"]), \
                 patch("production.tap_runner.subprocess.run") as mock_run:
                mock_run.return_value = SimpleNamespace(returncode=1, stdout="1 failed", stderr="")
                res = run_tap(repo_root=root, fast=True)
                self.assertFalse(res.passed)
                self.assertEqual(res.exit_code, 1)
                self.assertFalse(res.pytest_passed)


if __name__ == "__main__":
    unittest.main()
