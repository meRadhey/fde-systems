#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for Tool Proxy CLI, Multi-Party Authorization (MPA), and Breakglass Tripwire."""

import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from production.tool_proxy import (
    auto_sign_mpa_with_verifier,
    create_mpa_request,
    get_breakglass_audit_path,
    get_mpa_ledger_path,
    intercept_privileged_action,
    sign_mpa_request,
    trigger_breakglass,
    validate_breakglass_reason,
)


class ToolProxyTest(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="tool_proxy_test_")
        self.root = Path(self.test_dir)

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_mpa_creation_and_signing(self):
        req = create_mpa_request(
            cl_id="CL_20261125_test",
            action="submit",
            maker="alice@local",
            justification="Test CL submission",
            repo_root=self.root,
        )
        self.assertEqual(req.status, "PENDING")
        self.assertIsNone(req.checker)

        # Signing with different checker succeeds
        approved = sign_mpa_request(req.request_id, checker="bob@local", repo_root=self.root)
        self.assertEqual(approved.status, "APPROVED")
        self.assertEqual(approved.checker, "bob@local")
        self.assertIsNotNone(approved.signature)

    def test_mpa_maker_checker_invariant_violation(self):
        """Asserts that Maker cannot sign as Checker (Single-Person rule violation)."""
        req = create_mpa_request(
            cl_id="CL_20261125_test",
            action="submit",
            maker="alice@local",
            repo_root=self.root,
        )
        with self.assertRaises(ValueError) as ctx:
            sign_mpa_request(req.request_id, checker="alice@local", repo_root=self.root)
        self.assertIn("cannot act as Checker", str(ctx.exception))

    def test_auto_sign_mpa_with_verifier(self):
        """Tests 0-human-loop autonomous Maker-Checker verification."""
        req = auto_sign_mpa_with_verifier(
            cl_id="CL_20261125_auto",
            action="submit",
            maker="developer@local",
            repo_root=self.root,
        )
        self.assertEqual(req.status, "APPROVED")
        self.assertEqual(req.checker, "sre-cold-verifier@google.com")
        self.assertIsNotNone(req.signature)

    def test_validate_breakglass_reason(self):
        self.assertFalse(validate_breakglass_reason("short"))
        self.assertFalse(validate_breakglass_reason("abc"))
        self.assertTrue(validate_breakglass_reason("b/123456789 - SRE Oncall Outage Triage"))
        self.assertTrue(validate_breakglass_reason("INC-9912 Datacenter Power Down emergency unseal"))

    def test_trigger_breakglass_tripwire(self):
        receipt = trigger_breakglass(
            action="citc_unseal",
            actor="oncall-sre@google.com",
            reason="b/99887766 - Mitigating critical Borg outage in us-east1",
            cl_id="GLOBAL_TRUNK",
            repo_root=self.root,
        )
        self.assertTrue(receipt.allowed)
        self.assertTrue(receipt.event_id.startswith("BG_"))

        # Verify audit file created
        audit_path = get_breakglass_audit_path(self.root)
        self.assertTrue(audit_path.exists())
        with open(audit_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
            self.assertEqual(len(lines), 1)
            record = json.loads(lines[0])
            self.assertEqual(record["event_id"], receipt.event_id)
            self.assertEqual(record["action"], "citc_unseal")

    def test_intercept_privileged_action_mpa(self):
        res = intercept_privileged_action(
            action="submit",
            actor="builder-agent",
            cl_id="CL_TEST_123",
            repo_root=self.root,
        )
        self.assertTrue(res["allowed"])
        self.assertEqual(res["gate"], "GATE_1_MPA_TWO_PERSON_RULE")
        self.assertEqual(res["maker"], "builder-agent")
        self.assertEqual(res["checker"], "sre-cold-verifier@google.com")

    def test_intercept_privileged_action_breakglass(self):
        res = intercept_privileged_action(
            action="citc_unseal",
            actor="oncall-sre",
            breakglass=True,
            reason="b/44556677 - Emergency unseal to rollback bad config",
            repo_root=self.root,
        )
        self.assertTrue(res["allowed"])
        self.assertEqual(res["gate"], "GATE_2_BREAKGLASS")
        self.assertIn("BG_", res["event_id"])

    def test_relative_users_path_never_creates_users_dir_in_cwd(self):
        """Proves relative Users/ repo_root never creates a nested Users/ dir inside cwd."""
        prev_cwd = Path.cwd()
        try:
            os.chdir(self.root)
            for bad_root in (
                "Users/alice/Projects/FDE-Systems",
                Path("Users/alice/Projects/FDE-Systems"),
                os.path.join(".", "Users", "alice", "Projects", "FDE-Systems"),
                self.root / "Users" / "alice" / "Projects" / "FDE-Systems",
            ):
                with self.assertRaises(ValueError):
                    get_mpa_ledger_path(bad_root)
                with self.assertRaises(ValueError):
                    get_breakglass_audit_path(bad_root)
                self.assertFalse(
                    (self.root / "Users").exists(),
                    f"Nested Users/ directory created in cwd for {bad_root!r}",
                )
        finally:
            os.chdir(prev_cwd)

    def test_outside_repo_and_tmp_rejected(self):
        """Rejects arbitrary paths outside canonical repo root and valid tmp dirs."""
        with self.assertRaises(ValueError):
            get_mpa_ledger_path("/etc/nonexistent_fde_root")
        with self.assertRaises(ValueError):
            get_breakglass_audit_path("/var/log/nonexistent_fde_root")


if __name__ == "__main__":
    unittest.main()
