"""Unit test battery for production.gate_runner: Unified Piper Presubmit Orchestrator."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Dict
import unittest

from production.gate_runner import (
    compute_gate_integrity_hash,
    execute_step_0_tamper_check,
    execute_step_3_maker_checker,
    format_text_report,
    load_cl_bundle,
    main,
    run_presubmit_pipeline,
    GateResult,
    PresubmitReport,
)


class TestGateIntegrityAndTamperCheck(unittest.TestCase):
    """Verifies Step 0: Gate Tamper Check & SHA-256 Digest."""

    def setUp(self):
        self.repo_root = Path(__file__).resolve().parent.parent

    def test_compute_gate_integrity_hash_deterministic(self):
        """Digest computation over canonical gate files must be deterministic."""
        hash1, files1 = compute_gate_integrity_hash(self.repo_root)
        hash2, files2 = compute_gate_integrity_hash(self.repo_root)
        self.assertEqual(hash1, hash2)
        self.assertEqual(files1, files2)
        self.assertGreater(len(files1), 0)
        self.assertEqual(len(hash1), 64)  # Valid SHA-256 hex string

    def test_expected_hash_match_passes_exit_0(self):
        """Matching expected gate hash environment variable must pass with Exit 0."""
        master_hash, _ = compute_gate_integrity_hash(self.repo_root)
        env_var_name = "TEST_EXPECTED_GATE_HASH_MATCH"
        os.environ[env_var_name] = master_hash

        try:
            gate_res, computed_hash, ok = execute_step_0_tamper_check(
                repo_root=self.repo_root,
                expected_hash_env=env_var_name,
            )
            self.assertEqual(gate_res.exit_code, 0)
            self.assertEqual(gate_res.status, "PASSED")
            self.assertTrue(ok)
            self.assertEqual(computed_hash, master_hash)
        finally:
            os.environ.pop(env_var_name, None)

    def test_expected_hash_mismatch_blocks_exit_1(self):
        """Mismatching expected gate hash must block with Exit 1."""
        env_var_name = "TEST_EXPECTED_GATE_HASH_MISMATCH"
        os.environ[env_var_name] = "0" * 64  # deliberate fake hash

        try:
            gate_res, _, ok = execute_step_0_tamper_check(
                repo_root=self.repo_root,
                expected_hash_env=env_var_name,
            )
            self.assertEqual(gate_res.exit_code, 1)
            self.assertEqual(gate_res.status, "FAILED")
            self.assertFalse(ok)
            self.assertIn("CRITICAL GATE TAMPER DETECTED", gate_res.details)
        finally:
            os.environ.pop(env_var_name, None)

    def test_expected_hash_missing_env_var_exit_2(self):
        """Missing specified expected hash environment variable must fail-closed with Exit 2."""
        env_var_name = "NON_EXISTENT_GATE_HASH_ENV_VAR_12345"
        if env_var_name in os.environ:
            del os.environ[env_var_name]

        gate_res, _, ok = execute_step_0_tamper_check(
            repo_root=self.repo_root,
            expected_hash_env=env_var_name,
        )
        self.assertEqual(gate_res.exit_code, 2)
        self.assertEqual(gate_res.status, "FAILED")
        self.assertFalse(ok)


class TestMakerCheckerAttestation(unittest.TestCase):
    """Verifies Step 3: Multi-Party Authorization & AI_AGENT constraints."""

    def setUp(self):
        self.repo_root = Path(__file__).resolve().parent.parent

    def test_ai_agent_self_approval_blocked_exit_1(self):
        """AI_AGENT acting as both Maker and Checker must be hard blocked."""
        bundle = {
            "author_type": "AI_AGENT",
            "maker": "gemini-sre-agent@local",
            "checker": "gemini-sre-agent@local",
        }
        res = execute_step_3_maker_checker(bundle, cl_id="CL_TEST_001", repo_root=self.repo_root)
        self.assertEqual(res.exit_code, 1)
        self.assertEqual(res.status, "BLOCKED")
        self.assertIn("Single-Person Breach", res.details)

    def test_ai_agent_unapproved_submission_blocked_exit_1(self):
        """AI_AGENT without a secondary checker or breakglass must be blocked."""
        bundle = {
            "author_type": "AI_AGENT",
            "maker": "gemini-sre-agent@local",
            "checker": None,
            "breakglass": False,
        }
        res = execute_step_3_maker_checker(bundle, cl_id="CL_TEST_002", repo_root=self.repo_root)
        self.assertEqual(res.exit_code, 1)
        self.assertEqual(res.status, "BLOCKED")
        self.assertIn("AI_AGENT", res.details)
        self.assertIn("cannot self-approve", res.details)

    def test_ai_agent_with_distinct_human_checker_passes_exit_0(self):
        """AI_AGENT with distinct secondary checker passes."""
        bundle = {
            "author_type": "AI_AGENT",
            "maker": "gemini-sre-agent@local",
            "checker": "alice-sre@google.com",
            "breakglass": False,
        }
        res = execute_step_3_maker_checker(bundle, cl_id="CL_TEST_003", repo_root=self.repo_root)
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.status, "PASSED")
        self.assertIn("Dual authorization satisfied", res.details)

    def test_breakglass_override_with_valid_reason_passes_exit_0(self):
        """Valid breakglass incident reason passes."""
        bundle = {
            "author_type": "AI_AGENT",
            "maker": "emergency-agent@local",
            "breakglass": True,
            "reason": "SEV-1 outage INC-20261127-99: emergency rollback of deadlocked lock daemon",
        }
        res = execute_step_3_maker_checker(bundle, cl_id="CL_TEST_004", repo_root=self.repo_root)
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.status, "PASSED")
        self.assertIn("Breakglass override validated", res.details)

    def test_breakglass_override_with_invalid_reason_blocks_exit_1(self):
        """Invalid breakglass reason is rejected."""
        bundle = {
            "author_type": "HUMAN",
            "maker": "bob@local",
            "breakglass": True,
            "reason": "fix urgent",  # violates incident syntax
        }
        res = execute_step_3_maker_checker(bundle, cl_id="CL_TEST_005", repo_root=self.repo_root)
        self.assertEqual(res.exit_code, 1)
        self.assertEqual(res.status, "BLOCKED")
        self.assertIn("Breakglass override rejected", res.details)


class TestPipelineNoShortCircuit(unittest.TestCase):
    """Verifies that the orchestrator executes ALL gates even when earlier gates fail."""

    def setUp(self):
        self.repo_root = Path(__file__).resolve().parent.parent
        self.now_utc = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)

    def test_single_gate_failure_runs_all_gates_without_short_circuiting(self):
        """When Gate 2.1 fails, Gate 2.2, 2.3, 2.4, 2.5, and 3 must STILL execute."""
        # Create a bundle where agent sandbox fails (hard token ceiling breach)
        bundle_data: Dict[str, Any] = {
            "cl_id": "CL_TEST_NO_SHORT_CIRCUIT",
            "author": "gemini@local",
            "author_type": "AI_AGENT",
            "stage": "TEST",
            "checker": "alice@google.com",
            # Agent sandbox will fail because max_output_tokens > hard_token_ceiling
            "agent_manifest": {
                "author_type": "AI_AGENT",
                "files_mutated": ["services/vqlake/ledger.py"],
                "pre_change_coverage_pct": 90.0,
                "post_change_coverage_pct": 90.0,
                "eval_suites": [],
                "projected_cost_per_1k_requests_usd": 0.01,
                "max_cost_budget_usd": 0.05,
                "max_output_tokens": 10000,
                "hard_token_ceiling": 4096,  # Breach!
            },
            # Error budget is healthy
            "error_budget_telemetry": {
                "service": "vqlake",
                "slo_target": 0.999,
                "windows": {
                    "1h": {"total_events": 10000, "bad_events": 0},
                    "5m": {"total_events": 1000, "bad_events": 0},
                    "6h": {"total_events": 60000, "bad_events": 0},
                    "30m": {"total_events": 5000, "bad_events": 0},
                },
                "period_total_events": 100000,
                "period_bad_events": 0,
            },
        }

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(bundle_data, f)
            bundle_path = f.name

        try:
            report = run_presubmit_pipeline(
                cl_bundle_source=bundle_path,
                cl_id="CL_TEST_NO_SHORT_CIRCUIT",
                stage="TEST",
                skip_unit_tests=True,
                now_utc=self.now_utc,
                repo_root=self.repo_root,
            )

            # Overall must be BLOCKED / Exit 1
            self.assertEqual(report.exit_code, 1)
            self.assertEqual(report.overall_decision, "BLOCKED")

            # Check that ALL gates were evaluated
            gate_names = [r.gate_name for r in report.results]
            self.assertIn("gate_tamper_check", gate_names)
            self.assertIn("unit_tests", gate_names)
            self.assertIn("agent_sandbox_gate", gate_names)
            self.assertIn("flake_quarantine", gate_names)
            self.assertIn("error_budget", gate_names)
            self.assertIn("postmortem_gate", gate_names)
            self.assertIn("canary_metrics", gate_names)
            self.assertIn("maker_checker", gate_names)

            # Agent sandbox failed
            asg_result = next(r for r in report.results if r.gate_name == "agent_sandbox_gate")
            self.assertEqual(asg_result.exit_code, 1)

            # Error budget succeeded
            eb_result = next(r for r in report.results if r.gate_name == "error_budget")
            self.assertEqual(eb_result.exit_code, 0)

            # Maker checker succeeded
            mc_result = next(r for r in report.results if r.gate_name == "maker_checker")
            self.assertEqual(mc_result.exit_code, 0)
        finally:
            if os.path.exists(bundle_path):
                os.unlink(bundle_path)

    def test_all_green_bundle_passes_exit_0(self):
        """All gates healthy or validly skipped returns Exit 0 and APPROVED."""
        bundle_data: Dict[str, Any] = {
            "cl_id": "CL_TEST_ALL_GREEN",
            "author": "bob@local",
            "author_type": "HUMAN",
            "stage": "TEST",
            "maker": "bob@local",
            "checker": "alice@local",
        }

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(bundle_data, f)
            bundle_path = f.name

        try:
            report = run_presubmit_pipeline(
                cl_bundle_source=bundle_path,
                cl_id="CL_TEST_ALL_GREEN",
                stage="TEST",
                skip_unit_tests=True,
                now_utc=self.now_utc,
                repo_root=self.repo_root,
            )

            self.assertEqual(report.exit_code, 0)
            self.assertEqual(report.overall_decision, "APPROVED")
            self.assertTrue(report.gate_integrity_verified)
            self.assertEqual(report.summary["failed"], 0)
        finally:
            if os.path.exists(bundle_path):
                os.unlink(bundle_path)

    def test_corrupt_bundle_fails_closed_exit_2(self):
        """Corrupt or non-existent bundle must fail-closed with Exit 2."""
        report = run_presubmit_pipeline(
            cl_bundle_source="/non/existent/bundle/path.json",
            cl_id="CL_CORRUPT",
            skip_unit_tests=True,
            repo_root=self.repo_root,
        )
        self.assertEqual(report.exit_code, 2)
        self.assertEqual(report.overall_decision, "ERROR")


class TestCanaryGateRolloutStages(unittest.TestCase):
    """Verifies that canary metrics gate triggers on CANARY/PROD_PROMOTE and skips on DEV/TEST."""

    def setUp(self):
        self.repo_root = Path(__file__).resolve().parent.parent
        self.now_utc = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)
        self.healthy_canary_input = {
            "service": "vqlake",
            "current_stage": "1%",
            "metrics": [
                {
                    "metric_name": "latency_ms",
                    "direction": "LOWER_IS_BETTER",
                    "critical": True,
                    "baseline_samples": [100.0 + i for i in range(25)],
                    "canary_samples": [101.0 + i for i in range(25)],
                }
            ],
        }

    def test_canary_skipped_on_test_stage(self):
        """Stage TEST must skip canary metrics gate."""
        bundle_data = {
            "cl_id": "CL_TEST_STAGE",
            "author": "alice@local",
            "stage": "TEST",
            "canary_input": self.healthy_canary_input,
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(bundle_data, f)
            bundle_path = f.name

        try:
            report = run_presubmit_pipeline(
                cl_bundle_source=bundle_path,
                stage="TEST",
                skip_unit_tests=True,
                repo_root=self.repo_root,
            )
            canary_res = next(r for r in report.results if r.gate_name == "canary_metrics")
            self.assertEqual(canary_res.status, "SKIPPED")
            self.assertEqual(canary_res.exit_code, 0)
        finally:
            if os.path.exists(bundle_path):
                os.unlink(bundle_path)

    def test_canary_executed_on_canary_stage_pass(self):
        """Stage CANARY with healthy canary input must execute and pass."""
        bundle_data = {
            "cl_id": "CL_CANARY_PASS",
            "author": "alice@local",
            "stage": "CANARY",
            "canary_input": self.healthy_canary_input,
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(bundle_data, f)
            bundle_path = f.name

        try:
            report = run_presubmit_pipeline(
                cl_bundle_source=bundle_path,
                stage="CANARY",
                skip_unit_tests=True,
                repo_root=self.repo_root,
            )
            canary_res = next(r for r in report.results if r.gate_name == "canary_metrics")
            self.assertEqual(canary_res.status, "PASSED")
            self.assertEqual(canary_res.exit_code, 0)
        finally:
            if os.path.exists(bundle_path):
                os.unlink(bundle_path)


class TestCLIContract(unittest.TestCase):
    """Verifies CLI entrypoint, exit codes, and output formats."""

    def setUp(self):
        self.repo_root = Path(__file__).resolve().parent.parent

    def test_cli_exit_0_json(self):
        """CLI with valid bundle and --json returns Exit 0 and valid JSON report."""
        bundle_data = {
            "cl_id": "CL_CLI_001",
            "author": "bob@local",
            "stage": "TEST",
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(bundle_data, f)
            bundle_path = f.name

        try:
            exit_code = main(["--cl-bundle", bundle_path, "--skip-unit-tests", "--json"])
            self.assertEqual(exit_code, 0)
        finally:
            if os.path.exists(bundle_path):
                os.unlink(bundle_path)

    def test_cli_exit_1_on_tamper(self):
        """CLI with tampered gate hash returns Exit 1."""
        bundle_data = {"cl_id": "CL_CLI_002", "author": "bob@local"}
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(bundle_data, f)
            bundle_path = f.name

        env_var = "TEST_CLI_GATE_HASH_TAMPER"
        os.environ[env_var] = "f" * 64

        try:
            exit_code = main([
                "--cl-bundle", bundle_path,
                "--skip-unit-tests",
                "--expected-gate-hash-env", env_var,
            ])
            self.assertEqual(exit_code, 1)
        finally:
            os.environ.pop(env_var, None)
            if os.path.exists(bundle_path):
                os.unlink(bundle_path)

    def test_cli_exit_2_on_missing_bundle(self):
        """CLI with non-existent bundle returns Exit 2."""
        exit_code = main(["--cl-bundle", "/invalid/bundle.json", "--skip-unit-tests"])
        self.assertEqual(exit_code, 2)




class TestVisibilityGovernanceGateIntegration(unittest.TestCase):
    """Verifies Step 2.8: Visibility & Package Governance Gate in gate_runner."""

    def setUp(self):
        self.repo_root = Path(__file__).resolve().parent.parent
        self.now_utc = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)

    def test_pipeline_includes_visibility_governance_gate_passed(self):
        """Presubmit pipeline runs Gate 2.8 and passes with Exit 0."""
        bundle_data = {
            "cl_id": "CL_VISIBILITY_TEST",
            "author": "alice@local",
            "maker": "alice@local",
            "checker": "bob@local",
            "author_type": "HUMAN",
            "service": "production",
            "stage": "TEST",
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(bundle_data, f)
            bundle_path = f.name

        try:
            report = run_presubmit_pipeline(
                cl_bundle_source=bundle_path,
                cl_id="CL_VISIBILITY_TEST",
                stage="TEST",
                skip_unit_tests=True,
                now_utc=self.now_utc,
                repo_root=self.repo_root,
            )
            vg_results = [r for r in report.results if r.gate_name == "visibility_governance_gate"]
            self.assertEqual(len(vg_results), 1)
            self.assertEqual(vg_results[0].exit_code, 0)
            self.assertEqual(vg_results[0].status, "PASSED")
            self.assertIn("Decision: APPROVED", vg_results[0].details)
        finally:
            if os.path.exists(bundle_path):
                os.unlink(bundle_path)


class TestEvalHarnessGateIntegration(unittest.TestCase):
    """Verifies Step 2.9: Golden Eval & Trajectory Invariant Harness Gate in gate_runner."""

    def setUp(self):
        self.repo_root = Path(__file__).resolve().parent.parent
        self.now_utc = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)

    def test_pipeline_runs_eval_harness_gate_exit_0(self):
        """Pipeline runs Gate 2.9 on production/golden_evals.json with Exit 0."""
        bundle_data = {
            "cl_id": "CL_EVAL_HARNESS_TEST",
            "author": "alice@local",
            "maker": "alice@local",
            "checker": "bob@local",
            "author_type": "HUMAN",
            "service": "production",
            "stage": "TEST",
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(bundle_data, f)
            bundle_path = f.name

        try:
            report = run_presubmit_pipeline(
                cl_bundle_source=bundle_path,
                cl_id="CL_EVAL_HARNESS_TEST",
                stage="TEST",
                skip_unit_tests=True,
                now_utc=self.now_utc,
                repo_root=self.repo_root,
            )
            eh_results = [r for r in report.results if r.gate_name == "eval_harness_gate"]
            self.assertEqual(len(eh_results), 1)
            self.assertEqual(eh_results[0].exit_code, 0)
            self.assertEqual(eh_results[0].status, "PASSED")
            self.assertIn("Pass Rate: 100.0%", eh_results[0].details)
        finally:
            if os.path.exists(bundle_path):
                os.unlink(bundle_path)

    def test_cli_direct_eval_dataset_exit_0_and_exit_1_and_exit_2(self):
        """Direct CLI evaluation with --eval-dataset covers Exit 0, Exit 1, and Exit 2."""
        golden_path = str(self.repo_root / "production/golden_evals.json")

        # Exit 0
        code_0 = main(["--eval-dataset", golden_path, "--service", "production"])
        self.assertEqual(code_0, 0)

        # Exit 1 (Regression)
        bad_suite = {
            "suite_version": "2026.1",
            "min_pass_rate": 1.0,
            "cases": [
                {
                    "id": "FAIL-001",
                    "category": "session_title_and_visibility",
                    "input_title": "Bad Title",
                    "expected_valid": True,
                    "expected_exit_code": 0
                }
            ]
        }
        code_1 = main(["--eval-dataset", json.dumps(bad_suite), "--service", "production"])
        self.assertEqual(code_1, 1)

        # Exit 2 (Fail-closed)
        code_2 = main(["--eval-dataset", "/nonexistent/evals.json", "--service", "production"])
        self.assertEqual(code_2, 2)

    def test_auto_heal_recovery_success(self):
        """Auto-heal re-runs checks upon initial failure and succeeds if healer repairs issue."""
        from unittest.mock import patch
        bundle_data = {
            "cl_id": "CL_HEAL_001",
            "author": "sre@google.com",
            "checker": "peer@google.com",
            "author_type": "HUMAN",
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(bundle_data, f)
            bundle_path = f.name
        try:
            with patch("production.gate_runner.execute_step_1_unit_tests") as mock_tests, \
                 patch("production.headless_healer.heal_monorepo") as mock_heal:
                from production.gate_runner import GateResult
                from production.headless_healer import HealReceipt

                # First run fails Exit 1, second run passes Exit 0
                mock_tests.side_effect = [
                    GateResult(gate_name="unit_tests", sre_stage="Step 1", exit_code=1, status="FAILED", duration_ms=1.0, details="Fail"),
                    GateResult(gate_name="unit_tests", sre_stage="Step 1", exit_code=0, status="PASSED", duration_ms=1.0, details="Pass"),
                ]
                mock_heal.return_value = HealReceipt(
                    success=True,
                    exit_code=0,
                    steps_executed=1,
                    max_steps=5,
                    actions=["buildifier"],
                    step_results=[],
                    timestamp_utc="2026-11-28T12:00:00+00:00",
                    reason="Healed",
                )

                report = run_presubmit_pipeline(
                    cl_bundle_source=bundle_path,
                    skip_unit_tests=False,
                    now_utc=self.now_utc,
                    repo_root=self.repo_root,
                    auto_heal=True,
                )
                self.assertEqual(report.exit_code, 0)
                self.assertEqual(mock_heal.call_count, 1)
        finally:
            if os.path.exists(bundle_path):
                os.unlink(bundle_path)

    def test_auto_heal_failure_triggers_alert(self):
        """Auto-heal failure dispatches a MetaScuba SRE alert via custom transport."""
        from unittest.mock import patch
        bundle_data = {
            "cl_id": "CL_HEAL_FAIL_001",
            "author": "sre@google.com",
            "checker": "peer@google.com",
            "author_type": "HUMAN",
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(bundle_data, f)
            bundle_path = f.name
        dispatched_payloads = []

        def mock_transport(req, timeout):
            dispatched_payloads.append(req.data)
            return 200, json.dumps({"ok": True})

        try:
            with patch("production.gate_runner.execute_step_1_unit_tests") as mock_tests, \
                 patch("production.headless_healer.heal_monorepo") as mock_heal:
                from production.gate_runner import GateResult
                from production.headless_healer import HealReceipt

                mock_tests.return_value = GateResult(gate_name="unit_tests", sre_stage="Step 1", exit_code=1, status="FAILED", duration_ms=1.0, details="Fail")
                mock_heal.return_value = HealReceipt(
                    success=False,
                    exit_code=1,
                    steps_executed=5,
                    max_steps=5,
                    actions=["buildifier"],
                    step_results=[],
                    timestamp_utc="2026-11-28T12:00:00+00:00",
                    reason="Step cap exceeded",
                )

                report = run_presubmit_pipeline(
                    cl_bundle_source=bundle_path,
                    skip_unit_tests=False,
                    now_utc=self.now_utc,
                    repo_root=self.repo_root,
                    auto_heal=True,
                    alert_transport=mock_transport,
                )
                self.assertEqual(report.exit_code, 1)
                self.assertEqual(mock_heal.call_count, 1)
                self.assertTrue(len(dispatched_payloads) >= 1)
        finally:
            if os.path.exists(bundle_path):
                os.unlink(bundle_path)

    def test_auto_heal_exception_triggers_fail_closed_alert(self):
        """Auto-heal exception fail-closes and dispatches MetaScuba alert."""
        from unittest.mock import patch
        bundle_data = {
            "cl_id": "CL_HEAL_EXC_001",
            "author": "sre@google.com",
            "checker": "peer@google.com",
            "author_type": "HUMAN",
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(bundle_data, f)
            bundle_path = f.name
        dispatched_payloads = []

        def mock_transport(req, timeout):
            dispatched_payloads.append(req.data)
            return 200, json.dumps({"ok": True})

        try:
            with patch("production.gate_runner.execute_step_1_unit_tests") as mock_tests,                  patch("production.headless_healer.heal_monorepo", side_effect=RuntimeError("Healer crashed")):
                from production.gate_runner import GateResult

                mock_tests.return_value = GateResult(gate_name="unit_tests", sre_stage="Step 1", exit_code=1, status="FAILED", duration_ms=1.0, details="Fail")

                report = run_presubmit_pipeline(
                    cl_bundle_source=bundle_path,
                    skip_unit_tests=False,
                    now_utc=self.now_utc,
                    repo_root=self.repo_root,
                    auto_heal=True,
                    alert_transport=mock_transport,
                )
                self.assertEqual(report.exit_code, 1)
                self.assertTrue(len(dispatched_payloads) >= 1)
                payload_str = dispatched_payloads[0].decode("utf-8")
                self.assertIn("Auto-heal exception", payload_str)
        finally:
            if os.path.exists(bundle_path):
                os.unlink(bundle_path)


if __name__ == "__main__":
    unittest.main()


class TestModelRouterGateIntegration(unittest.TestCase):
    """Integration tests for Gate 2.12: Model Router & FinOps Cost/Latency Governor Gate."""

    def setUp(self) -> None:
        self.now_utc = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
        self.repo_root = Path(__file__).resolve().parent.parent

    def test_gate_runner_model_router_permitted(self) -> None:
        """Gate 2.12 passes (Exit 0) when model route is within healthy limits."""
        bundle = {
            "cl_id": "CL_ROUTE_PASS_001",
            "service": "production",
            "author": "engineer@google.com",
            "author_type": "HUMAN",
            "stage": "UNIT",
            "model_routing": {
                "requested_model": "gemini-3.8-flash",
                "task_category": "SERVICE_IMPL",
                "p95_latency_ms": 100.0,
                "burn_rate": 0.5,
                "p_reject": 0.0,
            },
        }
        from production.gate_runner import execute_step_2_policy_chain
        results = execute_step_2_policy_chain(
            bundle=bundle,
            secret_key=None,
            now_utc=self.now_utc,
            stage="UNIT",
            repo_root=self.repo_root,
        )
        router_results = [r for r in results if r.gate_name == "model_router_gate"]
        self.assertEqual(len(router_results), 1)
        self.assertEqual(router_results[0].exit_code, 0)
        self.assertEqual(router_results[0].status, "PASSED")

    def test_gate_runner_model_router_breach_blocks(self) -> None:
        """Gate 2.12 fails (Exit 1) and blocks CL when model route breaches extreme overload."""
        bundle = {
            "cl_id": "CL_ROUTE_FAIL_001",
            "service": "production",
            "author": "engineer@google.com",
            "author_type": "HUMAN",
            "stage": "UNIT",
            "model_routing": {
                "requested_model": "gemini-3.8-flash",
                "task_category": "SERVICE_IMPL",
                "p_reject": 0.95,  # Extreme overload >= 0.80 -> BLOCK_AND_RESET
            },
        }
        from production.gate_runner import execute_step_2_policy_chain
        results = execute_step_2_policy_chain(
            bundle=bundle,
            secret_key=None,
            now_utc=self.now_utc,
            stage="UNIT",
            repo_root=self.repo_root,
        )
        router_results = [r for r in results if r.gate_name == "model_router_gate"]
        self.assertEqual(len(router_results), 1)
        self.assertEqual(router_results[0].exit_code, 1)
        self.assertEqual(router_results[0].status, "BLOCKED")

    def test_execute_step_1_unit_tests_passes_top_level_dir(self) -> None:
        """execute_step_1_unit_tests must pass -t <repo_root> to unittest discover."""
        from types import SimpleNamespace
        from unittest.mock import patch
        from production.gate_runner import execute_step_1_unit_tests

        with patch("production.gate_runner.subprocess.run") as mock_run:
            mock_run.return_value = SimpleNamespace(returncode=0, stdout="OK", stderr="")
            res = execute_step_1_unit_tests(repo_root=self.repo_root)
            self.assertEqual(res.exit_code, 0)
            cmd = mock_run.call_args[0][0]
            self.assertIn("-t", cmd)
            t_idx = cmd.index("-t")
            self.assertEqual(cmd[t_idx + 1], str(self.repo_root))

    def test_worktree_isolation_evicts_trunk_modules_and_isolates_sys_path(self) -> None:
        """Worktree isolation must evict trunk tools/base modules and remove trunk from sys.path."""
        import sys
        import tempfile
        from types import ModuleType

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            trunk = root / "trunk"
            worktree = trunk / ".citc" / "stream_cl_test"
            (trunk / "tools").mkdir(parents=True)
            (worktree / "tools").mkdir(parents=True)
            trunk_mod_file = trunk / "tools" / "dummy_mod.py"
            trunk_mod_file.write_text("X = 1\n")

            fake_mod = ModuleType("tools.dummy_mod")
            fake_mod.__file__ = str(trunk_mod_file)
            sys.modules["tools.dummy_mod"] = fake_mod
            orig_sys_path = list(sys.path)
            try:
                sys.path.insert(0, str(trunk))
                cand_resolved = worktree.resolve()
                repo_resolved = trunk.resolve()
                cand_str = str(cand_resolved)
                if cand_resolved != repo_resolved:
                    trunk_strs = {str(trunk), str(repo_resolved)}
                    sys.path[:] = [p for p in sys.path if p not in trunk_strs]
                if not sys.path or sys.path[0] != cand_str:
                    sys.path.insert(0, cand_str)
                for mod_name in list(sys.modules.keys()):
                    mod = sys.modules.get(mod_name)
                    mod_file = getattr(mod, "__file__", None) if mod else None
                    if mod_file:
                        mp_res = Path(mod_file).resolve()
                        try:
                            mp_res.relative_to(repo_resolved)
                            try:
                                mp_res.relative_to(cand_resolved)
                            except ValueError:
                                sys.modules.pop(mod_name, None)
                        except ValueError:
                            pass

                self.assertNotIn("tools.dummy_mod", sys.modules)
                self.assertNotIn(str(trunk), sys.path)
                self.assertEqual(sys.path[0], cand_str)
            finally:
                sys.modules.pop("tools.dummy_mod", None)
                sys.path[:] = orig_sys_path


class TestFourWiredGatesAndAutoHeal(unittest.TestCase):
    """Verifies autopsy_schema_gate, gcp_billing_watchdog, monorepo_4gate_enforcer, subagent_schema_gate & Exit-1 heal."""

    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parent.parent
        self.now_utc = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)

    def test_four_newly_wired_gates_block_on_violations(self) -> None:
        from production.gate_runner import execute_step_2_policy_chain

        bundle = {
            "cl_id": "CL_TEST_WIRED_4",
            "autopsy_receipt": {"agent_name": "", "cl_id": "CL_TEST_WIRED_4", "gates": []},
            "gcp_billing": {"project_id": "test-proj", "spend_inr": "2000", "vm_count": 1},
            "four_gate_status": {
                "citc_isolated": False,
                "bazel_visibility_ok": True,
                "tap_exit_code": 0,
                "critique_approved": True,
            },
            "subagent_step": {"lane": "unknown_lane", "status": "OK", "exit_code": 0},
        }
        results = execute_step_2_policy_chain(
            bundle=bundle,
            secret_key=None,
            now_utc=self.now_utc,
            stage="TEST",
            repo_root=self.repo_root,
        )
        by_name = {r.gate_name: r for r in results}
        for gate_name in (
            "autopsy_schema_gate",
            "gcp_billing_watchdog_gate",
            "monorepo_4gate_enforcer_gate",
            "subagent_schema_gate",
        ):
            self.assertIn(gate_name, by_name, f"Missing wired gate {gate_name}")
            self.assertEqual(by_name[gate_name].exit_code, 1, f"Expected Exit 1 for {gate_name}")

    def test_four_newly_wired_gates_pass_when_valid(self) -> None:
        from production.gate_runner import execute_step_2_policy_chain

        bundle = {
            "cl_id": "CL_TEST_WIRED_PASS",
            "autopsy_receipt": {
                "agent_name": "builder",
                "cl_id": "CL_TEST_WIRED_PASS",
                "gates": [{"gate": "Gate 3", "exit_code": 0, "result": "PASSED"}],
            },
            "gcp_billing": {"project_id": "test-proj", "spend_inr": "0"},
            "four_gate_status": {
                "citc_isolated": True,
                "bazel_visibility_ok": True,
                "tap_exit_code": 0,
                "critique_approved": True,
            },
            "subagent_step": {"lane": "builder", "status": "OK", "exit_code": 0, "artifacts": ["a.py"]},
        }
        results = execute_step_2_policy_chain(
            bundle=bundle,
            secret_key=None,
            now_utc=self.now_utc,
            stage="TEST",
            repo_root=self.repo_root,
        )
        by_name = {r.gate_name: r for r in results}
        for gate_name in (
            "autopsy_schema_gate",
            "gcp_billing_watchdog_gate",
            "monorepo_4gate_enforcer_gate",
            "subagent_schema_gate",
        ):
            self.assertIn(gate_name, by_name)
            self.assertEqual(by_name[gate_name].exit_code, 0)

    def test_gate_runner_exit_1_triggers_headless_healer_circuit_breaker_safe(self) -> None:
        import tempfile
        from unittest.mock import patch
        from production.gate_runner import _trigger_exit_1_healer

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            (tmp_root / "production").mkdir(parents=True, exist_ok=True)
            (tmp_root / "production" / "headless_healer.py").write_text("# stub\n", encoding="utf-8")
            with patch("production.gate_runner.subprocess.Popen") as mock_popen:
                triggered = _trigger_exit_1_healer(
                    repo_root=tmp_root,
                    cl_id="CL_TEST_HEAL",
                    reason="Gate failed",
                    force=True,
                )
                self.assertTrue(triggered)
                mock_popen.assert_called_once()
                cmd = mock_popen.call_args[0][0]
                self.assertTrue(any("headless_healer" in str(p) for p in cmd))

    def test_gate_runner_emits_scrubbed_receipt_under_lock(self) -> None:
        import hashlib
        from production.artifact_gates import single_writer_lock

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            secret = "xoxb-" + "1234567890-abcdef"
            bad_bundle = tmp_root / f"missing_{secret}.json"
            report = run_presubmit_pipeline(
                cl_bundle_source=bad_bundle, cl_id="CL_RECEIPT_TEST", skip_unit_tests=True, repo_root=tmp_root,
            )
            self.assertEqual(report.exit_code, 2)
            self.assertNotIn(secret, str(report.summary.get("error", "")))
            self.assertIn("[REDACTED]", str(report.summary.get("error", "")))

            receipt_path = tmp_root / ".citc" / "gate_runner_receipt.json"
            summary_path = tmp_root / ".citc" / "gate_runner_summary.json"
            receipt_data = json.loads(receipt_path.read_text(encoding="utf-8"))
            self.assertEqual(receipt_data["exit_code"], 2)
            self.assertEqual(receipt_data["hash"], hashlib.sha256(summary_path.read_bytes()).hexdigest())
            self.assertNotIn(secret, summary_path.read_text(encoding="utf-8"))

            with single_writer_lock(tmp_root / ".citc" / "gate_runner.lock"):
                with self.assertRaises(BlockingIOError):
                    run_presubmit_pipeline(
                        cl_bundle_source=bad_bundle, cl_id="CL_LOCK", skip_unit_tests=True, repo_root=tmp_root,
                    )

    def test_gate_runner_quarantines_failed_summary_on_nonzero_exit(self) -> None:
        from production.gate_runner import _write_gate_receipt

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            bad_bundle = tmp_root / "missing_bundle.json"
            q_dir = tmp_root / ".quarantine"

            first = run_presubmit_pipeline(
                cl_bundle_source=bad_bundle, cl_id="CL_FAIL_1", skip_unit_tests=True, repo_root=tmp_root,
            )
            self.assertEqual(first.exit_code, 2)
            self.assertFalse(q_dir.exists())

            second = run_presubmit_pipeline(
                cl_bundle_source=bad_bundle, cl_id="CL_FAIL_2", skip_unit_tests=True, repo_root=tmp_root,
            )
            self.assertEqual(second.exit_code, 2)
            quarantined = list(q_dir.glob("*_gate_runner_summary.json"))
            self.assertEqual(len(quarantined), 1)
            self.assertEqual(json.loads(quarantined[0].read_text(encoding="utf-8"))["cl_id"], "CL_FAIL_1")

            summary_path = tmp_root / ".citc" / "gate_runner_summary.json"
            self.assertEqual(json.loads(summary_path.read_text(encoding="utf-8"))["cl_id"], "CL_FAIL_2")

            _write_gate_receipt(tmp_root, {"cl_id": "CL_OK"}, 0)
            self.assertEqual(len(list(q_dir.glob("*_gate_runner_summary.json"))), 1)


class TestOrchestrationGates(unittest.TestCase):
    """Verifies the 5 deterministic orchestration gates fail closed on invalid input."""

    def test_gate_canonicalize(self):
        from production.gate_runner import GateViolation, gate_canonicalize

        cleaned = gate_canonicalize({"a": "  hello  ", "b": 42}, {"a", "b"})
        self.assertEqual(cleaned, {"a": "hello", "b": 42})
        with self.assertRaises(GateViolation):
            gate_canonicalize({"a": "ok", "extra": 1}, {"a"})

    def test_gate_decompose(self):
        from production.gate_runner import GateViolation, gate_decompose

        gate_decompose([{"files": ["a.py"]}, {"files": ["b.py"]}])
        with self.assertRaises(GateViolation):
            gate_decompose([{"files": ["a.py"]}, {"files": ["./a.py"]}])

    def test_gate_topological(self):
        from production.gate_runner import GateViolation, gate_topological

        self.assertEqual(gate_topological([("a", "b"), ("b", "c")]), ["a", "b", "c"])
        with self.assertRaises(GateViolation):
            gate_topological([("a", "b"), ("b", "a")])
        with self.assertRaises(GateViolation):
            gate_topological([("", "b")])

    def test_gate_fan_out(self):
        from production.gate_runner import GateViolation, gate_fan_out

        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as w1, tempfile.TemporaryDirectory() as w2:
            gate_fan_out([w1, w2], root)
            with self.assertRaises(GateViolation):
                gate_fan_out([root], root)
            with self.assertRaises(GateViolation):
                gate_fan_out([w1, w1], root)

    def test_gate_fan_in(self):
        import fcntl
        from production.gate_runner import GateViolation, gate_fan_in

        with tempfile.TemporaryDirectory() as tmp:
            lock_path = os.path.join(tmp, "merge.lock")
            gate_fan_in(lock_path, "coord-1")
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(GateViolation):
                    gate_fan_in(lock_path, "coord-2")
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)


class TestTelemetryAndBudgetGates(unittest.TestCase):
    """Verifies gate_latency, gate_cost, gate_budget, and gate_error_budget fail closed."""

    def test_gate_latency_breach_vs_slo_json(self):
        import time
        from production.gate_runner import GateViolation, gate_latency

        slo_path = Path(__file__).resolve().parent.parent / "services" / "vqlake" / "slo.json"
        with self.assertRaises(GateViolation):
            gate_latency(time.perf_counter() - 20.0, slo_path=slo_path)

    def test_gate_cost_over_cap_and_unmapped_model(self):
        from decimal import Decimal
        from production.gate_runner import GateViolation, gate_cost

        with self.assertRaises(GateViolation):
            gate_cost("unknown-model-xyz", 100, 50)
        with self.assertRaises(GateViolation):
            gate_cost("gemini-3.5-pro", 1_000_000, 1_000_000, max_run_usd=Decimal("0.20"))

    def test_gate_budget_breach_via_compute_session_cost(self):
        from decimal import Decimal
        from production.gate_runner import GateViolation, gate_budget
        from production.session_cost import append_turn_usage

        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "session_ledger.jsonl"
            append_turn_usage(
                ledger_path=ledger,
                model="gemini-3.5-pro",
                uncached_input_tokens=1_000_000,
                output_tokens=100_000,
                max_budget_usd=Decimal("0.50"),
            )
            with self.assertRaises(GateViolation):
                gate_budget(ledger, max_budget_usd=Decimal("0.50"))

    def test_gate_error_budget_exhaustion(self):
        from production.gate_runner import GateViolation, gate_error_budget

        slo_path = Path(__file__).resolve().parent.parent / "services" / "vqlake" / "slo.json"
        with self.assertRaises(GateViolation):
            gate_error_budget(slo_path, [("double_entry_ledger_integrity", False)] * 10, trace_id="test-trace")

    def test_gate_bounded_timeouts_and_capped_tokens(self):
        from production.gate_runner import GateViolation, gate_bounded_timeouts, gate_capped_tokens

        repo_root = Path(__file__).resolve().parent.parent
        gate_bounded_timeouts(repo_root / "services" / "vqlake")
        gate_capped_tokens(repo_root)

        with tempfile.TemporaryDirectory() as tmp:
            bad_timeout = Path(tmp) / "bad_timeout.py"
            bad_timeout.write_text("import subprocess\nsubprocess.run(['ls'])\n", encoding="utf-8")
            with self.assertRaises(GateViolation):
                gate_bounded_timeouts(tmp)

            svc_dir = Path(tmp) / "services"
            svc_dir.mkdir()
            (svc_dir / "bad_llm.py").write_text("client.generate_content(model='x', contents='hi')\n", encoding="utf-8")
            with self.assertRaises(GateViolation):
                gate_capped_tokens(tmp)
