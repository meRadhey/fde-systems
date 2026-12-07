#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit tests for Rapid Push-on-Green Canary Release Train."""

import json
from pathlib import Path
import socket
import pytest

from production.rapid import (
    list_deployable_services,
    run_canary_pipeline,
)


def _create_minimal_repo(tmp_path: Path, service_name: str, registry_content: str) -> Path:
    """Creates a minimal repo layout with a valid hermetic service for isolated canary tests."""
    svc_dir = tmp_path / "services" / service_name
    svc_dir.mkdir(parents=True, exist_ok=True)
    (svc_dir / "BUILD.bazel").write_text('load("@rules_python//python:defs.bzl", "py_test")\n', encoding="utf-8")
    (svc_dir / "OWNERS").write_text("vishaltuli\n", encoding="utf-8")
    (svc_dir / f"{service_name}_test.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    prod_dir = tmp_path / "production"
    prod_dir.mkdir(parents=True, exist_ok=True)
    (prod_dir / "port_registry.json").write_text(registry_content, encoding="utf-8")
    return tmp_path


def test_list_deployable_services():
    services = list_deployable_services()
    assert len(services) > 0
    assert "vqlake" in services
    assert "botmart" in services


def test_canary_pipeline_clean_pass(tmp_path: Path):
    repo = _create_minimal_repo(tmp_path, "vqlake", json.dumps({"ports": {}}))
    receipt = run_canary_pipeline(
        "vqlake",
        repo_root=repo,
        probe_fn=lambda _svc, _port: (True, "OK"),
    )
    assert receipt.service == "vqlake"
    assert receipt.passed is True
    assert receipt.action_taken == "PROMOTED_TO_PRODUCTION"
    assert len(receipt.valves) == 4
    for v in receipt.valves:
        assert v.status == "PASS"


def test_canary_pipeline_rollback_on_failed_probe(tmp_path: Path):
    repo = _create_minimal_repo(tmp_path, "vqlake", json.dumps({"ports": {}}))
    receipt = run_canary_pipeline(
        "vqlake",
        repo_root=repo,
        probe_fn=lambda _svc, _port: (False, "Connection refused"),
    )
    assert receipt.passed is False
    assert receipt.action_taken == "ROLLED_BACK"
    failed_valves = [v for v in receipt.valves if v.status == "FAIL"]
    assert len(failed_valves) == 1
    assert "Valve 4" in failed_valves[0].name
    assert "Connection refused" in failed_valves[0].details


def test_canary_pipeline_corrupt_port_registry(tmp_path: Path):
    repo = _create_minimal_repo(tmp_path, "demosvc", "{invalid json")
    receipt = run_canary_pipeline("demosvc", repo_root=repo)
    assert receipt.passed is False
    assert receipt.action_taken == "ROLLED_BACK"
    valve3 = [v for v in receipt.valves if "Valve 3" in v.name][0]
    assert valve3.status == "FAIL"


def test_canary_pipeline_tcp_probe_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    registry = json.dumps(
        {
            "ports": {
                "59999": {
                    "service": "demosvc",
                    "protocol": "tcp",
                    "description": "Test service TCP port",
                }
            }
        }
    )
    repo = _create_minimal_repo(tmp_path, "demosvc", registry)

    def _fail_connect(*_args, **_kwargs):
        raise ConnectionRefusedError("Connection refused")

    monkeypatch.setattr(socket, "create_connection", _fail_connect)

    receipt = run_canary_pipeline("demosvc", repo_root=repo)
    assert receipt.passed is False
    assert receipt.action_taken == "ROLLED_BACK"
    valve4 = [v for v in receipt.valves if "Valve 4" in v.name][0]
    assert valve4.status == "FAIL"
    assert "127.0.0.1:59999" in valve4.details


def test_canary_pipeline_missing_service():
    receipt = run_canary_pipeline("nonexistent_service_xyz")
    assert receipt.passed is False
    assert receipt.action_taken == "ROLLED_BACK"
    assert receipt.valves[0].status == "FAIL"
