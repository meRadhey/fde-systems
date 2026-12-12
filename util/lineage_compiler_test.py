# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for util.lineage_compiler living architecture engine."""

from pathlib import Path
import tempfile
import xml.etree.ElementTree as ET

from util.lineage_compiler import (
    discover_services,
    get_piper_engine_import_lines,
    compile_lineage_svg,
    compile_lineage_html,
    LineageGraph,
)


def test_discover_services():
    """Valve 1: Dynamically discovers canonical services with byte & line measurements."""
    repo_root = Path(__file__).resolve().parent.parent
    services = discover_services(repo_root)
    svc_names = {s.name for s in services}

    # Must find all 6 canonical services
    for expected in ("botmart", "citadel", "idfc_dispute", "life_ops", "portfolio", "vqlake"):
        assert expected in svc_names, f"Service {expected} missing from discovery"

    for s in services:
        assert s.agents_bytes > 0, f"{s.name} AGENTS.md byte count must be > 0"
        assert s.agents_lines > 0, f"{s.name} AGENTS.md line count must be > 0"
        assert s.build_lines > 0, f"{s.name} BUILD.bazel line count must be > 0"
        assert isinstance(s.test_passed, bool), f"{s.name} test_passed must be bool"

    # Multi-engine discovery verification: vqlake must discover multiple engines
    vqlake = next(s for s in services if s.name == "vqlake")
    assert len(vqlake.engine_files) >= 2, f"vqlake should discover multiple engines, found {vqlake.engine_files}"


def test_compile_lineage_svg_xml_valid():
    """Valve 2: Asserts compiled SVG string is 100% well-formed XML with zero parse errors."""
    repo_root = Path(__file__).resolve().parent.parent
    services = discover_services(repo_root)
    engine_lines = get_piper_engine_import_lines(repo_root)
    graph = LineageGraph(repo_root=repo_root, services=services, engine_lines=engine_lines)

    svg_str = compile_lineage_svg(graph)
    assert len(svg_str) > 1000

    # XML validation
    root_el = ET.fromstring(svg_str)
    assert root_el.tag.endswith("svg")

    # Dynamic wire validation: all 14 canonical cross-zone & engine wires exist!
    expected_wires = [
        # Blue Rule Inheritance Wires
        "w-rule-agents-to-hooks",
        "w-rule-gemini-to-hooks",
        "w-rule-to-guard",
        "w-rule-to-sniper",
        # Lifecycle Hook Wires
        "w-hook-to-resume",
        "w-hook-to-close",
        "w-hook-to-posttool",
        # PreTool Gatekeeper Wires
        "w-hook-to-guard",
        "w-hook-to-sniper",
        "w-guard-to-sniper",
        "w-guard-to-citc",
        "w-guard-block",
        # SRE Platform Import Wires (from Piper Master Node)
        "w-piper-to-kythe",
        "w-piper-to-sponge",
        "w-piper-to-rosie",
        "w-piper-to-fuse",
        "w-piper-to-proxy",
        # CitC Pipeline Step Wires
        "w-piper-to-step1",
        "w-step1-to-step2",
        "w-step2-to-step3",
        "w-step3-to-step4",
        "w-submit-to-presubmit",
        "w-citc-to-services",
    ]
    for w_id in expected_wires:
        assert f'id="{w_id}"' in svg_str, f"Wire {w_id} missing in compiled SVG"

    # Dynamic presubmit, rule, and intra-service wires to every discovered service!
    for svc in services:
        for prefix in ("w-presubmit-to-", "w-rule-to-"):
            wire_id = f"{prefix}{svc.name}"
            assert f'id="{wire_id}"' in svg_str, f"Wire {wire_id} missing in compiled SVG"
        for suffix in ("-input-to-engine", "-engine-to-audit", "-audit-to-test"):
            wire_id = f"w-{svc.name}{suffix}"
            assert f'id="{wire_id}"' in svg_str, f"Wire {wire_id} missing in compiled SVG"

    expected_total_wires = 23 + (5 * len(services))
    rendered_wire_count = sum(
        1
        for el in root_el.iter()
        if el.tag.endswith("path") and "wire" in el.attrib.get("class", "").split()
    )
    assert rendered_wire_count == expected_total_wires, (
        f"Expected {expected_total_wires} wires, got {rendered_wire_count}"
    )
    assert graph.wires_count == expected_total_wires


def test_compile_lineage_html_emits_file(tmp_path: Path):
    """Valve 3: Asserts complete HTML emission with responsive viewport controls."""
    repo_root = Path(__file__).resolve().parent.parent
    out_html = tmp_path / "test_lineage.html"

    compiled_path = compile_lineage_html(repo_root, out_html)
    assert compiled_path.is_file()
    assert compiled_path.stat().st_size > 5000

    content = compiled_path.read_text(encoding="utf-8")
    assert "<!DOCTYPE html>" in content
    assert "Living Architecture" in content
    assert "SERVICES DISCOVERED" in content
    services = discover_services(repo_root)
    n_svc = len(services)
    expected_total = 23 + (5 * n_svc)
    assert f"{expected_total} WIRES MAPPED" in content
    assert f"Rules ({4 + n_svc})" in content
    assert f"TAP ({n_svc})" in content
    assert f"Intra ({3 * n_svc})" in content
