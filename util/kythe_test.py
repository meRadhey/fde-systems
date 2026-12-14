#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit tests for Kythe AST Semantic Code Graph."""

from pathlib import Path
import tempfile
import pytest

from util.kythe import (
    audit_graph_connectivity,
    blast_radius,
    build_code_graph,
    transitive_blast_radius,
    who_calls,
)


@pytest.fixture
def sample_repo():
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)

        # File A: defines a function and a class
        file_a = root / "base" / "math_lib.py"
        file_a.parent.mkdir(parents=True, exist_ok=True)
        file_a.write_text("""
def calculate_tax(amount: float, rate: float) -> float:
    \"\"\"Calculates GST tax accurately.\"\"\"
    return amount * rate

class TaxCalculator:
    def process(self, val: float) -> float:
        return calculate_tax(val, 0.18)
""")

        # File B: calls calculate_tax
        file_b = root / "services" / "vqlake" / "invoice.py"
        file_b.parent.mkdir(parents=True, exist_ok=True)
        file_b.write_text("""
from base.math_lib import calculate_tax

def generate_invoice(item_val: float):
    tax = calculate_tax(item_val, 0.18)
    return item_val + tax
""")

        # File C: unit test calling generate_invoice
        file_c = root / "services" / "vqlake" / "invoice_test.py"
        file_c.write_text("""
from services.vqlake.invoice import generate_invoice

def test_invoice():
    res = generate_invoice(100.0)
    assert res == 118.0
""")

        yield root


def test_build_code_graph(sample_repo):
    cg = build_code_graph(sample_repo)
    assert "calculate_tax" in cg.symbols
    assert "TaxCalculator" in cg.symbols
    assert "generate_invoice" in cg.symbols

    sym = cg.symbols["calculate_tax"][0]
    assert sym.kind == "function"
    assert "GST tax" in (sym.docstring or "")


def test_who_calls(sample_repo):
    cg = build_code_graph(sample_repo)
    calls = who_calls("calculate_tax", cg)
    assert len(calls) >= 2  # TaxCalculator.process and generate_invoice
    callers = [c["caller"] for c in calls]
    assert "generate_invoice" in callers
    assert "process" in callers


def test_blast_radius(sample_repo):
    cg = build_code_graph(sample_repo)
    radius = blast_radius("base/math_lib.py", cg, sample_repo)
    assert radius["defined_symbols_count"] == 3  # calculate_tax, TaxCalculator, process
    assert "vqlake" in radius["impacted_services"]
    assert "services/vqlake/invoice.py" in radius["impacted_files"]
    assert len(radius["impacted_tests"]) == 0  # math_lib is directly called by invoice.py


def test_transitive_blast_radius_and_audit(sample_repo):
    cg = build_code_graph(sample_repo)
    tr = transitive_blast_radius("services/vqlake/invoice.py", cg, sample_repo)
    assert "services/vqlake/invoice_test.py" in tr["impacted_tests"]

    # Introduce broken internal import and verify audit_graph_connectivity fails
    (sample_repo / "services" / "vqlake" / "bad.py").write_text(
        "from services.vqlake.nonexistent_mod import foo\n", encoding="utf-8"
    )
    audit = audit_graph_connectivity(sample_repo)
    assert audit["passed"] is False
    assert audit["exit_code"] == 1


def test_select_incremental_targets_and_owners_routing(sample_repo):
    from util.kythe import select_incremental_targets

    (sample_repo / "services" / "vqlake" / "OWNERS").write_text("vqlake-owner@google.com\n", encoding="utf-8")
    res = select_incremental_targets(["base/math_lib.py"], repo_root=sample_repo)
    assert res["exit_code"] == 0
    assert "services/vqlake/invoice_test.py" in res["test_targets"]
    assert "vqlake-owner@google.com" in res["owners"]

    # Negative test: empty changed_files fails closed with exit_code=1
    neg = select_incremental_targets([], repo_root=sample_repo)
    assert neg["exit_code"] == 1


def test_audit_graph_connectivity_includes_deterministic_sha256(sample_repo):
    import re
    from util.kythe import validate_kythe_report_hash

    audit1 = audit_graph_connectivity(sample_repo)
    audit2 = audit_graph_connectivity(sample_repo)
    assert "total_imports" in audit1 and "total_symbols" in audit1
    assert "sha256" in audit1
    assert re.fullmatch(r"[0-9a-f]{64}", audit1["sha256"])
    assert audit1["sha256"] == audit2["sha256"]
    assert validate_kythe_report_hash(audit1) == []

    # Mutating code changes the sha256 hash
    (sample_repo / "base" / "math_lib.py").write_text(
        "def calculate_tax(amount: float, rate: float) -> float:\n    return amount * rate * 1.0\n",
        encoding="utf-8",
    )
    audit3 = audit_graph_connectivity(sample_repo)
    assert audit3["sha256"] != audit1["sha256"]

    # Negative: missing/invalid sha256 on total_imports/total_symbols report fails closed
    errs_missing = validate_kythe_report_hash({"total_imports": 3, "total_symbols": 5})
    assert len(errs_missing) == 1
    assert "KYTHE_HASH_MISSING" in errs_missing[0]

    errs_bad = validate_kythe_report_hash({"total_imports": 3, "total_symbols": 5, "sha256": "not-a-hash"})
    assert len(errs_bad) == 1
    assert "KYTHE_HASH_MISSING" in errs_bad[0]
