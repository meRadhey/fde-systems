#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for PostToolUse formatter and syntax gate."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
FORMAT_SCRIPT = REPO_ROOT / ".agents" / "scripts" / "post_tool_format.py"


class PostToolFormatTest(unittest.TestCase):
    """Hermetic unit tests verifying PostToolUse formatting and syntax checks."""

    def _run_hook(self, raw_stdin: str) -> tuple[int, dict]:
        res = subprocess.run(
            [sys.executable, str(FORMAT_SCRIPT)],
            input=raw_stdin,
            capture_output=True,
            text=True,
        )
        out_json = json.loads(res.stdout.strip()) if res.stdout.strip() else {}
        return res.returncode, out_json

    def test_valid_py_returns_zero(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            py_file = Path(tmpdir) / "valid.py"
            py_file.write_text("def ok():\n    return 42\n", encoding="utf-8")
            payload = {"toolCall": {"name": "write_file", "args": {"Path": str(py_file)}}}
            ret, out = self._run_hook(json.dumps(payload))
        self.assertEqual(ret, 0)
        self.assertEqual(out, {"status": "ok"})

    def test_invalid_syntax_py_returns_one(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            py_file = Path(tmpdir) / "broken.py"
            py_file.write_text("def broken(:\n    pass\n", encoding="utf-8")
            payload = {"args": {"path": str(py_file)}}
            ret, out = self._run_hook(json.dumps(payload))
        self.assertEqual(ret, 1)
        self.assertEqual(out.get("status"), "error")
        self.assertTrue(out.get("reason"))

    def test_nonexistent_path_returns_zero(self):
        payload = {"toolCall": {"args": {"Path": "/tmp/definitely_missing_fde_file_12345.py"}}}
        ret, out = self._run_hook(json.dumps(payload))
        self.assertEqual(ret, 0)
        self.assertEqual(out, {"status": "ok"})

    def test_empty_stdin_returns_zero(self):
        ret, out = self._run_hook("")
        self.assertEqual(ret, 0)
        self.assertEqual(out, {"status": "ok"})

    def test_bzl_file_runs_buildifier_and_returns_zero(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bzl_file = Path(tmpdir) / "BUILD.bazel"
            bzl_file.write_text('py_library(name="demo",srcs=["demo.py"])\n', encoding="utf-8")
            payload = {"toolCall": {"args": {"Path": str(bzl_file)}}}
            ret, out = self._run_hook(json.dumps(payload))
        self.assertEqual(ret, 0)
        self.assertEqual(out, {"status": "ok"})


if __name__ == "__main__":
    unittest.main()
