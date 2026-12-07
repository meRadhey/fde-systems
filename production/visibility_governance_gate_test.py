# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit test battery for production.visibility_governance_gate.

Verifies:
- Exit 0: Fully compliant repo with private default_visibility and required governance manifests.
- Exit 1: Policy breaches (//visibility:public leak, missing private default_visibility, missing OWNERS, missing service governance docs).
- Exit 2: Fail-closed errors (corrupt/unreadable BUILD.bazel, missing repo_root).
- Deterministic UTC timestamps and pure stdlib implementation.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from typing import List
import unittest

from production.visibility_governance_gate import (
    evaluate_visibility_governance,
    parse_build_file_default_visibility,
    main,
    REQUIRED_GOVERNANCE_PACKAGES,
    REQUIRED_SERVICE_GOVERNANCE_FILES,
    VisibilityGateReport,
)


class TestVisibilityGovernanceGate(unittest.TestCase):
    """Test battery for layer-wide visibility and package governance gate."""

    def setUp(self) -> None:
        self.test_dir = tempfile.TemporaryDirectory()
        self.repo_root = Path(self.test_dir.name)
        self.fixed_now = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
        self._init_compliant_repo()

    def tearDown(self) -> None:
        self.test_dir.cleanup()

    def _init_compliant_repo(self) -> None:
        """Sets up a minimal compliant repository structure."""
        for pkg in REQUIRED_GOVERNANCE_PACKAGES:
            pkg_dir = self.repo_root / pkg
            pkg_dir.mkdir(parents=True, exist_ok=True)
            (pkg_dir / "OWNERS").write_text("sre_lead@google.com\n", encoding="utf-8")
            (pkg_dir / "BUILD.bazel").write_text(
                'package(default_visibility = ["//visibility:private"])\n\n'
                'py_library(\n    name = "lib",\n    srcs = ["lib.py"],\n)\n',
                encoding="utf-8",
            )
            if pkg.startswith("services/"):
                (pkg_dir / "slo.json").write_text('{"service": "test", "version": "1.0.0"}', encoding="utf-8")
                (pkg_dir / "CONTEXT.md").write_text("# Context\n", encoding="utf-8")
                (pkg_dir / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
                (pkg_dir / "GEMINI.md").write_text("# Gemini\n", encoding="utf-8")

    def test_compliant_repo_passes_exit_0(self) -> None:
        """A repository satisfying all visibility and governance contracts must return Exit 0."""
        report = evaluate_visibility_governance(
            repo_root=self.repo_root,
            now_utc=self.fixed_now,
        )
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.decision, "APPROVED")
        self.assertEqual(len(report.violations), 0)
        self.assertEqual(len(report.errors), 0)
        self.assertEqual(report.timestamp_utc, "2026-11-28T12:00:00+00:00")

    def test_visibility_public_leak_fails_exit_1(self) -> None:
        """A package declaring default_visibility = ['//visibility:public'] must return Exit 1."""
        botmart_build = self.repo_root / "services/botmart/BUILD.bazel"
        botmart_build.write_text(
            'package(default_visibility = ["//visibility:public"])\n',
            encoding="utf-8",
        )

        report = evaluate_visibility_governance(
            repo_root=self.repo_root,
            now_utc=self.fixed_now,
        )
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.decision, "BLOCKED")
        self.assertTrue(any("VISIBILITY_LEAK" in v for v in report.violations))

    def test_missing_default_visibility_fails_exit_1(self) -> None:
        """A BUILD.bazel omitting package(default_visibility = [...]) must return Exit 1."""
        vqlake_build = self.repo_root / "services/vqlake/BUILD.bazel"
        vqlake_build.write_text(
            'py_library(name = "vqlake", srcs = ["vqlake.py"])\n',
            encoding="utf-8",
        )

        report = evaluate_visibility_governance(
            repo_root=self.repo_root,
            now_utc=self.fixed_now,
        )
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.decision, "BLOCKED")
        self.assertTrue(any("MISSING_DEFAULT_VISIBILITY" in v for v in report.violations))

    def test_missing_owners_manifest_fails_exit_1(self) -> None:
        """A package missing an OWNERS file must return Exit 1."""
        owners_file = self.repo_root / "services/portfolio/OWNERS"
        owners_file.unlink()

        report = evaluate_visibility_governance(
            repo_root=self.repo_root,
            now_utc=self.fixed_now,
        )
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.decision, "BLOCKED")
        self.assertTrue(any("MISSING_OWNERS" in v for v in report.violations))

    def test_missing_service_governance_doc_fails_exit_1(self) -> None:
        """A service missing slo.json or CONTEXT.md must return Exit 1."""
        slo_file = self.repo_root / "services/life_ops/slo.json"
        slo_file.unlink()

        report = evaluate_visibility_governance(
            repo_root=self.repo_root,
            now_utc=self.fixed_now,
        )
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.decision, "BLOCKED")
        self.assertTrue(any("MISSING_GOVERNANCE_DOC" in v for v in report.violations))

    def test_missing_build_file_fails_exit_1(self) -> None:
        """A package missing BUILD.bazel must return Exit 1."""
        build_file = self.repo_root / "services/life_ops/BUILD.bazel"
        build_file.unlink()

        report = evaluate_visibility_governance(
            repo_root=self.repo_root,
            now_utc=self.fixed_now,
        )
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.decision, "BLOCKED")
        self.assertTrue(any("MISSING_BUILD" in v for v in report.violations))

    def test_corrupt_syntax_build_file_fails_exit_2(self) -> None:
        """A syntactically corrupt BUILD.bazel must fail-closed with Exit 2."""
        prod_build = self.repo_root / "production/BUILD.bazel"
        prod_build.write_text("def broken_syntax(:\n", encoding="utf-8")

        report = evaluate_visibility_governance(
            repo_root=self.repo_root,
            now_utc=self.fixed_now,
        )
        self.assertEqual(report.exit_code, 2)
        self.assertEqual(report.decision, "ERROR")
        self.assertTrue(any("CORRUPT_BUILD" in e for e in report.errors))

    def test_invalid_repo_root_fails_exit_2(self) -> None:
        """A non-existent or invalid repo_root must fail-closed with Exit 2."""
        invalid_path = self.repo_root / "non_existent_subdir"
        report = evaluate_visibility_governance(
            repo_root=invalid_path,
            now_utc=self.fixed_now,
        )
        self.assertEqual(report.exit_code, 2)
        self.assertEqual(report.decision, "ERROR")
        self.assertTrue(any("Corrupt or non-existent repo_root" in e for e in report.errors))

    def test_main_cli_exit_codes(self) -> None:
        """Verifies CLI entrypoint exit codes."""
        from unittest.mock import patch

        # Compliant -> Exit 0
        with patch("sys.argv", ["visibility_governance_gate.py", "--repo-root", str(self.repo_root)]):
            self.assertEqual(main(), 0)

        # Breach -> Exit 1
        (self.repo_root / "production/OWNERS").unlink()
        with patch("sys.argv", ["visibility_governance_gate.py", "--repo-root", str(self.repo_root)]):
            self.assertEqual(main(), 1)


if __name__ == "__main__":
    unittest.main()
