# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Deterministic Layer-Wide Private Visibility & Package Governance Gate.

Enforces SRE Law #1 (Executable Checks):
- Every service package (services/*/) and production package must declare
  package(default_visibility = ["//visibility:private"]).
- No //visibility:public leaks in default_visibility.
- Rule-level visibility may retain public/explicit target visibility only where required.
- Required package governance manifests (OWNERS, BUILD.bazel) must exist.
- Required service governance manifests (slo.json, CONTEXT.md, AGENTS.md, GEMINI.md) must exist.

Exit Codes:
  0: Fully compliant (all required packages enforce private default visibility & governance).
  1: Policy breach (//visibility:public leak, missing private default_visibility, missing governance manifests).
  2: Fail-closed error (unreadable/corrupt BUILD.bazel, syntax error, or missing repository root).
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Tuple


# Packages required to have OWNERS, BUILD.bazel, and package(default_visibility = ["//visibility:private"])
REQUIRED_GOVERNANCE_PACKAGES: Tuple[str, ...] = (
    "production",
    "services/botmart",
    "services/idfc_dispute",
    "services/life_ops",
    "services/portfolio",
    "services/vqlake",
)

REQUIRED_SERVICE_GOVERNANCE_FILES: Tuple[str, ...] = (
    "OWNERS",
    "BUILD.bazel",
    "slo.json",
    "CONTEXT.md",
    "AGENTS.md",
    "GEMINI.md",
)


@dataclass
class VisibilityGateReport:
    """Structured audit report for layer-wide visibility and governance."""

    decision: str  # "APPROVED" | "BLOCKED" | "ERROR"
    exit_code: int  # 0: PASS, 1: BREACH, 2: FAIL-CLOSED ERROR
    timestamp_utc: str
    audited_packages: List[str]
    violations: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def parse_build_file_default_visibility(
    build_path: Path,
) -> Tuple[Optional[List[str]], Optional[str]]:
    """Parses BUILD.bazel using Python standard library ast.

    Returns:
        (default_visibility_list, None) on success,
        (None, error_str) if corrupt or unparseable.
    """
    if not build_path.is_file():
        return None, f"File not found: {build_path}"

    try:
        source = build_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"Unreadable BUILD.bazel at {build_path}: {exc}"

    try:
        tree = ast.parse(source, filename=str(build_path))
    except SyntaxError as exc:
        return None, f"Syntax error in BUILD.bazel at {build_path}:{exc.lineno}: {exc.msg}"

    default_visibility: Optional[List[str]] = None

    for node in tree.body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            call = node.value
            func_name = getattr(call.func, "id", None)
            if func_name == "package":
                for kw in call.keywords:
                    if kw.arg == "default_visibility":
                        if isinstance(kw.value, (ast.List, ast.Tuple)):
                            extracted: List[str] = []
                            for elt in kw.value.elts:
                                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                    extracted.append(elt.value)
                            default_visibility = extracted

    return default_visibility, None


def discover_governance_packages(repo_root: Path) -> List[str]:
    """Dynamically discovers all packages requiring visibility governance."""
    packages: List[str] = ["production"]
    services_dir = repo_root / "services"
    if services_dir.is_dir():
        for item in sorted(services_dir.iterdir()):
            if item.is_dir() and not item.name.startswith(".") and item.name != "__pycache__":
                packages.append(f"services/{item.name}")
    else:
        for pkg in REQUIRED_GOVERNANCE_PACKAGES:
            if pkg not in packages:
                packages.append(pkg)
    return packages


def evaluate_visibility_governance(
    repo_root: Path,
    now_utc: datetime,
    packages_to_check: Optional[List[str]] = None,
) -> VisibilityGateReport:
    """Evaluates layer-wide private visibility and package governance invariants deterministically.

    Exit code contract:
      Exit 0: Compliant
      Exit 1: Visibility or governance policy breach
      Exit 2: Fail-closed error (unreadable/corrupt files or invalid root)
    """
    if not isinstance(repo_root, Path) or not repo_root.is_dir():
        return VisibilityGateReport(
            decision="ERROR",
            exit_code=2,
            timestamp_utc=now_utc.isoformat(),
            audited_packages=[],
            errors=[f"Corrupt or non-existent repo_root: {repo_root}"],
        )

    targets = list(packages_to_check) if packages_to_check is not None else discover_governance_packages(repo_root)
    violations: List[str] = []
    errors: List[str] = []
    pkg_status: Dict[str, Any] = {}

    for pkg_rel in targets:
        pkg_dir = repo_root / pkg_rel
        if not pkg_dir.is_dir():
            violations.append(f"MISSING_PACKAGE: Directory {pkg_rel} does not exist")
            pkg_status[pkg_rel] = {"status": "MISSING_DIR"}
            continue

        owners_file = pkg_dir / "OWNERS"
        build_file = pkg_dir / "BUILD.bazel"

        if not owners_file.is_file():
            violations.append(f"MISSING_OWNERS: {pkg_rel}/OWNERS does not exist")

        if not build_file.is_file():
            violations.append(f"MISSING_BUILD: {pkg_rel}/BUILD.bazel does not exist")
            pkg_status[pkg_rel] = {"status": "MISSING_BUILD"}
            continue

        # Service-specific governance file enforcement (slo.json, CONTEXT.md, AGENTS.md, GEMINI.md)
        if pkg_rel.startswith("services/"):
            for req_doc in ("slo.json", "CONTEXT.md", "AGENTS.md", "GEMINI.md"):
                doc_file = pkg_dir / req_doc
                if not doc_file.is_file():
                    violations.append(f"MISSING_GOVERNANCE_DOC: {pkg_rel}/{req_doc} does not exist")
                elif doc_file.stat().st_size <= 0:
                    violations.append(f"EMPTY_GOVERNANCE_DOC: {pkg_rel}/{req_doc} is empty")

        vis_list, err = parse_build_file_default_visibility(build_file)
        if err is not None:
            errors.append(f"CORRUPT_BUILD: {pkg_rel}/BUILD.bazel parse error: {err}")
            pkg_status[pkg_rel] = {"status": "PARSE_ERROR", "error": err}
            continue

        if vis_list is None:
            violations.append(
                f"MISSING_DEFAULT_VISIBILITY: {pkg_rel}/BUILD.bazel does not declare package(default_visibility = [...])"
            )
            pkg_status[pkg_rel] = {"status": "NO_DEFAULT_VISIBILITY"}
            continue

        if "//visibility:public" in vis_list:
            violations.append(
                f"VISIBILITY_LEAK: {pkg_rel}/BUILD.bazel has '//visibility:public' in default_visibility: {vis_list}"
            )
            pkg_status[pkg_rel] = {"status": "PUBLIC_LEAK", "visibility": vis_list}
            continue

        if vis_list != ["//visibility:private"]:
            violations.append(
                f"NON_PRIVATE_VISIBILITY: {pkg_rel}/BUILD.bazel default_visibility is {vis_list}, expected ['//visibility:private']"
            )
            pkg_status[pkg_rel] = {"status": "NON_PRIVATE", "visibility": vis_list}
            continue

        pkg_status[pkg_rel] = {"status": "COMPLIANT", "visibility": vis_list}

    # Strict POSIX exit code resolution
    if errors:
        return VisibilityGateReport(
            decision="ERROR",
            exit_code=2,
            timestamp_utc=now_utc.isoformat(),
            audited_packages=targets,
            violations=violations,
            errors=errors,
            metadata={"packages": pkg_status},
        )

    if violations:
        return VisibilityGateReport(
            decision="BLOCKED",
            exit_code=1,
            timestamp_utc=now_utc.isoformat(),
            audited_packages=targets,
            violations=violations,
            errors=[],
            metadata={"packages": pkg_status},
        )

    return VisibilityGateReport(
        decision="APPROVED",
        exit_code=0,
        timestamp_utc=now_utc.isoformat(),
        audited_packages=targets,
        violations=[],
        errors=[],
        metadata={"packages": pkg_status},
    )


def main(argv: Optional[List[str]] = None) -> int:
    """CLI Entrypoint for layer-wide visibility governance check."""
    parser = argparse.ArgumentParser(
        description="Verify layer-wide private visibility & package governance invariants."
    )
    parser.add_argument(
        "--repo-root",
        type=str,
        default=None,
        help="Path to repository root (defaults to autodetected root).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON report to stdout.",
    )
    parser.add_argument(
        "--package",
        action="append",
        dest="packages",
        help="Specific package to check (can be specified multiple times).",
    )

    if argv is None:
        argv = sys.argv[1:]

    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2

    root = Path(args.repo_root).resolve() if args.repo_root else Path(__file__).resolve().parent.parent
    now = datetime.now(timezone.utc)

    report = evaluate_visibility_governance(
        repo_root=root,
        now_utc=now,
        packages_to_check=args.packages,
    )

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        badge = "🟢 APPROVED" if report.exit_code == 0 else ("❌ BLOCKED" if report.exit_code == 1 else "💥 ERROR")
        print(f"[VISIBILITY-GOVERNANCE] {badge} · Exit Code: {report.exit_code}")
        print(f"  • Decision: {report.decision} | Audited Packages: {len(report.audited_packages)}")
        if report.violations:
            print("  • Violations:")
            for v in report.violations:
                print(f"     ✗ {v}")
        if report.errors:
            print("  • Errors:")
            for e in report.errors:
                print(f"     ! {e}")

    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
