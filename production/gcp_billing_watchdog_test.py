#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit tests for production.gcp_billing_watchdog."""

from decimal import Decimal
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from production.gcp_billing_watchdog import (
    DEFAULT_BILLING_ACCOUNT,
    aggregate_billing_projects,
    evaluate_billing,
    format_slack_alert,
    main,
    probe_live_projects,
)


class GcpBillingWatchdogTest(unittest.TestCase):
    """Verify ₹500 Warn / ₹1,500 Hard Cap, shared quotas, and SILENT_EXIT_BAN."""

    def test_green_within_free_tier(self):
        rep = evaluate_billing("gen-lang-client-0538492463", Decimal("120"))
        self.assertEqual(rep.status, "GREEN")
        self.assertEqual(rep.exit_code, 0)
        self.assertEqual(rep.yearly_projection_inr, "1440")
        self.assertEqual(rep.billing_account, DEFAULT_BILLING_ACCOUNT)

    def test_green_at_exact_free_tier_limits_exits_0(self):
        rep = evaluate_billing(
            "gen-lang-client-0538492463",
            Decimal("0"),
            billing_account="Vanquish Nutrition India",
            vm_count=0,
            sql_count=0,
            min_scale_leaks=[],
            secret_count=6,
            scheduler_count=3,
            artifact_registry_gb=Decimal("0.5"),
            unchecked_services=[],
            permission_denied=False,
        )
        self.assertEqual(rep.status, "GREEN")
        self.assertEqual(rep.exit_code, 0)
        self.assertEqual(rep.secret_count, 6)
        self.assertEqual(rep.scheduler_count, 3)
        self.assertEqual(rep.artifact_registry_gb, "0.5")
        self.assertFalse(rep.permission_denied)
        self.assertEqual(rep.unchecked_services, [])

    def test_warn_at_500_inr_includes_culprit_and_reason(self):
        rep = evaluate_billing(
            "gen-lang-client-0538492463",
            Decimal("650"),
            top_culprit="vq-lake-prod",
            reason="Webhook traffic surpassed free tier",
        )
        self.assertEqual(rep.status, "WARN")
        self.assertEqual(rep.exit_code, 0)
        alert = format_slack_alert(rep)
        self.assertIn("WARN", alert)
        self.assertIn("vq-lake-prod", alert)
        self.assertIn("Webhook traffic surpassed free tier", alert)

    def test_critical_at_1500_hard_cap_exits_1(self):
        rep = evaluate_billing(
            "gen-lang-client-0538492463",
            Decimal("1500"),
            top_culprit="generativelanguage.googleapis.com",
            reason="Gemini API token spike",
        )
        self.assertEqual(rep.status, "CRITICAL")
        self.assertEqual(rep.exit_code, 1)
        self.assertEqual(rep.yearly_projection_inr, "18000")
        alert = format_slack_alert(rep)
        self.assertIn("<!channel>", alert)
        self.assertIn("₹18000", alert)

    def test_critical_on_infra_leak_even_with_zero_spend(self):
        rep = evaluate_billing(
            "gen-lang-client-0538492463",
            Decimal("0"),
            vm_count=1,
        )
        self.assertEqual(rep.status, "CRITICAL")
        self.assertEqual(rep.exit_code, 1)
        self.assertIn("vm=1", rep.reason)

    def test_negative_sql_and_min_scale_leaks_exit_1(self):
        rep = evaluate_billing(
            "gen-lang-client-0538492463",
            Decimal("0"),
            sql_count=1,
            min_scale_leaks=["botmart-webhook"],
        )
        self.assertEqual(rep.status, "CRITICAL")
        self.assertEqual(rep.exit_code, 1)
        self.assertIn("sql=1", rep.reason)
        self.assertIn("botmart-webhook", rep.reason)

    def test_negative_secret_manager_breach_exits_1(self):
        rep = evaluate_billing(
            "gen-lang-client-0538492463",
            Decimal("0"),
            secret_count=7,
        )
        self.assertEqual(rep.status, "CRITICAL")
        self.assertEqual(rep.exit_code, 1)
        self.assertEqual(rep.secret_count, 7)
        self.assertIn("Secret Manager", rep.reason)

    def test_negative_cloud_scheduler_breach_exits_1(self):
        rep = evaluate_billing(
            "gen-lang-client-0538492463",
            Decimal("0"),
            scheduler_count=4,
        )
        self.assertEqual(rep.status, "CRITICAL")
        self.assertEqual(rep.exit_code, 1)
        self.assertEqual(rep.scheduler_count, 4)
        self.assertIn("Cloud Scheduler", rep.reason)

    def test_negative_cloud_build_breach_exits_1(self):
        rep = evaluate_billing(
            "gen-lang-client-0538492463",
            Decimal("0"),
            artifact_registry_gb=Decimal("0.6"),
        )
        self.assertEqual(rep.status, "CRITICAL")
        self.assertEqual(rep.exit_code, 1)
        self.assertEqual(rep.artifact_registry_gb, "0.6")
        self.assertIn("0.6", rep.reason)

    def test_negative_permission_denied_exits_1(self):
        rep = evaluate_billing(
            "gen-lang-client-0538492463",
            Decimal("0"),
            permission_denied=True,
        )
        self.assertEqual(rep.status, "CRITICAL")
        self.assertEqual(rep.exit_code, 1)
        self.assertTrue(rep.permission_denied)
        self.assertIn("SILENT_EXIT_BAN", rep.reason)
        self.assertIn("PERMISSION_DENIED", rep.reason)

    def test_negative_unchecked_services_exits_1(self):
        rep = evaluate_billing(
            "gen-lang-client-0538492463",
            Decimal("0"),
            unchecked_services=["cloudbuild", "secretmanager"],
        )
        self.assertEqual(rep.status, "CRITICAL")
        self.assertEqual(rep.exit_code, 1)
        self.assertEqual(rep.unchecked_services, ["cloudbuild", "secretmanager"])
        self.assertIn("SILENT_EXIT_BAN", rep.reason)
        self.assertIn("cloudbuild", rep.reason)

    def test_multi_project_billing_account_aggregation_breaches_shared_quota(self):
        # Individually each project is under limits (4+3=7 secrets, 2+2=4 schedulers, 0.3+0.3=0.6 GB).
        rep = aggregate_billing_projects(
            [
                {
                    "project_id": "proj-alpha",
                    "spend_inr": "100",
                    "secret_count": 4,
                    "scheduler_count": 2,
                    "artifact_registry_gb": "0.3",
                },
                {
                    "project_id": "proj-beta",
                    "spend_inr": "50",
                    "secret_count": 3,
                    "scheduler_count": 2,
                    "artifact_registry_gb": "0.3",
                },
            ],
            billing_account="Vanquish Nutrition India",
        )
        self.assertEqual(rep.billing_account, "Vanquish Nutrition India")
        self.assertEqual(rep.projects, ["proj-alpha", "proj-beta"])
        self.assertEqual(rep.secret_count, 7)
        self.assertEqual(rep.scheduler_count, 4)
        self.assertEqual(rep.artifact_registry_gb, "0.6")
        self.assertEqual(rep.spend_inr, "150")
        self.assertEqual(rep.status, "CRITICAL")
        self.assertEqual(rep.exit_code, 1)

    def test_multi_project_billing_account_aggregation_green_within_shared_quota(self):
        rep = aggregate_billing_projects(
            [
                {
                    "project_id": "proj-alpha",
                    "spend_inr": "50",
                    "secret_count": 3,
                    "scheduler_count": 1,
                    "artifact_registry_gb": "0.2",
                },
                {
                    "project_id": "proj-beta",
                    "spend_inr": "50",
                    "secret_count": 3,
                    "scheduler_count": 2,
                    "artifact_registry_gb": "0.3",
                },
            ],
            billing_account="Vanquish Nutrition India",
        )
        self.assertEqual(rep.billing_account, "Vanquish Nutrition India")
        self.assertEqual(rep.secret_count, 6)
        self.assertEqual(rep.scheduler_count, 3)
        self.assertEqual(rep.artifact_registry_gb, "0.5")
        self.assertEqual(rep.status, "GREEN")
        self.assertEqual(rep.exit_code, 0)

    def test_empty_project_aggregation_triggers_silent_exit_ban(self):
        rep = aggregate_billing_projects([], billing_account="Vanquish Nutrition India")
        self.assertEqual(rep.status, "CRITICAL")
        self.assertEqual(rep.exit_code, 1)
        self.assertIn("SILENT_EXIT_BAN", rep.reason)

    def test_cli_main_flags_and_json_output(self):
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc_green = main(
                [
                    "--billing-account",
                    "Vanquish Nutrition India",
                    "--secret-count",
                    "6",
                    "--scheduler-count",
                    "3",
                    "--artifact-registry-gb",
                    "0.5",
                    "--json",
                ]
            )
        self.assertEqual(rc_green, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "GREEN")
        self.assertEqual(payload["billing_account"], "Vanquish Nutrition India")

        with patch("sys.stdout", io.StringIO()):
            self.assertEqual(main(["--secret-count", "7"]), 1)
            self.assertEqual(main(["--scheduler-count", "4"]), 1)
            self.assertEqual(main(["--artifact-registry-gb", "0.6"]), 1)
            self.assertEqual(main(["--permission-denied"]), 1)
            self.assertEqual(main(["--unchecked-services", "cloudbuild"]), 1)

    def test_bin_piper_billing_subcommand_cli(self):
        repo_root = Path(__file__).resolve().parent.parent
        piper_bin = repo_root / "bin" / "piper"
        env = os.environ.copy()
        env["PYTHONPATH"] = str(repo_root)

        root_help = subprocess.run(
            [sys.executable, str(piper_bin), "--help"],
            capture_output=True,
            text=True,
            cwd=str(repo_root),
            env=env,
        )
        self.assertEqual(root_help.returncode, 0, root_help.stderr)
        self.assertIn("billing", root_help.stdout)

        help_res = subprocess.run(
            [sys.executable, str(piper_bin), "billing", "--help"],
            capture_output=True,
            text=True,
            cwd=str(repo_root),
            env=env,
        )
        self.assertEqual(help_res.returncode, 0, help_res.stderr)
        self.assertIn("GCP Billing & Quota Watchdog", help_res.stdout)
        self.assertIn("--secret-count", help_res.stdout)

        breach_res = subprocess.run(
            [sys.executable, str(piper_bin), "billing", "--secret-count", "7"],
            capture_output=True,
            text=True,
            cwd=str(repo_root),
            env=env,
        )
        self.assertEqual(breach_res.returncode, 1, breach_res.stderr)
        self.assertIn("CRITICAL", breach_res.stdout)

        green_res = subprocess.run(
            [sys.executable, str(piper_bin), "billing", "--secret-count", "6"],
            capture_output=True,
            text=True,
            cwd=str(repo_root),
            env=env,
        )
        self.assertEqual(green_res.returncode, 0, green_res.stderr)
        self.assertIn("GREEN", green_res.stdout)

    def _gcloud_ok(self, payload):
        return subprocess.CompletedProcess(
            args=["gcloud"],
            returncode=0,
            stdout=json.dumps(payload),
            stderr="",
        )

    def test_live_multi_project_secrets_breach_exits_1(self):
        with patch("production.gcp_billing_watchdog.subprocess.run") as mock_run:
            mock_run.side_effect = [
                self._gcloud_ok([{"projectId": "proj-alpha"}, {"projectId": "proj-beta"}]),
                self._gcloud_ok([{"name": f"s{i}"} for i in range(4)]),
                self._gcloud_ok([{"name": "j1"}]),
                self._gcloud_ok([{"name": f"s{i}"} for i in range(3)]),
                self._gcloud_ok([{"name": "j2"}]),
            ]
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = main(["--live", "--json"])
        self.assertEqual(rc, 1)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "CRITICAL")
        self.assertEqual(payload["projects"], ["proj-alpha", "proj-beta"])
        self.assertEqual(payload["secret_count"], 7)
        self.assertEqual(payload["scheduler_count"], 2)
        self.assertIn("Secret Manager", payload["reason"])
        called_cmds = [call.args[0] for call in mock_run.call_args_list]
        self.assertEqual(
            called_cmds,
            [
                ["gcloud", "projects", "list", "--format=json"],
                ["gcloud", "secrets", "list", "--project=proj-alpha", "--format=json"],
                ["gcloud", "scheduler", "jobs", "list", "--project=proj-alpha", "--format=json"],
                ["gcloud", "secrets", "list", "--project=proj-beta", "--format=json"],
                ["gcloud", "scheduler", "jobs", "list", "--project=proj-beta", "--format=json"],
            ],
        )

    def test_live_multi_project_scheduler_breach_exits_1(self):
        with patch("production.gcp_billing_watchdog.subprocess.run") as mock_run:
            mock_run.side_effect = [
                self._gcloud_ok([{"projectId": "proj-alpha"}, {"projectId": "proj-beta"}]),
                self._gcloud_ok([{"name": "s1"}, {"name": "s2"}]),
                self._gcloud_ok([{"name": "j1"}, {"name": "j2"}]),
                self._gcloud_ok([{"name": "s3"}, {"name": "s4"}]),
                self._gcloud_ok([{"name": "j3"}, {"name": "j4"}]),
            ]
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = main(["--live", "--json"])
        self.assertEqual(rc, 1)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "CRITICAL")
        self.assertEqual(payload["secret_count"], 4)
        self.assertEqual(payload["scheduler_count"], 4)
        self.assertIn("Cloud Scheduler", payload["reason"])

    def test_live_multi_project_green_within_quota_exits_0(self):
        with patch("production.gcp_billing_watchdog.subprocess.run") as mock_run:
            mock_run.side_effect = [
                self._gcloud_ok([{"projectId": "proj-alpha"}, {"projectId": "proj-beta"}]),
                self._gcloud_ok([{"name": f"s{i}"} for i in range(3)]),
                self._gcloud_ok([{"name": "j1"}]),
                self._gcloud_ok([{"name": f"s{i}"} for i in range(3)]),
                self._gcloud_ok([{"name": "j2"}, {"name": "j3"}]),
            ]
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = main(["--live", "--billing-account", "Vanquish Nutrition India", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "GREEN")
        self.assertEqual(payload["billing_account"], "Vanquish Nutrition India")
        self.assertEqual(payload["projects"], ["proj-alpha", "proj-beta"])
        self.assertEqual(payload["secret_count"], 6)
        self.assertEqual(payload["scheduler_count"], 3)

    def test_live_permission_denied_and_empty_projects_trigger_silent_exit_ban(self):
        with patch("production.gcp_billing_watchdog.subprocess.run") as mock_run:
            mock_run.side_effect = [
                self._gcloud_ok([{"projectId": "proj-alpha"}]),
                subprocess.CompletedProcess(
                    args=["gcloud"],
                    returncode=1,
                    stdout="",
                    stderr="ERROR: (gcloud.secrets.list) PERMISSION_DENIED",
                ),
                self._gcloud_ok([]),
            ]
            rep = probe_live_projects(billing_account="Vanquish Nutrition India")
        self.assertEqual(rep.status, "CRITICAL")
        self.assertEqual(rep.exit_code, 1)
        self.assertTrue(rep.permission_denied)
        self.assertIn("SILENT_EXIT_BAN", rep.reason)

        with patch("production.gcp_billing_watchdog.subprocess.run") as mock_run:
            mock_run.return_value = self._gcloud_ok([])
            rep_empty = probe_live_projects()
        self.assertEqual(rep_empty.status, "CRITICAL")
        self.assertEqual(rep_empty.exit_code, 1)
        self.assertIn("SILENT_EXIT_BAN", rep_empty.reason)


if __name__ == "__main__":
    unittest.main()
