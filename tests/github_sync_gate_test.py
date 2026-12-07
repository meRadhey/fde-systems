"""Scoped hermetic tests for zero-history public GitHub auto-push & SHA verify gate."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from production.github_sync import sync_public_github_snapshot

_GIT_ENV_STRIP = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


def clean_git_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in _GIT_ENV_STRIP:
        env.pop(key, None)
    return env


class TestGitHubSyncGate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.local_repo = self.root / "local"
        self.bare_remote = self.root / "public.git"
        self.local_repo.mkdir()
        self.bare_remote.mkdir()

        subprocess.run(["git", "init", "--bare", str(self.bare_remote)], check=True, capture_output=True, env=clean_git_env())
        subprocess.run(["git", "init", "-b", "master"], cwd=self.local_repo, check=True, capture_output=True, env=clean_git_env())
        subprocess.run(["git", "config", "user.email", "sre@google.com"], cwd=self.local_repo, check=True, env=clean_git_env())
        subprocess.run(["git", "config", "user.name", "SRE"], cwd=self.local_repo, check=True, env=clean_git_env())

        # Create 2 local commits on master to prove history is NOT pushed
        (self.local_repo / "README.md").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=self.local_repo, check=True, env=clean_git_env())
        subprocess.run(["git", "commit", "-m", "local 1"], cwd=self.local_repo, check=True, capture_output=True, env=clean_git_env())

        (self.local_repo / "README.md").write_text("v2\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=self.local_repo, check=True, env=clean_git_env())
        subprocess.run(["git", "commit", "-m", "local 2"], cwd=self.local_repo, check=True, capture_output=True, env=clean_git_env())

        subprocess.run(["git", "remote", "add", "public", str(self.bare_remote)], cwd=self.local_repo, check=True, env=clean_git_env())

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_initial_and_incremental_zero_history_push(self) -> None:
        sha1 = sync_public_github_snapshot(
            repo_root=self.local_repo,
            cl_id="CL_TEST_1",
            allow_in_pytest=True,
            pii_checker=lambda _: [],
        )
        count1 = subprocess.check_output(
            ["git", "rev-list", "--count", "refs/heads/main"],
            cwd=self.bare_remote,
            text=True,
            env=clean_git_env(),
        ).strip()
        self.assertEqual(count1, "1")

        # Second commit locally -> incremental -p parent_sha push
        (self.local_repo / "README.md").write_text("v3\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=self.local_repo, check=True, env=clean_git_env())
        subprocess.run(["git", "commit", "-m", "local 3"], cwd=self.local_repo, check=True, capture_output=True, env=clean_git_env())

        sha2 = sync_public_github_snapshot(
            repo_root=self.local_repo,
            cl_id="CL_TEST_2",
            allow_in_pytest=True,
            pii_checker=lambda _: [],
        )
        self.assertNotEqual(sha1, sha2)
        count2 = subprocess.check_output(
            ["git", "rev-list", "--count", "refs/heads/main"],
            cwd=self.bare_remote,
            text=True,
            env=clean_git_env(),
        ).strip()
        self.assertEqual(count2, "2")

    def test_pii_gate_blocks_push_and_logs_audit(self) -> None:
        with self.assertRaises(RuntimeError):
            sync_public_github_snapshot(
                repo_root=self.local_repo,
                cl_id="CL_PII_BLOCK",
                allow_in_pytest=True,
                pii_checker=lambda _: ["PII_SECRET_BLOCKED [SLACK_TOKEN] in foo.py:1"],
            )
        audit_file = self.local_repo / ".citc" / "healer_crash_audit.jsonl"
        self.assertTrue(audit_file.is_file())
        data = json.loads(audit_file.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(data["event"], "CRITICAL: GITHUB_SYNC_FAILED")
        self.assertEqual(data["cl_id"], "CL_PII_BLOCK")

    def test_sha_mismatch_fails_loud_and_logs_audit(self) -> None:
        orig_run = subprocess.run

        def fake_run(cmd, *args, **kwargs):
            res = orig_run(cmd, *args, **kwargs)
            if isinstance(cmd, list) and cmd[:3] == ["git", "ls-remote", "public"]:
                # Return a mismatched SHA on the post-push verification call
                if res.stdout.strip():
                    res.stdout = "0" * 40 + "\trefs/heads/main\n"
            return res

        with patch("production.github_sync.subprocess.run", side_effect=fake_run):
            with self.assertRaises(RuntimeError):
                sync_public_github_snapshot(
                    repo_root=self.local_repo,
                    cl_id="CL_SHA_MISMATCH",
                    allow_in_pytest=True,
                    pii_checker=lambda _: [],
                )
        audit_file = self.local_repo / ".citc" / "healer_crash_audit.jsonl"
        self.assertTrue(audit_file.is_file())
        self.assertIn("SHA mismatch", audit_file.read_text(encoding="utf-8"))
