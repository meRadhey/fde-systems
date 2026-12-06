#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for production/postmortem_gate.py: Blameless Postmortem & Attestation Gate."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
import os
import sys
import unittest
from unittest.mock import patch

from production.postmortem_gate import (
    ActionItem,
    IncidentPostmortem,
    PostmortemGateReport,
    compute_canonical_ledger_bytes,
    evaluate_postmortem_gate,
    load_ledger_json,
    main,
    parse_action_item,
    parse_utc_timestamp,
    sign_ledger,
    verify_ledger_signature,
)

TEST_SECRET = "top-secret-sre-attestation-key-2026"


class TestPostmortemHMACAndParsing(unittest.TestCase):
    def test_canonical_signature_verification(self) -> None:
        raw_ledger = {
            "service": "vqlake",
            "incidents": [
                {
                    "incident_id": "SEV-1-20261120-01",
                    "severity": "SEV-1",
                    "summary": "Ledger sync timeout",
                    "action_items": [
                        {
                            "action_id": "AI-101",
                            "severity": "P1",
                            "title": "Add retry backoff",
                            "status": "VERIFIED_CLOSED",
                            "due_date_utc": "2026-11-25T12:00:00Z",
                        }
                    ],
                }
            ],
        }
        signed = sign_ledger(raw_ledger, TEST_SECRET, signer="alice@google.com")
        self.assertIn("attestation_sig", signed)
        self.assertEqual(signed["attestation_signer"], "alice@google.com")

        valid, signer = verify_ledger_signature(signed, TEST_SECRET)
        self.assertTrue(valid)
        self.assertEqual(signer, "alice@google.com")

    def test_tampered_payload_rejected(self) -> None:
        raw_ledger = {"service": "vqlake", "incidents": []}
        signed = sign_ledger(raw_ledger, TEST_SECRET)

        # Attacker modifies summary or service
        signed["service"] = "tampered_service"
        valid, msg = verify_ledger_signature(signed, TEST_SECRET)
        self.assertFalse(valid)
        self.assertIn("mismatch", msg)

    def test_wrong_secret_key_rejected(self) -> None:
        raw_ledger = {"service": "vqlake", "incidents": []}
        signed = sign_ledger(raw_ledger, TEST_SECRET)

        valid, msg = verify_ledger_signature(signed, "wrong-key")
        self.assertFalse(valid)


class TestPostmortemEvaluationEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.now_utc = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)

    def test_healthy_zero_overdue_permitted(self) -> None:
        raw_ledger = {
            "service": "vqlake",
            "incidents": [
                {
                    "incident_id": "SEV-1-01",
                    "action_items": [
                        {
                            "action_id": "AI-1",
                            "severity": "P1",
                            "title": "Fix lock",
                            "status": "VERIFIED_CLOSED",
                            "due_date_utc": "2026-11-20T12:00:00Z", # in past but closed
                        },
                        {
                            "action_id": "AI-2",
                            "severity": "P0",
                            "title": "Add monitor",
                            "status": "OPEN",
                            "due_date_utc": "2026-12-05T12:00:00Z", # open but future due date
                        },
                        {
                            "action_id": "AI-3",
                            "severity": "P2",
                            "title": "Refactor docs",
                            "status": "OPEN",
                            "due_date_utc": "2026-11-10T12:00:00Z", # overdue but P2, not P0/P1
                        },
                    ],
                }
            ],
        }
        signed = sign_ledger(raw_ledger, TEST_SECRET)
        report = evaluate_postmortem_gate("vqlake", signed, TEST_SECRET, self.now_utc)
        self.assertTrue(report.passed)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.decision, "RELEASE_PERMITTED")
        self.assertEqual(report.overdue_p0_p1_count, 0)

    def test_overdue_p0_action_item_blocks(self) -> None:
        raw_ledger = {
            "service": "botmart",
            "incidents": [
                {
                    "incident_id": "SEV-0-01",
                    "action_items": [
                        {
                            "action_id": "AI-P0-UNRESOLVED",
                            "severity": "P0",
                            "title": "Patch memory leak",
                            "status": "OPEN",
                            "due_date_utc": "2026-11-25T12:00:00Z", # Past due!
                        }
                    ],
                }
            ],
        }
        signed = sign_ledger(raw_ledger, TEST_SECRET)
        report = evaluate_postmortem_gate("botmart", signed, TEST_SECRET, self.now_utc)
        self.assertFalse(report.passed)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.decision, "RELEASE_BLOCKED_OVERDUE_ACTION_ITEMS")
        self.assertEqual(report.overdue_p0_p1_count, 1)

    def test_invalid_signature_blocks(self) -> None:
        raw_ledger = {"service": "idfc_dispute", "incidents": []}
        signed = sign_ledger(raw_ledger, TEST_SECRET)
        # Tamper without updating signature
        signed["tampered"] = True

        report = evaluate_postmortem_gate("idfc_dispute", signed, TEST_SECRET, self.now_utc)
        self.assertFalse(report.passed)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.decision, "RELEASE_BLOCKED_INVALID_ATTESTATION")


class TestCLIContract(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["SRE_TEST_SECRET"] = TEST_SECRET

    def tearDown(self) -> None:
        os.environ.pop("SRE_TEST_SECRET", None)

    def test_cli_clean_exit_0(self) -> None:
        ledger = sign_ledger({"service": "vqlake", "incidents": []}, TEST_SECRET)
        code = main([
            "--service", "vqlake",
            "--ledger", json.dumps(ledger),
            "--now", "2026-11-27T12:00:00Z",
            "--secret-env", "SRE_TEST_SECRET",
        ])
        self.assertEqual(code, 0)

    def test_cli_clean_json_exit_0(self) -> None:
        ledger = sign_ledger({"service": "vqlake", "incidents": []}, TEST_SECRET)
        stdout_capture = io.StringIO()
        with patch("sys.stdout", stdout_capture):
            code = main([
                "--service", "vqlake",
                "--ledger", json.dumps(ledger),
                "--now", "2026-11-27T12:00:00Z",
                "--secret-env", "SRE_TEST_SECRET",
                "--json",
            ])
        self.assertEqual(code, 0)
        data = json.loads(stdout_capture.getvalue())
        self.assertTrue(data["passed"])
        self.assertEqual(data["decision"], "RELEASE_PERMITTED")

    def test_cli_overdue_exit_1(self) -> None:
        raw_ledger = {
            "service": "vqlake",
            "action_items": [
                {
                    "action_id": "AI-99",
                    "severity": "P1",
                    "title": "Database pool exhaustion",
                    "status": "OPEN",
                    "due_date_utc": "2026-11-20T12:00:00Z",
                }
            ],
        }
        signed = sign_ledger(raw_ledger, TEST_SECRET)
        code = main([
            "--service", "vqlake",
            "--ledger", json.dumps(signed),
            "--now", "2026-11-27T12:00:00Z",
            "--secret-env", "SRE_TEST_SECRET",
        ])
        self.assertEqual(code, 1)

    def test_cli_missing_secret_env_exit_2(self) -> None:
        code = main([
            "--service", "vqlake",
            "--ledger", "{}",
            "--now", "2026-11-27T12:00:00Z",
            "--secret-env", "NON_EXISTENT_ENV_VAR",
        ])
        self.assertEqual(code, 2)

    def test_cli_missing_args_exit_2(self) -> None:
        code = main([])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
