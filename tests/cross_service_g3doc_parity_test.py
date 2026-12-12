"""E2E Cross-Service & g3doc Runbook Parity Suite (Positive + Negative Fail-Closed)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _create_valid_service(
    root: Path,
    svc: str,
    *,
    archetype: str = "B: Signal/Pattern Engine",
    slo_name: str = "availability_ratio",
    slo_metric: str = "svc_availability_ratio",
) -> None:
    svc_dir = root / "services" / svc
    svc_dir.mkdir(parents=True, exist_ok=True)
    (svc_dir / "BUILD.bazel").write_text(
        'package(default_visibility = ["//visibility:private"])\n',
        encoding="utf-8",
    )
    (svc_dir / "OWNERS").write_text("vishaltuli@local\n", encoding="utf-8")
    (svc_dir / "CONTEXT.md").write_text(
        f"# {svc}\n> **Package:** `//services/{svc}`\n> **Archetype:** `{archetype}`\n",
        encoding="utf-8",
    )
    (svc_dir / "AGENTS.md").write_text(
        f"# {svc} (`//services/{svc}`)\nEmit `cost_receipt`.\n",
        encoding="utf-8",
    )
    (svc_dir / "GEMINI.md").write_text(
        f'# {svc} (`//services/{svc}`)\nAddress user as "Aap".\n',
        encoding="utf-8",
    )
    (svc_dir / "rollout_spec.json").write_text(
        json.dumps(
            {
                "service": svc,
                "stages": [1, 5, 25, 100],
                "canary_gate": f"python3 -m production.progressive_rollout --spec services/{svc}/rollout_spec.json",
                "max_retries": 2,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (svc_dir / "slo.json").write_text(
        json.dumps(
            {
                "service": svc,
                "version": "1.0.0",
                "archetype": archetype,
                "slo_targets": [
                    {
                        "name": slo_name,
                        "metric": slo_metric,
                        "target_percent": 99.9,
                        "window_days": 30,
                        "description": "Availability SLO",
                    }
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    g3doc_dir = root / "g3doc"
    g3doc_dir.mkdir(parents=True, exist_ok=True)
    rb_name = f"{svc}_master_runbook_sre_architecture.md"
    (g3doc_dir / rb_name).write_text(
        f"# {svc}\n\n"
        f"> **Package:** `//services/{svc}`  \n"
        f"> **Archetype:** `{archetype}`  \n"
        f"> **Classification:** Tier-1 Operational Domain Subsystem ({archetype})  \n\n"
        f"## SLOs\n"
        f"- `{slo_name}` (`{slo_metric}`)\n\n"
        f"## Governance & Rollout Parity\n"
        f"- `services/{svc}/rollout_spec.json`\n"
        f"- `services/{svc}/slo.json`\n"
        f"- `services/{svc}/AGENTS.md`\n"
        f"- `services/{svc}/GEMINI.md`\n"
        f"- `services/{svc}/CONTEXT.md`\n",
        encoding="utf-8",
    )


def _create_valid_repo(tmp_path: Path) -> Path:
    _create_valid_service(tmp_path, "alpha", archetype="A: Data/Funnel")
    _create_valid_service(tmp_path, "beta", archetype="C: Transactional Core")
    g3doc_dir = tmp_path / "g3doc"
    (g3doc_dir / "OWNERS").write_text("vishaltuli@local\n", encoding="utf-8")
    (g3doc_dir / "BUILD.bazel").write_text(
        'package(default_visibility = ["//visibility:public"])\n\n'
        "exports_files([\n"
        '    "alpha_master_runbook_sre_architecture.md",\n'
        '    "beta_master_runbook_sre_architecture.md",\n'
        '    "index.md",\n'
        "])\n",
        encoding="utf-8",
    )
    (g3doc_dir / "index.md").write_text(
        "# Index\n"
        "- [alpha](alpha_master_runbook_sre_architecture.md)\n"
        "- [beta](beta_master_runbook_sre_architecture.md)\n"
        "`//services/...`: `alpha`, `beta`\n",
        encoding="utf-8",
    )
    return tmp_path


class TestCrossServiceG3docParityLive:
    """Positive E2E parity assertions on the live FDE-Systems monorepo."""

    def test_validate_cross_service_parity_live_monorepo_exit_0(self) -> None:
        from scripts.validate_cross_service_parity import validate_repo_parity

        report = validate_repo_parity(REPO_ROOT)
        assert report.exit_code == 0, f"Violations: {report.violations}; Errors: {report.errors}"
        assert report.passed is True
        assert set(report.services_checked) >= {
            "botmart",
            "citadel",
            "idfc_dispute",
            "life_ops",
            "portfolio",
            "vqlake",
        }

    def test_validate_cross_service_parity_cli_exit_0(self) -> None:
        res = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "validate_cross_service_parity.py"),
                "--repo-root",
                str(REPO_ROOT),
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stdout + res.stderr
        payload = json.loads(res.stdout)
        assert payload["passed"] is True
        assert payload["exit_code"] == 0

    def test_every_service_metadata_matches_g3doc_and_rollout_contract(self) -> None:
        from base.slo_budget import load_slo_spec
        from production.runtime_guards import evaluate_runbook_code_drift

        drift = evaluate_runbook_code_drift(REPO_ROOT)
        assert drift.passed is True, drift.violations

        g3doc_build = (REPO_ROOT / "g3doc" / "BUILD.bazel").read_text(encoding="utf-8")
        assert ".DS_Store" not in g3doc_build
        assert '"//visibility:public"' not in g3doc_build.split("exports_files", 1)[-1]

        index_text = (REPO_ROOT / "g3doc" / "index.md").read_text(encoding="utf-8")
        for svc_dir in sorted((REPO_ROOT / "services").iterdir()):
            if not svc_dir.is_dir() or svc_dir.name.startswith(".") or svc_dir.name == "__pycache__":
                continue
            svc = svc_dir.name
            rollout = json.loads((svc_dir / "rollout_spec.json").read_text(encoding="utf-8"))
            assert rollout["service"] == svc
            assert rollout["stages"] == [1, 5, 25, 100]
            assert rollout["max_retries"] <= 2
            assert f"services/{svc}/rollout_spec.json" in rollout["canary_gate"]

            slo_spec = load_slo_spec(svc_dir / "slo.json")
            assert slo_spec.service == svc
            assert len(slo_spec.slo_targets) >= 1

            runbook_name = f"{svc}_master_runbook_sre_architecture.md"
            assert runbook_name in g3doc_build
            assert runbook_name in index_text
            rb_text = (REPO_ROOT / "g3doc" / runbook_name).read_text(encoding="utf-8")
            assert f"//services/{svc}" in rb_text
            assert f"services/{svc}/rollout_spec.json" in rb_text
            assert f"services/{svc}/slo.json" in rb_text
            assert f"services/{svc}/AGENTS.md" in rb_text
            assert f"services/{svc}/GEMINI.md" in rb_text
            for target in slo_spec.slo_targets:
                assert target.name in rb_text, f"{svc} runbook missing SLO {target.name}"
                assert target.metric in rb_text, f"{svc} runbook missing metric {target.metric}"


class TestCrossServiceG3docParityNegativeFailClosed:
    """Negative fail-closed tests verifying every drift/tamper mode exits non-zero."""

    def test_synthetic_valid_repo_passes(self, tmp_path: Path) -> None:
        from scripts.validate_cross_service_parity import validate_repo_parity

        repo = _create_valid_repo(tmp_path)
        report = validate_repo_parity(repo)
        assert report.exit_code == 0, report.violations
        assert report.passed is True

    def test_missing_repo_root_fails_closed_exit_2(self, tmp_path: Path) -> None:
        from scripts.validate_cross_service_parity import validate_repo_parity

        report = validate_repo_parity(tmp_path / "does_not_exist")
        assert report.exit_code == 2
        assert report.passed is False

    def test_corrupt_rollout_spec_json_fails_closed_exit_2(self, tmp_path: Path) -> None:
        from scripts.validate_cross_service_parity import validate_repo_parity

        repo = _create_valid_repo(tmp_path)
        (repo / "services" / "alpha" / "rollout_spec.json").write_text("{bad json", encoding="utf-8")
        report = validate_repo_parity(repo)
        assert report.exit_code == 2
        assert report.passed is False

    def test_wrong_rollout_stages_or_retries_fails_closed_exit_1(self, tmp_path: Path) -> None:
        from scripts.validate_cross_service_parity import validate_repo_parity

        repo = _create_valid_repo(tmp_path)
        (repo / "services" / "alpha" / "rollout_spec.json").write_text(
            json.dumps(
                {
                    "service": "alpha",
                    "stages": [1, 100],
                    "canary_gate": "python3 -m production.progressive_rollout --spec services/alpha/rollout_spec.json",
                    "max_retries": 5,
                }
            ),
            encoding="utf-8",
        )
        report = validate_repo_parity(repo)
        assert report.exit_code == 1
        assert report.passed is False
        assert any("ROLLOUT_SPEC_DRIFT" in v for v in report.violations)

    def test_archetype_mismatch_between_slo_and_runbook_fails_closed(self, tmp_path: Path) -> None:
        from scripts.validate_cross_service_parity import validate_repo_parity

        repo = _create_valid_repo(tmp_path)
        rb_path = repo / "g3doc" / "alpha_master_runbook_sre_architecture.md"
        rb_path.write_text(
            rb_path.read_text(encoding="utf-8").replace("A: Data/Funnel", "B: Signal/Pattern Engine"),
            encoding="utf-8",
        )
        report = validate_repo_parity(repo)
        assert report.exit_code == 1
        assert any("ARCHETYPE_DRIFT" in v for v in report.violations)

    def test_missing_slo_target_in_runbook_fails_closed(self, tmp_path: Path) -> None:
        from scripts.validate_cross_service_parity import validate_repo_parity

        repo = _create_valid_repo(tmp_path)
        rb_path = repo / "g3doc" / "beta_master_runbook_sre_architecture.md"
        rb_path.write_text(
            rb_path.read_text(encoding="utf-8").replace("availability_ratio", "renamed_slo"),
            encoding="utf-8",
        )
        report = validate_repo_parity(repo)
        assert report.exit_code == 1
        assert any("RUNBOOK_SLO_DRIFT" in v for v in report.violations)

    def test_missing_rollout_or_agents_cross_ref_fails_closed(self, tmp_path: Path) -> None:
        from scripts.validate_cross_service_parity import validate_repo_parity

        repo = _create_valid_repo(tmp_path)
        rb_path = repo / "g3doc" / "alpha_master_runbook_sre_architecture.md"
        rb_path.write_text(
            rb_path.read_text(encoding="utf-8").replace("services/alpha/rollout_spec.json", "removed"),
            encoding="utf-8",
        )
        report = validate_repo_parity(repo)
        assert report.exit_code == 1
        assert any("RUNBOOK_CROSSREF_DRIFT" in v for v in report.violations)

    def test_g3doc_build_invalid_exports_files_entry_fails_closed(self, tmp_path: Path) -> None:
        from scripts.validate_cross_service_parity import validate_repo_parity

        repo = _create_valid_repo(tmp_path)
        (repo / "g3doc" / "BUILD.bazel").write_text(
            'package(default_visibility = ["//visibility:public"])\n\n'
            'exports_files(["//visibility:public", "index.md", '
            '"alpha_master_runbook_sre_architecture.md", "beta_master_runbook_sre_architecture.md"])\n',
            encoding="utf-8",
        )
        report = validate_repo_parity(repo)
        assert report.exit_code == 1
        assert any("G3DOC_BUILD_INVALID_EXPORT" in v for v in report.violations)

    def test_agents_md_missing_cost_receipt_fails_closed(self, tmp_path: Path) -> None:
        from scripts.validate_cross_service_parity import validate_repo_parity

        repo = _create_valid_repo(tmp_path)
        (repo / "services" / "alpha" / "AGENTS.md").write_text(
            "# alpha (`//services/alpha`)\nNo receipt.\n",
            encoding="utf-8",
        )
        report = validate_repo_parity(repo)
        assert report.exit_code == 1
        assert any("AGENTS_PARITY_DRIFT" in v for v in report.violations)

    def test_missing_runbook_file_fails_closed(self, tmp_path: Path) -> None:
        from scripts.validate_cross_service_parity import validate_repo_parity

        repo = _create_valid_repo(tmp_path)
        shutil.move(
            str(repo / "g3doc" / "beta_master_runbook_sre_architecture.md"),
            str(tmp_path / "removed.md"),
        )
        report = validate_repo_parity(repo)
        assert report.exit_code == 1
        assert any("RUNBOOK_MISSING" in v for v in report.violations)
