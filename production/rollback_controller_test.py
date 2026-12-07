#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for Google SRE N-1 Compatibility & Auto-Rollback Gate."""

import json
from pathlib import Path
import subprocess
import sys
import unittest

from production.rollback_controller import (
    DESTRUCTIVE_MUTATIONS,
    SchemaMutationType,
    evaluate_rollback_gate,
)

PYTHON = sys.executable
REPO_ROOT = Path(__file__).resolve().parent.parent


class RollbackControllerTest(unittest.TestCase):
    """Verifies hermetic N-1 compatibility and artifact verification."""

    def test_n_minus_1_artifact_digest_verification(self):
        """Verified immutable artifact digest in release ledger is mandatory."""
        # Valid N-1 release
        valid_spec = {
            "service": "vqlake",
            "current_release_n": "v1.2.0",
            "target_release_n_plus_1": "v1.3.0",
            "release_ledger": [
                {
                    "release_id": "v1.2.0",
                    "artifact_digest": "sha256:7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1fa3d677284addd200126d9069",
                    "status": "VERIFIED_HEALTHY",
                }
            ],
            "schema_migrations": [
                {"operation": "ADD_COLUMN", "target": "orders.payment_reference"}
            ],
        }
        res_valid = evaluate_rollback_gate(valid_spec)
        self.assertTrue(res_valid.n_minus_1_verified)
        self.assertTrue(res_valid.passed)
        self.assertEqual(res_valid.exit_code, 0)
        self.assertEqual(res_valid.decision, "PROMOTION_PERMITTED")

        # Missing N-1 in ledger
        missing_spec = dict(valid_spec)
        missing_spec["release_ledger"] = [
            {
                "release_id": "v1.1.0",
                "artifact_digest": "sha256:7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1fa3d677284addd200126d9069",
                "status": "VERIFIED_HEALTHY",
            }
        ]
        res_missing = evaluate_rollback_gate(missing_spec)
        self.assertFalse(res_missing.n_minus_1_verified)
        self.assertFalse(res_missing.passed)
        self.assertEqual(res_missing.exit_code, 1)

    def test_expand_and_contract_schema_compatibility(self):
        """Destructive schema changes in single release violate N-1 compatibility."""
        base_spec = {
            "service": "vqlake",
            "current_release_n": "v1.2.0",
            "target_release_n_plus_1": "v1.3.0",
            "release_ledger": [
                {
                    "release_id": "v1.2.0",
                    "artifact_digest": "sha256:7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1fa3d677284addd200126d9069",
                    "status": "VERIFIED_HEALTHY",
                }
            ],
        }

        # Additive / Expand changes -> PASS
        expand_spec = dict(base_spec)
        expand_spec["schema_migrations"] = [
            {"operation": "ADD_COLUMN", "target": "orders.channel"},
            {"operation": "ADD_TABLE", "target": "settlement_ledger"},
            {"operation": "WIDEN_TYPE", "target": "invoices.tax_rate"},
        ]
        res_expand = evaluate_rollback_gate(expand_spec)
        self.assertTrue(res_expand.backward_compatible)
        self.assertTrue(res_expand.passed)

        # Destructive changes -> FAIL (Exit 1)
        for destructive_op in ["DROP_COLUMN", "DROP_TABLE", "REMOVE_FIELD", "TYPE_NARROWING", "RENAME_FIELD"]:
            spec = dict(base_spec)
            spec["schema_migrations"] = [
                {"operation": destructive_op, "target": "invoices.legacy_code"}
            ]
            res = evaluate_rollback_gate(spec)
            self.assertFalse(res.backward_compatible, f"Expected {destructive_op} to be blocked")
            self.assertFalse(res.passed)
            self.assertEqual(res.exit_code, 1)
            self.assertIn(destructive_op, res.destructive_operations[0])

    def test_cli_contract_exit_codes(self):
        """CLI: Exit 0 (promotion permitted), Exit 1 (blocked), Exit 2 (bad input)."""
        valid_spec = {
            "service": "vqlake",
            "current_release_n": "v1.2.0",
            "target_release_n_plus_1": "v1.3.0",
            "release_ledger": [
                {
                    "release_id": "v1.2.0",
                    "artifact_digest": "sha256:7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1fa3d677284addd200126d9069",
                    "status": "VERIFIED_HEALTHY",
                }
            ],
            "schema_migrations": [{"operation": "ADD_COLUMN", "target": "orders.upi_id"}],
        }

        # Exit 0
        res_0 = subprocess.run(
            [PYTHON, "-m", "production.rollback_controller", "--spec", json.dumps(valid_spec), "--json"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_0.returncode, 0, f"Expected Exit 0, got {res_0.returncode}")
        data_0 = json.loads(res_0.stdout)
        self.assertTrue(data_0["passed"])
        self.assertEqual(data_0["decision"], "PROMOTION_PERMITTED")

        # Exit 1: Destructive drop column
        blocked_spec = dict(valid_spec)
        blocked_spec["schema_migrations"] = [{"operation": "DROP_COLUMN", "target": "orders.old_status"}]
        res_1 = subprocess.run(
            [PYTHON, "-m", "production.rollback_controller", "--spec", json.dumps(blocked_spec), "--json"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_1.returncode, 1, f"Expected Exit 1, got {res_1.returncode}")
        data_1 = json.loads(res_1.stdout)
        self.assertFalse(data_1["passed"])
        self.assertIn("DROP_COLUMN", data_1["destructive_operations"][0])

        # Exit 2: Malformed JSON
        res_2 = subprocess.run(
            [PYTHON, "-m", "production.rollback_controller", "--spec", "{bad_spec_json"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_2.returncode, 2, f"Expected Exit 2, got {res_2.returncode}")


if __name__ == "__main__":
    unittest.main()
