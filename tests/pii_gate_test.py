"""Scoped tests for PRESUBMIT.py permanent PII & Secret Blocker Gate."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

import base.keychain_vault as keychain_vault
from PRESUBMIT import CheckPIIAndSecretGate, enforce_pii_and_secret_gate
from production.github_sync import sync_public_github_snapshot


def _init_git_repo(tmp_path: Path) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=tmp_path, check=True, capture_output=True)


def test_pii_gate_passes_clean_placeholders(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    clean_file = tmp_path / "clean.py"
    clean_file.write_text(
        'TOKEN = "DUMMY_SLACK_TOKEN"\n'
        'IFSC = "TEST0000001"\n'
        'UPI = "test@exampleupi"\n'
        'HOME_DIR = "$HOME/Projects"\n'
    )
    subprocess.run(["git", "add", "clean.py"], cwd=tmp_path, check=True, capture_output=True)
    errors = CheckPIIAndSecretGate(str(tmp_path))
    assert errors == []


def test_pii_gate_blocks_secrets_and_pii(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    bad_file = tmp_path / "bad.py"
    bad_file.write_text(
        f'SLACK = "{"xoxb"}-1234567890-abcdef"\n'
        f'IFSC = "{"IDFB"}0040101"\n'
        f'UPI = "{"merchant"}@{"okhdfcbank"}"\n'
        f'PATH = "{"/Users/"}alice/Projects"\n'
    )
    subprocess.run(["git", "add", "bad.py"], cwd=tmp_path, check=True, capture_output=True)
    errors = CheckPIIAndSecretGate(str(tmp_path))
    assert len(errors) == 4
    joined = "\n".join(errors)
    assert "SLACK_TOKEN" in joined
    assert "IFSC_CODE" in joined
    assert "UPI_ID" in joined
    assert "MACHINE_USER_PATH" in joined
    assert "1234567890-abcdef" not in joined


def test_pii_gate_blocks_stray_root_users_dir(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    clean_file = tmp_path / "clean.py"
    clean_file.write_text('OK = "clean"\n', encoding="utf-8")
    subprocess.run(["git", "add", "clean.py"], cwd=tmp_path, check=True, capture_output=True)

    assert CheckPIIAndSecretGate(str(tmp_path)) == []

    (tmp_path / "Users").mkdir()
    errors = CheckPIIAndSecretGate(str(tmp_path))
    assert errors == [
        "PII_SECRET_BLOCKED [LEAKED_ROOT_USERS_DIR] stray top-level Users/ directory detected in workspace root"
    ]


def test_pii_gate_blocks_push_and_logs_audit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_repo = tmp_path / "local"
    bare_remote = tmp_path / "public.git"
    local_repo.mkdir()
    bare_remote.mkdir()

    subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "master"], cwd=local_repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "sre@example.com"], cwd=local_repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "SRE Test"], cwd=local_repo, check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "public", str(bare_remote)], cwd=local_repo, check=True, capture_output=True)

    leaked_file = local_repo / "leaked_config.py"
    leaked_file.write_text(f'SLACK = "{"xoxb"}-9876543210-secretleak"\n', encoding="utf-8")
    subprocess.run(["git", "add", "leaked_config.py"], cwd=local_repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "leak secret"], cwd=local_repo, check=True, capture_output=True)

    keychain_calls: list[list[str]] = []

    def fake_security_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        keychain_calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(keychain_vault, "_default_runner", fake_security_runner)

    # 1. Deterministic Exit-1 block via enforce_pii_and_secret_gate + CLI subprocess
    exit_code = enforce_pii_and_secret_gate(str(local_repo))
    assert exit_code == 1

    presubmit_path = Path(__file__).resolve().parent.parent / "PRESUBMIT.py"
    cli_res = subprocess.run(
        [sys.executable, str(presubmit_path), "--pii-only", "--workspace", str(local_repo)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli_res.returncode == 1
    assert "PII_SECRET_BLOCKED [SLACK_TOKEN]" in cli_res.stderr
    assert "9876543210-secretleak" not in cli_res.stderr

    # 2. Keychain / secret-rotation hook invoked deterministically
    assert len(keychain_calls) >= 1
    assert any(
        "add-generic-password" in cmd and "com.fde.piper.ROTATION_REQUIRED_SLACK_TOKEN" in cmd
        for cmd in keychain_calls
    )

    # 3. .citc/pii_gate_audit.jsonl recorded with redaction & rotation receipt
    pii_audit_file = local_repo / ".citc" / "pii_gate_audit.jsonl"
    assert pii_audit_file.is_file()
    pii_audit_raw = pii_audit_file.read_text(encoding="utf-8")
    assert "9876543210-secretleak" not in pii_audit_raw
    pii_entries = [json.loads(line) for line in pii_audit_raw.splitlines() if line.strip()]
    assert len(pii_entries) >= 2
    first_entry = pii_entries[0]
    assert first_entry["event"] == "PII_GATE_BLOCKED"
    assert first_entry["exit_code"] == 1
    assert first_entry["rotation_hook_invoked"] is True
    assert first_entry["rotation_receipts"][0]["status"] == "ROTATION_QUEUED"
    assert any("SLACK_TOKEN" in item for item in first_entry["findings"])
    assert pii_entries[1]["rotation_receipts"][0]["status"] == "DRY_RUN_PYTEST"

    # 4. Push gate (sync_public_github_snapshot) blocks push & writes .citc/healer_crash_audit.jsonl
    with pytest.raises(RuntimeError, match="PII/Secret gate blocked push"):
        sync_public_github_snapshot(
            repo_root=local_repo,
            cl_id="CL_PII_LEAK_PUSH",
            allow_in_pytest=True,
        )

    ls_remote = subprocess.run(
        ["git", "ls-remote", str(bare_remote), "refs/heads/main"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert ls_remote.stdout.strip() == ""

    crash_audit_file = local_repo / ".citc" / "healer_crash_audit.jsonl"
    assert crash_audit_file.is_file()
    crash_entry = json.loads(crash_audit_file.read_text(encoding="utf-8").splitlines()[-1])
    assert crash_entry["event"] == "CRITICAL: GITHUB_SYNC_FAILED"
    assert crash_entry["cl_id"] == "CL_PII_LEAK_PUSH"
