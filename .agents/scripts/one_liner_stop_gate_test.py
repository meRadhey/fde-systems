#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic 0/1 unit tests for .agents/scripts/one_liner_stop_gate.py."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

WORKTREE_ROOT = Path(__file__).resolve().parents[2]
GATE_SCRIPT = WORKTREE_ROOT / ".agents" / "scripts" / "one_liner_stop_gate.py"
HOOKS_JSON = WORKTREE_ROOT / ".agents" / "hooks.json"


def _init_git_repo(repo_dir: Path, *, dirty: bool = False) -> None:
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    tracked = repo_dir / "README.md"
    tracked.write_text("clean\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, check=True)
    if dirty:
        (repo_dir / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")


class OneLinerStopGateTest(unittest.TestCase):
    """Validates deterministic Stop hook one_liner_stop_gate.py."""

    def _run_gate(self, raw_stdin: str, cwd: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(GATE_SCRIPT)],
            input=raw_stdin,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )

    def test_stop_hook_active_exits_0_with_no_continue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp)
            _init_git_repo(repo_dir, dirty=True)
            payload = {"stop_hook_active": True}
            res = self._run_gate(json.dumps(payload), repo_dir)
            self.assertEqual(res.returncode, 0)
            self.assertEqual(res.stdout.strip(), "")

    def test_clean_tree_with_one_liner_and_proof_cmd_exits_0(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp)
            _init_git_repo(repo_dir, dirty=False)
            transcript = repo_dir / "transcript.jsonl"
            transcript.write_text(
                "[1-LINER] Completed task cleanly.\n[PROOF_CMD] pytest -q\n",
                encoding="utf-8",
            )
            payload = {
                "stop_hook_active": False,
                "transcriptPath": str(transcript),
            }
            res = self._run_gate(json.dumps(payload), repo_dir)
            self.assertEqual(res.returncode, 0)
            self.assertEqual(res.stdout.strip(), "")

    def test_dirty_tree_without_one_liner_emits_continue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp)
            _init_git_repo(repo_dir, dirty=True)
            transcript = repo_dir / "transcript.jsonl"
            transcript.write_text("Edited file without final receipt.\n", encoding="utf-8")
            payload = {
                "stop_hook_active": False,
                "transcriptPath": str(transcript),
            }
            res = self._run_gate(json.dumps(payload), repo_dir)
            self.assertEqual(res.returncode, 0)
            out = json.loads(res.stdout.strip())
            self.assertEqual(out.get("decision"), "continue")
            self.assertEqual(
                out.get("reason"),
                "Dirty tree or unbuilt gap detected: emit [1-LINER] and [PROOF_CMD].",
            )

    def test_dirty_tree_with_both_markers_exits_0(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp)
            _init_git_repo(repo_dir, dirty=True)
            transcript = repo_dir / "transcript.jsonl"
            transcript.write_text(
                "[1-LINER] Added hook.\n[PROOF_CMD] pytest --disable-socket\n",
                encoding="utf-8",
            )
            payload = {
                "stop_hook_active": False,
                "transcriptPath": str(transcript),
            }
            res = self._run_gate(json.dumps(payload), repo_dir)
            self.assertEqual(res.returncode, 0)
            self.assertEqual(res.stdout.strip(), "")

    def test_gap_keyword_on_clean_tree_without_markers_emits_continue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp)
            _init_git_repo(repo_dir, dirty=False)
            transcript = repo_dir / "transcript.jsonl"
            transcript.write_text(
                "Note: remaining unbuilt gap in stop hook verification.\n",
                encoding="utf-8",
            )
            payload = {
                "stop_hook_active": False,
                "transcriptPath": str(transcript),
            }
            res = self._run_gate(json.dumps(payload), repo_dir)
            self.assertEqual(res.returncode, 0)
            out = json.loads(res.stdout.strip())
            self.assertEqual(out.get("decision"), "continue")

    def test_empty_and_invalid_stdin_handled_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp)
            _init_git_repo(repo_dir, dirty=False)
            for raw in ("", "   ", "{not valid json"):
                res = self._run_gate(raw, repo_dir)
                self.assertEqual(res.returncode, 0)
                self.assertEqual(res.stderr.strip(), "")

    def test_hooks_json_wires_stop_hook_preserving_existing(self) -> None:
        data = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))
        stop_hooks = data.get("fde-monorepo-gates", {}).get("Stop", [])
        self.assertIsInstance(stop_hooks, list)
        self.assertTrue(all(isinstance(item, dict) for item in stop_hooks))
        cmds = [item.get("command", "") for item in stop_hooks]
        self.assertTrue(any("cost_receipt.py" in c for c in cmds))
        self.assertTrue(any("PRESUBMIT.py" in c for c in cmds))
        self.assertTrue(any("one_liner_stop_gate.py" in c for c in cmds))


if __name__ == "__main__":
    unittest.main()
