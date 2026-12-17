"""Card 1: topology layer direction gate ke hermetic tests."""

import json
from pathlib import Path

import PRESUBMIT

ROOT = Path(__file__).resolve().parent.parent


def test_aaj_ki_violations_baseline_se_match():
    baseline = set(json.loads((ROOT / "topology_baseline.json").read_text())["violations"])
    assert set(PRESUBMIT.find_topology_violations(ROOT)) == baseline
    assert PRESUBMIT.CheckLayerDirection(ROOT) == []


def test_naya_ulta_teer_pakda_jaaye(tmp_path):
    (tmp_path / "base").mkdir()
    (tmp_path / "base" / "BUILD.bazel").write_text('deps = ["//production:lib"]\n')
    (tmp_path / "topology_baseline.json").write_text('{"violations": []}')
    errors = PRESUBMIT.CheckLayerDirection(tmp_path)
    assert len(errors) == 1
    assert "base -> production" in errors[0]


def test_neeche_ka_teer_ok(tmp_path):
    (tmp_path / "services" / "x").mkdir(parents=True)
    (tmp_path / "services" / "x" / "BUILD.bazel").write_text('deps = ["//base:lib"]\n')
    (tmp_path / "topology_baseline.json").write_text('{"violations": []}')
    assert PRESUBMIT.CheckLayerDirection(tmp_path) == []
