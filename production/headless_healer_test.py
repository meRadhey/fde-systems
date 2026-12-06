#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit test battery for production.headless_healer: Bounded Autonomous Self-Healing Engine."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Dict
import unittest
from unittest.mock import patch

from production.headless_healer import (
    DEFAULT_MAX_STEPS,
    PERMITTED_ACTIONS,
    atomic_write_json,
    heal_monorepo,
    is_protected_file,
    main,
    HealReceipt,
)


class TestHeadlessHealerInvariants(unittest.TestCase):
    """Validates deterministic bounds, allowlists, and exit codes for headless healer."""

    def setUp(self) -> None:
        self.test_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.test_dir.name)
        self.now_utc = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
        self.state_file = self.root / "healer_state.json"

    def tearDown(self) -> None:
        self.test_dir.cleanup()

    def test_step_cap_breach_exit_1(self) -> None:
        """If max_steps is set too low (e.g. 1) to complete sequence, return Exit 1."""
        with patch("production.headless_healer.run_cmd") as mock_run:
            mock_run.return_value = (0, "buildifier passed", "")
            receipt = heal_monorepo(
                repo_root=self.root,
                max_steps=1,  # Only 1 step allowed, but 2 steps planned
                now_utc=self.now_utc,
                state_file=self.state_file,
            )
            self.assertFalse(receipt.success)
            self.assertEqual(receipt.exit_code, 1)
            self.assertIn("Step-cap breached", receipt.reason)
            self.assertTrue(self.state_file.exists())
            saved = json.loads(self.state_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["exit_code"], 1)

    def test_invalid_max_steps_zero_exit_1(self) -> None:
        """max_steps < 1 must immediately fail with Exit 1."""
        receipt = heal_monorepo(
            repo_root=self.root,
            max_steps=0,
            now_utc=self.now_utc,
        )
        self.assertFalse(receipt.success)
        self.assertEqual(receipt.exit_code, 1)
        self.assertIn("Step cap breached", receipt.reason)

    def test_disallowed_action_exit_1(self) -> None:
        """If an action is not in the explicit allowlist, fail with Exit 1."""
        restricted_allowlist = frozenset({"buildifier"})  # presubmit not allowed
        with patch("production.headless_healer.run_cmd") as mock_run:
            mock_run.return_value = (0, "buildifier passed", "")
            receipt = heal_monorepo(
                repo_root=self.root,
                max_steps=5,
                action_allowlist=restricted_allowlist,
                now_utc=self.now_utc,
            )
            self.assertFalse(receipt.success)
            self.assertEqual(receipt.exit_code, 1)
            self.assertIn("not in explicit allowlist", receipt.reason)

    def test_protected_path_block_exit_1(self) -> None:
        """Attempts to target OWNERS, bin/piper, production/*_gate.py, or .bazelrc must return Exit 1."""
        for blocked_path in ["OWNERS", "bin/piper", ".bazelrc", "production/sre_gate.py"]:
            self.assertTrue(is_protected_file(blocked_path, self.root))
            receipt = heal_monorepo(
                repo_root=self.root,
                max_steps=5,
                now_utc=self.now_utc,
                target_paths=[blocked_path],
            )
            self.assertFalse(receipt.success)
            self.assertEqual(receipt.exit_code, 1)
            self.assertIn("Protected path mutation attempt blocked", receipt.reason)

    def test_fuse_posix_ro_block_exit_1(self) -> None:
        """Attempts to target a 0o444 read-only sealed file must return Exit 1."""
        ro_file = self.root / "sealed_record.json"
        ro_file.write_text('{"sealed": true}', encoding="utf-8")
        ro_file.chmod(0o444)

        self.assertTrue(is_protected_file("sealed_record.json", self.root))
        receipt = heal_monorepo(
            repo_root=self.root,
            max_steps=5,
            now_utc=self.now_utc,
            target_paths=["sealed_record.json"],
        )
        self.assertFalse(receipt.success)
        self.assertEqual(receipt.exit_code, 1)

    def test_invalid_repo_root_exit_2(self) -> None:
        """Non-existent repo root directory must fail closed with Exit 2."""
        invalid_path = Path("/nonexistent/directory/for/testing")
        receipt = heal_monorepo(
            repo_root=invalid_path,
            now_utc=self.now_utc,
        )
        self.assertFalse(receipt.success)
        self.assertEqual(receipt.exit_code, 2)
        self.assertIn("Invalid repo root", receipt.reason)

    def test_bounded_pass_exit_0(self) -> None:
        """All allowed steps passing hermetically within step cap returns Exit 0."""
        with patch("production.headless_healer.run_cmd") as mock_run:
            mock_run.side_effect = [
                (0, "buildifier passed", ""),
                (0, "presubmit passed", ""),
            ]
            receipt = heal_monorepo(
                repo_root=self.root,
                max_steps=5,
                now_utc=self.now_utc,
                state_file=self.state_file,
            )
            self.assertTrue(receipt.success)
            self.assertEqual(receipt.exit_code, 0)
            self.assertEqual(receipt.steps_executed, 2)
            self.assertEqual(receipt.actions, ["buildifier", "presubmit"])
            self.assertTrue(self.state_file.exists())
            saved = json.loads(self.state_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["exit_code"], 0)

    def test_atomic_write_json(self) -> None:
        """atomic_write_json performs durable write."""
        target = self.root / "sub" / "state.json"
        data = {"key": "value", "step": 42}
        atomic_write_json(target, data)
        self.assertTrue(target.is_file())
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), data)

    def test_cli_exit_codes(self) -> None:
        """Verify CLI entrypoint returns 0, 1, 2."""
        # CLI exit 2 on invalid args
        self.assertEqual(main(["--max-steps", "invalid"]), 2)

        # CLI exit 0 on mock success
        with patch("production.headless_healer.run_cmd") as mock_run:
            mock_run.side_effect = [
                (0, "buildifier ok", ""),
                (0, "presubmit ok", ""),
            ]
            code = main(["--repo-root", str(self.root), "--max-steps", "5", "--json"])
            self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
