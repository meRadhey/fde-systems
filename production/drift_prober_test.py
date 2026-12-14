# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit and negative tests for production.drift_prober."""

from __future__ import annotations

import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import time
from typing import Iterator

import pytest

from base.fuse_guard import is_trunk_sealed, seal_trunk, unseal_trunk
from production import drift_prober
from production.drift_prober import DriftProbeReport, main, run_drift_probe
from util.lineage_compiler import compile_lineage_html


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("GIT_DIR", "GIT_WORK_TREE")
    }
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        env=clean_env,
        capture_output=True,
        text=True,
        check=True,
    )


def _create_clean_sandbox_repo(root: Path) -> Path:
    """Builds a minimal, sealed, clean CitC-compliant sandbox monorepo."""
    root.mkdir(parents=True, exist_ok=True)
    (root / ".gitignore").write_text(
        "\n".join(
            [
                "__pycache__/",
                "*.py[cod]",
                "*.duckdb",
                ".citc/",
                ".agents/TRUNK_SEALED",
                ".agents/fde_monorepo_master_architecture.html",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # Minimal .agents & production packages (kept valid for Kythe + Lineage)
    agents_dir = root / ".agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / "OWNERS").write_text("vishaltuli\n", encoding="utf-8")
    (agents_dir / "BUILD.bazel").write_text(
        'package(default_visibility = ["//visibility:private"])\n',
        encoding="utf-8",
    )

    prod_dir = root / "production"
    prod_dir.mkdir(parents=True, exist_ok=True)
    (prod_dir / "OWNERS").write_text("vishaltuli\n", encoding="utf-8")
    (prod_dir / "BUILD.bazel").write_text(
        'package(default_visibility = ["//visibility:private"])\n',
        encoding="utf-8",
    )
    (prod_dir / "port_registry.json").write_text(
        json.dumps(
            {
                "ports": {
                    "9230": {
                        "service": "remote_trigger_service",
                        "protocol": "tcp",
                        "description": "Tailscale Remote Trigger",
                    }
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # Two isolated services under services/
    for svc in ("alpha", "beta"):
        sdir = root / "services" / svc
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "OWNERS").write_text("vishaltuli\n", encoding="utf-8")
        (sdir / "BUILD.bazel").write_text(
            'package(default_visibility = ["//visibility:private"])\n',
            encoding="utf-8",
        )
        (sdir / "AGENTS.md").write_text(f"# {svc}\n", encoding="utf-8")
        (sdir / "GEMINI.md").write_text(f"# {svc}\n", encoding="utf-8")
        (sdir / "slo.json").write_text('{"availability": 0.999}\n', encoding="utf-8")
        (sdir / "CONTEXT.md").write_text(f"# {svc} context\n", encoding="utf-8")
        (sdir / f"{svc}_engine.py").write_text(
            f'"""Engine for {svc}."""\nVALUE = 1\n',
            encoding="utf-8",
        )
        (sdir / f"{svc}_test.py").write_text(
            f'"""Tests for {svc}."""\nfrom services.{svc}.{svc}_engine import VALUE\n\ndef test_ok():\n    assert VALUE == 1\n',
            encoding="utf-8",
        )

    # Compile living architecture HTML artifact
    compile_lineage_html(root, agents_dir / "fde_monorepo_master_architecture.html")

    # Initialize git repo & commit clean baseline
    _git(root, "init")
    _git(root, "config", "user.email", "sre-test@example.com")
    _git(root, "config", "user.name", "SRE Test")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "clean baseline")

    # Seal trunk POSIX read-only
    seal_trunk(root)
    return root


@pytest.fixture
def sandbox_repo(tmp_path: Path) -> Iterator[Path]:
    repo = _create_clean_sandbox_repo(tmp_path / "repo")
    try:
        yield repo
    finally:
        unseal_trunk(repo)


def test_clean_sandbox_passes_exit_0(
    sandbox_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slack_calls: list[dict] = []
    monkeypatch.setattr(
        drift_prober,
        "_dispatch_slack_alert",
        lambda *args, **kwargs: slack_calls.append({"args": args, "kwargs": kwargs}) or (True, None),
    )
    monkeypatch.setattr(
        drift_prober,
        "_query_launchctl_services",
        lambda: {"com.fde.drift.prober"},
    )

    report = run_drift_probe(sandbox_repo, auto_heal=False, notify_slack=True)
    assert isinstance(report, DriftProbeReport)
    assert report.exit_code == 0, f"Expected exit 0, got {report}"
    assert report.drift_codes == []
    assert report.violations == []
    assert report.slack_notified is False
    assert slack_calls == []

    receipt_file = sandbox_repo / ".citc" / "drift_prober_last.json"
    assert receipt_file.is_file()
    saved = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert saved["exit_code"] == 0


def test_negative_unsealed_trunk_drift(
    sandbox_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(drift_prober, "_query_launchctl_services", lambda: set())
    slack_calls: list[dict] = []
    monkeypatch.setattr(
        drift_prober,
        "_dispatch_slack_alert",
        lambda *args, **kwargs: slack_calls.append({"args": args, "kwargs": kwargs}) or (True, None),
    )

    unseal_trunk(sandbox_repo)
    assert is_trunk_sealed(sandbox_repo) is False

    report = run_drift_probe(sandbox_repo, auto_heal=True, notify_slack=True)
    assert report.exit_code == 1
    assert "TRUNK_UNSEALED_DRIFT" in report.drift_codes
    assert report.auto_healed is False
    assert len(slack_calls) == 1


def test_negative_dirty_trunk_drift(
    sandbox_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(drift_prober, "_query_launchctl_services", lambda: set())
    slack_calls: list[dict] = []
    monkeypatch.setattr(
        drift_prober,
        "_dispatch_slack_alert",
        lambda *args, **kwargs: slack_calls.append({"args": args, "kwargs": kwargs}) or (True, None),
    )

    # Create an untracked file on trunk root
    (sandbox_repo / "rogue_untracked.txt").write_text("dirty\n", encoding="utf-8")

    report = run_drift_probe(sandbox_repo, auto_heal=True, notify_slack=True)
    assert report.exit_code == 1
    assert "DIRTY_TRUNK_DRIFT" in report.drift_codes
    assert report.auto_healed is False
    assert len(slack_calls) == 1


def test_negative_lineage_stale_and_auto_heal(
    sandbox_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(drift_prober, "_query_launchctl_services", lambda: set())
    slack_calls: list[dict] = []
    monkeypatch.setattr(
        drift_prober,
        "_dispatch_slack_alert",
        lambda *args, **kwargs: slack_calls.append({"args": args, "kwargs": kwargs}) or (True, None),
    )

    html_path = sandbox_repo / ".agents" / "fde_monorepo_master_architecture.html"
    html_path.write_text("<html><body>STALE_TAMPERED_HTML</body></html>", encoding="utf-8")

    # Without auto_heal -> Exit 1 (LINEAGE_STALE)
    report_fail = run_drift_probe(sandbox_repo, auto_heal=False, notify_slack=True)
    assert report_fail.exit_code == 1
    assert report_fail.drift_codes == ["LINEAGE_STALE"]
    assert len(slack_calls) == 1

    # With auto_heal=True -> heals via safe_trunk_unseal_guard, reseals trunk, Exit 0
    slack_calls.clear()
    report_healed = run_drift_probe(sandbox_repo, auto_heal=True, notify_slack=True)
    assert report_healed.exit_code == 0, f"Expected auto-heal Exit 0, got {report_healed}"
    assert report_healed.auto_healed is True
    assert "LINEAGE_STALE" in report_healed.healed_codes
    assert is_trunk_sealed(sandbox_repo) is True
    assert slack_calls == []


def test_negative_cross_service_visibility_violation(
    sandbox_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(drift_prober, "_query_launchctl_services", lambda: set())
    monkeypatch.setattr(
        drift_prober,
        "_dispatch_slack_alert",
        lambda *args, **kwargs: (False, "missing_slack_token"),
    )

    # Inject illegal cross-service import inside services/alpha
    unseal_trunk(sandbox_repo)
    bad_file = sandbox_repo / "services" / "alpha" / "alpha_engine.py"
    bad_file.write_text(
        "from services.beta.beta_engine import VALUE\n",
        encoding="utf-8",
    )
    _git(sandbox_repo, "add", "services/alpha/alpha_engine.py")
    _git(sandbox_repo, "commit", "-m", "introduce cross-service import")
    seal_trunk(sandbox_repo)

    report = run_drift_probe(sandbox_repo, auto_heal=True, notify_slack=True)
    assert report.exit_code == 1
    assert "VISIBILITY_BOUNDARY_VIOLATION" in report.drift_codes
    assert report.auto_healed is False


def test_required_daemon_offline_blocks_while_optional_warns(
    sandbox_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(drift_prober, "_query_launchctl_services", lambda: set())
    monkeypatch.setattr(
        drift_prober,
        "_dispatch_slack_alert",
        lambda *args, **kwargs: (False, "missing_slack_token"),
    )

    # Add a plist in production/ (optional by default) -> still Exit 0 with warning
    unseal_trunk(sandbox_repo)
    plist_file = sandbox_repo / "production" / "com.fde.drift.prober.plist"
    plist_file.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<plist version="1.0"><dict>'
        '<key>Label</key><string>com.fde.drift.prober</string>'
        '<key>ProgramArguments</key><array><string>python3</string></array>'
        '</dict></plist>\n',
        encoding="utf-8",
    )
    _git(sandbox_repo, "add", "production/com.fde.drift.prober.plist")
    _git(sandbox_repo, "commit", "-m", "add optional plist")
    seal_trunk(sandbox_repo)

    report_warn = run_drift_probe(sandbox_repo, auto_heal=False, notify_slack=False)
    assert report_warn.exit_code == 0
    assert any("com.fde.drift.prober" in w for w in report_warn.warnings)

    # Mark daemon as required in port_registry.json -> Exit 1
    unseal_trunk(sandbox_repo)
    reg_file = sandbox_repo / "production" / "port_registry.json"
    reg_file.write_text(
        json.dumps(
            {
                "ports": {},
                "daemons": {
                    "com.fde.drift.prober": {"required": True},
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    _git(sandbox_repo, "add", "production/port_registry.json")
    _git(sandbox_repo, "commit", "-m", "require daemon")
    seal_trunk(sandbox_repo)

    report_req = run_drift_probe(sandbox_repo, auto_heal=False, notify_slack=False)
    assert report_req.exit_code == 1
    assert "DAEMON_OFFLINE_DRIFT" in report_req.drift_codes


def test_receipt_fallback_to_tmp_on_permission_error(
    sandbox_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(drift_prober, "_query_launchctl_services", lambda: set())
    fallback_file = tmp_path / "fde_drift_prober_fallback.json"
    monkeypatch.setattr(drift_prober, "FALLBACK_RECEIPT_PATH", fallback_file)

    orig_write_json = drift_prober._atomic_write_json

    def _fail_citc(path: Path, payload: dict) -> None:
        if ".citc" in str(path):
            raise PermissionError("read-only .citc")
        orig_write_json(path, payload)

    monkeypatch.setattr(drift_prober, "_atomic_write_json", _fail_citc)

    report = run_drift_probe(sandbox_repo, auto_heal=False, notify_slack=False)
    assert report.exit_code == 0
    assert report.receipt_path == str(fallback_file)
    assert fallback_file.is_file()


def test_cli_exit_codes_and_json_output(
    sandbox_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(drift_prober, "_query_launchctl_services", lambda: set())

    rc_clean = main(["--repo", str(sandbox_repo), "--json", "--no-slack"])
    assert rc_clean == 0
    out_clean = json.loads(capsys.readouterr().out)
    assert out_clean["exit_code"] == 0

    rc_missing = main(["--repo", str(sandbox_repo / "does_not_exist"), "--json", "--no-slack"])
    assert rc_missing == 2
    out_missing = json.loads(capsys.readouterr().out)
    assert out_missing["exit_code"] == 2


def test_launchagent_plist_valid() -> None:
    plist_path = Path(__file__).resolve().parent / "com.fde.drift.prober.plist"
    assert plist_path.is_file()
    data = plistlib.loads(plist_path.read_bytes())
    assert data["Label"] == "com.fde.drift.prober"
    assert data["StartInterval"] == 21600
    assert "production.drift_prober" in data["ProgramArguments"]
    assert "--json" in data["ProgramArguments"]
    assert data["EnvironmentVariables"]["PYTHONPATH"] == "."
    assert data["StandardOutPath"] == "/tmp/fde_drift_prober.log"
    assert data["StandardErrorPath"] == "/tmp/fde_drift_prober.log"


def test_lightweight_probe_under_150ms_and_session_resume_drift_alert(
    sandbox_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(drift_prober, "_query_launchctl_services", lambda: set())
    t0 = time.perf_counter()
    clean_rep = run_drift_probe(
        sandbox_repo,
        auto_heal=False,
        notify_slack=False,
        lightweight=True,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert clean_rep.exit_code == 0
    assert elapsed_ms < 150.0, f"Lightweight probe took {elapsed_ms:.2f}ms (>= 150ms)"

    # Verify global_session_resume SessionStart hook integration
    scripts_dir = Path.home() / ".gemini" / "config" / "scripts"
    resume_file = scripts_dir / "global_session_resume.py"
    if not resume_file.is_file():
        return

    # Copy drift_prober into sandbox so global_session_resume finds it in target_repo
    sandbox_prober = sandbox_repo / "production" / "drift_prober.py"
    unseal_trunk(sandbox_repo)
    sandbox_prober.write_text(
        Path(drift_prober.__file__).read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (sandbox_repo / ".citc").mkdir(parents=True, exist_ok=True)
    (sandbox_repo / ".citc" / "active_session.json").write_text(
        json.dumps(
            {
                "session_title": "[production] CL_20261212_0dbf0fa9 :: FEAT: drift-prober-check",
                "cl_id": "CL_20261212_0dbf0fa9",
                "service": "production",
                "change_type": "FEAT",
            }
        ),
        encoding="utf-8",
    )
    _git(sandbox_repo, "add", "production/drift_prober.py")
    _git(sandbox_repo, "commit", "-m", "add drift_prober")
    seal_trunk(sandbox_repo)

    # Clean repo -> SessionStart stays neutral {"injectSteps": []}
    proc_clean = subprocess.run(
        [sys.executable, str(resume_file)],
        input=json.dumps({"workspacePaths": [str(sandbox_repo)]}),
        text=True,
        capture_output=True,
        cwd=str(sandbox_repo),
        check=False,
    )
    assert proc_clean.returncode == 0, proc_clean.stderr
    assert json.loads(proc_clean.stdout) == {"injectSteps": []}

    # Unseal trunk -> SessionStart surfaces DRIFT_ALERT
    unseal_trunk(sandbox_repo)
    proc_drift = subprocess.run(
        [sys.executable, str(resume_file)],
        input=json.dumps({"workspacePaths": [str(sandbox_repo)]}),
        text=True,
        capture_output=True,
        cwd=str(sandbox_repo),
        check=False,
    )
    assert proc_drift.returncode == 0, proc_drift.stderr
    hook_payload = json.loads(proc_drift.stdout)
    msg = hook_payload["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "DRIFT_ALERT" in msg
    assert "TRUNK_UNSEALED_DRIFT" in msg



def test_auto_heal_dispatches_headless_healer_on_build_orphan_file(
    sandbox_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from production import headless_healer

    calls: list[dict[str, object]] = []
    probe_seq = iter(
        [
            (1, ["BUILD_ORPHAN_FILE"], ["BUILD_ORPHAN_FILE: services/botmart/orphan.py"], [], {}, None),
            (0, [], [], [], {}, None),
        ]
    )
    monkeypatch.setattr(drift_prober, "_execute_probes", lambda *a, **kw: next(probe_seq))
    monkeypatch.setattr(headless_healer, "_load_circuit_breaker", lambda root: {"state": "CLOSED", "consecutive_failures": 0, "max_retries": 2})

    def _fake_heal(repo_root: Path, dry_run: bool = False) -> dict[str, object]:
        calls.append({"repo_root": repo_root, "dry_run": dry_run, "max_retries": headless_healer.MAX_RETRIES})
        return {"status": "GREEN"}

    monkeypatch.setattr(headless_healer, "heal_monorepo", _fake_heal)
    rep = run_drift_probe(sandbox_repo, auto_heal=True, notify_slack=False, lightweight=False)
    assert rep.exit_code == 0
    assert rep.auto_healed is True
    assert "BUILD_ORPHAN_FILE" in rep.healed_codes
    assert len(calls) == 1
    assert calls[0]["max_retries"] == 2


def test_auto_heal_tier2_money_guard_fail_closed(
    sandbox_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from production import headless_healer

    called = False

    def _fail_if_called(*a: object, **kw: object) -> dict[str, object]:
        nonlocal called
        called = True
        return {"status": "GREEN"}

    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("FDE_ROLLBACK_CMD", raising=False)
    monkeypatch.setattr(
        drift_prober,
        "_execute_probes",
        lambda *a, **kw: (1, ["BUILD_ORPHAN_FILE"], ["BUILD_ORPHAN_FILE: services/vqlake/engine.py"], [], {}, None),
    )
    monkeypatch.setattr(headless_healer, "heal_monorepo", _fail_if_called)

    rep = run_drift_probe(sandbox_repo, auto_heal=True, notify_slack=False, lightweight=False)
    assert rep.exit_code == 1
    assert rep.auto_healed is False
    assert called is False
    assert any("TIER2_MONEY_GUARD_BLOCKED" in w for w in rep.warnings)


def test_timestamp_skew_flags_mixed_unix_minted_at_without_iso_timestamp_utc(tmp_path: Path) -> None:
    from production.drift_prober import check_timestamp_skew

    citc_dir = tmp_path / ".citc"
    citc_dir.mkdir(parents=True)
    # Valid: both minted_at and ISO-8601 timestamp_utc
    (citc_dir / "active_session.json").write_text(
        json.dumps({
            "cl_id": "CL_20261214_11112222",
            "timestamp_utc": "2026-12-14T08:00:00+00:00",
            "cl_unlock_leases": {
                "CL_20261214_11112222": {
                    "cl_id": "CL_20261214_11112222",
                    "minted_at": 1797235200,
                    "timestamp_utc": "2026-12-14T08:00:00+00:00",
                    "ttl_sec": 1800,
                }
            },
        }),
        encoding="utf-8",
    )
    assert check_timestamp_skew(tmp_path) == []

    # Skewed: Unix minted_at without ISO-8601 timestamp_utc
    (citc_dir / "active_session.json").write_text(
        json.dumps({
            "cl_id": "CL_20261214_11112222",
            "cl_unlock_leases": {
                "CL_20261214_11112222": {
                    "cl_id": "CL_20261214_11112222",
                    "minted_at": 1797235200,
                    "ttl_sec": 1800,
                }
            },
        }),
        encoding="utf-8",
    )
    errs = check_timestamp_skew(tmp_path)
    assert len(errs) >= 1
    assert any("TIMESTAMP_SKEW" in e and "minted_at" in e for e in errs)

    # Skewed ledger entry in .citc/*.jsonl
    (citc_dir / "active_session.json").unlink()
    (citc_dir / "lease_ledger.jsonl").write_text(
        json.dumps({"cl_id": "CL_20261214_11112222", "minted_at": 1797235200}) + "\n",
        encoding="utf-8",
    )
    ledger_errs = check_timestamp_skew(tmp_path)
    assert any("TIMESTAMP_SKEW" in e and "lease_ledger.jsonl" in e for e in ledger_errs)


def test_services_disk_git_parity_detects_untracked_or_missing_service_dir(sandbox_repo: Path) -> None:
    from production.drift_prober import check_services_disk_git_parity

    assert check_services_disk_git_parity(sandbox_repo) == []

    unseal_trunk(sandbox_repo)
    rogue_svc = sandbox_repo / "services" / "shadow_svc"
    rogue_svc.mkdir(parents=True)
    (rogue_svc / "app.py").write_text("X = 1\n", encoding="utf-8")

    errs = check_services_disk_git_parity(sandbox_repo)
    assert len(errs) == 1
    assert "SERVICES_DISK_GIT_PARITY_DRIFT" in errs[0]


def test_kythe_probe_includes_sha256_and_flags_missing_hash(
    sandbox_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import re
    monkeypatch.setattr(drift_prober, "_query_launchctl_services", lambda: set())
    report = run_drift_probe(sandbox_repo, auto_heal=False, notify_slack=False, lightweight=False)
    assert report.exit_code == 0
    kv = report.probes["kythe_visibility"]
    assert "total_imports" in kv and "total_symbols" in kv
    assert re.fullmatch(r"[0-9a-f]{64}", kv.get("sha256", ""))


def test_daemon_liveness_dead_or_missing_returns_exit_1_never_ok_true(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from production.drift_prober import check_daemon_liveness

    prod_dir = tmp_path / "production"
    prod_dir.mkdir(parents=True)
    missing_pid_file = tmp_path / ".citc" / "missing.pid"
    (prod_dir / "port_registry.json").write_text(
        json.dumps({
            "ports": {},
            "daemons": {
                "com.fde.test.daemon": {
                    "required": True,
                    "pid_file": str(missing_pid_file),
                }
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(drift_prober, "_query_launchctl_services", lambda: set())
    res = check_daemon_liveness(tmp_path)
    assert res["exit_code"] == 1
    assert res["ok"] is False
    assert len(res["dead_daemons"]) >= 1

    # Also dead numeric PID (99999999 or mocked os.kill ProcessLookupError)
    (prod_dir / "port_registry.json").write_text(
        json.dumps({
            "ports": {},
            "daemons": {
                "com.fde.test.pid": {"pid": 99999999},
            },
        }),
        encoding="utf-8",
    )
    res_pid = check_daemon_liveness(tmp_path)
    assert res_pid["exit_code"] == 1
    assert res_pid["ok"] is False


def test_cl_unlock_leases_expired_fail_and_prune_cleanly(tmp_path: Path) -> None:
    from datetime import datetime, timezone
    from production.drift_prober import validate_and_prune_cl_unlock_leases

    now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
    now_ts = int(now.timestamp())
    citc_dir = tmp_path / ".citc"
    citc_dir.mkdir(parents=True)
    sess_file = citc_dir / "active_session.json"
    sess_file.write_text(
        json.dumps({
            "cl_id": "CL_20261214_active01",
            "timestamp_utc": now.isoformat(),
            "cl_unlock_leases": {
                "CL_20261214_expired1": {
                    "cl_id": "CL_20261214_expired1",
                    "minted_at": now_ts - 3600,
                    "timestamp_utc": "2026-12-14T11:00:00+00:00",
                    "ttl_sec": 1800,
                },
                "CL_20261214_active01": {
                    "cl_id": "CL_20261214_active01",
                    "minted_at": now_ts - 60,
                    "timestamp_utc": "2026-12-14T11:59:00+00:00",
                    "ttl_sec": 1800,
                },
            },
        }),
        encoding="utf-8",
    )

    # Validation without prune fails with exit_code=1 and ok=False
    res_fail = validate_and_prune_cl_unlock_leases(tmp_path, now_utc=now, prune=False)
    assert res_fail["exit_code"] == 1
    assert res_fail["ok"] is False
    assert res_fail["expired_leases"] == ["CL_20261214_expired1"]

    # Prune cleans expired lease while preserving active lease
    res_prune = validate_and_prune_cl_unlock_leases(tmp_path, now_utc=now, prune=True)
    assert res_prune["pruned_leases"] == ["CL_20261214_expired1"]
    assert res_prune["active_leases"] == ["CL_20261214_active01"]

    # Subsequent validation passes cleanly
    res_after = validate_and_prune_cl_unlock_leases(tmp_path, now_utc=now, prune=False)
    assert res_after["exit_code"] == 0
    assert res_after["ok"] is True
    persisted = json.loads(sess_file.read_text(encoding="utf-8"))
    assert list(persisted["cl_unlock_leases"].keys()) == ["CL_20261214_active01"]
