#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit and negative tests for production.progressive_rollout."""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

from production.progressive_rollout import (
    PROGRESSIVE_STAGES,
    ProgressiveRolloutController,
    main,
    run_progressive_rollout,
)

VALID_DIGEST = "sha256:" + "a" * 64


def _healthy_metrics() -> Dict[str, Dict[str, Any]]:
    base_err = [0.001 + (i % 3) * 0.0002 for i in range(25)]
    base_lat = [20.0 + (i % 5) * 0.5 for i in range(25)]
    return {
        "error_rate": {
            "baseline_samples": base_err,
            "canary_samples": base_err,
            "direction": "LOWER_IS_BETTER",
            "critical": True,
            "weight": 2.0,
            "max_regression_pct": 10.0,
        },
        "p95_latency_ms": {
            "baseline_samples": base_lat,
            "canary_samples": base_lat,
            "direction": "LOWER_IS_BETTER",
            "critical": True,
            "weight": 1.0,
            "max_regression_pct": 15.0,
        },
    }


def _spiking_metrics() -> Dict[str, Dict[str, Any]]:
    base_err = [0.001 + (i % 3) * 0.0001 for i in range(25)]
    spike_err = [0.18 + (i % 4) * 0.01 for i in range(25)]
    base_lat = [20.0 + (i % 5) * 0.5 for i in range(25)]
    return {
        "error_rate": {
            "baseline_samples": base_err,
            "canary_samples": spike_err,
            "direction": "LOWER_IS_BETTER",
            "critical": True,
            "weight": 2.0,
            "max_regression_pct": 10.0,
        },
        "p95_latency_ms": {
            "baseline_samples": base_lat,
            "canary_samples": base_lat,
            "direction": "LOWER_IS_BETTER",
            "critical": True,
            "weight": 1.0,
            "max_regression_pct": 15.0,
        },
    }


def _ledger() -> List[Dict[str, Any]]:
    return [
        {
            "release_id": "v1.0.0",
            "artifact_digest": VALID_DIGEST,
            "status": "VERIFIED_HEALTHY",
        }
    ]


def test_progressive_rollout_completes_1_5_25_100():
    stage_metrics = {stage: _healthy_metrics() for stage in PROGRESSIVE_STAGES}
    report = ProgressiveRolloutController().run(
        service="vqlake",
        current_release="v1.0.0",
        target_release="v1.1.0",
        stage_metrics=stage_metrics,
        release_ledger=_ledger(),
        schema_migrations=[{"operation": "ADD_FIELD", "target": "invoice.note"}],
    )
    assert report.passed is True
    assert report.exit_code == 0
    assert report.status == "COMPLETED"
    assert report.final_stage == "100%"
    assert report.final_traffic_pct == 100
    assert report.rollback_triggered is False
    assert [t.stage for t in report.transitions] == ["1%", "5%", "25%", "100%"]
    assert [t.next_stage for t in report.transitions] == ["5%", "25%", "100%", "COMPLETED"]


def test_progressive_rollout_triggers_rollback_on_error_spike():
    stage_metrics = {
        "1%": _healthy_metrics(),
        "5%": _spiking_metrics(),
        "25%": _healthy_metrics(),
        "100%": _healthy_metrics(),
    }
    report = ProgressiveRolloutController().run(
        service="vqlake",
        current_release="v1.0.0",
        target_release="v1.1.0",
        stage_metrics=stage_metrics,
        release_ledger=_ledger(),
    )
    assert report.passed is False
    assert report.exit_code == 1
    assert report.status == "ROLLED_BACK"
    assert report.rollback_triggered is True
    assert report.final_traffic_pct == 0
    assert report.rollback_report is not None
    assert report.rollback_report["n_minus_1_verified"] is True
    assert [t.stage for t in report.transitions] == ["1%", "5%"]
    assert report.transitions[-1].decision == "ROLLED_BACK"
    assert "error_rate" in report.transitions[-1].critical_failures


def test_progressive_rollout_aborts_on_missing_n_minus_1_or_destructive_migration():
    report = ProgressiveRolloutController().run(
        service="vqlake",
        current_release="v1.0.0",
        target_release="v1.1.0",
        stage_metrics={"1%": _healthy_metrics()},
        release_ledger=[],
        schema_migrations=[{"operation": "DROP_COLUMN", "target": "invoices.amount"}],
    )
    assert report.passed is False
    assert report.exit_code == 1
    assert report.status == "ABORTED"
    assert report.final_traffic_pct == 0


def test_progressive_rollout_cli_json(capsys):
    spec = {
        "service": "botmart",
        "current_release": "v1.0.0",
        "target_release": "v1.1.0",
        "stage_metrics": {s: _healthy_metrics() for s in PROGRESSIVE_STAGES},
        "release_ledger": _ledger(),
    }
    code = main(["--spec", json.dumps(spec), "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "COMPLETED"
    assert payload["final_traffic_pct"] == 100
    assert run_progressive_rollout(spec).exit_code == 0
    assert main(["--spec", "{bad"]) == 2
