"""Hermetic TDD unit tests for production.artifact_gates."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from production.artifact_gates import (
    check_broken_symlinks,
    check_zero_byte_artifacts,
    emit_gate_receipt,
    quarantine_artifact,
    scrub_pii,
    single_writer_lock,
)


def test_zero_byte_artifacts_gate(tmp_path: Path) -> None:
    good = tmp_path / "good.txt"
    good.write_text("ok", encoding="utf-8")
    init_py = tmp_path / "__init__.py"
    init_py.write_text("", encoding="utf-8")
    gitkeep = tmp_path / ".gitkeep"
    gitkeep.write_text("", encoding="utf-8")
    empty = tmp_path / "empty.json"
    empty.write_text("", encoding="utf-8")
    missing = tmp_path / "does_not_exist.txt"

    assert check_zero_byte_artifacts([good, init_py, gitkeep]) == []

    issues = check_zero_byte_artifacts([good, empty, missing])
    assert len(issues) == 2
    assert any("empty.json" in msg for msg in issues)
    assert any("does_not_exist.txt" in msg for msg in issues)


def test_broken_symlinks_gate(tmp_path: Path) -> None:
    target = tmp_path / "real.txt"
    target.write_text("data", encoding="utf-8")
    valid_link = tmp_path / "valid_link.txt"
    valid_link.symlink_to(target)

    assert check_broken_symlinks(tmp_path) == []

    dead_link = tmp_path / "dead_link.txt"
    dead_link.symlink_to(tmp_path / "missing_target.txt")

    issues = check_broken_symlinks(tmp_path)
    assert len(issues) == 1
    assert "dead_link.txt" in issues[0]
    assert check_broken_symlinks(tmp_path / "no_such_root") != []


def test_emit_gate_receipt_present_and_missing(tmp_path: Path) -> None:
    artifact = tmp_path / "artifact.bin"
    payload = b"deterministic-payload"
    artifact.write_bytes(payload)
    out_present = tmp_path / "receipts" / "present.json"

    receipt = emit_gate_receipt(artifact, 0, out_present)
    disk_data = json.loads(out_present.read_text(encoding="utf-8"))
    expected_hash = hashlib.sha256(payload).hexdigest()

    assert receipt == disk_data
    assert disk_data["file"] == str(artifact)
    assert disk_data["hash"] == expected_hash
    assert disk_data["exit_code"] == 0
    assert disk_data["timestamp_utc"].endswith("Z")

    out_missing = tmp_path / "receipts" / "missing.json"
    missing_data = emit_gate_receipt(tmp_path / "absent.bin", 1, out_missing)
    assert missing_data["hash"] == "MISSING"
    assert missing_data["exit_code"] == 1
    assert json.loads(out_missing.read_text(encoding="utf-8")) == missing_data


def test_single_writer_lock_contention_and_release(tmp_path: Path) -> None:
    lock_file = tmp_path / "locks" / "writer.lock"
    with single_writer_lock(lock_file):
        assert lock_file.exists()
        with pytest.raises(BlockingIOError):
            with single_writer_lock(lock_file):
                pass

    # Re-acquiring after clean exit must succeed.
    with single_writer_lock(lock_file):
        assert os.path.exists(lock_file)


def test_quarantine_artifact_atomic_move(tmp_path: Path) -> None:
    corrupt = tmp_path / "bad_state.json"
    corrupt.write_text("{corrupt", encoding="utf-8")
    q_dir = tmp_path / ".quarantine"

    dest = quarantine_artifact(corrupt, q_dir)
    assert not corrupt.exists()
    assert dest.exists()
    assert dest.parent == q_dir
    assert dest.name.endswith("_bad_state.json")
    assert dest.read_text(encoding="utf-8") == "{corrupt"

    with pytest.raises(FileNotFoundError):
        quarantine_artifact(tmp_path / "missing.json", q_dir)


def test_scrub_pii_redacts_secrets_and_preserves_safe_text() -> None:
    slack = "xoxb-" + "1234567890-abcdef"
    slack_user = "xoxp-" + "9988776655-ghijkl"
    aws = "AKIA" + "IOSFODNN7EXAMPLE"
    gcp = "AIza" + "SyDummyKey1234567890123456789012345"
    gh = "ghp_" + "A1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6Q7R8"
    openai = "sk-" + "projTestKey1234567890abcd"
    email = "alice.bob@example.com"
    phone = "9876543210"

    raw = (
        f"slack={slack} user={slack_user} aws={aws} gcp={gcp} "
        f"gh={gh} openai={openai} email={email} phone={phone} status=OK"
    )
    cleaned = scrub_pii(raw)

    for secret in (slack, slack_user, aws, gcp, gh, openai, email, phone):
        assert secret not in cleaned
    assert cleaned.count("[REDACTED]") == 8
    assert "status=OK" in cleaned
    assert scrub_pii("clean log line code=200") == "clean log line code=200"


def test_presubmit_check_artifact_and_symlink_gate(tmp_path: Path) -> None:
    import PRESUBMIT

    (tmp_path / "good.py").write_text("x = 1\n", encoding="utf-8")
    for excluded in (".git", ".citc", ".quarantine", "node_modules"):
        d = tmp_path / excluded
        d.mkdir()
        (d / "dead_link").symlink_to(tmp_path / f"missing_{excluded}")

    assert PRESUBMIT.CheckArtifactAndSymlinkGate(str(tmp_path)) == []

    (tmp_path / "empty.json").write_text("", encoding="utf-8")
    (tmp_path / "dead_root_link").symlink_to(tmp_path / "missing_target")
    issues = PRESUBMIT.CheckArtifactAndSymlinkGate(str(tmp_path))
    assert len(issues) == 2
    assert any("dead_root_link" in msg for msg in issues)
    assert any("empty.json" in msg for msg in issues)

