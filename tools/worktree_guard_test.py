#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic Unit Tests for Worktree Clean-State Gate (tools/worktree_guard.py)."""

from __future__ import annotations

from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tools.worktree_guard import (
    evaluate_worktree,
    is_path_allowlisted,
    main,
    parse_utc_timestamp,
)


class TestWorktreeGuard(unittest.TestCase):
    """Unit test suite for worktree_guard evaluation and CLI entrypoint."""

    def setUp(self) -> None:
        self.now_utc = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.repo_dir = Path(self.temp_dir.name).resolve()

        # Initialize hermetic git repository
        self._run_git(["init", "-b", "master"])
        self._run_git(["config", "user.email", "sre@google.com"])
        self._run_git(["config", "user.name", "Google SRE"])

        # Initial commit
        readme = self.repo_dir / "README.md"
        readme.write_text("# Test Monorepo\n", encoding="utf-8")
        self._run_git(["add", "README.md"])
        self._run_git(["commit", "-m", "Initial commit"])

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _run_git(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git"] + args,
            cwd=str(self.repo_dir),
            capture_output=True,
            text=True,
            check=True,
        )

    # -------------------------------------------------------------------------
    # Invariant & Unit Tests
    # -------------------------------------------------------------------------

    def test_clean_worktree_returns_exit_0(self) -> None:
        """A clean repository with zero dirty or untracked files returns Exit 0."""
        report = evaluate_worktree(self.repo_dir, allow_paths=[], now_utc=self.now_utc)
        self.assertEqual(report.exit_code, 0)
        self.assertTrue(report.clean)
        self.assertTrue(report.passed)
        self.assertEqual(report.decision, "WORKTREE_CLEAN")
        self.assertEqual(report.total_dirty_files, 0)
        self.assertEqual(len(report.unallowlisted_files), 0)

    def test_dirty_modified_file_returns_exit_1(self) -> None:
        """Modifying a tracked file without allowlisting triggers Exit 1 breach."""
        (self.repo_dir / "README.md").write_text("# Modified Content\n", encoding="utf-8")
        report = evaluate_worktree(self.repo_dir, allow_paths=[], now_utc=self.now_utc)
        self.assertEqual(report.exit_code, 1)
        self.assertFalse(report.clean)
        self.assertFalse(report.passed)
        self.assertEqual(report.decision, "DIRTY_WORKTREE_BREACH")
        self.assertEqual(report.total_dirty_files, 1)
        self.assertIn("README.md", report.unallowlisted_files)

    def test_untracked_file_returns_exit_1(self) -> None:
        """Creating an untracked scratch file triggers Exit 1 policy breach."""
        scratch = self.repo_dir / "scratch_report.html"
        scratch.write_text("<html>scratch</html>\n", encoding="utf-8")
        report = evaluate_worktree(self.repo_dir, allow_paths=[], now_utc=self.now_utc)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.decision, "DIRTY_WORKTREE_BREACH")
        self.assertIn("scratch_report.html", report.unallowlisted_files)

    def test_allowlisted_dirty_files_return_exit_0(self) -> None:
        """When dirty or untracked files match allowlist, gate returns Exit 0."""
        scratch = self.repo_dir / "scratch_report.html"
        scratch.write_text("<html>scratch</html>\n", encoding="utf-8")
        (self.repo_dir / "README.md").write_text("# Modified\n", encoding="utf-8")

        report = evaluate_worktree(
            self.repo_dir,
            allow_paths=["scratch_report.html", "README.md"],
            now_utc=self.now_utc,
        )
        self.assertEqual(report.exit_code, 0)
        self.assertFalse(report.clean)
        self.assertTrue(report.passed)
        self.assertEqual(report.decision, "WORKTREE_ALLOWLISTED")
        self.assertEqual(report.total_dirty_files, 2)
        self.assertEqual(len(report.unallowlisted_files), 0)
        self.assertIn("scratch_report.html", report.allowlisted_files)
        self.assertIn("README.md", report.allowlisted_files)

    def test_glob_and_prefix_allowlist_patterns(self) -> None:
        """Verifies glob patterns (*.tmp, scratch/*) match properly."""
        self.assertTrue(is_path_allowlisted("scratch/report.html", ["scratch/*"]))
        self.assertTrue(is_path_allowlisted("temp_output.tmp", ["*.tmp"]))
        self.assertTrue(is_path_allowlisted(".agents/sessions/state.json", [".agents/sessions/"]))
        self.assertFalse(is_path_allowlisted("production/secret.py", ["scratch/*", "*.tmp"]))

    def test_partial_allowlist_fails_closed_exit_1(self) -> None:
        """If one file is allowlisted but another is unallowlisted, gate returns Exit 1."""
        (self.repo_dir / "allowed.tmp").write_text("allowed", encoding="utf-8")
        (self.repo_dir / "unexpected.py").write_text("breach", encoding="utf-8")

        report = evaluate_worktree(
            self.repo_dir,
            allow_paths=["*.tmp"],
            now_utc=self.now_utc,
        )
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.decision, "DIRTY_WORKTREE_BREACH")
        self.assertEqual(report.total_dirty_files, 2)
        self.assertIn("unexpected.py", report.unallowlisted_files)
        self.assertIn("allowed.tmp", report.allowlisted_files)

    def test_now_utc_injection_contract(self) -> None:
        """Evaluation mandates explicit, timezone-aware UTC datetime."""
        with self.assertRaises(ValueError):
            evaluate_worktree(self.repo_dir, now_utc=None)  # type: ignore[arg-type]

        with self.assertRaises(ValueError):
            naive_dt = datetime(2026, 11, 28, 12, 0, 0)
            evaluate_worktree(self.repo_dir, now_utc=naive_dt)

    def test_nonexistent_root_raises_error(self) -> None:
        """Nonexistent root raises ValueError fail-closed."""
        nonexistent = self.repo_dir / "does_not_exist"
        with self.assertRaises(ValueError):
            evaluate_worktree(nonexistent, now_utc=self.now_utc)

    # -------------------------------------------------------------------------
    # CLI Tests
    # -------------------------------------------------------------------------

    def test_cli_clean_exit_0(self) -> None:
        """CLI invocation on clean repo returns Exit 0."""
        code = main(["--root", str(self.repo_dir), "--now", "2026-11-28T12:00:00+00:00"])
        self.assertEqual(code, 0)

    def test_cli_dirty_breach_exit_1(self) -> None:
        """CLI invocation on unallowlisted dirty repo returns Exit 1."""
        (self.repo_dir / "untracked.txt").write_text("data", encoding="utf-8")
        code = main(["--root", str(self.repo_dir), "--now", "2026-11-28T12:00:00+00:00"])
        self.assertEqual(code, 1)

    def test_cli_allowlist_exit_0(self) -> None:
        """CLI invocation with --allow-path returns Exit 0."""
        (self.repo_dir / "untracked.txt").write_text("data", encoding="utf-8")
        code = main([
            "--root", str(self.repo_dir),
            "--allow-path", "untracked.txt",
            "--now", "2026-11-28T12:00:00+00:00",
        ])
        self.assertEqual(code, 0)

    def test_cli_invalid_now_returns_exit_2(self) -> None:
        """CLI invocation with malformed --now returns Exit 2."""
        code = main(["--root", str(self.repo_dir), "--now", "invalid-timestamp"])
        self.assertEqual(code, 2)

    def test_cli_naive_now_returns_exit_2(self) -> None:
        """CLI invocation with naive timestamp lacking timezone returns Exit 2."""
        code = main(["--root", str(self.repo_dir), "--now", "2026-11-28T12:00:00"])
        self.assertEqual(code, 2)

    def test_cli_nonexistent_root_returns_exit_2(self) -> None:
        """CLI invocation with nonexistent root returns Exit 2."""
        code = main(["--root", "/path/to/nowhere/nonexistent"])
        self.assertEqual(code, 2)

    def test_cli_json_output(self) -> None:
        """CLI with --json emits valid JSON matching schema."""
        buf = io.StringIO()
        old_stdout = sys.stdout
        sys.stdout = buf
        try:
            code = main([
                "--root", str(self.repo_dir),
                "--now", "2026-11-28T12:00:00+00:00",
                "--json",
            ])
        finally:
            sys.stdout = old_stdout

        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["exit_code"], 0)
        self.assertTrue(data["clean"])
        self.assertEqual(data["decision"], "WORKTREE_CLEAN")
        self.assertEqual(data["timestamp_utc"], "2026-11-28T12:00:00+00:00")


if __name__ == "__main__":
    unittest.main()
