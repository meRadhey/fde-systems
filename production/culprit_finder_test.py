"""Hermetic unit tests for production/culprit_finder.py."""

import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from production.culprit_finder import find_culprit


class TestCulpritFinder(unittest.TestCase):
    def test_find_culprit_parses_sha_and_resets(self) -> None:
        mock_start = MagicMock(returncode=0, stdout="", stderr="")
        mock_run = MagicMock(
            returncode=0,
            stdout="deadbeef1234567 is the first bad commit\n",
            stderr="",
        )
        mock_reset = MagicMock(returncode=0, stdout="", stderr="")
        with patch(
            "production.culprit_finder.subprocess.run",
            side_effect=[mock_start, mock_run, mock_reset],
        ) as mock_sub:
            res = find_culprit(good_ref="abc1234", bad_ref="HEAD", repo_root=Path("."))
            self.assertEqual(res.exit_code, 0)
            self.assertEqual(res.culprit_sha, "deadbeef1234567")
            self.assertEqual(mock_sub.call_count, 3)


if __name__ == "__main__":
    unittest.main()
