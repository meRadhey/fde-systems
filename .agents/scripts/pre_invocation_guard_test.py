#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic 0/1 unit tests for .agents/scripts/pre_invocation_guard.py."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

WORKTREE_ROOT = Path(__file__).resolve().parents[2]
GUARD_SCRIPT = WORKTREE_ROOT / ".agents" / "scripts" / "pre_invocation_guard.py"
HOOKS_JSON = WORKTREE_ROOT / ".agents" / "hooks.json"


class PreInvocationGuardTest(unittest.TestCase):
    """Validates 0-token ADK PreInvocation gate and hooks.json wiring."""

    def test_hooks_json_wires_pre_invocation_under_fde_monorepo_gates(self) -> None:
        data = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))
        gates = data.get("fde-monorepo-gates", {})
        self.assertIn("PreInvocation", gates)
        pre_inv = gates["PreInvocation"]
        self.assertIsInstance(pre_inv, list)
        self.assertGreater(len(pre_inv), 0)
        cmds = json.dumps(pre_inv)
        self.assertIn("scripts/pre_invocation_guard.py", cmds)

    def _run_in_tmp(self, session_data: dict | None, payload: dict, env_extra: dict | None = None) -> tuple[int, dict]:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            script_copy = root / ".agents" / "scripts" / "pre_invocation_guard.py"
            script_copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(GUARD_SCRIPT, script_copy)
            (root / ".citc").mkdir(parents=True, exist_ok=True)
            if session_data is not None:
                (root / ".citc" / "active_session.json").write_text(json.dumps(session_data), encoding="utf-8")
            env = os.environ.copy()
            env.pop("FDE_BREAK_GLASS", None)
            if env_extra:
                env.update(env_extra)
            res = subprocess.run(
                [sys.executable, str(script_copy)],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env=env,
            )
            out = json.loads(res.stdout.strip().splitlines()[-1]) if res.stdout.strip() else {}
            return res.returncode, out

    def test_healthy_session_allows_exit_0(self) -> None:
        rc, out = self._run_in_tmp(
            {"budget_remaining_usd": 1.5, "cl_id": "CL_20261210_test"},
            {"agent": "builder", "model": "flash"},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out.get("decision"), "allow")

    def test_budget_exhausted_denies_exit_1(self) -> None:
        rc, out = self._run_in_tmp(
            {"budget_remaining_usd": 0.0, "cl_id": "CL_20261210_test"},
            {"agent": "builder", "model": "flash"},
        )
        self.assertEqual(rc, 1)
        self.assertEqual(out.get("decision"), "deny")
        self.assertIn("budget_remaining_usd", out.get("reason", ""))

    def test_inherit_model_denies_exit_1(self) -> None:
        rc, out = self._run_in_tmp(
            {"budget_remaining_usd": 1.5},
            {"agent": "builder", "model": "inherit"},
        )
        self.assertEqual(rc, 1)
        self.assertEqual(out.get("decision"), "deny")

    def test_break_glass_allows_exit_0_even_on_zero_budget(self) -> None:
        rc, out = self._run_in_tmp(
            {"budget_remaining_usd": 0.0},
            {"agent": "builder", "model": "inherit"},
            env_extra={"FDE_BREAK_GLASS": "1"},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out.get("decision"), "allow")


if __name__ == "__main__":
    unittest.main()
