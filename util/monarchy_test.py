#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit and negative tests for util.monarchy (King/Scout/Surgeon/Guard)."""

import subprocess
from pathlib import Path
from unittest.mock import patch

from util.dapper import SpanRecorder, TraceContext
from util.monarchy import (
    CLScout,
    ConfigScout,
    ForensicScout,
    GuardAgent,
    GuardReport,
    KingOrchestrator,
    ScoutAgent,
    ScoutReport,
    SurgeonAgent,
    SurgeonReport,
    decode_protobuf_wire_hex,
    main,
    run_monarchy,
)


def _setup_mini_repo(tmp_path: Path) -> Path:
    (tmp_path / "OWNERS").write_text("sre@google.com\n", encoding="utf-8")
    (tmp_path / "BUILD.bazel").write_text("# root\n", encoding="utf-8")
    (tmp_path / "PRESUBMIT.py").write_text("# presubmit\n", encoding="utf-8")
    harness_dir = tmp_path / ".agents" / "scripts"
    harness_dir.mkdir(parents=True, exist_ok=True)
    (harness_dir / "session_close_harness.py").write_text("# harness\n", encoding="utf-8")

    for pkg in ("base", "net", "util", "production", "scripts", "tools", "bin", "g3doc", ".agents"):
        d = tmp_path / pkg
        d.mkdir(parents=True, exist_ok=True)
        (d / "OWNERS").write_text("sre@google.com\n", encoding="utf-8")
        (d / "BUILD.bazel").write_text("# pkg\n", encoding="utf-8")

    svc = tmp_path / "services" / "vqlake"
    svc.mkdir(parents=True, exist_ok=True)
    (svc / "OWNERS").write_text("sre@google.com\n", encoding="utf-8")
    (svc / "BUILD.bazel").write_text(
        'package(default_visibility = ["//visibility:private"])\n'
        '# ledger.py ledger_test.py\n',
        encoding="utf-8",
    )
    (svc / "ledger.py").write_text(
        "def compute_invoice_total(qty: int, rate: int) -> int:\n"
        "    return qty * rate\n",
        encoding="utf-8",
    )
    (svc / "ledger_test.py").write_text(
        "from services.vqlake.ledger import compute_invoice_total\n"
        "def test_total():\n"
        "    assert compute_invoice_total(2, 50) == 100\n",
        encoding="utf-8",
    )
    return tmp_path


def test_king_orchestrator_never_reads_raw_files(tmp_path: Path):
    repo = _setup_mini_repo(tmp_path)
    scout = ScoutAgent()
    surgeon = SurgeonAgent()
    guard = GuardAgent()

    king = KingOrchestrator(scout=scout, surgeon=surgeon, guard=guard)
    with patch("util.monarchy.run_cold_verify", return_value=0), patch(
        "util.monarchy.run_autopsy", return_value=0
    ):
        receipt = king.execute(
            intent="vqlake invoice ledger compute_invoice_total",
            repo_root=repo,
            dry_run=True,
        )

    assert receipt.exit_code == 0
    assert receipt.passed is True
    assert receipt.scout.target_file == "services/vqlake/ledger.py"
    assert "compute_invoice_total" in receipt.scout.defined_symbols
    assert len(receipt.plan_steps) == 3
    assert receipt.surgeon is not None and receipt.surgeon.status == "DRY_RUN_READY"
    assert receipt.guard is not None and receipt.guard.passed is True


def test_scout_maps_kythe_callers_and_blast_radius(tmp_path: Path):
    repo = _setup_mini_repo(tmp_path)
    rep = ScoutAgent().recon("vqlake invoice ledger", repo_root=repo)
    assert rep.exit_code == 0
    assert rep.target_service == "services/vqlake"
    assert "services/vqlake/ledger_test.py" in rep.impacted_tests
    assert any(c["callee"] == "compute_invoice_total" for c in rep.callers)


def test_surgeon_rejects_out_of_scope_and_syntax_error(tmp_path: Path):
    repo = _setup_mini_repo(tmp_path)
    scout_rep = ScoutAgent().recon("vqlake invoice ledger", repo_root=repo)

    bad_scope = SurgeonAgent().operate(
        intent="edit unrelated",
        scout_report=scout_rep,
        repo_root=repo,
        proposed_edits={"services/botmart/rogue.py": "x = 1\n"},
        dry_run=True,
    )
    assert bad_scope.exit_code == 1
    assert bad_scope.status == "SCOPE_VIOLATION"

    bad_ast = SurgeonAgent().operate(
        intent="broken python",
        scout_report=scout_rep,
        repo_root=repo,
        proposed_edits={"services/vqlake/ledger.py": "def broken(:\n"},
        dry_run=True,
    )
    assert bad_ast.exit_code == 1
    assert bad_ast.status == "AST_SYNTAX_ERROR"


def test_guard_blocks_missing_owners_and_failed_cold_verify(tmp_path: Path):
    repo = _setup_mini_repo(tmp_path)
    (repo / "services" / "vqlake" / "OWNERS").unlink()
    (repo / "OWNERS").write_text("set noparent\nother@google.com\n", encoding="utf-8")

    scout_rep = ScoutReport(
        intent="test",
        target_service="services/vqlake",
        target_agent="vqlake-ledger-agent",
        target_file="services/vqlake/ledger.py",
        impacted_files=[],
        impacted_services=["vqlake"],
        impacted_tests=["services/vqlake/ledger_test.py"],
        defined_symbols=["compute_invoice_total"],
        callers=[],
        gate_test_cmd="pytest -q services/vqlake/ledger_test.py",
        exit_code=0,
    )
    surgeon_rep = SurgeonReport(
        packages=["services/vqlake"],
        modified_files=["services/vqlake/ledger.py"],
        diff_lines=2,
        ast_valid=True,
        lsc_receipt=None,
        status="APPLIED",
        exit_code=0,
    )

    with patch("util.monarchy.run_cold_verify", return_value=1), patch(
        "util.monarchy.run_autopsy", return_value=0
    ):
        guard_rep: GuardReport = GuardAgent().verify(
            scout_report=scout_rep,
            surgeon_report=surgeon_rep,
            repo_root=repo,
            author="unauthorized@google.com",
        )
    assert guard_rep.exit_code == 1
    assert guard_rep.passed is False
    assert guard_rep.critique_exit_code == 1
    assert guard_rep.sre_gates_exit_code == 1
    assert guard_rep.presubmit_checks_exit_code == 1


def test_monarchy_cli_dry_run_and_ungrounded(tmp_path: Path):
    repo = _setup_mini_repo(tmp_path)
    with patch("util.monarchy.run_cold_verify", return_value=0), patch(
        "util.monarchy.run_autopsy", return_value=0
    ):
        code_ok = main(["vqlake invoice ledger", "--repo-root", str(repo), "--dry-run", "--json"])
        assert code_ok == 0

    code_fail = run_monarchy("bhai please kardo", repo_root=repo, dry_run=True).exit_code
    assert code_fail == 1


def test_forensic_scouts_cl_wire_config_and_dapper(tmp_path: Path):
    repo = _setup_mini_repo(tmp_path)
    subprocess.run(["git", "init", "-b", "master"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "sre@google.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "SRE"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=repo, check=True, capture_output=True)

    # Second commit touching ledger.py + retry config
    (repo / "services" / "vqlake" / "ledger.py").write_text(
        "def compute_invoice_total(qty: int, rate: int) -> int:\n"
        "    return qty * rate  # culprit change\n",
        encoding="utf-8",
    )
    (repo / "services" / "vqlake" / "retry_config.json").write_text(
        '{"max_retries": 8, "backoff_ms": 0, "jitter": false, "timeout_ms": 5000, "upstream_timeout_ms": 10000, "feature_flags": {"disable_circuit_breaker": true}}',
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "culprit: crank retries and break wire"], cwd=repo, check=True, capture_output=True)

    # Protobuf wire bytes: field 1 varint (08 96 01 -> 150), field 2 varint (10 2a -> 42) when schema expects string!
    decoded = decode_protobuf_wire_hex("089601102a")
    assert decoded[0]["field_number"] == 1 and decoded[0]["value"] == 150
    assert decoded[1]["field_number"] == 2 and decoded[1]["wire_type_name"] == "varint"

    rec = SpanRecorder()
    root = TraceContext.root(service="vqlake", operation="invoice", trace_id="tr-scout-1")
    rec.record_span(
        root,
        latency_ms=820.0,
        status="ERROR",
        error="WireTypeMismatch",
        wire_payload_hex="089601102a",
        tags={
            "expected_schema": {"1": "int64", "2": "string"},
            "json_payload": '{"amount": "not_an_int"}',
            "expected_json_schema": {"amount": "int", "currency": "str"},
        },
    )

    report = ScoutAgent().recon(
        "vqlake invoice ledger",
        repo_root=repo,
        trace_recorder=rec,
        trace_id="tr-scout-1",
    )
    assert report.exit_code == 0
    assert report.dapper_trace is not None
    assert report.dapper_trace["trace_id"] == "tr-scout-1"
    assert report.cl_findings[0]["touches_target"] is True
    assert "culprit" in report.cl_findings[0]["subject"]

    kinds = {f["kind"] for f in report.forensic_findings}
    assert "WIRE_TYPE_MISMATCH" in kinds
    assert "JSON_TYPE_MISMATCH" in kinds
    assert "JSON_MISSING_FIELD" in kinds

    cfg_kinds = {f["kind"] for f in report.config_findings}
    assert "RETRY_STORM_RISK" in cfg_kinds
    assert "CASCADING_TIMEOUT_RISK" in cfg_kinds
    assert "RISKY_FEATURE_FLAG" in cfg_kinds

    # Negative check on truncated wire bytes
    corrupt = ForensicScout().inspect([{"source": "bad_hex", "wire_payload_hex": "0a05dead"}])
    assert corrupt[0]["kind"] == "WIRE_CORRUPTION"
    assert CLScout().scan(tmp_path / "nonexistent") == []
    assert ConfigScout().scan(repo, config_snapshots=[{"max_retries": 2, "backoff_ms": 100, "jitter": True}]) == []


def test_pillar_20_worktree_env_retry_quarantine_and_locks(tmp_path: Path):
    from util.monarchy import (
        MAX_RETRIES,
        WorktreeLifecycleManager,
        build_hermetic_worker_env,
        safe_trunk_unseal_guard,
    )

    assert MAX_RETRIES == 2
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _setup_mini_repo(repo_root)
    # Add idfc_dispute locked files + runbook
    idfc = repo_root / "services" / "idfc_dispute"
    idfc.mkdir(parents=True, exist_ok=True)
    (idfc / "OWNERS").write_text("sre@google.com\n", encoding="utf-8")
    (idfc / "BUILD.bazel").write_text('package(default_visibility = ["//visibility:private"])\n', encoding="utf-8")
    (idfc / "case_facts.json").write_text("{}\n", encoding="utf-8")
    (idfc / "forensic_gate.py").write_text("def gate(): return 0\n", encoding="utf-8")
    (idfc / "dispute_fsm.py").write_text("def step(): return 0\n", encoding="utf-8")
    (repo_root / "g3doc" / "idfc_dispute_master_runbook_sre_architecture.md").write_text(
        "# IDFC\n> **Package:** `//services/idfc_dispute`\n"
        "# AI Agent Mutation Boundaries:\n"
        "#   - case_facts.json (facts)\n"
        "#   - gotchas.json (traps)\n"
        "#   - research_dossier.json (registry)\n"
        "#   - *_gate.py (gates)\n",
        encoding="utf-8",
    )

    subprocess.run(["git", "init", "-b", "master"], cwd=repo_root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "sre@google.com"], cwd=repo_root, check=True)
    subprocess.run(["git", "config", "user.name", "SRE"], cwd=repo_root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo_root, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_root, check=True, capture_output=True)

    # (a) WorktreeLifecycleManager prepare + cleanup in finally
    mgr = WorktreeLifecycleManager(repo_root=repo_root)
    with mgr.managed_worktrees(["vqlake", "botmart"], delete_branches=True) as wt_map:
        assert (tmp_path / "fde_wt" / "vqlake").is_dir()
        assert (tmp_path / "fde_wt" / "botmart").is_dir()
        # (b) Hermetic worker env isolation
        env_vq = build_hermetic_worker_env("vqlake", wt_map["vqlake"])
        env_bm = build_hermetic_worker_env("botmart", wt_map["botmart"])
        assert env_vq["PYTHONPATH"] == str(wt_map["vqlake"].resolve())
        assert env_vq["TMPDIR"] == "/tmp/fde_wt_vqlake"
        assert env_bm["TMPDIR"] == "/tmp/fde_wt_botmart"
        assert Path(env_vq["TMPDIR"]).is_dir()
    assert not (tmp_path / "fde_wt" / "vqlake").exists()
    assert not (tmp_path / "fde_wt" / "botmart").exists()

    # (d) GuardAgent & SurgeonAgent hard-block Human-Owner Mutation Boundaries
    scout_rep = ScoutReport(
        intent="idfc",
        target_service="services/idfc_dispute",
        target_agent="idfc-fsm-agent",
        target_file="services/idfc_dispute/case_facts.json",
        impacted_files=[],
        impacted_services=["idfc_dispute"],
        impacted_tests=[],
        defined_symbols=[],
        callers=[],
        gate_test_cmd="",
        exit_code=0,
    )
    bad_surgeon = SurgeonAgent().operate(
        intent="mutate locked file",
        scout_report=scout_rep,
        repo_root=repo_root,
        proposed_edits={"services/idfc_dispute/case_facts.json": '{"hacked": true}\n'},
        dry_run=True,
    )
    assert bad_surgeon.exit_code == 1
    assert bad_surgeon.status == "HUMAN_OWNER_LOCK_VIOLATION"

    synth_surgeon = SurgeonReport(
        packages=["services/idfc_dispute"],
        modified_files=["services/idfc_dispute/forensic_gate.py"],
        diff_lines=1,
        ast_valid=True,
        lsc_receipt=None,
        status="APPLIED",
        exit_code=0,
    )
    with patch("util.monarchy.run_cold_verify", return_value=0), patch(
        "util.monarchy.run_autopsy", return_value=0
    ):
        guard_rep = GuardAgent().verify(
            scout_report=scout_rep,
            surgeon_report=synth_surgeon,
            repo_root=repo_root,
            author="sre@google.com",
        )
    assert guard_rep.exit_code == 1
    assert guard_rep.passed is False
    assert any("HUMAN_OWNER_LOCK_VIOLATION" in v for v in guard_rep.violations)

    # (c) Retry cap (MAX_RETRIES=2) -> Quarantine + rollback on 3rd failure while healthy pillar passes
    king = KingOrchestrator()
    calls = {"vqlake": 0, "botmart": 0}

    def _run_pillar(svc: str, wt_path: Path, worker_env: dict[str, str], attempt: int) -> tuple[bool, str]:
        calls[svc] += 1
        assert worker_env["PYTHONPATH"] == str(wt_path.resolve())
        assert worker_env["TMPDIR"] == f"/tmp/fde_wt_{svc}"
        if svc == "vqlake":
            return False, f"vqlake fail attempt {attempt}"
        return True, "ok"

    parallel_rec = king.execute_parallel_pillars(
        services=["vqlake", "botmart"],
        worker_fn=_run_pillar,
        repo_root=repo_root,
    )
    assert calls["vqlake"] == 3  # 1 initial + MAX_RETRIES(2) = 3 attempts -> QUARANTINED on 3rd failure
    assert calls["botmart"] == 1
    assert parallel_rec.outcomes["vqlake"].status == "QUARANTINED"
    assert parallel_rec.outcomes["vqlake"].retries_used == 2
    assert parallel_rec.outcomes["botmart"].status == "VERIFIED"
    assert parallel_rec.healthy_services == ["botmart"]
    assert parallel_rec.quarantined_services == ["vqlake"]

    # (e) Safe Trunk Unseal/Reseal Wrapper always reseals in finally even on exception
    from base.fuse_guard import is_trunk_sealed, seal_trunk

    seal_trunk(repo_root)
    assert is_trunk_sealed(repo_root) is True
    try:
        with safe_trunk_unseal_guard(repo_root):
            assert is_trunk_sealed(repo_root) is False
            raise RuntimeError("boom during submit")
    except RuntimeError:
        pass
    assert is_trunk_sealed(repo_root) is True


def test_monarchy_dry_run_exits_0_when_cl_submitted(tmp_path: Path):
    repo = _setup_mini_repo(tmp_path)
    king = KingOrchestrator()
    with patch("util.monarchy.run_critique") as mock_critique, patch(
        "util.monarchy.run_cold_verify", return_value=1
    ), patch("util.monarchy.run_autopsy", return_value=1):
        mock_critique.return_value.exit_code = 1
        mock_critique.return_value.syntax_errors = ["CL is SUBMITTED"]
        receipt = king.execute(
            intent="vqlake invoice ledger compute_invoice_total",
            repo_root=repo,
            dry_run=True,
            cl_id="CL_20261208_deadbeef",
        )
    assert receipt.exit_code == 0
    assert receipt.passed is True


def test_worktree_lifecycle_manager_seeds_read_receipts(tmp_path: Path):
    repo = _setup_mini_repo(tmp_path)
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    (repo / ".citc").mkdir(parents=True, exist_ok=True)
    (repo / ".citc" / "read_receipts.jsonl").write_text(
        '{"file": "services/vqlake/ledger.py", "cl_id": "CL_20261208_deadbeef"}\n',
        encoding="utf-8",
    )

    from util.monarchy import WorktreeLifecycleManager

    mgr = WorktreeLifecycleManager(repo_root=repo)
    wt_map = mgr.prepare(["vqlake"])
    try:
        wt_receipts = wt_map["vqlake"] / ".citc" / "read_receipts.jsonl"
        assert wt_receipts.is_file()
        assert "services/vqlake/ledger.py" in wt_receipts.read_text(encoding="utf-8")
    finally:
        mgr.cleanup(["vqlake"])

