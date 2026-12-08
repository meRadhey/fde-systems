#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit tests for production.gcp_billing_watchdog."""

from decimal import Decimal
import unittest

from production.gcp_billing_watchdog import evaluate_billing, format_slack_alert


class GcpBillingWatchdogTest(unittest.TestCase):
    """Verify ₹500 Warn / ₹1,500 Hard Cap and infra leak detection."""

    def test_green_within_free_tier(self):
        rep = evaluate_billing("gen-lang-client-0538492463", Decimal("120"))
        self.assertEqual(rep.status, "GREEN")
        self.assertEqual(rep.exit_code, 0)
        self.assertEqual(rep.yearly_projection_inr, "1440")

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


if __name__ == "__main__":
    unittest.main()
