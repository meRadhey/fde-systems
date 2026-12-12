#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Deterministic Cross-Service & g3doc Runbook Parity Validator.

Verifies that every service under services/ has synchronized:
  - rollout_spec.json (stages=[1, 5, 25, 100], max_retries<=2, progressive_rollout gate)
  - slo.json (valid SLOSpec via base.slo_budget.load_slo_spec + canonical archetype)
  - AGENTS.md (//services/<svc> + cost_receipt contract)
  - GEMINI.md (//services/<svc> + respectful "Aap" + Latin script only)
  - g3doc/<svc>_master_runbook_sre_architecture.md (exported, linked, archetype-aligned,
    documents all slo.json targets & metrics, and cross-references rollout_spec.json,
    slo.json, AGENTS.md, GEMINI.md, CONTEXT.md with zero dead paths/symbols).

Exit Codes:
  0: Full cross-service & g3doc parity verified.
  1: Policy, schema, cross-reference, or runbook parity breach.
  2: Fail-closed error (missing repo_root, corrupt JSON, or Starlark syntax error).
"""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
import re
import sys
from typing import Any, List, Literal, Optional, Set, Tuple

from pydantic import BaseModel, Field

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from base.slo_budget import load_slo_spec
from production.runtime_guards import evaluate_runbook_code_drift

REQUIRED_SERVICE_FILES: Tuple[str, ...] = (
    "BUILD.bazel",
    "OWNERS",
    "AGENTS.md",
    "GEMINI.md",
    "slo.json",
    "CONTEXT.md",
    "rollout_spec.json",
)
VALID_ARCHETYPES: frozenset[str] = frozenset(
    {
        "A: Data/Funnel",
        "B: Signal/Pattern Engine",
        "C: Transactional Core",
        "D: 3D Web/Asset Pipeline",
    }
)
_DEVANAGARI_RE = re.compile(r"[\u0900-\u097f]")
_SYNC_BLOCK_RE = re.compile(
    r"<!-- (?:LIFEOPS_)?NOTEBOOK_(?:DRIVE_)?SYNC_START -->[\s\S]*?<!-- (?:LIFEOPS_)?NOTEBOOK_(?:DRIVE_)?SYNC_END -->",
    re.MULTILINE,
)
_ARCHETYPE_LINE_RE = re.compile(r"^\s*>\s*\*\*(?:Archetype|Classification):\*\*(.+)$", re.MULTILINE)


class ParityReport(BaseModel):
    """Pydantic V2 parity verification receipt."""

    passed: bool
    exit_code: Literal[0, 1, 2]
    services_checked: List[str] = Field(default_factory=list)
    violations: List[str] = Field(default_factory=list)
    errors: List[str] = Field(default_factory=list)


def _extract_exports_files(build_path: Path) -> Tuple[Optional[List[str]], Optional[str]]:
    """Parses g3doc/BUILD.bazel using AST and returns strings inside exports_files([...])."""
    try:
        source = build_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(build_path))
    except (OSError, SyntaxError) as exc:
        return None, f"G3DOC_BUILD_SYNTAX: {build_path}: {exc}"

    exported: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "exports_files":
            for arg in node.args:
                if isinstance(arg, (ast.List, ast.Tuple)):
                    for elt in arg.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                            exported.append(elt.value)
    return exported, None


def _validate_rollout_spec(svc: str, rollout_path: Path, violations: List[str], errors: List[str]) -> None:
    try:
        raw = json.loads(rollout_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"CORRUPT_ROLLOUT_SPEC: services/{svc}/rollout_spec.json: {exc}")
        return

    if not isinstance(raw, dict):
        violations.append(f"ROLLOUT_SPEC_DRIFT: services/{svc}/rollout_spec.json must be a JSON object")
        return

    if raw.get("service") != svc:
        violations.append(
            f"ROLLOUT_SPEC_DRIFT: services/{svc}/rollout_spec.json service={raw.get('service')!r} != {svc!r}"
        )
    if raw.get("stages") != [1, 5, 25, 100]:
        violations.append(
            f"ROLLOUT_SPEC_DRIFT: services/{svc}/rollout_spec.json stages={raw.get('stages')!r} != [1, 5, 25, 100]"
        )
    max_retries = raw.get("max_retries")
    if not isinstance(max_retries, int) or isinstance(max_retries, bool) or not (1 <= max_retries <= 2):
        violations.append(
            f"ROLLOUT_SPEC_DRIFT: services/{svc}/rollout_spec.json max_retries={max_retries!r} must be 1..2"
        )
    canary_gate = str(raw.get("canary_gate") or "")
    expected_spec_ref = f"services/{svc}/rollout_spec.json"
    if "production.progressive_rollout" not in canary_gate or expected_spec_ref not in canary_gate:
        violations.append(
            f"ROLLOUT_SPEC_DRIFT: services/{svc}/rollout_spec.json canary_gate missing progressive_rollout or {expected_spec_ref}"
        )


def _validate_service_docs(
    svc: str,
    svc_dir: Path,
    violations: List[str],
) -> None:
    agents_text = (svc_dir / "AGENTS.md").read_text(encoding="utf-8")
    if f"//services/{svc}" not in agents_text:
        violations.append(f"AGENTS_PARITY_DRIFT: services/{svc}/AGENTS.md missing //services/{svc}")
    if "cost_receipt" not in agents_text:
        violations.append(f"AGENTS_PARITY_DRIFT: services/{svc}/AGENTS.md missing cost_receipt contract")

    gemini_text = (svc_dir / "GEMINI.md").read_text(encoding="utf-8")
    if f"//services/{svc}" not in gemini_text:
        violations.append(f"GEMINI_PARITY_DRIFT: services/{svc}/GEMINI.md missing //services/{svc}")
    if "Aap" not in gemini_text:
        violations.append(f"GEMINI_PARITY_DRIFT: services/{svc}/GEMINI.md missing respectful 'Aap' contract")
    if _DEVANAGARI_RE.search(gemini_text):
        violations.append(f"GEMINI_PARITY_DRIFT: services/{svc}/GEMINI.md contains banned Devanagari script")


def _validate_runbook_parity(
    svc: str,
    slo_data: dict[str, Any],
    slo_targets: list[Any],
    g3doc_dir: Path,
    exported_set: Set[str],
    index_text: str,
    violations: List[str],
) -> None:
    rb_name = f"{svc}_master_runbook_sre_architecture.md"
    rb_path = g3doc_dir / rb_name
    if not rb_path.is_file() or rb_path.stat().st_size == 0:
        violations.append(f"RUNBOOK_MISSING: g3doc/{rb_name} missing or empty")
        return

    if rb_name not in exported_set:
        violations.append(f"G3DOC_UNEXPORTED: g3doc/{rb_name} missing from g3doc/BUILD.bazel exports_files")
    if rb_name not in index_text:
        violations.append(f"G3DOC_UNLINKED: g3doc/{rb_name} missing from g3doc/index.md")

    rb_text = rb_path.read_text(encoding="utf-8")
    if f"//services/{svc}" not in rb_text:
        violations.append(f"RUNBOOK_CROSSREF_DRIFT: g3doc/{rb_name} missing //services/{svc}")

    required_refs = (
        f"services/{svc}/rollout_spec.json",
        f"services/{svc}/slo.json",
        f"services/{svc}/AGENTS.md",
        f"services/{svc}/GEMINI.md",
        f"services/{svc}/CONTEXT.md",
    )
    for ref in required_refs:
        if ref not in rb_text:
            violations.append(f"RUNBOOK_CROSSREF_DRIFT: g3doc/{rb_name} missing cross-reference '{ref}'")

    declared_archetype = str(slo_data.get("archetype") or "").strip()
    if declared_archetype:
        body_without_sync = _SYNC_BLOCK_RE.sub("", rb_text)
        for match in _ARCHETYPE_LINE_RE.finditer(body_without_sync):
            line_val = match.group(1)
            for candidate in VALID_ARCHETYPES:
                if candidate in line_val and candidate != declared_archetype:
                    violations.append(
                        f"ARCHETYPE_DRIFT: g3doc/{rb_name} declares '{candidate}' but services/{svc}/slo.json declares '{declared_archetype}'"
                    )
        if declared_archetype not in body_without_sync:
            violations.append(
                f"ARCHETYPE_DRIFT: g3doc/{rb_name} missing declared archetype '{declared_archetype}' from services/{svc}/slo.json"
            )

    for target in slo_targets:
        if target.name not in rb_text:
            violations.append(f"RUNBOOK_SLO_DRIFT: g3doc/{rb_name} missing SLO target '{target.name}'")
        if target.metric not in rb_text:
            violations.append(f"RUNBOOK_SLO_DRIFT: g3doc/{rb_name} missing SLO metric '{target.metric}'")


def validate_repo_parity(repo_root: str | Path) -> ParityReport:
    """Validates cross-service rollout/SLO/AGENTS/GEMINI/g3doc parity across repo_root."""
    root = Path(repo_root).resolve()
    services_dir = root / "services"
    g3doc_dir = root / "g3doc"
    if not root.is_dir() or not services_dir.is_dir() or not g3doc_dir.is_dir():
        return ParityReport(
            passed=False,
            exit_code=2,
            errors=[f"INVALID_REPO_ROOT: missing services/ or g3doc/ under {root}"],
        )

    violations: List[str] = []
    errors: List[str] = []

    build_file = g3doc_dir / "BUILD.bazel"
    index_file = g3doc_dir / "index.md"
    owners_file = g3doc_dir / "OWNERS"
    for req_name, req_path in (("BUILD.bazel", build_file), ("index.md", index_file), ("OWNERS", owners_file)):
        if not req_path.is_file() or req_path.stat().st_size == 0:
            violations.append(f"G3DOC_MISSING: g3doc/{req_name} missing or empty")

    exported_list: List[str] = []
    if build_file.is_file():
        parsed_exports, parse_err = _extract_exports_files(build_file)
        if parse_err:
            errors.append(parse_err)
        elif parsed_exports is not None:
            exported_list = parsed_exports
            for entry in exported_list:
                if entry == ".DS_Store" or entry.startswith("//"):
                    violations.append(
                        f"G3DOC_BUILD_INVALID_EXPORT: g3doc/BUILD.bazel exports_files contains invalid entry '{entry}'"
                    )

    exported_set = set(exported_list)
    index_text = index_file.read_text(encoding="utf-8") if index_file.is_file() else ""

    service_dirs = [
        d for d in sorted(services_dir.iterdir())
        if d.is_dir() and not d.name.startswith(".") and d.name != "__pycache__"
    ]
    if not service_dirs:
        return ParityReport(
            passed=False,
            exit_code=2,
            errors=[f"NO_SERVICES_FOUND: no service packages found in {services_dir}"],
        )

    services_checked: List[str] = []
    for svc_dir in service_dirs:
        svc = svc_dir.name
        services_checked.append(svc)

        missing = [
            f"services/{svc}/{fn}"
            for fn in REQUIRED_SERVICE_FILES
            if not (svc_dir / fn).is_file() or (svc_dir / fn).stat().st_size == 0
        ]
        if missing:
            violations.extend(f"SERVICE_MISSING_FILE: {m}" for m in missing)
            continue

        _validate_rollout_spec(svc, svc_dir / "rollout_spec.json", violations, errors)
        _validate_service_docs(svc, svc_dir, violations)

        slo_path = svc_dir / "slo.json"
        try:
            slo_raw = json.loads(slo_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"CORRUPT_SLO_JSON: services/{svc}/slo.json: {exc}")
            continue

        if not isinstance(slo_raw, dict):
            violations.append(f"SLO_SCHEMA_DRIFT: services/{svc}/slo.json must be a JSON object")
            continue

        archetype = str(slo_raw.get("archetype") or "").strip()
        if archetype and archetype not in VALID_ARCHETYPES:
            violations.append(
                f"ARCHETYPE_INVALID: services/{svc}/slo.json archetype '{archetype}' not in {sorted(VALID_ARCHETYPES)}"
            )

        try:
            slo_spec = load_slo_spec(slo_path)
        except Exception as exc:
            violations.append(f"SLO_SCHEMA_DRIFT: services/{svc}/slo.json invalid SLOSpec: {exc}")
            continue

        if slo_spec.service != svc:
            violations.append(
                f"SLO_SCHEMA_DRIFT: services/{svc}/slo.json service={slo_spec.service!r} != {svc!r}"
            )

        _validate_runbook_parity(
            svc=svc,
            slo_data=slo_raw,
            slo_targets=slo_spec.slo_targets,
            g3doc_dir=g3doc_dir,
            exported_set=exported_set,
            index_text=index_text,
            violations=violations,
        )

    drift_receipt = evaluate_runbook_code_drift(root)
    if not drift_receipt.passed:
        violations.extend(drift_receipt.violations)

    if errors:
        return ParityReport(
            passed=False,
            exit_code=2,
            services_checked=services_checked,
            violations=violations,
            errors=errors,
        )
    if violations:
        return ParityReport(
            passed=False,
            exit_code=1,
            services_checked=services_checked,
            violations=violations,
            errors=[],
        )
    return ParityReport(
        passed=True,
        exit_code=0,
        services_checked=services_checked,
        violations=[],
        errors=[],
    )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Validate cross-service & g3doc runbook parity.")
    parser.add_argument("--repo-root", type=str, default=str(REPO_ROOT), help="Monorepo root path.")
    parser.add_argument("--json", action="store_true", help="Emit JSON ParityReport on stdout.")
    args = parser.parse_args(argv)

    report = validate_repo_parity(args.repo_root)
    if args.json:
        print(report.model_dump_json(indent=2))
    else:
        status = "GREEN" if report.passed else f"FAILED (exit={report.exit_code})"
        print(f"[CROSS_SERVICE_PARITY] {status} | services={len(report.services_checked)}")
        for err in report.errors:
            print(f"  ERROR: {err}", file=sys.stderr)
        for v in report.violations:
            print(f"  VIOLATION: {v}", file=sys.stderr)
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
