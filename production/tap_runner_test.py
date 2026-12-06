#!/usr/bin/env python3
"""Unit tests for production/tap_runner.py."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from production.tap_runner import run_tap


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


if __name__ == "__main__":
    unittest.main()
