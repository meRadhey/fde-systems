#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit tests for Phase 0 Sniper PreToolUse Hook."""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

WORKTREE_ROOT = Path(__file__).resolve().parent.parent.parent
ACTIVE_WORKTREE = (
    WORKTREE_ROOT
    if ".citc/stream_" in str(WORKTREE_ROOT)
    else WORKTREE_ROOT / ".citc" / "stream_test"
)
HOOK_SCRIPT = WORKTREE_ROOT / ".agents" / "scripts" / "sniper_pre_tool_hook.py"


class SniperPreToolHookTest(unittest.TestCase):
    """Verify Sniper PreToolUse allow/deny contracts across repo and external paths."""

    def _run_hook(self, payload: dict) -> tuple[int, dict]:
        env = os.environ.copy()
        env["PYTHONPATH"] = str(WORKTREE_ROOT)
        res = subprocess.run(
            [sys.executable, str(HOOK_SCRIPT)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            cwd=str(WORKTREE_ROOT),
        )
        out_json = json.loads(res.stdout.strip()) if res.stdout.strip() else {}
        return res.returncode, out_json

    def test_valid_repo_file_is_allowed(self):
        """Canonical package paths and governance files inside repo must return Exit 0."""
        payload = {
            "toolCall": {
                "name": "edit_file",
                "args": {
                    "Path": str(ACTIVE_WORKTREE / "services" / "vqlake" / "whatsapp_daemon.py"),
                },
            }
        }
        ret, out = self._run_hook(payload)
        self.assertEqual(ret, 0)
        self.assertEqual(out.get("decision"), "allow")
        self.assertTrue(out.get("reason", "").startswith("SNIPER_LOCK_OK"))

    def test_citc_worktree_valid_file_is_allowed(self):
        """Canonical package paths inside .citc/stream_*/ must be allowed."""
        payload = {
            "toolCall": {
                "toolName": "replace_file_content",
                "arguments": {
                    "TargetFile": str(
                        WORKTREE_ROOT / ".citc" / "stream_cl_demo" / "util" / "sniper.py"
                    ),
                },
            }
        }
        ret, out = self._run_hook(payload)
        self.assertEqual(ret, 0)
        self.assertEqual(out.get("decision"), "allow")
        self.assertTrue(out.get("reason", "").startswith("SNIPER_LOCK_OK"))

    def test_external_gemini_path_is_allowed(self):
        """Paths outside the repo (e.g. ~/.gemini/, /tmp/) must return SNIPER_SKIP_EXTERNAL."""
        payload = {
            "toolCall": {
                "name": "write_to_file",
                "args": {
                    "file_path": "~/.gemini/config/settings.json",
                },
            }
        }
        ret, out = self._run_hook(payload)
        self.assertEqual(ret, 0)
        self.assertEqual(out.get("decision"), "allow")
        self.assertEqual(out.get("reason"), "SNIPER_SKIP_EXTERNAL")

    def test_ungrounded_core_dir_is_denied(self):
        """Invented/banned top-level directory core/foo.py inside repo must return Exit 1."""
        payload = {
            "toolCall": {
                "name": "write_file",
                "args": {
                    "Path": str(WORKTREE_ROOT / "core" / "foo.py"),
                },
            }
        }
        ret, out = self._run_hook(payload)
        self.assertEqual(ret, 1)
        self.assertEqual(out.get("decision"), "deny")
        self.assertTrue(out.get("reason", "").startswith("SNIPER_LOCK_FAILED"))

    def test_ungrounded_citc_core_dir_is_denied(self):
        """Invented core/foo.py inside .citc/stream_*/ must also return Exit 1."""
        payload = {
            "toolCall": {
                "name": "edit_file",
                "args": {
                    "path": str(WORKTREE_ROOT / ".citc" / "stream_cl_demo" / "core" / "foo.py"),
                },
            }
        }
        ret, out = self._run_hook(payload)
        self.assertEqual(ret, 1)
        self.assertEqual(out.get("decision"), "deny")
        self.assertTrue(out.get("reason", "").startswith("SNIPER_LOCK_FAILED"))

    def test_allowed_special_paths_bypass_sniper(self):
        """Paths in .agents/, g3doc/, and BUILD.bazel must be allowed; *_test.py must NOT bypass."""
        for rel in (
            ".agents/hooks.json",
            "g3doc/architecture.md",
            "services/vqlake/BUILD.bazel",
        ):
            payload = {
                "toolCall": {
                    "name": "write_file",
                    "args": {"Path": str(WORKTREE_ROOT / rel)},
                }
            }
            ret, out = self._run_hook(payload)
            self.assertEqual(ret, 0, msg=f"Expected allow for {rel}, got {out}")

        blocked_test_payload = {
            "toolCall": {
                "name": "write_file",
                "args": {"Path": str(WORKTREE_ROOT / "core/foo_test.py")},
            }
        }
        ret, out = self._run_hook(blocked_test_payload)
        self.assertEqual(ret, 1, msg=f"Expected deny for core/foo_test.py without sniper_lock, got {out}")
        self.assertEqual(out.get("decision"), "deny")

    def test_adversarial_missing_read_receipt_is_denied(self):
        """Editing an existing worktree file without an entry in .citc/read_receipts.jsonl must exit 1."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / ".citc" / "stream_cl_test"
            svc_dir = wt / "services" / "vqlake"
            svc_dir.mkdir(parents=True)
            target = svc_dir / "whatsapp_daemon.py"
            target.write_text("# dummy\n", encoding="utf-8")
            (wt / ".citc").mkdir(parents=True, exist_ok=True)
            payload = {
                "toolCall": {
                    "name": "edit_file",
                    "args": {"Path": str(target)},
                }
            }
            ret, out = self._run_hook(payload)
            self.assertEqual(ret, 1)
            self.assertEqual(out.get("decision"), "deny")
            self.assertIn("SNIPER_LOCK_FAILED", out.get("reason", ""))

    def test_adversarial_stale_sha256_receipt_is_denied(self):
        """Editing an existing worktree file with a mismatched/stale SHA-256 hash must exit 1."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / ".citc" / "stream_cl_test"
            svc_dir = wt / "services" / "vqlake"
            svc_dir.mkdir(parents=True)
            target = svc_dir / "whatsapp_daemon.py"
            target.write_text("# current content\n", encoding="utf-8")
            citc_dir = wt / ".citc"
            citc_dir.mkdir(parents=True, exist_ok=True)
            (citc_dir / "read_receipts.jsonl").write_text(
                json.dumps({"target_file": "services/vqlake/whatsapp_daemon.py", "file_sha256": "0" * 64}) + "\n",
                encoding="utf-8",
            )
            payload = {
                "toolCall": {
                    "name": "edit_file",
                    "args": {"Path": str(target)},
                }
            }
            ret, out = self._run_hook(payload)
            self.assertEqual(ret, 1)
            self.assertEqual(out.get("decision"), "deny")

    def test_adversarial_corrupt_jsonl_line_survives_and_denies_without_match(self):
        """Malformed JSON lines in read_receipts.jsonl do not crash and still deny ungrounded writes."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / ".citc" / "stream_cl_test"
            svc_dir = wt / "services" / "vqlake"
            svc_dir.mkdir(parents=True)
            target = svc_dir / "whatsapp_daemon.py"
            target.write_text("# current content\n", encoding="utf-8")
            citc_dir = wt / ".citc"
            citc_dir.mkdir(parents=True, exist_ok=True)
            (citc_dir / "read_receipts.jsonl").write_text(
                "{corrupt json line\n",
                encoding="utf-8",
            )
            payload = {
                "toolCall": {
                    "name": "edit_file",
                    "args": {"Path": str(target)},
                }
            }
            ret, out = self._run_hook(payload)
            self.assertEqual(ret, 1)
            self.assertEqual(out.get("decision"), "deny")

    def test_adversarial_path_traversal_escape_is_denied(self):
        """../ traversal targeting trunk outside .citc/stream_* must exit 1."""
        payload = {
            "toolCall": {
                "name": "edit_file",
                "args": {
                    "Path": str(ACTIVE_WORKTREE / ".." / ".." / "services" / "vqlake" / "whatsapp_daemon.py"),
                },
            }
        }
        ret, out = self._run_hook(payload)
        self.assertEqual(ret, 1)
        self.assertEqual(out.get("decision"), "deny")

    def test_adversarial_ungrounded_new_file_without_build_receipt_is_denied(self):
        """Creating a new file in services/ or production/ without a BUILD.bazel receipt must exit 1."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / ".citc" / "stream_cl_test"
            svc_dir = wt / "services" / "vqlake"
            svc_dir.mkdir(parents=True)
            (wt / ".citc").mkdir(parents=True, exist_ok=True)
            target = svc_dir / "brand_new_ungrounded_module.py"
            payload = {
                "toolCall": {
                    "name": "write_file",
                    "args": {"Path": str(target)},
                }
            }
            ret, out = self._run_hook(payload)
            self.assertEqual(ret, 1)
            self.assertEqual(out.get("decision"), "deny")

    def test_worktree_falls_back_to_trunk_read_receipts_when_absent(self):
        """When <worktree>/.citc/read_receipts.jsonl is absent, fallback to <trunk>/.citc/read_receipts.jsonl."""
        import hashlib
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            trunk = Path(tmp)
            wt = trunk / ".citc" / "stream_cl_test"
            svc_dir = wt / "services" / "vqlake"
            svc_dir.mkdir(parents=True)
            (wt / ".citc").mkdir(parents=True, exist_ok=True)
            target = svc_dir / "whatsapp_daemon.py"
            content = b"# trunk receipt fallback test\n"
            target.write_bytes(content)
            sha = hashlib.sha256(content).hexdigest()
            (trunk / ".citc" / "read_receipts.jsonl").write_text(
                json.dumps({"target_file": "services/vqlake/whatsapp_daemon.py", "file_sha256": sha}) + "\n",
                encoding="utf-8",
            )
            payload = {
                "toolCall": {
                    "name": "edit_file",
                    "args": {"Path": str(target)},
                }
            }
            ret, out = self._run_hook(payload)
            self.assertEqual(ret, 0, msg=f"Expected trunk fallback allow, got {out}")
            self.assertEqual(out.get("decision"), "allow")


if __name__ == "__main__":
    unittest.main()
