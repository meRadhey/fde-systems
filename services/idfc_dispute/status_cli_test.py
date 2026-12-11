#!/usr/bin/env python3
"""Hermetic unit tests for services/idfc_dispute/status_cli.py."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from services.idfc_dispute.dossier_schema import DisputeState
from services.idfc_dispute.status_cli import evaluate_complaint_status, main


def _write_valid_fixture(
    root: Path,
    *,
    current_state: str = DisputeState.S5_REGULATORY_PARITY_DOCKET.value,
    rbi_parity_filed: bool = True,
    bank_latest_crm_ack_at: str = "2026-09-10T06:00:00Z",
    max_sla_hours: int = 72,
    extra_fsm: dict | None = None,
    include_lineage: bool = True,
) -> Path:
    svc_dir = root / "services" / "idfc_dispute"
    svc_dir.mkdir(parents=True, exist_ok=True)

    fsm_payload = {
        "current_state": current_state,
        "account_number": "ACC-TEST-0001",
        "customer_id": "CUST-TEST-0001",
        "disputed_amount": 52286.0,
        "rbi_complaint_ref": "RB-IOS-TEST0001",
        "rbi_cms_case_id": "0009000001",
        "rbi_secondary_complaint_ref": "N20260000000002",
        "rbi_secondary_complaint_status": "CLOSED_NON_MAINTAINABLE_CLAUSE_12_5_10_1_i",
        "bank_crm_case": "1170000001",
        "bank_latest_crm_case": "1170000002",
        "bank_executive_crm_cases": ["1170000002", "1170000001"],
        "rbi_parity_filed": rbi_parity_filed,
        "max_sla_hours": max_sla_hours,
        "bank_latest_crm_ack_at": bank_latest_crm_ack_at,
    }
    if extra_fsm:
        fsm_payload.update(extra_fsm)
    (svc_dir / "dispute_fsm_state.json").write_text(
        json.dumps(fsm_payload, indent=2), encoding="utf-8"
    )

    if include_lineage:
        lineage_payload = {
            "version": "1.0.0",
            "generated_at_utc": "2026-09-10T00:00:00+00:00",
            "lineage_root_sha256": "a" * 64,
            "upstream_hashes": {"case_facts.json": "b" * 64},
            "nodes_count": 2,
            "edges_count": 1,
            "nodes": [
                {"node_id": "REC:001", "node_type": "EMAIL_EVENT", "label": "Primary Grievance"},
                {"node_id": "DRAFT_RBI_PETITION", "node_type": "DRAFT", "label": "RBI Petition"},
            ],
            "edges": [{"source_id": "REC:001", "target_id": "DRAFT_RBI_PETITION", "relation": "CITES"}],
        }
        (svc_dir / "lineage_graph.json").write_text(
            json.dumps(lineage_payload, indent=2), encoding="utf-8"
        )

    (svc_dir / "case_facts.json").write_text(
        json.dumps({"customer_id": "CUST-TEST-0001", "net_payable_paise": 0}),
        encoding="utf-8",
    )
    (svc_dir / "fight_schedule.json").write_text(
        json.dumps({"phases": []}),
        encoding="utf-8",
    )
    return root


def test_healthy_within_sla_returns_exit_0(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _write_valid_fixture(
        tmp_path,
        current_state=DisputeState.S5_REGULATORY_PARITY_DOCKET.value,
        bank_latest_crm_ack_at="2026-09-10T06:00:00Z",
    )
    exit_code = main(["--repo-root", str(repo), "--now", "2026-09-10T12:00:00Z"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "RB-IOS-TEST0001" in captured.out
    assert "S5_REGULATORY_PARITY_DOCKET" in captured.out
    assert "HEALTHY" in captured.out


def test_resolved_s9_state_returns_exit_0_even_past_sla_dates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _write_valid_fixture(
        tmp_path,
        current_state=DisputeState.S9_ZERO_BALANCE_CLOSED_CLEAN.value,
        rbi_parity_filed=True,
        bank_latest_crm_ack_at="2026-10-01T00:00:00Z",
    )
    exit_code = main(["--repo-root", str(repo), "--now", "2026-12-11T00:00:00Z", "--json"])
    captured = capsys.readouterr()

    assert exit_code == 0
    payload = json.loads(captured.out)
    assert payload["exit_code"] == 0
    assert payload["healthy"] is True
    assert payload["status"] == "RESOLVED"
    assert payload["breach_flags"] == []
    assert payload["fsm"]["current_state"] == DisputeState.S9_ZERO_BALANCE_CLOSED_CLEAN.value


def test_critical_breach_returns_exit_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # 2026-09-16 is 16 days after genesis 2026-08-31 -> Citizen's Charter 15d breached,
    # while grievance_days from 2026-09-18 is -2 (not yet expired).
    repo = _write_valid_fixture(
        tmp_path,
        current_state=DisputeState.S4_STAGE1_BANK_DISPATCHED.value,
        rbi_parity_filed=False,
        bank_latest_crm_ack_at="2026-09-16T00:00:00Z",
    )
    exit_code = main(["--repo-root", str(repo), "--now", "2026-09-16T12:00:00Z", "--json"])
    captured = capsys.readouterr()

    assert exit_code == 1
    payload = json.loads(captured.out)
    assert payload["healthy"] is False
    assert "CRITICAL_BREACH" in payload["breach_flags"]
    assert payload["sla"]["citizen_charter_status"] == "CRITICAL_BREACH"


def test_statutory_window_expired_returns_exit_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 2026-10-20 is 32 days after statutory grievance anchor 2026-09-18.
    repo = _write_valid_fixture(
        tmp_path,
        current_state=DisputeState.S7_STAGE2_REBUTTAL_SQUEEZE.value,
        rbi_parity_filed=True,
        bank_latest_crm_ack_at="2026-10-20T00:00:00Z",
    )
    exit_code = main(["--repo-root", str(repo), "--now", "2026-10-20T12:00:00Z", "--json"])
    captured = capsys.readouterr()

    assert exit_code == 1
    payload = json.loads(captured.out)
    assert "STATUTORY_WINDOW_EXPIRED" in payload["breach_flags"]
    assert payload["sla"]["rb_ios_status"] == "STATUTORY_WINDOW_EXPIRED"


def test_bank_72h_sla_default_triggered_returns_exit_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Day 12 (within 15d charter) and before grievance expiry, but ack is >72h old.
    repo = _write_valid_fixture(
        tmp_path,
        current_state=DisputeState.S4_STAGE1_BANK_DISPATCHED.value,
        rbi_parity_filed=False,
        bank_latest_crm_ack_at="2026-09-08T00:00:00Z",
        max_sla_hours=72,
    )
    exit_code = main(["--repo-root", str(repo), "--now", "2026-09-12T12:00:00Z", "--json"])
    captured = capsys.readouterr()

    assert exit_code == 1
    payload = json.loads(captured.out)
    assert payload["sla"]["citizen_charter_status"] == "OK"
    assert payload["sla"]["rb_ios_status"] == "ACTIVE"
    assert payload["sla"]["bank_sla_status"] == "SLA_DEFAULT_TRIGGERED"
    assert "SLA_DEFAULT_TRIGGERED" in payload["breach_flags"]


def test_missing_state_files_return_exit_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Missing both state and lineage files in isolated repo root
    exit_code = main(["--repo-root", str(tmp_path), "--now", "2026-09-10T12:00:00Z", "--json"])
    captured = capsys.readouterr()

    assert exit_code == 1
    payload = json.loads(captured.out)
    assert payload["healthy"] is False
    assert payload["status"] == "ERROR"
    assert "MISSING_STATE" in payload["breach_flags"]

    # Present FSM state but missing lineage_graph.json
    repo2 = _write_valid_fixture(tmp_path / "missing_lineage", include_lineage=False)
    exit_code2 = main(["--repo-root", str(repo2), "--now", "2026-09-10T12:00:00Z", "--json"])
    captured2 = capsys.readouterr()
    assert exit_code2 == 1
    payload2 = json.loads(captured2.out)
    assert "MISSING_LINEAGE" in payload2["breach_flags"]


def test_corrupt_json_and_parity_violation_return_exit_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1. Corrupt JSON in dispute_fsm_state.json
    repo_bad_json = _write_valid_fixture(tmp_path / "bad_json")
    (repo_bad_json / "services" / "idfc_dispute" / "dispute_fsm_state.json").write_text(
        "{not valid json", encoding="utf-8"
    )
    code_json = main(["--repo-root", str(repo_bad_json), "--now", "2026-09-10T12:00:00Z", "--json"])
    out_json = json.loads(capsys.readouterr().out)
    assert code_json == 1
    assert "CORRUPT_STATE" in out_json["breach_flags"]

    # 2. Parity violation: S7 without rbi_parity_filed=True
    repo_bad_parity = _write_valid_fixture(
        tmp_path / "bad_parity",
        current_state=DisputeState.S7_STAGE2_REBUTTAL_SQUEEZE.value,
        rbi_parity_filed=False,
    )
    code_parity = main(["--repo-root", str(repo_bad_parity), "--now", "2026-09-10T12:00:00Z", "--json"])
    out_parity = json.loads(capsys.readouterr().out)
    assert code_parity == 1
    assert "CORRUPT_STATE" in out_parity["breach_flags"]

    # 3. Corrupt lineage_graph.json (missing lineage_root_sha256)
    repo_bad_lineage = _write_valid_fixture(tmp_path / "bad_lineage")
    (repo_bad_lineage / "services" / "idfc_dispute" / "lineage_graph.json").write_text(
        json.dumps({"nodes": []}), encoding="utf-8"
    )
    code_lineage = main(["--repo-root", str(repo_bad_lineage), "--now", "2026-09-10T12:00:00Z", "--json"])
    out_lineage = json.loads(capsys.readouterr().out)
    assert code_lineage == 1
    assert "CORRUPT_LINEAGE" in out_lineage["breach_flags"]


def test_json_output_format_structure(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _write_valid_fixture(tmp_path)
    exit_code, report = evaluate_complaint_status(
        repo_root=repo,
        now_utc="2026-09-10T12:00:00Z",
    )
    assert exit_code == 0
    assert report["lineage"]["root_sha256"] == "a" * 64
    assert report["lineage"]["nodes_count"] == 2

    cli_code = main(["--repo-root", str(repo), "--now", "2026-09-10T12:00:00Z", "--json"])
    assert cli_code == 0
    parsed = json.loads(capsys.readouterr().out)
    for required_key in (
        "status",
        "healthy",
        "exit_code",
        "evaluation_time_utc",
        "fsm",
        "complaints",
        "sla",
        "breach_flags",
        "lineage",
    ):
        assert required_key in parsed
    complaint_ids = {c["complaint_id"] for c in parsed["complaints"]}
    assert "RB-IOS-TEST0001" in complaint_ids
    assert "1170000002" in complaint_ids


def test_subprocess_cli_entrypoint_hermetic(tmp_path: Path) -> None:
    repo = _write_valid_fixture(
        tmp_path,
        current_state=DisputeState.S5_REGULATORY_PARITY_DOCKET.value,
        bank_latest_crm_ack_at="2026-09-10T06:00:00Z",
    )
    proc_ok = subprocess.run(
        [
            sys.executable,
            "-m",
            "services.idfc_dispute.status_cli",
            "--repo-root",
            str(repo),
            "--now",
            "2026-09-10T12:00:00Z",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ok.returncode == 0
    ok_payload = json.loads(proc_ok.stdout)
    assert ok_payload["status"] == "HEALTHY"

    proc_breach = subprocess.run(
        [
            sys.executable,
            "-m",
            "services.idfc_dispute.status_cli",
            "--repo-root",
            str(repo),
            "--now",
            "2026-12-11T00:00:00Z",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_breach.returncode == 1
    breach_payload = json.loads(proc_breach.stdout)
    assert "CRITICAL_BREACH" in breach_payload["breach_flags"]
    assert "STATUTORY_WINDOW_EXPIRED" in breach_payload["breach_flags"]
    assert "SLA_DEFAULT_TRIGGERED" in breach_payload["breach_flags"]
