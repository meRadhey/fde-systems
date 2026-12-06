"""Scoped tests for PRESUBMIT.py permanent PII & Secret Blocker Gate."""

import subprocess
from pathlib import Path

from PRESUBMIT import CheckPIIAndSecretGate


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
