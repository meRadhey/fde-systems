"""Tests for production.tool_proxy path sink lock."""

from __future__ import annotations

from pathlib import Path
import pytest

from production.tool_proxy import get_mpa_ledger_path


def test_get_mpa_ledger_path_never_creates_relative_users_tree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError):
        get_mpa_ledger_path("Users/alice/Projects/FDE-Systems")
    assert not (tmp_path / "Users").exists()
