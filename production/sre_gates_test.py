#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit and negative tests for production/sre_gates.py."""

import importlib.util
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import patch

import pytest

import PRESUBMIT
from production.sre_gates import (
    run_autopsy,
    run_cold_verify,
    run_pytest_verify,
)


def _create_autopsy_repo(tmp_path: Path) -> Path:
    """Creates minimal repo structure with target and required gate scripts."""
    (tmp_path / "bin").mkdir(parents=True, exist_ok=True)
    (tmp_path / "bin" / "piper").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (tmp_path / "PRESUBMIT.py").write_text("# presubmit\n", encoding="utf-8")
    harness_dir = tmp_path / ".agents" / "scripts"
    harness_dir.mkdir(parents=True, exist_ok=True)
    (harness_dir / "session_close_harness.py").write_text("# harness\n", encoding="utf-8")
    return tmp_path


def test_pytest_verify_missing_binary_returns_1(tmp_path: Path):
    missing_bin = tmp_path / "does-not-exist"
    code = run_pytest_verify("diff", bin_path=missing_bin, repo_root=tmp_path)
    assert code == 1


def test_pytest_verify_propagates_exact_exit_code(tmp_path: Path):
    fake_bin = tmp_path / "gemini-cli-pytest-verify"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    class MockProc:
        def __init__(self, returncode: int):
            self.returncode = returncode

    with patch("production.sre_gates.subprocess.run", return_value=MockProc(0)) as mock_run:
        assert run_pytest_verify("diff", bin_path=fake_bin, repo_root=tmp_path) == 0
        mock_run.assert_called_once_with(
            [str(fake_bin), "diff"], cwd=str(tmp_path.resolve()), check=False
        )

    with patch("production.sre_gates.subprocess.run", return_value=MockProc(2)):
        assert run_pytest_verify("services/vqlake", bin_path=fake_bin, repo_root=tmp_path) == 2


def test_cold_verify_rejects_tautological_assert_true(tmp_path: Path):
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    bad_test = pkg / "sample_test.py"
    bad_test.write_text("def test_tautology():\n    assert True\n", encoding="utf-8")

    with patch("production.sre_gates.subprocess.run") as mock_run:
        code = run_cold_verify("pkg", repo_root=tmp_path)
        assert code == 1
        mock_run.assert_not_called()


def test_cold_verify_missing_target_returns_1(tmp_path: Path):
    code = run_cold_verify("missing_pkg", repo_root=tmp_path)
    assert code == 1


def test_cold_verify_runs_pytest_and_handles_pass_fail(tmp_path: Path):
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    good_test = pkg / "sample_test.py"
    good_test.write_text("def test_math():\n    assert 2 + 2 == 4\n", encoding="utf-8")

    class MockPass:
        returncode = 0
        stdout = "1 passed\n"
        stderr = ""

    class MockFail:
        returncode = 1
        stdout = "1 failed\n"
        stderr = ""

    with patch("production.sre_gates.subprocess.run", return_value=MockPass()) as mock_run:
        assert run_cold_verify("pkg", repo_root=tmp_path) == 0
        called_cmd = mock_run.call_args[0][0]
        assert "-q" in called_cmd
        assert "--disable-socket" in called_cmd
        assert str(pkg.resolve()) in called_cmd

    with patch("production.sre_gates.subprocess.run", return_value=MockFail()):
        assert run_cold_verify("pkg", repo_root=tmp_path) == 1


def test_autopsy_passes_when_gates_and_target_exist(tmp_path: Path):
    repo = _create_autopsy_repo(tmp_path)
    code = run_autopsy("bin/piper", repo_root=repo, sponge_repo_root=repo)
    assert code == 0


def test_autopsy_fails_when_presubmit_missing(tmp_path: Path):
    repo = _create_autopsy_repo(tmp_path)
    (repo / "PRESUBMIT.py").unlink()
    code = run_autopsy("bin/piper", repo_root=repo, sponge_repo_root=repo)
    assert code == 1


def test_autopsy_fails_when_harness_missing(tmp_path: Path):
    repo = _create_autopsy_repo(tmp_path)
    (repo / ".agents" / "scripts" / "session_close_harness.py").unlink()
    code = run_autopsy("bin/piper", repo_root=repo, sponge_repo_root=repo)
    assert code == 1


def test_autopsy_fails_when_target_missing(tmp_path: Path):
    repo = _create_autopsy_repo(tmp_path)
    code = run_autopsy("missing/file.py", repo_root=repo, sponge_repo_root=repo)
    assert code == 1


def test_piper_cli_routes_sre_subcommands(monkeypatch: pytest.MonkeyPatch):
    piper_path = Path(__file__).resolve().parent.parent / "bin" / "piper"
    loader = SourceFileLoader("piper_cli_mod", str(piper_path))
    spec = importlib.util.spec_from_loader("piper_cli_mod", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)

    with patch.object(mod, "run_pytest_verify", return_value=0) as m_pv:
        monkeypatch.setattr("sys.argv", ["piper", "pytest-verify"])
        assert mod.main() == 0
        m_pv.assert_called_once()
        assert m_pv.call_args.kwargs["target"] == "diff"

    with patch.object(mod, "run_cold_verify", return_value=0) as m_cv:
        monkeypatch.setattr("sys.argv", ["piper", "cold-verify"])
        assert mod.main() == 0
        m_cv.assert_called_once()
        assert m_cv.call_args.kwargs["target"] == "services"

    with patch.object(mod, "run_autopsy", return_value=0) as m_au:
        monkeypatch.setattr("sys.argv", ["piper", "autopsy"])
        assert mod.main() == 0
        m_au.assert_called_once()
        assert m_au.call_args.kwargs["target"] == "bin/piper"


def _create_g3doc_repo(tmp_path: Path) -> Path:
    """Creates minimal valid g3doc workspace with exported and linked docs."""
    g3doc = tmp_path / "g3doc"
    g3doc.mkdir(parents=True, exist_ok=True)
    (g3doc / "OWNERS").write_text("vishaltuli@local\n", encoding="utf-8")
    (g3doc / "BUILD.bazel").write_text(
        'package(default_visibility = ["//visibility:public"])\n\n'
        'exports_files([\n    "index.md",\n    "arch.md",\n    "diagram.png",\n])\n',
        encoding="utf-8",
    )
    (g3doc / "index.md").write_text(
        "# Docs\n- [Arch](arch.md)\n- [Diagram](diagram.png)\n",
        encoding="utf-8",
    )
    (g3doc / "arch.md").write_text("# Arch\n", encoding="utf-8")
    (g3doc / "diagram.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    return tmp_path


def test_g3doc_integrity_passes_when_all_exported_and_linked(tmp_path: Path):
    repo = _create_g3doc_repo(tmp_path)
    assert PRESUBMIT.CheckG3docIntegrity(str(repo)) == []


def test_g3doc_integrity_fails_when_required_manifest_missing(tmp_path: Path):
    repo = _create_g3doc_repo(tmp_path)
    (repo / "g3doc" / "OWNERS").unlink()
    errors = PRESUBMIT.CheckG3docIntegrity(str(repo))
    assert any("OWNERS" in err for err in errors)


def test_g3doc_integrity_fails_when_md_missing_from_build_bazel(tmp_path: Path):
    repo = _create_g3doc_repo(tmp_path)
    (repo / "g3doc" / "extra.md").write_text("# Extra\n", encoding="utf-8")
    index = repo / "g3doc" / "index.md"
    index.write_text(index.read_text(encoding="utf-8") + "- [Extra](extra.md)\n", encoding="utf-8")
    errors = PRESUBMIT.CheckG3docIntegrity(str(repo))
    assert len(errors) == 1
    assert "extra.md" in errors[0]
    assert "BUILD.bazel" in errors[0]


def test_g3doc_integrity_fails_when_png_missing_from_index_md(tmp_path: Path):
    repo = _create_g3doc_repo(tmp_path)
    (repo / "g3doc" / "orphan.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (repo / "g3doc" / "BUILD.bazel").write_text(
        'exports_files(["index.md", "arch.md", "diagram.png", "orphan.png"])\n',
        encoding="utf-8",
    )
    errors = PRESUBMIT.CheckG3docIntegrity(str(repo))
    assert len(errors) == 1
    assert "orphan.png" in errors[0]
    assert "index.md" in errors[0]


def test_g3doc_integrity_fails_when_new_md_missing_from_both(tmp_path: Path):
    repo = _create_g3doc_repo(tmp_path)
    (repo / "g3doc" / "untracked.md").write_text("# Untracked\n", encoding="utf-8")
    errors = PRESUBMIT.CheckG3docIntegrity(str(repo))
    assert any("untracked.md" in err and "BUILD.bazel" in err for err in errors)
    assert any("untracked.md" in err and "index.md" in err for err in errors)


def test_check_change_on_commit_wires_g3doc_gate_and_alerts_on_failure(capsys):
    with (
        patch.object(PRESUBMIT, "_get_changed_files", return_value=["PRESUBMIT.py"]),
        patch.object(PRESUBMIT, "CheckBuildifier", return_value=[]),
        patch.object(PRESUBMIT, "CheckPortfolioCIOAndHooks", return_value=[]),
        patch.object(PRESUBMIT, "CheckPackageVisibilityBoundaries", return_value=[]),
        patch.object(PRESUBMIT, "CheckG3docIntegrity", return_value=["G3DOC_UNLINKED: g3doc/orphan.png"]),
        patch.object(PRESUBMIT, "check_service_canonical_parity", return_value=True),
        patch.object(PRESUBMIT, "check_doc_canonical_drift", return_value=True),
        patch.object(PRESUBMIT, "CheckLivingArchitectureInvariants", return_value=[]),
        patch.object(PRESUBMIT, "CheckUnguardedLLMCalls", return_value=[]),
        patch.object(PRESUBMIT, "CheckSchemaWireBreaking", return_value=[]),
        patch.object(PRESUBMIT, "CheckHeadlessHealerLock", return_value=[]),
        patch.object(PRESUBMIT, "CheckHermeticTests", return_value=[]),
        patch("production.headless_healer.heal_monorepo", return_value=False),
        patch("production.slack_notifier.send_slack_alert") as mock_slack,
    ):
        exit_code = PRESUBMIT.CheckChangeOnCommit()

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "py=True" in captured.out
    assert "[PRESUBMIT] 4/5 Running g3doc Integrity & Export Gate..." in captured.out
    assert "[PRESUBMIT] 5/5 Running Hermetic Unit Test Battery..." in captured.out
    mock_slack.assert_called_once()


def test_autopsy_consumes_dapper_trace_file(tmp_path: Path):
    from util.dapper import SpanRecorder, TraceContext

    repo = _create_autopsy_repo(tmp_path)
    rec = SpanRecorder()
    ctx = TraceContext.root(service="vqlake", operation="sync", trace_id="tr-autopsy")
    rec.record_span(ctx, latency_ms=25.0, status="OK")
    good_trace = tmp_path / "good_trace.json"
    good_trace.write_text(rec.to_json(), encoding="utf-8")
    assert run_autopsy("bin/piper", repo_root=repo, sponge_repo_root=repo, trace_file=good_trace) == 0

    bad_rec = SpanRecorder()
    bad_rec.record_span(ctx, latency_ms=900.0, status="ERROR", error="wire mismatch")
    bad_trace = tmp_path / "bad_trace.json"
    bad_trace.write_text(bad_rec.to_json(), encoding="utf-8")
    assert run_autopsy("bin/piper", repo_root=repo, sponge_repo_root=repo, trace_file=bad_trace) == 1


def test_route_tricorder_checks_always_enables_buildifier():
    plan = PRESUBMIT.route_tricorder_checks(["services/botmart/app.py"])
    assert plan["mode"] == "diff_driven"
    assert plan["run_buildifier"] is True


def test_check_buildifier_uses_shutil_which_and_recursive_dot(tmp_path: Path):
    class MockProc:
        returncode = 0
        stdout = ""
        stderr = ""

    with (
        patch("PRESUBMIT.shutil.which", return_value="/custom/bin/buildifier"),
        patch("PRESUBMIT.subprocess.run", return_value=MockProc()) as mock_run,
    ):
        errs = PRESUBMIT.CheckBuildifier(str(tmp_path))

    assert errs == []
    mock_run.assert_called_once_with(
        ["/custom/bin/buildifier", "-mode=check", "-r", "."],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )


def test_check_buildifier_fails_closed_on_nonzero_exit(tmp_path: Path):
    class MockFailProc:
        returncode = 1
        stdout = ""
        stderr = "BUILD.bazel # reformat"

    with (
        patch("PRESUBMIT.shutil.which", return_value=None),
        patch("PRESUBMIT.subprocess.run", return_value=MockFailProc()) as mock_run,
    ):
        errs = PRESUBMIT.CheckBuildifier(str(tmp_path))

    assert len(errs) == 1
    assert "BUILDIFIER_FAIL" in errs[0]
    mock_run.assert_called_once_with(
        ["/opt/homebrew/bin/buildifier", "-mode=check", "-r", "."],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )


def test_presubmit_runs_buildifier_zero_skip_on_py_only_diff(tmp_path: Path, capsys):
    with (
        patch.object(PRESUBMIT, "CheckBuildifier", return_value=[]) as mock_buildifier,
        patch.object(PRESUBMIT, "CheckPortfolioCIOAndHooks", return_value=[]),
        patch.object(PRESUBMIT, "CheckPackageVisibilityBoundaries", return_value=[]),
        patch.object(PRESUBMIT, "CheckG3docIntegrity", return_value=[]),
        patch.object(PRESUBMIT, "check_service_canonical_parity", return_value=True),
        patch.object(PRESUBMIT, "check_doc_canonical_drift", return_value=True),
        patch.object(PRESUBMIT, "CheckLivingArchitectureInvariants", return_value=[]),
        patch.object(PRESUBMIT, "CheckUnguardedLLMCalls", return_value=[]),
        patch.object(PRESUBMIT, "CheckSchemaWireBreaking", return_value=[]),
        patch.object(PRESUBMIT, "CheckHeadlessHealerLock", return_value=[]),
        patch.object(PRESUBMIT, "CheckPIIAndSecretGate", return_value=[]),
        patch.object(PRESUBMIT, "CheckDeterministicServiceContract", return_value=[]),
        patch.object(PRESUBMIT, "CheckGcpBillingWatchdog", return_value=[]),
        patch.object(PRESUBMIT, "CheckCloudRunDeployGate", return_value=[]),
        patch.object(PRESUBMIT, "CheckHermeticTests", return_value=[]),
    ):
        exit_code = PRESUBMIT._run_presubmit_gates(
            str(tmp_path), changed_files=["services/botmart/app.py"]
        )

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "[PRESUBMIT] 1/5 Running Buildifier Starlark check..." in captured.out
    assert "Skipping Buildifier" not in captured.out
    mock_buildifier.assert_called_once_with(str(tmp_path))


def test_presubmit_blocks_ds_store_artifact(tmp_path: Path):
    assert PRESUBMIT.CheckDSStoreArtifact(str(tmp_path)) == []

    svc_dir = tmp_path / "services"
    svc_dir.mkdir(parents=True)
    ds_file = svc_dir / ".DS_Store"
    ds_file.write_bytes(b"\x00\x00\x00\x01Bud1")

    errors = PRESUBMIT.CheckDSStoreArtifact(str(tmp_path))
    assert len(errors) == 1
    assert "PRESUBMIT_BLOCKED [DS_STORE_ARTIFACT]" in errors[0]
    assert "services/.DS_Store" in errors[0]

    # Verify .citc and .git internal directories are ignored
    ds_file.unlink()
    citc_dir = tmp_path / ".citc"
    citc_dir.mkdir()
    (citc_dir / ".DS_Store").write_bytes(b"ignored")
    assert PRESUBMIT.CheckDSStoreArtifact(str(tmp_path)) == []


def test_presubmit_blindspots_and_liveness_gate_catches_all_breaches(tmp_path: Path):
    import json

    assert PRESUBMIT.CheckBlindspotsAndLiveness(str(tmp_path)) == []

    # 1. Timestamp skew + expired cl_unlock_leases
    citc_dir = tmp_path / ".citc"
    citc_dir.mkdir(parents=True, exist_ok=True)
    (citc_dir / "active_session.json").write_text(
        json.dumps({
            "cl_id": "CL_20261214_deadbeef",
            "cl_unlock_leases": {
                "CL_20261214_deadbeef": {
                    "cl_id": "CL_20261214_deadbeef",
                    "minted_at": 1000,
                    "ttl_sec": 60,
                }
            },
        }),
        encoding="utf-8",
    )
    # 2. Missing/dead daemon in port_registry.json
    prod_dir = tmp_path / "production"
    prod_dir.mkdir(parents=True, exist_ok=True)
    (prod_dir / "port_registry.json").write_text(
        json.dumps({"ports": {}, "daemons": {"com.fde.dead": {"required": True, "pid": 99999999}}}),
        encoding="utf-8",
    )
    errs = PRESUBMIT.CheckBlindspotsAndLiveness(str(tmp_path))
    assert any("TIMESTAMP_SKEW" in e for e in errs)
    assert any("EXPIRED_CL_UNLOCK_LEASE" in e for e in errs)
    assert any("DAEMON_LIVENESS_FAIL" in e for e in errs)


def test_presubmit_check_hermetic_tests_fails_closed_on_exit_5_and_collected_0_items(tmp_path: Path):
    class MockExit5:
        returncode = 5
        stdout = "collected 0 items\n\nno tests ran in 0.01s\n"
        stderr = ""

    class MockExit0ZeroItems:
        returncode = 0
        stdout = "collected 0 items\n\nno tests ran in 0.01s\n"
        stderr = ""

    with patch.object(PRESUBMIT.subprocess, "run", return_value=MockExit5()):
        errs = PRESUBMIT.CheckHermeticTests(str(tmp_path))
        assert errs, "Exit 5 must fail closed in CheckHermeticTests"

    with patch.object(PRESUBMIT.subprocess, "run", return_value=MockExit0ZeroItems()):
        errs = PRESUBMIT.CheckHermeticTests(str(tmp_path))
        assert errs, "collected 0 items with returncode=0 must fail closed in CheckHermeticTests"


def test_cold_verify_fails_closed_on_exit_5_and_collected_0_items(tmp_path: Path):
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "empty_test.py").write_text("# empty\n", encoding="utf-8")

    class MockExit5:
        returncode = 5
        stdout = "collected 0 items\n"
        stderr = ""

    class MockExit0ZeroItems:
        returncode = 0
        stdout = "collected 0 items\n"
        stderr = ""

    with patch("production.sre_gates.subprocess.run", return_value=MockExit5()):
        assert run_cold_verify("pkg", repo_root=tmp_path) == 1

    with patch("production.sre_gates.subprocess.run", return_value=MockExit0ZeroItems()):
        assert run_cold_verify("pkg", repo_root=tmp_path) == 1


def test_presubmit_build_visibility_ast_handles_multiline_private_and_blocks_multiline_public(tmp_path: Path):
    for pkg in ("bin", "scripts", ".agents"):
        (tmp_path / pkg).mkdir(parents=True)
        (tmp_path / pkg / "BUILD.bazel").write_text("# ok\n", encoding="utf-8")
        (tmp_path / pkg / "OWNERS").write_text("*\n", encoding="utf-8")

    svc = tmp_path / "services" / "alpha"
    svc.mkdir(parents=True)
    (svc / "AGENTS.md").write_text("# //services/alpha cost_receipt\n", encoding="utf-8")
    (svc / "GEMINI.md").write_text("# gemini\n", encoding="utf-8")
    (svc / "OWNERS").write_text("*\n", encoding="utf-8")
    (svc / "slo.json").write_text("{}\n", encoding="utf-8")
    (svc / "CONTEXT.md").write_text("# ctx\n", encoding="utf-8")
    (svc / "BUILD.bazel").write_text(
        'package(\n    default_visibility = [\n        "//visibility:private",\n    ],\n)\n',
        encoding="utf-8",
    )
    assert PRESUBMIT.check_service_canonical_parity(tmp_path) is True

    # Multiline //visibility:public must be rejected even when default_visibility is on another line
    (svc / "BUILD.bazel").write_text(
        'package(\n    default_visibility = [\n        "//visibility:public",\n    ],\n)\n',
        encoding="utf-8",
    )
    assert PRESUBMIT.check_service_canonical_parity(tmp_path) is False


def test_presubmit_doc_drift_parses_multiline_frontmatter_and_skill_headers(tmp_path: Path):
    (tmp_path / "services" / "alpha").mkdir(parents=True)
    skill_dir = tmp_path / ".agents" / "skills"
    (skill_dir / "piper").mkdir(parents=True)
    (skill_dir / "piper" / "SKILL.md").write_text(
        "---\n"
        "name: piper\n"
        "description: >\n"
        "  Canonical runner for alpha --- and more.\n"
        "---\n"
        "Body mentions alpha.\n",
        encoding="utf-8",
    )
    for sk in ("repo-map", "fix", "design", "build"):
        (skill_dir / sk).mkdir(parents=True)
        (skill_dir / sk / "SKILL.md").write_text(
            f"---\nname: {sk}\ndescription: Valid frontmatter.\n---\nBody.\n",
            encoding="utf-8",
        )
    assert PRESUBMIT.check_doc_canonical_drift(tmp_path) is True

    # Body-only 'name: fix' without frontmatter must fail closed
    (skill_dir / "fix" / "SKILL.md").write_text(
        "# No frontmatter\nname: fix\ndescription: sneaky body match\n",
        encoding="utf-8",
    )
    assert PRESUBMIT.check_doc_canonical_drift(tmp_path) is False


def test_presubmit_cloud_run_gate_blocks_zero_padded_min_instances(tmp_path: Path):
    svc_file = tmp_path / "services" / "alpha" / "deploy.sh"
    svc_file.parent.mkdir(parents=True)
    svc_file.write_text("gcloud run deploy alpha --min-instances=01 --max-instances=1\n", encoding="utf-8")
    errs = PRESUBMIT.CheckCloudRunDeployGate(str(tmp_path), changed_files=["services/alpha/deploy.sh"])
    assert any("Non-zero --min-instances" in e for e in errs)


