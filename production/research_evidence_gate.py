"""3-Gate Evidence & Math Protocol for Business/Market Research."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import List


@dataclass(frozen=True)
class ResearchReport:
    """Structured research deliverable subject to 0/1 verification."""

    claims_with_urls: List[tuple[str, str]]
    revenue: Decimal
    cost: Decimal
    ad_spend: Decimal
    reported_margin_pct: Decimal
    reported_roas: Decimal
    has_geo_age_breakdown: bool


def compute_margin_pct(revenue: Decimal, cost: Decimal) -> Decimal:
    """Computes exact gross margin percentage using Decimal."""
    if revenue <= Decimal("0"):
        return Decimal("0")
    return ((revenue - cost) / revenue) * Decimal("100")


def compute_roas(revenue: Decimal, ad_spend: Decimal) -> Decimal:
    """Computes exact Return on Ad Spend using Decimal."""
    if ad_spend <= Decimal("0"):
        return Decimal("0")
    return revenue / ad_spend


def verify_research_report(report: ResearchReport) -> tuple[int, List[str]]:
    """Enforces 3-Gate Evidence & Math Protocol. Returns (0|1, reasons)."""
    reasons: List[str] = []

    # Gate 1: Ground-Truth Source Gate
    if not report.claims_with_urls:
        reasons.append("GATE_1_FAIL: No claims with source URLs.")
    for claim, url in report.claims_with_urls:
        if not url.startswith("https://"):
            reasons.append(f"GATE_1_FAIL: Invalid source URL for '{claim}'.")

    # Gate 2: Python Decimal Math Gate
    expected_margin = compute_margin_pct(report.revenue, report.cost)
    if abs(expected_margin - report.reported_margin_pct) > Decimal("0.01"):
        reasons.append("GATE_2_FAIL: Margin mismatch against Decimal math.")

    expected_roas = compute_roas(report.revenue, report.ad_spend)
    if abs(expected_roas - report.reported_roas) > Decimal("0.01"):
        reasons.append("GATE_2_FAIL: ROAS mismatch against Decimal math.")

    # Gate 3: Adversarial Verifier Completeness Gate
    if not report.has_geo_age_breakdown:
        reasons.append("GATE_3_FAIL: Missing geo/age-wise breakdown.")

    return (0 if not reasons else 1), reasons
