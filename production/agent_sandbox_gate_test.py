#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for production/agent_sandbox_gate.py: 2026 AI Agent Sandbox SRE Gate."""

from __future__ import annotations

import io
import json
import os
import sys
from datetime import datetime, timezone
import pathlib, tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from production.agent_sandbox_gate import (
    AgentSandboxReport,
    check_cost_and_tokens,
    check_eval_benchmarks,
    check_governance_lock,
    check_test_coverage,
    evaluate_agent_sandbox_gate,
    generate_approver_token,
    is_protected_file,
    main,
    verify_approver_token,
)

TEST_SECRET = "ai-governance-secret-key-2026"


class TestAgentSandboxGuardrailUnits(unittest.TestCase):
    def test_protected_file_patterns(self) -> None:
        self.assertTrue(is_protected_file("OWNERS"))
        self.assertTrue(is_protected_file("base/OWNERS"))
        self.assertTrue(is_protected_file("services/vqlake/OWNERS"))
        self.assertTrue(is_protected_file("bin/piper"))
        self.assertTrue(is_protected_file("production/sre_gates.py"))
        self.assertTrue(is_protected_file("production/postmortem_gate.py"))
        self.assertTrue(is_protected_file(".bazelrc"))

        self.assertFalse(is_protected_file("services/vqlake/ledger.py"))
        self.assertFalse(is_protected_file("util/math.py"))
        self.assertFalse(is_protected_file("base/sponge.py"))

    def test_approver_token_roundtrip(self) -> None:
        token = generate_approver_token("CL_101", "alice@google.com", TEST_SECRET)
        self.assertTrue(verify_approver_token("CL_101", "alice@google.com", token, TEST_SECRET))
        self.assertFalse(verify_approver_token("CL_101", "bob@google.com", token, TEST_SECRET))
        self.assertFalse(verify_approver_token("CL_101", "alice@google.com", "bad-token", TEST_SECRET))

    def test_coverage_non_regression(self) -> None:
        # Pre 95.0%, Post 95.5% (increase) -> PASS
        res1 = check_test_coverage({"pre_change_coverage_pct": 95.0, "post_change_coverage_pct": 95.5})
        self.assertTrue(res1.passed)

        # Pre 95.0%, Post 94.95% (drop of 0.05% <= 0.1%) -> PASS
        res2 = check_test_coverage({"pre_change_coverage_pct": 95.0, "post_change_coverage_pct": 94.95})
        self.assertTrue(res2.passed)

        # Pre 95.0%, Post 94.8% (drop of 0.2% > 0.1%) -> FAIL
        res3 = check_test_coverage({"pre_change_coverage_pct": 95.0, "post_change_coverage_pct": 94.8})
        self.assertFalse(res3.passed)

    def test_eval_benchmarks(self) -> None:
        # Healthy eval
        suites_ok = {
            "math_suite": {
                "pass_rate": 0.98,
                "min_pass_rate": 0.95,
                "hallucination_rate": 0.005,
                "max_hallucination_rate": 0.02,
                "p95_ttft_ms": 300.0,
                "max_ttft_ms": 500.0,
            }
        }
        res_ok = check_eval_benchmarks(suites_ok)
        self.assertTrue(res_ok.passed)

        # Hallucination breach
        suites_hallucination = {
            "finance_suite": {
                "pass_rate": 0.99,
                "hallucination_rate": 0.05, # > 0.02
                "max_hallucination_rate": 0.02,
            }
        }
        res_fail = check_eval_benchmarks(suites_hallucination)
        self.assertFalse(res_fail.passed)
        self.assertIn("finance_suite", res_fail.failed_suites)

    def test_cost_and_tokens(self) -> None:
        # Healthy cost and tokens
        ok_spec = {
            "projected_cost_per_1k_requests_usd": 0.50,
            "max_cost_budget_usd": 2.0,
            "max_output_tokens": 2048,
            "hard_token_ceiling": 8192,
        }
        self.assertTrue(check_cost_and_tokens(ok_spec).passed)

        # Cost breach
        high_cost_spec = {
            "projected_cost_per_1k_requests_usd": 5.0,
            "max_cost_budget_usd": 2.0,
            "max_output_tokens": 2048,
            "hard_token_ceiling": 8192,
        }
        self.assertFalse(check_cost_and_tokens(high_cost_spec).passed)

        # Token runaway breach
        high_tokens_spec = {
            "projected_cost_per_1k_requests_usd": 0.50,
            "max_cost_budget_usd": 2.0,
            "max_output_tokens": 16384,
            "hard_token_ceiling": 8192,
        }
        self.assertFalse(check_cost_and_tokens(high_tokens_spec).passed)


class TestAgentSandboxEvaluationEngine(unittest.TestCase):
    def test_ai_agent_normal_files_permitted(self) -> None:
        manifest = {
            "cl_id": "CL_101",
            "service": "vqlake",
            "author_type": "AI_AGENT",
            "touched_files": ["services/vqlake/ledger.py"],
            "coverage": {"pre_change_coverage_pct": 90.0, "post_change_coverage_pct": 91.0},
            "eval_suites": {"suite1": {"pass_rate": 0.99, "hallucination_rate": 0.01, "p95_ttft_ms": 250.0}},
            "cost_and_tokens": {"projected_cost_per_1k_requests_usd": 0.20, "max_output_tokens": 1024},
        }
        report = evaluate_agent_sandbox_gate(manifest, TEST_SECRET)
        self.assertTrue(report.passed)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.decision, "AI_AGENTIC_RELEASE_PERMITTED")

    def test_ai_agent_unauthorized_governance_touch_blocked(self) -> None:
        manifest = {
            "cl_id": "CL_ROGUE_AI",
            "service": "vqlake",
            "author_type": "AI_AGENT",
            "touched_files": ["OWNERS", "bin/piper"],
            # Missing human approval token!
            "coverage": {"pre_change_coverage_pct": 90.0, "post_change_coverage_pct": 91.0},
        }
        report = evaluate_agent_sandbox_gate(manifest, TEST_SECRET)
        self.assertFalse(report.passed)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.decision, "AI_AGENTIC_RELEASE_BLOCKED")
        self.assertFalse(report.governance_lock.passed)

    def test_ai_agent_authorized_governance_touch_permitted(self) -> None:
        token = generate_approver_token("CL_AUTHORIZED", "sre-lead@google.com", TEST_SECRET)
        manifest = {
            "cl_id": "CL_AUTHORIZED",
            "service": "vqlake",
            "author_type": "AI_AGENT",
            "touched_files": ["OWNERS"],
            "human_approver": "sre-lead@google.com",
            "approver_token": token,
            "coverage": {"pre_change_coverage_pct": 90.0, "post_change_coverage_pct": 90.0},
        }
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            report = evaluate_agent_sandbox_gate(manifest, TEST_SECRET, repo_root=pathlib.Path(tmp))
            self.assertTrue(report.passed)
            self.assertEqual(report.exit_code, 0)
            self.assertTrue(report.governance_lock.passed)


class TestCLIContract(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["SRE_AI_SECRET"] = TEST_SECRET

    def tearDown(self) -> None:
        os.environ.pop("SRE_AI_SECRET", None)

    def test_cli_healthy_exit_0(self) -> None:
        manifest = {
            "cl_id": "CL_501",
            "service": "vqlake",
            "author_type": "AI_AGENT",
            "touched_files": ["services/vqlake/ssot.py"],
            "coverage": {"pre_change_coverage_pct": 92.0, "post_change_coverage_pct": 92.5},
        }
        code = main([
            "--manifest", json.dumps(manifest),
            "--secret-env", "SRE_AI_SECRET",
        ])
        self.assertEqual(code, 0)

    def test_cli_healthy_json_exit_0(self) -> None:
        manifest = {
            "cl_id": "CL_501",
            "service": "vqlake",
            "author_type": "AI_AGENT",
            "touched_files": ["services/vqlake/ssot.py"],
            "coverage": {"pre_change_coverage_pct": 92.0, "post_change_coverage_pct": 92.5},
        }
        stdout_capture = io.StringIO()
        with patch("sys.stdout", stdout_capture):
            code = main([
                "--manifest", json.dumps(manifest),
                "--secret-env", "SRE_AI_SECRET",
                "--json",
            ])
        self.assertEqual(code, 0)
        data = json.loads(stdout_capture.getvalue())
        self.assertTrue(data["passed"])
        self.assertEqual(data["decision"], "AI_AGENTIC_RELEASE_PERMITTED")

    def test_cli_governance_breach_exit_1(self) -> None:
        manifest = {
            "cl_id": "CL_502",
            "service": "vqlake",
            "author_type": "AI_AGENT",
            "touched_files": ["production/sre_gates.py"],
        }
        code = main([
            "--manifest", json.dumps(manifest),
            "--secret-env", "SRE_AI_SECRET",
        ])
        self.assertEqual(code, 1)

    def test_cli_missing_secret_env_exit_2(self) -> None:
        code = main([
            "--manifest", "{}",
            "--secret-env", "UNSET_KEY",
        ])
        self.assertEqual(code, 2)

    def test_cli_missing_args_exit_2(self) -> None:
        code = main([])
        self.assertEqual(code, 2)


class TestHermeticBoundaryInvariants(unittest.TestCase):
    """Tests covering protected-path lock (Exit 1), FUSE_POSIX_RO (Exit 1), and corrupt input/missing secret (Exit 2)."""

    def setUp(self) -> None:
        self.test_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.test_dir.name)
        self.now_utc = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)

    def tearDown(self) -> None:
        self.test_dir.cleanup()

    def test_protected_path_lock_blocks_exit_1(self) -> None:
        """Touching protected governance files without human HMAC token returns Exit 1."""
        protected_targets = [
            "OWNERS",
            "bin/piper",
            "production/agent_sandbox_gate.py",
            ".bazelrc",
        ]
        for target in protected_targets:
            manifest = {
                "cl_id": f"CL_TEST_{target.replace('/', '_')}",
                "service": "production",
                "author_type": "AI_AGENT",
                "touched_files": [target],
                "coverage": {"pre_change_coverage_pct": 90.0, "post_change_coverage_pct": 90.0},
            }
            report = evaluate_agent_sandbox_gate(
                manifest,
                secret_key=TEST_SECRET,
                now_utc=self.now_utc,
                repo_root=self.root,
            )
            self.assertFalse(report.passed)
            self.assertEqual(report.exit_code, 1)
            self.assertIn("GOVERNANCE_LOCK", report.violations[0])

    def test_fuse_posix_ro_mode_breach_exit_1(self) -> None:
        """Touching a file sealed with 0o444 permissions returns Exit 1."""
        ro_file = self.root / "sealed_manifest.txt"
        ro_file.write_text("sealed content")
        # Set file to 0o444 (read-only)
        ro_file.chmod(0o444)

        manifest = {
            "cl_id": "CL_FUSE_RO_TEST",
            "service": "production",
            "author_type": "HUMAN",
            "touched_files": ["sealed_manifest.txt"],
            "coverage": {"pre_change_coverage_pct": 90.0, "post_change_coverage_pct": 90.0},
        }
        report = evaluate_agent_sandbox_gate(
            manifest,
            secret_key=TEST_SECRET,
            now_utc=self.now_utc,
            repo_root=self.root,
        )
        # Restore permissions for cleanup
        ro_file.chmod(0o644)

        self.assertFalse(report.passed)
        self.assertEqual(report.exit_code, 1)
        self.assertTrue(any("FUSE_POSIX_RO" in v for v in report.violations))

    def test_corrupt_manifest_json_exit_2(self) -> None:
        """Corrupt JSON manifest must trigger fail-closed Exit 2."""
        with patch.dict(os.environ, {"TEST_SRE_SECRET": TEST_SECRET}):
            code = main([
                "--manifest", "{this is corrupt json}",
                "--secret-env", "TEST_SRE_SECRET",
            ])
            self.assertEqual(code, 2)

    def test_missing_secret_env_exit_2(self) -> None:
        """Missing secret env var must trigger fail-closed Exit 2."""
        with patch.dict(os.environ, {}, clear=True):
            code = main([
                "--manifest", "{}",
                "--secret-env", "NONEXISTENT_SECRET_ENV_VAR",
            ])
            self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
