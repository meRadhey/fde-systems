"""
Ledger Reconciliation Module for IDFC Dispute & Financial Reconciliation Engine.
Uses decimal and exact integer paisa arithmetic, verifying ₹52,286.00 disputed sum
across 5 heads and ₹0.00 principal.
"""

from typing import List
from decimal import Decimal


def rupees_to_paise(rupees: float) -> int:
    return int(Decimal(str(rupees)) * Decimal("100"))


def paise_to_rupees(paise: int) -> Decimal:
    return Decimal(str(paise)) / Decimal("100")


class LedgerReconciliation:
    # Expected target totals
    EXPECTED_DISPUTED_SUM_PAISE = rupees_to_paise(52286.00)
    EXPECTED_PRINCIPAL_PAISE = rupees_to_paise(0.00)

    def __init__(self, dispute_heads_paise: List[int], principal_paise: int):
        self.dispute_heads_paise = dispute_heads_paise
        self.principal_paise = principal_paise

    def compute_total_disputed(self) -> int:
        """Computes exact sum in paise using integer arithmetic."""
        return sum(self.dispute_heads_paise)

    def verify_reconciliation(self) -> bool:
        """
        Verifies that total disputed sum equals exactly ₹52,286.00 (5,228,600 paise)
        across 5 heads and principal is exactly ₹0.00 (0 paise).
        """
        total_disputed = self.compute_total_disputed()
        if len(self.dispute_heads_paise) != 5:
            raise ValueError(f"Expected exactly 5 dispute heads, got {len(self.dispute_heads_paise)}")
        
        if total_disputed != self.EXPECTED_DISPUTED_SUM_PAISE:
            raise AssertionError(
                f"Disputed sum mismatch: expected {self.EXPECTED_DISPUTED_SUM_PAISE} paise "
                f"(₹{paise_to_rupees(self.EXPECTED_DISPUTED_SUM_PAISE)}), got {total_disputed} paise "
                f"(₹{paise_to_rupees(total_disputed)})"
            )

        if self.principal_paise != self.EXPECTED_PRINCIPAL_PAISE:
            raise AssertionError(
                f"Principal outstanding mismatch: expected {self.EXPECTED_PRINCIPAL_PAISE} paise, "
                f"got {self.principal_paise} paise"
            )

        return True
