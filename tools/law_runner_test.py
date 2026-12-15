"""Hermetic unit tests for tools/law_runner.py."""

from __future__ import annotations

from pathlib import Path
import pytest

from tools.law_runner import (
    check_image_uri_digest,
    cmd_assert,
    cmd_freeze,
    cmd_pin,
    cmd_receipt,
)


def test_rejects_latest_image_uri() -> None:
    with pytest.raises(ValueError, match=":latest"):
        check_image_uri_digest("asia-south1-docker.pkg.dev/p/r/svc:latest")
    assert cmd_assert("asia-south1-docker.pkg.dev/p/r/svc:latest") == 1


def test_rejects_missing_sha256_digest() -> None:
    with pytest.raises(ValueError, match="@sha256:"):
        check_image_uri_digest("asia-south1-docker.pkg.dev/p/r/svc:v1")
    assert cmd_assert("asia-south1-docker.pkg.dev/p/r/svc:v1") == 1


def test_accepts_sha256_digest() -> None:
    uri = "asia-south1-docker.pkg.dev/p/r/svc@sha256:" + ("a" * 64)
    check_image_uri_digest(uri)
    assert cmd_assert(uri) == 0


def test_freeze_blocks_unfrozen_file() -> None:
    assert cmd_freeze(["a.py"], ["a.py", "b.py"]) == 1
    assert cmd_freeze(["a.py", "b.py"], ["a.py"]) == 0


def test_pin_and_receipt(tmp_path: Path) -> None:
    f = tmp_path / "sample.txt"
    f.write_text("ok", encoding="utf-8")
    assert cmd_pin(tmp_path, ["sample.txt"]) == 0
    assert cmd_pin(tmp_path, ["missing.txt"]) == 1
    rcpt = tmp_path / "receipt.json"
    assert cmd_receipt(rcpt, {"status": "PASS"}) == 0
    assert rcpt.exists()
