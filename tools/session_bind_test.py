#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic Unit Tests for Canonical SRE Session & Workspace Naming Engine."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from tools.session_bind import (
    CANONICAL_SESSION_REGEX,
    GENERIC_TITLES_PATTERN,
    bind_session,
    derive_slug,
    discover_change_type,
    discover_cl_id,
    discover_service,
    emit_osc_sequences,
    expire_session,
    normalize_slug,
    status_session,
    validate_session_title,
)


class TestCanonicalTaxonomyRegex(unittest.TestCase):
    """Validates strict regex conformity and rejection of non-conforming titles."""

    def test_valid_canonical_titles(self):
        valid_cases = [
            "[production] CL_20261127_a5221764 :: FEAT: canonical-sre-session-naming-engine",
            "[base] CL_20261127_12345678 :: FIX: memory-hash-sync-fix",
            "[services/vqlake] CL_20261127_abcdef01 :: HARDEN: zoho-invoice-reconciler",
            "[infra] CL_20261127_00000000 :: AUDIT: presubmit-tap-shield",
            "[production] CL_20261127_11223344 :: HOTFIX: zero-day-rate-limit",
            "[services/botmart] CL_20261127_55667788 :: PERF: async-batch-sniper",
            "[services/idfc_dispute] CL_20261127_cafebabe :: FEAT: dossier-pdf-generator",
        ]
        for title in valid_cases:
            with self.subTest(title=title):
                self.assertTrue(
                    validate_session_title(title),
                    f"Title failed validation unexpectedly: {title}",
                )

    def test_rejection_of_generic_titles(self):
        generic_cases = [
            "Session Resume...",
            "Untitled",
            "New session",
            "Fix bug in system",
            "WIP: working on something",
            "temp task",
            "test session",
        ]
        for title in generic_cases:
            with self.subTest(title=title):
                self.assertFalse(
                    validate_session_title(title),
                    f"Generic title was not rejected: {title}",
                )

    def test_rejection_of_invalid_packages(self):
        invalid_packages = [
            "[unknown] CL_20261127_12345678 :: FEAT: test-task",
            "[core] CL_20261127_12345678 :: FEAT: test-task",
            "[services/] CL_20261127_12345678 :: FEAT: test-task",
            "[service/vqlake] CL_20261127_12345678 :: FEAT: test-task",
            "[] CL_20261127_12345678 :: FEAT: test-task",
        ]
        for title in invalid_packages:
            with self.subTest(title=title):
                self.assertFalse(validate_session_title(title))

    def test_rejection_of_invalid_change_types(self):
        invalid_types = [
            "[production] CL_20261127_12345678 :: CHORE: test-task",
            "[production] CL_20261127_12345678 :: REFACTOR: test-task",
            "[production] CL_20261127_12345678 :: DOCS: test-task",
            "[production] CL_20261127_12345678 :: UPDATE: test-task",
            "[production] CL_20261127_12345678 :: feat: test-task",  # Lowercase not allowed
        ]
        for title in invalid_types:
            with self.subTest(title=title):
                self.assertFalse(validate_session_title(title))

    def test_rejection_of_invalid_cl_ids(self):
        invalid_cls = [
            "[production] CL_123 :: FEAT: test-task",
            "[production] cl_20261127_12345678 :: FEAT: test-task",  # Lowercase CL
            "[production] CL_20261127_xyz :: FEAT: test-task",
            "[production] CL_20261127_123456789 :: FEAT: test-task",  # 9 hex chars
            "[production] CL_2026112_12345678 :: FEAT: test-task",  # 7 digits date
        ]
        for title in invalid_cls:
            with self.subTest(title=title):
                self.assertFalse(validate_session_title(title))

    def test_rejection_of_invalid_slugs(self):
        invalid_slugs = [
            "[production] CL_20261127_12345678 :: FEAT: a",  # < 4 chars
            "[production] CL_20261127_12345678 :: FEAT: abc",  # 3 chars
            "[production] CL_20261127_12345678 :: FEAT: abc-",  # Trailing hyphen
            "[production] CL_20261127_12345678 :: FEAT: -abc",  # Leading hyphen
            "[production] CL_20261127_12345678 :: FEAT: Test-Slug",  # Uppercase
            "[production] CL_20261127_12345678 :: FEAT: test_slug",  # Underscore
            "[production] CL_20261127_12345678 :: FEAT: " + ("a" * 61),  # > 60 chars
        ]
        for title in invalid_slugs:
            with self.subTest(title=title):
                self.assertFalse(validate_session_title(title))


class TestNormalizeSlug(unittest.TestCase):
    """Validates normalization of arbitrary intent strings into canonical slugs."""

    def test_slug_normalization(self):
        cases = [
            ("feat(tools): canonical sre session naming engine", "canonical-sre-session-naming-engine"),
            ("fix: memory leak in worker", "memory-leak-in-worker"),
            ("harden(vqlake): GST invoice reconciliation", "gst-invoice-reconciliation"),
            ("hotfix: P0 rate limiter crash!!!", "p0-rate-limiter-crash"),
            ("ab", "ab-cl"),  # Too short, auto-extended
            ("a" * 100, ("a" * 60)),  # Truncated to 60
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                norm = normalize_slug(raw)
                self.assertEqual(norm, expected)
                self.assertGreaterEqual(len(norm), 4)
                self.assertLessEqual(len(norm), 60)
                self.assertTrue(norm[0].isalnum())
                self.assertTrue(norm[-1].isalnum())


class TestAtomicPersistenceAndOsc(unittest.TestCase):
    """Validates atomic .citc/active_session.json writing and ANSI OSC emission."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="fde_session_test_")
        self.repo_root = Path(self.test_dir)

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_atomic_persistence(self):
        stream = io.StringIO()
        code, title = bind_session(
            repo_root=self.repo_root,
            cl_id="CL_20261127_12345678",
            service="production",
            change_type="FEAT",
            slug="session-naming-engine",
            stream=stream,
        )
        self.assertEqual(code, 0)
        self.assertEqual(title, "[production] CL_20261127_12345678 :: FEAT: session-naming-engine")

        session_file = self.repo_root / ".citc" / "active_session.json"
        self.assertTrue(session_file.is_file())

        with open(session_file, "r", encoding="utf-8") as f:
            data = json.load(f)

        self.assertEqual(data["session_title"], "[production] CL_20261127_12345678 :: FEAT: session-naming-engine")
        self.assertEqual(data["cl_id"], "CL_20261127_12345678")
        self.assertEqual(data["service"], "production")
        self.assertEqual(data["change_type"], "FEAT")
        self.assertEqual(data["host"], "darwin")
        self.assertIn("updated_at_utc", data)
        self.assertIn("cumulative_tokens", data)
        self.assertIn("cost_usd", data)
        self.assertIn("cost_inr", data)
        self.assertIn("compute_mol", data)
        self.assertIn("budget_remaining_usd", data)

        # Verify ANSI OSC escape sequences emitted to stream
        output = stream.getvalue()
        self.assertIn("]0;[production] CL_20261127_12345678 :: FEAT: session-naming-engine", output)
        self.assertIn("]1;[production] CL_20261127_12345678 :: FEAT: session-naming-engine", output)

    def test_status_session_lifecycle(self):
        stream = io.StringIO()
        # 1. Status with missing file -> Exit 1
        code, data = status_session(repo_root=self.repo_root, stream=stream)
        self.assertEqual(code, 1)
        self.assertIn("error", data)

        # 2. Status with corrupt file -> Exit 2
        citc_dir = self.repo_root / ".citc"
        citc_dir.mkdir(parents=True, exist_ok=True)
        session_file = citc_dir / "active_session.json"
        session_file.write_text("{ corrupt json :::: ", encoding="utf-8")
        code, data = status_session(repo_root=self.repo_root, stream=stream)
        self.assertEqual(code, 2)
        self.assertIn("error", data)

        # 3. Status with non-conforming title -> Exit 1
        invalid_payload = {
            "session_title": "Untitled Session",
            "cl_id": "CL_20261127_12345678",
            "service": "production",
            "change_type": "FEAT",
        }
        session_file.write_text(json.dumps(invalid_payload), encoding="utf-8")
        code, data = status_session(repo_root=self.repo_root, stream=stream)
        self.assertEqual(code, 1)
        self.assertIn("Non-conforming session title", data.get("error", ""))

        # 4. Status with valid conforming title -> Exit 0 and emits OSC
        valid_payload = {
            "session_title": "[base] CL_20261127_cafebabe :: AUDIT: memory-sync-audit",
            "cl_id": "CL_20261127_cafebabe",
            "service": "base",
            "change_type": "AUDIT",
            "host": "darwin",
            "updated_at_utc": "2026-11-27T12:00:00Z",
        }
        session_file.write_text(json.dumps(valid_payload), encoding="utf-8")
        stream = io.StringIO()
        code, data = status_session(repo_root=self.repo_root, stream=stream)
        self.assertEqual(code, 0)
        self.assertEqual(data["session_title"], "[base] CL_20261127_cafebabe :: AUDIT: memory-sync-audit")
        self.assertIn("]0;[base] CL_20261127_cafebabe :: AUDIT: memory-sync-audit", stream.getvalue())


    def test_expire_session_lifecycle(self):
        # 1. Bind an active session
        stream = io.StringIO()
        code, _ = bind_session(
            repo_root=self.repo_root,
            cl_id="CL_20261129_11112222",
            service="base",
            change_type="HARDEN",
            slug="expire-test-task",
            stream=stream,
        )
        self.assertEqual(code, 0)

        # 2. Expire the active session
        expire_stream = io.StringIO()
        code, expired_data = expire_session(
            repo_root=self.repo_root,
            cl_id="CL_20261129_11112222",
            stream=expire_stream,
        )
        self.assertEqual(code, 0)
        self.assertEqual(expired_data["status"], "SUBMITTED")
        self.assertEqual(expired_data["cl_id"], "CL_20261129_11112222")

        # 3. Status session reports SUBMITTED and re-emits [TRUNK] CLEAN
        status_stream = io.StringIO()
        code, status_data = status_session(repo_root=self.repo_root, stream=status_stream)
        self.assertEqual(code, 0)
        self.assertEqual(status_data["status"], "SUBMITTED")
        self.assertIn("[TRUNK] CLEAN", status_stream.getvalue())

        # 4. discover_cl_id ignores SUBMITTED active session
        discovered = discover_cl_id(self.repo_root)
        self.assertIsNone(discovered)

    def test_expire_session_cl_mismatch(self):
        # Bind session with CL A
        bind_session(
            repo_root=self.repo_root,
            cl_id="CL_20261129_aaaaaaaa",
            service="base",
            change_type="FIX",
            slug="cl-a-task",
        )
        # Attempt to expire with CL B
        code, data = expire_session(
            repo_root=self.repo_root,
            cl_id="CL_20261129_bbbbbbbb",
        )
        self.assertEqual(code, 0)
        self.assertEqual(data["status"], "CL_MISMATCH")
        self.assertEqual(data["active_cl"], "CL_20261129_aaaaaaaa")


class TestAutoDiscovery(unittest.TestCase):
    """Validates auto-discovery of CL ID, service, and change type from workspace state."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="fde_discovery_test_")
        self.repo_root = Path(self.test_dir)

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_discover_cl_id_from_agents_cl(self):
        cl_dir = self.repo_root / ".agents" / "cl" / "CL_20261127_87654321"
        cl_dir.mkdir(parents=True, exist_ok=True)
        discovered = discover_cl_id(self.repo_root)
        self.assertEqual(discovered, "CL_20261127_87654321")

    def test_discover_service_and_type_from_metadata(self):
        cl_id = "CL_20261127_99887766"
        cl_dir = self.repo_root / ".agents" / "cl" / cl_id
        cl_dir.mkdir(parents=True, exist_ok=True)
        meta_file = cl_dir / "metadata.json"
        meta_file.write_text(json.dumps({
            "cl_id": cl_id,
            "description": "fix(production): circuit breaker cascade failure",
        }), encoding="utf-8")

        svc = discover_service(self.repo_root, cl_id=cl_id)
        self.assertEqual(svc, "production")

        ctype = discover_change_type(self.repo_root, cl_id=cl_id)
        self.assertEqual(ctype, "FIX")

        slug = derive_slug(self.repo_root, cl_id=cl_id)
        self.assertEqual(slug, "circuit-breaker-cascade-failure")


class TestCliExecution(unittest.TestCase):
    """Validates subprocess execution of tools.session_bind and bin/piper session."""

    def test_cli_help(self):
        cmd = [sys.executable, "-m", "tools.session_bind", "--help"]
        res = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0)
        self.assertIn("Canonical SRE Session & Workspace Naming Engine", res.stdout)

    def test_cli_bind_and_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            # Create dummy CL
            cl_id = "CL_20261127_12345678"
            cl_dir = tmp_root / ".agents" / "cl" / cl_id
            cl_dir.mkdir(parents=True, exist_ok=True)
            (cl_dir / "metadata.json").write_text(json.dumps({
                "cl_id": cl_id,
                "description": "feat(tools): session naming CLI test",
            }), encoding="utf-8")

            # Run tools.session_bind bind
            env = dict(os.environ)
            env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)

            cmd = [
                sys.executable,
                "-m",
                "tools.session_bind",
                "bind",
                "--cl-id", cl_id,
                "--service", "infra",
                "--type", "FEAT",
                "--slug", "cli-test-session",
            ]
            res = subprocess.run(cmd, cwd=str(tmp_root), capture_output=True, text=True, env=env)
            self.assertEqual(res.returncode, 0)
            self.assertIn("ACTIVE_SESSION: [infra] CL_20261127_12345678 :: FEAT: cli-test-session", res.stdout)

            # Run tools.session_bind status
            cmd_status = [sys.executable, "-m", "tools.session_bind", "status"]
            res_status = subprocess.run(cmd_status, cwd=str(tmp_root), capture_output=True, text=True, env=env)
            self.assertEqual(res_status.returncode, 0)
            self.assertIn("ACTIVE_SESSION:", res_status.stdout)
            # Run tools.session_bind expire
            cmd_expire = [sys.executable, "-m", "tools.session_bind", "expire", "--cl-id", cl_id]
            res_expire = subprocess.run(cmd_expire, cwd=str(tmp_root), capture_output=True, text=True, env=env)
            self.assertEqual(res_expire.returncode, 0)
            self.assertIn("EXPIRED_SESSION: SUBMITTED", res_expire.stdout)


    def test_zsh_session_hook_script(self):
        """Tests tools/zsh_session_hook.zsh in a real zsh subshell."""
        hook_path = Path(__file__).resolve().parent / "zsh_session_hook.zsh"
        self.assertTrue(hook_path.is_file())

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            citc_dir = tmp_root / ".citc"
            citc_dir.mkdir(parents=True, exist_ok=True)
            payload = {
                "session_title": "[production] CL_20261127_12345678 :: FEAT: zsh-hook-test",
                "cl_id": "CL_20261127_12345678",
                "service": "production",
                "change_type": "FEAT",
                "host": "darwin",
                "updated_at_utc": "2026-11-27T12:00:00Z",
            }
            (citc_dir / "active_session.json").write_text(json.dumps(payload), encoding="utf-8")

            # 1. Run inside directory with active session
            zsh_cmd = f"source {hook_path} && _fde_session_precmd"
            res = subprocess.run(["zsh", "-c", zsh_cmd], cwd=str(tmp_root), capture_output=True, text=True)
            self.assertEqual(res.returncode, 0)
            self.assertIn("\033]0;[production] CL_20261127_12345678 :: FEAT: zsh-hook-test\007", res.stdout)
            self.assertIn("\033]1;[production] CL_20261127_12345678 :: FEAT: zsh-hook-test\007", res.stdout)

            # 2. Run inside clean directory without active session -> [TRUNK] CLEAN
            clean_dir = tmp_root / "empty"
            clean_dir.mkdir()
            res_clean = subprocess.run(["zsh", "-c", zsh_cmd], cwd=str(clean_dir), capture_output=True, text=True)
            self.assertEqual(res_clean.returncode, 0)
            # In empty parent where .citc is a sibling, it looks upward; in /tmp it will be [TRUNK] CLEAN
            res_tmp = subprocess.run(["zsh", "-c", zsh_cmd], cwd="/tmp", capture_output=True, text=True)
            self.assertIn("\033]0;[TRUNK] CLEAN\007", res_tmp.stdout)



class TestScopedSessionFile(unittest.TestCase):
    """Per-conversation and per-worktree isolation for session_bind."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo_root = Path(self.tmp.name)
        (self.repo_root / ".citc").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_scoped_by_agy_conversation_id(self):
        old_env = os.environ.get("AGY_CONVERSATION_ID")
        try:
            os.environ["AGY_CONVERSATION_ID"] = "conv-abc-123"
            code, _ = bind_session(
                repo_root=self.repo_root,
                service="services/vqlake",
                cl_id="CL_20261207_11223344",
                slug="scoped-conv-test",
                
            )
            self.assertEqual(code, 0)
            self.assertTrue((self.repo_root / ".citc" / "sessions" / "conv-abc-123.json").exists())
            self.assertFalse((self.repo_root / ".citc" / "active_session.json").exists())
            st_code, st_data = status_session(repo_root=self.repo_root)
            self.assertEqual(st_code, 0)
            self.assertEqual(st_data["service"], "services/vqlake")
        finally:
            if old_env is None:
                os.environ.pop("AGY_CONVERSATION_ID", None)
            else:
                os.environ["AGY_CONVERSATION_ID"] = old_env

    def test_scoped_by_worktree_path(self):
        wt_root = self.repo_root / ".citc" / "stream_cl_20261207_99887766"
        wt_root.mkdir(parents=True)
        old_env = os.environ.pop("AGY_CONVERSATION_ID", None)
        try:
            code, _ = bind_session(
                repo_root=wt_root,
                service="services/portfolio",
                cl_id="CL_20261207_99887766",
                slug="scoped-wt-test",
                
            )
            self.assertEqual(code, 0)
            self.assertTrue((wt_root / ".citc" / "sessions" / "stream_cl_20261207_99887766.json").exists())
            self.assertFalse((wt_root / ".citc" / "active_session.json").exists())
        finally:
            if old_env is not None:
                os.environ["AGY_CONVERSATION_ID"] = old_env


if __name__ == "__main__":
    unittest.main()
