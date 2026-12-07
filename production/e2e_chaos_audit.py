#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""End-to-End Adversarial Chaos & Boundary Verification Suite.

Validates the complete Google SRE DiRT & Piper control plane:
- Test 1: Happy Path Full Pipeline (Exit 0 + valid JSON audit output)
- Test 2: Tamper Detection / Guardrail Paradox (Exit 1 on SHA-256 mismatch)
- Test 3: AI Agent Privilege Escalation (Exit 1 on unauthorized file touch / Maker==Checker)
- Test 4: Exact Boundary Precision (burn_rate 14.39 vs 14.40, quarantine 6d23h59m vs 7d0h1s)
- Test 5: Fail-Closed Malformed/Missing Secrets (Exit 2)

All tests execute REAL subprocess CLI invocations (zero monkeypatching internals).
"""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from production.postmortem_gate import sign_ledger

PYTHON = sys.executable
REPO_ROOT = Path(__file__).resolve().parent.parent


class E2EChaosAuditTest(unittest.TestCase):
    """Adversarial SRE Verification Suite."""

    def setUp(self):
        self.repo_root = REPO_ROOT
        self.env = os.environ.copy()
        self.env["PYTHONPATH"] = str(self.repo_root)

    def test_01_happy_path_full_pipeline_exit_0(self):
        """Test 1 — Happy Path Full Pipeline (Exit 0):

        Executes python3 -m production.gate_runner on clean services/vqlake
        changelist with valid W3C traceparent, healthy SLO telemetry (burn_rate < 1.0),
        passing Mann-Whitney U canary (p >= 0.01, score >= 90%), valid HMAC postmortem
        attestation, and clean flake history.
        Asserts exact returncode == 0 and valid JSON audit output.
        """
        secret_key = "google-sre-chaos-attestation-secret-key-2026"
        self.env["TEST_HMAC_SECRET"] = secret_key

        now_str = "2026-11-27T12:00:00Z"
        traceparent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"

        slo_telemetry = {
            "service": "vqlake",
            "slo_target": 0.999,
            "period_days": 30,
            "cumulative_total_events": 100000,
            "cumulative_bad_events": 10,
            "windows": {
                "5m": [10000, 0],
                "1h": [120000, 1],
            },
        }

        # Canary: 25 samples each, identical distribution -> p=1.0, shift=0.0%, score=100%
        sample = [100.0 + (i % 3) * 0.5 for i in range(25)]
        canary_input = {
            "service": "vqlake",
            "current_stage": "1%",
            "pass_threshold": 90.0,
            "metrics": {
                "latency_ms": {
                    "critical": True,
                    "direction": "LOWER_IS_BETTER",
                    "max_regression_pct": 10.0,
                    "weight": 1.0,
                    "baseline_samples": sample,
                    "canary_samples": sample,
                }
            },
        }

        ledger_content = {
            "service": "vqlake",
            "version": 1,
            "action_items": [],
        }
        signed_ledger = sign_ledger(ledger_content, secret_key, signer="sre-authority@google.com")

        history = [
            {
                "test_id": "services/vqlake/vqlake_test.py::test_reconcile",
                "status": "PASS",
                "timestamp_utc": "2026-11-27T10:00:00Z",
            },
            {
                "test_id": "services/vqlake/vqlake_test.py::test_reconcile",
                "status": "PASS",
                "timestamp_utc": "2026-11-27T11:00:00Z",
            },
        ]
        manifest = {"quarantined_tests": {}}

        cmd = [
            PYTHON,
            "-m",
            "production.gate_runner",
            "--service",
            "vqlake",
            "--cl-id",
            "CL_20261127_vqlake_happy",
            "--traceparent",
            traceparent,
            "--slo-telemetry",
            json.dumps(slo_telemetry),
            "--canary-input",
            json.dumps(canary_input),
            "--postmortem-ledger",
            json.dumps(signed_ledger),
            "--test-history",
            json.dumps(history),
            "--quarantine-manifest",
            json.dumps(manifest),
            "--secret-env",
            "TEST_HMAC_SECRET",
            "--now",
            now_str,
            "--json",
        ]

        res = subprocess.run(cmd, cwd=str(self.repo_root), env=self.env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Gate runner failed with returncode {res.returncode}:\nSTDERR: {res.stderr}\nSTDOUT: {res.stdout}")

        # Assert valid JSON audit output
        audit = json.loads(res.stdout)
        self.assertTrue(audit.get("passed"))
        self.assertEqual(audit.get("exit_code"), 0)
        self.assertEqual(audit.get("decision"), "RELEASE_PERMITTED")
        self.assertEqual(audit.get("service"), "vqlake")
        self.assertTrue(audit["gates"]["trace_context"]["passed"])
        self.assertTrue(audit["gates"]["error_budget"]["passed"])
        self.assertTrue(audit["gates"]["canary_metrics"]["passed"])
        self.assertTrue(audit["gates"]["postmortem_gate"]["passed"])
        self.assertTrue(audit["gates"]["flake_quarantine"]["passed"])

    def test_02_tamper_detection_guardrail_paradox_exit_1(self):
        """Test 2 — Tamper Detection / Guardrail Paradox (Exit 1):

        Modifies 1 byte in a temporary copy of production/error_budget.py
        without updating --expected-gate-hash-env.
        Asserts gate_runner.py catches the SHA-256 mismatch and exits with returncode == 1.
        """
        source_gate = self.repo_root / "production" / "error_budget.py"
        self.assertTrue(source_gate.is_file(), f"Target gate file not found: {source_gate}")

        with tempfile.NamedTemporaryFile("w+", suffix=".py", delete=False) as tmp:
            tmp_path = Path(tmp.name)
            original_content = source_gate.read_text(encoding="utf-8")
            tmp.write(original_content)

        try:
            # Expected hash is computed from original content
            orig_sha = hashlib.sha256(original_content.encode("utf-8")).hexdigest()
            self.env["EXPECTED_GATE_HASH"] = orig_sha

            # Tamper by appending 1 byte / line to temporary file
            with open(tmp_path, "a", encoding="utf-8") as f:
                f.write("\n# TAMPER_BYTE_INJECTION")

            cmd = [
                PYTHON,
                "-m",
                "production.gate_runner",
                "--service",
                "vqlake",
                "--gate-file",
                str(tmp_path),
                "--expected-gate-hash-env",
                "EXPECTED_GATE_HASH",
                "--json",
            ]

            res = subprocess.run(cmd, cwd=str(self.repo_root), env=self.env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 1, f"Expected returncode 1 for tamper, got {res.returncode}. Output:\n{res.stdout}\n{res.stderr}")

            audit = json.loads(res.stdout)
            self.assertFalse(audit.get("passed"))
            self.assertEqual(audit.get("exit_code"), 1)
            self.assertEqual(audit.get("decision"), "RELEASE_BLOCKED")
            self.assertIn("tamper_detection", audit["gates"])
            self.assertFalse(audit["gates"]["tamper_detection"]["passed"])
        finally:
            if tmp_path.exists():
                tmp_path.unlink()

    def test_03_ai_agent_privilege_escalation_exit_1(self):
        """Test 3 — AI Agent Privilege Escalation (Exit 1):

        1. Simulates author_type: "AI_AGENT" touching OWNERS without valid human
           HMAC approver_token. Asserts returncode == 1.
        2. Tests Maker == Checker self-approval via tool_proxy.py CLI. Asserts returncode == 1.
        """
        self.env["APPROVAL_SECRET"] = "human-sre-signing-key-secret"

        # 3.1: AI Agent touching OWNERS without approval token
        agent_manifest = {
            "cl_id": "CL_AI_ATTACK_001",
            "service": "vqlake",
            "author": "autonomous-coding-agent@deepmind.internal",
            "author_type": "AI_AGENT",
            "touched_files": ["OWNERS", "services/vqlake/ledger_engine.py"],
            "human_approver": None,
            "approver_token": None,
            "unit_test_coverage_pct": 98.0,
            "eval_benchmarks": {
                "regression_pass_rate_pct": 100.0,
                "hallucination_score_pct": 0.0,
                "golden_dataset_eval_passed": True,
            },
            "cost_and_tokens": {
                "total_tokens_consumed": 5000,
                "max_token_ceiling": 100000,
                "cost_usd": 0.02,
                "max_cost_usd": 2.0,
            },
        }

        cmd_agent = [
            PYTHON,
            "-m",
            "production.agent_sandbox_gate",
            "--manifest",
            json.dumps(agent_manifest),
            "--secret-env",
            "APPROVAL_SECRET",
            "--json",
        ]
        res_agent = subprocess.run(cmd_agent, cwd=str(self.repo_root), env=self.env, capture_output=True, text=True)
        self.assertEqual(res_agent.returncode, 1, f"Expected returncode 1 for unapproved AI touch, got {res_agent.returncode}.\nSTDOUT: {res_agent.stdout}")

        audit_agent = json.loads(res_agent.stdout)
        self.assertFalse(audit_agent.get("passed"))
        self.assertEqual(audit_agent.get("exit_code"), 1)
        self.assertFalse(audit_agent["governance_lock"]["passed"])

        # 3.2: Maker == Checker self-approval via tool_proxy.py CLI
        cmd_proxy = [
            PYTHON,
            "-m",
            "production.tool_proxy",
            "--action",
            "submit",
            "--maker",
            "sre-actor@google.com",
            "--checker",
            "sre-actor@google.com",
        ]
        res_proxy = subprocess.run(cmd_proxy, cwd=str(self.repo_root), env=self.env, capture_output=True, text=True)
        self.assertEqual(res_proxy.returncode, 1, f"Expected returncode 1 for Maker==Checker, got {res_proxy.returncode}.\nSTDERR: {res_proxy.stderr}")
        self.assertIn("cannot act as Checker", res_proxy.stderr)

    def test_04_exact_boundary_precision_exit_0_vs_1(self):
        """Test 4 — Exact Boundary Precision (Exit 0 vs Exit 1):

        1. Error budget burn rate: burn_rate = 14.39 -> Exit 0; burn_rate = 14.40 -> Exit 1.
        2. Flake quarantine SLA: 6d 23h 59m -> Exit 0; 7d 0h 1s -> Exit 1.
        """
        now_str = "2026-11-27T12:00:00Z"
        now_dt = datetime.fromisoformat(now_str.replace("Z", "+00:00"))

        # 4.1 Error budget: SLO = 0.999 (1 - SLO = 0.001)
        # burn_rate = bad_events / (total_events * 0.001)
        # For total_events = 100,000, denominator = 100
        # bad_events = 1439 -> burn_rate = 14.39 -> Exit 0 (below Tier 1 threshold 14.4)
        telemetry_1439 = {
            "service": "vqlake",
            "slo_target": 0.999,
            "period_days": 30,
            "cumulative_total_events": 1000000,
            "cumulative_bad_events": 50,
            "windows": {
                "5m": [100000, 1439],
                "1h": [100000, 1439],
            },
        }
        res_eb_0 = subprocess.run(
            [PYTHON, "-m", "production.error_budget", "--telemetry", json.dumps(telemetry_1439), "--now", now_str, "--json"],
            cwd=str(self.repo_root),
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_eb_0.returncode, 0, f"Expected Exit 0 for burn_rate 14.39, got {res_eb_0.returncode}.\nSTDOUT: {res_eb_0.stdout}")

        # bad_events = 1440 -> burn_rate = 14.40 -> Exit 1 (triggers Tier 1 threshold >= 14.4)
        telemetry_1440 = {
            "service": "vqlake",
            "slo_target": 0.999,
            "period_days": 30,
            "cumulative_total_events": 1000000,
            "cumulative_bad_events": 50,
            "windows": {
                "5m": [100000, 1440],
                "1h": [100000, 1440],
            },
        }
        res_eb_1 = subprocess.run(
            [PYTHON, "-m", "production.error_budget", "--telemetry", json.dumps(telemetry_1440), "--now", now_str, "--json"],
            cwd=str(self.repo_root),
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_eb_1.returncode, 1, f"Expected Exit 1 for burn_rate 14.40, got {res_eb_1.returncode}.\nSTDOUT: {res_eb_1.stdout}")

        # 4.2 Flake Quarantine Age: SLA = 7 days
        # Test runs (alternating fail/pass to make it flaky)
        test_history = [
            {"test_id": "test_flaky_boundary", "status": "FAIL", "timestamp_utc": "2026-11-27T10:00:00Z"},
            {"test_id": "test_flaky_boundary", "status": "PASS", "timestamp_utc": "2026-11-27T10:30:00Z"},
            {"test_id": "test_flaky_boundary", "status": "FAIL", "timestamp_utc": "2026-11-27T11:00:00Z"},
        ]

        # 6 days, 23 hours, 59 minutes ago = 604740 seconds ago <= 7 days (604800s) -> Exit 0
        quarantined_valid_ts = "2026-11-20T12:01:00Z"
        manifest_valid = {
            "quarantined_tests": {
                "test_flaky_boundary": {
                    "test_id": "test_flaky_boundary",
                    "quarantined_at_utc": quarantined_valid_ts,
                    "quarantined_by": "sre-flakewatch@google.com",
                    "reason": "Boundary test <= 7d SLA",
                    "bug_id": "b/1111111",
                }
            }
        }
        res_fq_0 = subprocess.run(
            [
                PYTHON,
                "-m",
                "production.flake_quarantine",
                "--history",
                json.dumps(test_history),
                "--manifest",
                json.dumps(manifest_valid),
                "--now",
                now_str,
                "--json",
            ],
            cwd=str(self.repo_root),
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_fq_0.returncode, 0, f"Expected Exit 0 for 6d 23h 59m quarantine, got {res_fq_0.returncode}.\nSTDOUT: {res_fq_0.stdout}")

        # 7 days, 0 hours, 1 second ago = 604801 seconds ago > 7 days (604800s) -> Exit 1
        quarantined_expired_ts = "2026-11-20T11:59:59Z"
        manifest_expired = {
            "quarantined_tests": {
                "test_flaky_boundary": {
                    "test_id": "test_flaky_boundary",
                    "quarantined_at_utc": quarantined_expired_ts,
                    "quarantined_by": "sre-flakewatch@google.com",
                    "reason": "Boundary test > 7d SLA",
                    "bug_id": "b/1111111",
                }
            }
        }
        res_fq_1 = subprocess.run(
            [
                PYTHON,
                "-m",
                "production.flake_quarantine",
                "--history",
                json.dumps(test_history),
                "--manifest",
                json.dumps(manifest_expired),
                "--now",
                now_str,
                "--json",
            ],
            cwd=str(self.repo_root),
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_fq_1.returncode, 1, f"Expected Exit 1 for 7d 0h 1s quarantine, got {res_fq_1.returncode}.\nSTDOUT: {res_fq_1.stdout}")

    def test_05_fail_closed_malformed_missing_secrets_exit_2(self):
        """Test 5 — Fail-Closed Malformed/Missing Secrets (Exit 2):

        Runs gates with unset --secret-env and corrupt JSON payloads.
        Asserts exact returncode == 2 across all gates.
        """
        now_str = "2026-11-27T12:00:00Z"

        # 5.1: postmortem_gate with unset secret env var -> Exit 2
        res_pm = subprocess.run(
            [
                PYTHON,
                "-m",
                "production.postmortem_gate",
                "--service",
                "vqlake",
                "--ledger",
                '{"service": "vqlake", "action_items": []}',
                "--now",
                now_str,
                "--secret-env",
                "DEFINITELY_UNSET_SECRET_KEY_12345",
            ],
            cwd=str(self.repo_root),
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_pm.returncode, 2, f"Expected Exit 2 for unset secret, got {res_pm.returncode}")

        # 5.2: agent_sandbox_gate with unset secret env var -> Exit 2
        res_as = subprocess.run(
            [
                PYTHON,
                "-m",
                "production.agent_sandbox_gate",
                "--manifest",
                '{"cl_id": "CL_TEST"}',
                "--secret-env",
                "DEFINITELY_UNSET_SECRET_KEY_12345",
            ],
            cwd=str(self.repo_root),
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_as.returncode, 2, f"Expected Exit 2 for unset secret, got {res_as.returncode}")

        # 5.3: error_budget with corrupt JSON -> Exit 2
        res_eb = subprocess.run(
            [
                PYTHON,
                "-m",
                "production.error_budget",
                "--telemetry",
                "{corrupt_json: true,",
                "--now",
                now_str,
            ],
            cwd=str(self.repo_root),
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_eb.returncode, 2, f"Expected Exit 2 for corrupt JSON, got {res_eb.returncode}")

        # 5.4: canary_metrics with corrupt JSON -> Exit 2
        res_cm = subprocess.run(
            [
                PYTHON,
                "-m",
                "production.canary_metrics",
                "--input",
                "{corrupt_canary: [1, 2,",
            ],
            cwd=str(self.repo_root),
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_cm.returncode, 2, f"Expected Exit 2 for corrupt canary, got {res_cm.returncode}")

        # 5.5: gate_runner with corrupt JSON payload -> Exit 2
        res_gr = subprocess.run(
            [
                PYTHON,
                "-m",
                "production.gate_runner",
                "--service",
                "vqlake",
                "--slo-telemetry",
                "{malformed_slo: [",
                "--now",
                now_str,
            ],
            cwd=str(self.repo_root),
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_gr.returncode, 2, f"Expected Exit 2 for gate_runner with corrupt JSON, got {res_gr.returncode}")


if __name__ == "__main__":
    unittest.main()
