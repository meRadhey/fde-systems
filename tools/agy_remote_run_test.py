"""Unit and boundary tests for tools.agy_remote_run."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest

from tools.agy_remote_run import (
    AGYRunReceipt,
    execute_remote_run,
    resolve_prompt,
)


class AGYRemoteRunTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.test_root = Path(self.temp_dir.name)
        self.receipt_path = self.test_root / ".citc" / "last_remote_run.json"
        self.fake_agy = self.test_root / "fake_agy"
        self.fake_agy.write_text("#!/bin/sh\necho '{\"status\": \"ok\"}'\n")
        self.fake_agy.chmod(0o755)
        self.now_utc = datetime(2026, 11, 30, 0, 0, 0, tzinfo=timezone.utc)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_dry_run_with_valid_base64_prompt_returns_exit_0(self) -> None:
        prompt_raw = "Refactor tools/session_bind.py to comply with SRE Law #1"
        prompt_b64 = base64.b64encode(prompt_raw.encode("utf-8")).decode("utf-8")

        code, receipt = execute_remote_run(
            prompt_b64=prompt_b64,
            dry_run=True,
            now_utc=self.now_utc,
            receipt_path=self.receipt_path,
            dispatch_slack=False,
        )

        self.assertEqual(code, 0)
        self.assertEqual(receipt.exit_code, 0)
        self.assertTrue(receipt.dry_run)
        self.assertEqual(receipt.prompt, prompt_raw)
        self.assertTrue(self.receipt_path.exists())

        persisted = json.loads(self.receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["exit_code"], 0)
        self.assertEqual(persisted["prompt"], prompt_raw)

    def test_empty_or_whitespace_prompt_returns_exit_1(self) -> None:
        # 1. Plaintext empty
        code, receipt = execute_remote_run(
            prompt="   ",
            dry_run=True,
            now_utc=self.now_utc,
            receipt_path=self.receipt_path,
            dispatch_slack=False,
        )
        self.assertEqual(code, 1)
        self.assertEqual(receipt.exit_code, 1)

        # 2. Base64 empty
        b64_empty = base64.b64encode(b"   ").decode("utf-8")
        code, receipt = execute_remote_run(
            prompt_b64=b64_empty,
            dry_run=True,
            now_utc=self.now_utc,
            receipt_path=self.receipt_path,
            dispatch_slack=False,
        )
        self.assertEqual(code, 1)
        self.assertEqual(receipt.exit_code, 1)

        # 3. None provided
        code, receipt = execute_remote_run(
            prompt=None,
            prompt_b64=None,
            dry_run=True,
            now_utc=self.now_utc,
            receipt_path=self.receipt_path,
            dispatch_slack=False,
        )
        self.assertEqual(code, 1)
        self.assertEqual(receipt.exit_code, 1)

    def test_missing_agy_binary_returns_exit_2(self) -> None:
        missing_bin = self.test_root / "nonexistent_bin"
        code, receipt = execute_remote_run(
            prompt="echo test",
            dry_run=False,
            now_utc=self.now_utc,
            agy_bin=missing_bin,
            receipt_path=self.receipt_path,
            dispatch_slack=False,
        )
        self.assertEqual(code, 2)
        self.assertEqual(receipt.exit_code, 2)
        self.assertIn("Missing AGY binary", receipt.stderr)
        self.assertTrue(self.receipt_path.exists())

    def test_resolve_prompt_mutual_exclusion(self) -> None:
        with self.assertRaises(ValueError):
            resolve_prompt(prompt="foo", prompt_b64="YmFy")

    def test_resolve_prompt_invalid_base64(self) -> None:
        with self.assertRaises(ValueError):
            resolve_prompt(prompt=None, prompt_b64="!!!not_valid_b64!!!")


if __name__ == "__main__":
    unittest.main()
