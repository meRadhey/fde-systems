"""Hermetic Golden Eval test suite for vqlake (60 historical-style invoices, 100% exact-match JSON/ledger)."""

import json
import unittest
from decimal import Decimal
from pathlib import Path

from services.vqlake.zoho_reconciler import ZohoReconciler


class GoldenEvalTest(unittest.TestCase):
    """Validates 50-100 invoice Golden Eval fixture for 100% exact-match JSON/ledger invariants."""

    def test_golden_eval_exact_match_ledger(self):
        """Proves 60-invoice Golden Eval fixture passes all forensic, GST, and paisa invariants."""
        fixture_path = Path(__file__).resolve().parent / "fixtures" / "golden_eval_invoices.json"
        data = json.loads(fixture_path.read_text(encoding="utf-8"))
        invoices = data["invoices"]
        expected = data["forensic_assertions"]

        self.assertGreaterEqual(len(invoices), 50)
        self.assertLessEqual(len(invoices), 100)
        self.assertEqual(len(invoices), expected["invoice_count"])

        reconciler = ZohoReconciler(fixture_path)
        forensic = reconciler.verify_forensic_invariants()
        self.assertTrue(forensic["passed"], f"Forensic discrepancies: {forensic['discrepancies']}")
        self.assertEqual(forensic["invoice_count"], expected["invoice_count"])
        self.assertEqual(forensic["total_invoiced_paisa"], expected["total_invoiced_paisa"])
        self.assertEqual(forensic["total_balance_paisa"], expected["total_balance_paisa"])
        self.assertEqual(forensic["fully_paid_count"], expected["fully_paid_count"])

        for inv in invoices:
            line_sum = sum(Decimal(str(item["amount"])) for item in inv["line_items"])
            self.assertEqual(line_sum, Decimal(str(inv["total"])))
            tax_sum = Decimal(str(inv["cgst_amount"])) + Decimal(str(inv["sgst_amount"])) + Decimal(str(inv["igst_amount"]))
            self.assertEqual(tax_sum, Decimal(str(inv["line_items"][1]["amount"])))


if __name__ == "__main__":
    unittest.main()
