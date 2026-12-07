#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for tools.service_onboard: Canonical Service Onboarder."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from tools.service_onboard import (
    main,
    onboard_service,
    validate_service_name,
)


class TestServiceOnboard(unittest.TestCase):
    """Test suite covering Exit 0, Exit 1, and Exit 2 boundaries."""

    def setUp(self) -> None:
        self.test_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.test_dir.name)
        (self.root / "services").mkdir(parents=True, exist_ok=True)
        # Create dummy piper skill file to test sync
        skill_dir = self.root / ".agents" / "skills" / "piper"
        skill_dir.mkdir(parents=True, exist_ok=True)
        skill_content = (
            "---\n"
            'name: piper\ndescription: "Canonical Piper CLI with vqlake, botmart"\n'
            "---\n# Piper monorepo\n"
        )
        (skill_dir / "SKILL.md").write_text(skill_content, encoding="utf-8")
        self.now_utc = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)

    def tearDown(self) -> None:
        self.test_dir.cleanup()

    def test_name_validation(self) -> None:
        """Validate naming regex and reserved packages."""
        # Valid names
        self.assertTrue(validate_service_name("billing_v2")[0])
        self.assertTrue(validate_service_name("audit_log")[0])

        # Invalid names (Exit 2)
        self.assertFalse(validate_service_name("")[0])
        self.assertFalse(validate_service_name("123service")[0])
        self.assertFalse(validate_service_name("service-with-hyphens")[0])
        self.assertFalse(validate_service_name("UpperCase")[0])

        # Reserved names
        self.assertFalse(validate_service_name("base")[0])
        self.assertFalse(validate_service_name("production")[0])
        self.assertFalse(validate_service_name("tools")[0])

    def test_onboard_service_success_exit_0(self) -> None:
        """Atomically scaffolds all 9 canonical files with private visibility."""
        receipt = onboard_service(
            service_name="custody_vault",
            repo_root=self.root,
            author="vault-sre@google.com",
            now_utc=self.now_utc,
        )
        self.assertEqual(receipt.exit_code, 0)
        self.assertEqual(receipt.decision, "APPROVED")
        self.assertEqual(len(receipt.created_files), 9)

        target_dir = self.root / "services" / "custody_vault"
        self.assertTrue(target_dir.is_dir())

        # Verify BUILD.bazel has private visibility
        build_bazel = (target_dir / "BUILD.bazel").read_text(encoding="utf-8")
        self.assertIn('package(default_visibility = ["//visibility:private"])', build_bazel)
        self.assertNotIn("//visibility:public", build_bazel)

        # Verify OWNERS
        owners = (target_dir / "OWNERS").read_text(encoding="utf-8")
        self.assertIn("vault-sre@google.com", owners)

        # Verify AGENTS.md
        agents = (target_dir / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("//services/custody_vault", agents)

        # Verify slo.json
        slo = json.loads((target_dir / "slo.json").read_text(encoding="utf-8"))
        self.assertEqual(slo["service"], "custody_vault")
        self.assertIn("slo_targets", slo)

        # Verify CONTEXT.md
        context = (target_dir / "CONTEXT.md").read_text(encoding="utf-8")
        self.assertIn("//services/custody_vault", context)

        # Verify starter module and test
        self.assertTrue((target_dir / "custody_vault.py").is_file())
        self.assertTrue((target_dir / "custody_vault_test.py").is_file())
        self.assertTrue((target_dir / "__init__.py").is_file())

    def test_onboard_service_duplicate_exit_1(self) -> None:
        """Scaffolding duplicate existing service must return Exit 1."""
        # First creation
        r1 = onboard_service(
            service_name="payment_router",
            repo_root=self.root,
            now_utc=self.now_utc,
        )
        self.assertEqual(r1.exit_code, 0)

        # Second creation should trigger duplicate policy breach (Exit 1)
        r2 = onboard_service(
            service_name="payment_router",
            repo_root=self.root,
            now_utc=self.now_utc,
        )
        self.assertEqual(r2.exit_code, 1)
        self.assertEqual(r2.decision, "DUPLICATE_SERVICE_BREACH")
        self.assertIn("already exists", r2.violations[0])

    def test_onboard_service_invalid_name_exit_2(self) -> None:
        """Invalid service name returns Exit 2."""
        receipt = onboard_service(
            service_name="INVALID-NAME!",
            repo_root=self.root,
            now_utc=self.now_utc,
        )
        self.assertEqual(receipt.exit_code, 2)
        self.assertEqual(receipt.decision, "INVALID_INPUT")

    def test_onboard_service_missing_repo_root_exit_2(self) -> None:
        """Non-existent repo root directory returns Exit 2."""
        receipt = onboard_service(
            service_name="valid_name",
            repo_root=Path("/nonexistent/repo/root"),
            now_utc=self.now_utc,
        )
        self.assertEqual(receipt.exit_code, 2)
        self.assertEqual(receipt.decision, "FAIL_CLOSED")

    def test_cli_main_exit_codes(self) -> None:
        """CLI main entrypoint returns POSIX exit codes 0, 1, 2."""
        # Exit 0
        code = main([
            "order_sniper",
            "--repo-root", str(self.root),
            "--json",
        ])
        self.assertEqual(code, 0)

        # Exit 1 (duplicate)
        code = main([
            "order_sniper",
            "--repo-root", str(self.root),
        ])
        self.assertEqual(code, 1)

        # Exit 2 (bad name or syntax)
        code = main([
            "bad-name-@",
            "--repo-root", str(self.root),
        ])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
