# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for Triad Micro-Agent Registry and Execution Primitives."""

from pathlib import Path
import pytest

from base.agents import (
    TRIAD_REGISTRY,
    get_triad_agent,
    list_triad_agents,
    verify_triad_agent,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_list_triad_agents_count_and_names():
    agents = list_triad_agents()
    assert len(agents) == 15

    expected_names = {
        "vqlake-schema-agent",
        "vqlake-ledger-agent",
        "vqlake-zoho-agent",
        "botmart-intent-agent",
        "botmart-sink-agent",
        "botmart-cdp-agent",
        "idfc-dossier-agent",
        "idfc-fsm-agent",
        "idfc-dispatch-agent",
        "portfolio-schema-agent",
        "portfolio-valuation-agent",
        "portfolio-sync-agent",
        "lifeops-schema-agent",
        "lifeops-engine-agent",
        "lifeops-dispatch-agent",
    }
    registered_names = {a.name for a in agents}
    assert registered_names == expected_names


def test_triad_agent_manifests_exist_on_disk():
    for agent in list_triad_agents():
        manifest_path = REPO_ROOT / agent.manifest_rel_path
        assert manifest_path.exists(), f"Manifest missing for {agent.name}: {manifest_path}"
        content = manifest_path.read_text(encoding="utf-8")
        assert f"name: {agent.name}" in content
        assert "## 🏛️ Scope & Boundary Law" in content
        assert "## ⚖️ Non-Negotiable Invariants" in content


def test_get_triad_agent():
    schema_agent = get_triad_agent("vqlake-schema-agent")
    assert schema_agent is not None
    assert schema_agent.service == "//services/vqlake"
    assert "models.py" in schema_agent.target_files[0]
    assert "/rg" in schema_agent.bound_tools
    assert any("qty * rate == amount" in inv for inv in schema_agent.invariants)

    # Unknown agent
    assert get_triad_agent("nonexistent-agent") is None


def test_verify_triad_agent_execution(monkeypatch):
    # Hermetic execution of vqlake agent test suite
    import subprocess
    from types import SimpleNamespace
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout="", stderr=""))
    ret = verify_triad_agent("vqlake-schema-agent", repo_root=REPO_ROOT)
    assert ret == 0

    # Unknown agent failure
    ret_unknown = verify_triad_agent("nonexistent-agent", repo_root=REPO_ROOT)
    assert ret_unknown == 1
