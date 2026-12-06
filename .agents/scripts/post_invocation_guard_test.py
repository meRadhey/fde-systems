#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for PostInvocation telemetry guard."""

import json
import subprocess
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
GUARD_SCRIPT = REPO_ROOT / ".agents" / "scripts" / "post_invocation_guard.py"
INVOCATIONS_LOG = REPO_ROOT / ".agents" / "telemetry" / "invocations.jsonl"


class PostInvocationGuardTest(unittest.TestCase):
    """Hermetic unit tests verifying PostInvocation JSONL telemetry."""

    def _line_count(self) -> int:
        if not INVOCATIONS_LOG.exists():
            return 0
        return len(INVOCATIONS_LOG.read_text(encoding="utf-8").splitlines())

    def _run_guard(self, raw_stdin: str) -> tuple[int, dict, dict]:
        before_count = self._line_count()
        res = subprocess.run(
            [sys.executable, str(GUARD_SCRIPT)],
            input=raw_stdin,
            capture_output=True,
            text=True,
        )
        out_json = json.loads(res.stdout.strip()) if res.stdout.strip() else {}
        lines = INVOCATIONS_LOG.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), before_count + 1)
        last_record = json.loads(lines[-1])
        return res.returncode, out_json, last_record

    def test_empty_stdin_returns_zero(self):
        ret, out, record = self._run_guard("")
        self.assertEqual(ret, 0)
        self.assertEqual(out, {"status": "ok"})
        self.assertEqual(record.get("event"), "PostInvocation")
        self.assertEqual(record.get("status"), "ok")
        self.assertEqual(record.get("agent"), "unknown")
        self.assertTrue(record.get("ts"))

    def test_json_payload_writes_valid_jsonl_line(self):
        payload = {"agent": "fde-builder", "hookEventName": "PostInvocation"}
        ret, out, record = self._run_guard(json.dumps(payload))
        self.assertEqual(ret, 0)
        self.assertEqual(out, {"status": "ok"})
        self.assertEqual(record.get("event"), "PostInvocation")
        self.assertEqual(record.get("agent"), "fde-builder")
        self.assertEqual(record.get("status"), "ok")
        self.assertTrue(record.get("ts"))


if __name__ == "__main__":
    unittest.main()
