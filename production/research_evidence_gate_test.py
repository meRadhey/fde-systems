"""Hermetic unit tests for production.research_evidence_gate."""

from decimal import Decimal

from production.research_evidence_gate import (
    ResearchReport,
    verify_research_report,
)


def test_valid_research_report_passes_exit_0() -> None:
    report = ResearchReport(
        claims_with_urls=[("Supplement demand up 22%", "https://example.com/report")],
        revenue=Decimal("1000"),
        cost=Decimal("400"),
        ad_spend=Decimal("200"),
        reported_margin_pct=Decimal("60"),
        reported_roas=Decimal("5"),
        has_geo_age_breakdown=True,
    )
    rc, reasons = verify_research_report(report)
    assert rc == 0
    assert reasons == []


def test_missing_url_or_bad_math_fails_exit_1() -> None:
    report = ResearchReport(
        claims_with_urls=[("Unverified stat", "http://bad.example.com")],
        revenue=Decimal("1000"),
        cost=Decimal("400"),
        ad_spend=Decimal("200"),
        reported_margin_pct=Decimal("99"),
        reported_roas=Decimal("5"),
        has_geo_age_breakdown=False,
    )
    rc, reasons = verify_research_report(report)
    assert rc == 1
    assert len(reasons) == 3
