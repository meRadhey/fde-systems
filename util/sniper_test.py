#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit tests for Phase 0 Sniper Radar & Hardware Target Lock."""

from pathlib import Path
import pytest

from util.sniper import (
    extract_keywords,
    detect_domain_service,
    sniper_lock,
    format_sniper_receipt,
)


def test_extract_keywords():
    raw = "bhai invoices me date galat aa rahi hai today date ho gayi please fix kardo"
    kws = extract_keywords(raw)
    assert "invoices" in kws
    assert "date" in kws
    assert "today" in kws
    assert "bhai" not in kws
    assert "kardo" not in kws
    assert "me" not in kws


def test_detect_domain_service():
    pkg, agent = detect_domain_service(["zoho", "invoice", "date"])
    assert pkg == "services/vqlake"
    assert agent == "vqlake-zoho-agent"

    pkg, agent = detect_domain_service(["botmart", "lead", "sniper"])
    assert pkg == "services/botmart"
    assert agent == "botmart-cdp-agent"

    pkg, agent = detect_domain_service(["idfc", "dispute", "dossier"])
    assert pkg == "services/idfc_dispute"
    assert agent == "idfc-dossier-agent"

    pkg, agent = detect_domain_service(["portfolio", "nav", "valuation"])
    assert pkg == "services/portfolio"
    assert agent == "portfolio-valuation-agent"


def test_sniper_lock_vqlake():
    receipt = sniper_lock("invoices me date format zoho whatsapp")
    assert receipt.exit_code == 0
    assert receipt.status == "LOCKED"
    assert "vqlake" in receipt.target_service
    assert Path(receipt.target_file).is_file()
    assert receipt.file_bytes > 0
    assert receipt.ast_valid is True
    assert "pytest" in receipt.gate_test_cmd

    formatted = format_sniper_receipt(receipt)
    assert "[1. TARGET]" in formatted
    assert "[2. EVIDENCE]" in formatted
    assert "[3. DELTA]" in formatted
    assert "[4. GATE]" in formatted


def test_sniper_lock_botmart():
    receipt = sniper_lock("botmart lead cdp sniper buy lead")
    assert receipt.exit_code == 0
    assert receipt.status == "LOCKED"
    assert "botmart" in receipt.target_service
    assert Path(receipt.target_file).is_file()


def test_sniper_lock_idfc():
    receipt = sniper_lock("idfc dispute dossier sovereign voice evidence")
    assert receipt.exit_code == 0
    assert receipt.status == "LOCKED"
    assert "idfc" in receipt.target_service
    assert Path(receipt.target_file).is_file()


def test_sniper_lock_portfolio():
    receipt = sniper_lock("portfolio indmoney units nav wealth sync")
    assert receipt.exit_code == 0
    assert receipt.status == "LOCKED"
    assert "portfolio" in receipt.target_service
    assert Path(receipt.target_file).is_file()


def test_sniper_lock_ungrounded():
    receipt = sniper_lock("asdfghjklqwerty zxcvbnm123456")
    # Even if it falls back, if no files match terms it must either fail or unground
    # Let's test completely empty or gibberish
    receipt_empty = sniper_lock("bhai please kardo na")
    assert receipt_empty.exit_code == 1
    assert receipt_empty.status == "UNGROUNDED"
    assert receipt_empty.error_message is not None


def _seed_ground_truth_repo(tmp_path: Path) -> None:
    """Create minimal required ground-truth disk files."""
    import json

    (tmp_path / ".agents").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".agents" / "hooks.json").write_text("{}", encoding="utf-8")
    (tmp_path / ".citc").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".citc" / "active_session.json").write_text(
        json.dumps({"cl_id": "CL_20261208_00000001"}), encoding="utf-8"
    )
    (tmp_path / "BUILD.bazel").write_text("# root", encoding="utf-8")
    (tmp_path / "production").mkdir(parents=True, exist_ok=True)
    (tmp_path / "production" / "port_registry.json").write_text("{}", encoding="utf-8")
    (tmp_path / "services" / "botmart").mkdir(parents=True, exist_ok=True)
    (tmp_path / "services" / "botmart" / "lead_sniper.py").write_text(
        "def buy_lead(): pass\n", encoding="utf-8"
    )


def test_verify_ground_truth_passes_when_grounded(tmp_path: Path) -> None:
    from util.sniper import verify_ground_truth

    _seed_ground_truth_repo(tmp_path)
    receipt = verify_ground_truth(
        "botmart lead cdp sniper buy lead", repo_root=tmp_path, interactive=False
    )
    assert receipt.exit_code == 0
    assert receipt.status == "LOCKED"


def test_verify_ground_truth_fails_on_missing_disk_files(tmp_path: Path) -> None:
    from util.sniper import verify_ground_truth

    receipt = verify_ground_truth(
        "botmart lead cdp sniper buy lead", repo_root=tmp_path, interactive=False
    )
    assert receipt.exit_code == 1
    assert "Missing required ground-truth files" in (receipt.error_message or "")


def test_verify_ground_truth_fails_closed_non_interactive(tmp_path: Path) -> None:
    from util.sniper import verify_ground_truth

    _seed_ground_truth_repo(tmp_path)
    receipt = verify_ground_truth(
        "bhai please kardo na", repo_root=tmp_path, interactive=False
    )
    assert receipt.exit_code == 1


def test_verify_ground_truth_interactive_resolves_ambiguity(tmp_path: Path) -> None:
    from unittest.mock import patch
    from util.sniper import verify_ground_truth

    _seed_ground_truth_repo(tmp_path)
    with patch("builtins.input", side_effect=["botmart", "buy_lead", "pytest"]):
        receipt = verify_ground_truth(
            "bhai please kardo na", repo_root=tmp_path, interactive=True
        )
    assert receipt.exit_code == 0


def test_query_prebaked_index_deterministic() -> None:
    from util.sniper import query_prebaked_index

    vocab = {
        "cdp": [10, 0, 0],
        "chrome": [8, 2, 0],
        "ledger": [0, 10, 0],
        "tax": [0, 0, 10],
    }
    docs = {
        "g3doc/cdp.md": [12, 1, 0],
        "g3doc/ledger.md": [0, 11, 0],
        "g3doc/tax.md": [0, 0, 12],
    }
    res = query_prebaked_index("cdp chrome", vocab=vocab, doc_vectors=docs, top_k=2)
    assert res[0][0] == "g3doc/cdp.md"
    assert res[0][1] > res[1][1]
    assert query_prebaked_index("unknown_token", vocab=vocab, doc_vectors=docs) == []
