#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Root Chromium-grade presubmit script for FDE-Systems monorepo."""

import ast
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

from production.artifact_gates import check_broken_symlinks, check_zero_byte_artifacts
from production.gate_runner import (
    GateViolation,
    gate_bounded_timeouts,
    gate_budget,
    gate_canonicalize,
    gate_capped_tokens,
    gate_cost,
    gate_decompose,
    gate_error_budget,
    gate_fan_in,
    gate_fan_out,
    gate_latency,
    gate_topological,
)

ORCHESTRATION_GATES = {
    "canonicalize": gate_canonicalize,
    "decompose": gate_decompose,
    "topological": gate_topological,
    "fan_out": gate_fan_out,
    "fan_in": gate_fan_in,
    "latency": gate_latency,
    "cost": gate_cost,
    "budget": gate_budget,
    "error_budget": gate_error_budget,
    "bounded_timeouts": gate_bounded_timeouts,
    "capped_tokens": gate_capped_tokens,
}

PRESUBMIT_VERSION = "2.1.0"


def _get_changed_files(workspace_root: str) -> List[str]:
    """Returns sorted, deduplicated repo-relative paths from git working tree/index."""
    res = subprocess.run(
        ["git", "status", "--porcelain", "-uall"],
        cwd=workspace_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return []
    paths: List[str] = []
    seen: Set[str] = set()
    for raw_line in res.stdout.splitlines():
        if len(raw_line) <= 3:
            continue
        entry = raw_line[3:].strip()
        if " -> " in entry:
            entry = entry.split(" -> ")[-1].strip()
        entry = entry.strip('"').replace("\\", "/")
        if entry.startswith(".citc/"):
            continue
        if entry and entry not in seen:
            seen.add(entry)
            paths.append(entry)
    return sorted(paths)


def route_tricorder_checks(changed_files: Optional[List[str]]) -> Dict[str, Any]:
    """Single diff-driven Tricorder router mapping changed paths to presubmit checks.

    Routing rules:
      - `*.py` -> `pytest --disable-socket`
      - `BUILD.bazel` / Starlark -> `buildifier -mode=check -r .` (always enforced, zero-skip)
      - `production/|services/` -> `gcp_billing_watchdog` + `cloud_run_deploy_gate`
      - `production/*.sql` / schema files -> `schema_wire_gate` (additive-only & DROP COLUMN check)
    Empty diff falls back to full monorepo enforcement.
    """
    files = sorted(
        {f.strip().lstrip("./").replace("\\", "/") for f in (changed_files or []) if f and f.strip()}
    )
    if not files:
        return {
            "mode": "full_fallback",
            "changed_files": [],
            "py_files": [],
            "bazel_files": [],
            "infra_files": [],
            "schema_files": [],
            "run_pytest": True,
            "run_buildifier": True,
            "run_gcp_billing_watchdog": True,
            "run_cloud_run_deploy_gate": True,
            "run_schema_wire_gate": True,
        }

    py_files = [f for f in files if f.endswith(".py")]
    bazel_files = [
        f for f in files if Path(f).name == "BUILD.bazel" or f.endswith((".bazel", ".bzl"))
    ]
    infra_files = [
        f for f in files if f.startswith("production/") or f.startswith("services/")
    ]
    schema_files = [
        f
        for f in files
        if f.endswith((".sql", ".proto"))
        or (
            f.startswith("production/")
            and (f.endswith((".sql", ".proto")) or "schema" in Path(f).name.lower())
        )
        or (
            "schema" in Path(f).name.lower()
            and f.endswith(".py")
            and not Path(f).name.endswith("_test.py")
        )
    ]
    return {
        "mode": "diff_driven",
        "changed_files": files,
        "py_files": py_files,
        "bazel_files": bazel_files,
        "infra_files": infra_files,
        "schema_files": schema_files,
        "run_pytest": bool(py_files),
        "run_buildifier": True,
        "run_gcp_billing_watchdog": bool(infra_files),
        "run_cloud_run_deploy_gate": bool(infra_files),
        "run_schema_wire_gate": bool(schema_files or py_files),
    }


def CheckBuildifier(workspace_root, target_files: Optional[List[str]] = None):
    """Asserts all BUILD.bazel and Starlark files conform to buildifier formatting."""
    buildifier_bin = shutil.which("buildifier") or "/opt/homebrew/bin/buildifier"
    if target_files:
        existing = [
            str(Path(workspace_root) / rel)
            for rel in target_files
            if (Path(workspace_root) / rel).is_file()
        ]
        if not existing:
            return []
        cmd = [buildifier_bin, "-mode=check", *existing]
        res = subprocess.run(cmd, capture_output=True, text=True)
    else:
        cmd = [buildifier_bin, "-mode=check", "-r", "."]
        res = subprocess.run(cmd, cwd=workspace_root, capture_output=True, text=True)
    if res.returncode != 0:
        return [f"BUILDIFIER_FAIL: Unformatted Starlark files:\n{res.stderr or res.stdout}"]
    return []


def _is_zero_tests_pytest(returncode: int, output: str) -> bool:
    """Return True if pytest exited 5 or reported 0 tests collected/ran."""
    if returncode == 5:
        return True
    lowered = (output or "").lower()
    return (
        "collected 0 items" in lowered
        or "0 tests collected" in lowered
        or "no tests ran" in lowered
    )


def CheckHermeticTests(workspace_root):
    """Asserts all unit tests pass hermetically without socket egress."""
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        workspace_root,
        "-n",
        "auto",
        "--dist=loadfile",
        "-v",
        "-q",
        "--disable-socket",
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired as exc:
        return [f"PYTEST_TIMEOUT: Hermetic test battery exceeded 90s:\n{exc.stdout or ''}\n{exc.stderr or ''}"]
    combined = f"{res.stdout or ''}\n{res.stderr or ''}"
    if _is_zero_tests_pytest(res.returncode, combined):
        return [
            f"PYTEST_ZERO_TESTS: Hermetic test run collected 0 items (Exit {res.returncode} -> Fail-Closed Exit 1):\n"
            f"{res.stdout}\n{res.stderr}"
        ]
    if res.returncode != 0:
        return [f"PYTEST_FAIL: Hermetic test failure (Exit {res.returncode}):\n{res.stdout}\n{res.stderr}"]
    return []


def CheckPortfolioCIOAndHooks(workspace_root):
    """Asserts hook symlinks exist and services/portfolio production code uses zero float() or hardcoded 84.0 FX."""
    errors = []
    root = Path(workspace_root)
    try:
        git_common = subprocess.check_output(
            ["git", "rev-parse", "--git-common-dir"], cwd=workspace_root, text=True, stderr=subprocess.DEVNULL
        ).strip()
        hooks_dir = (root / git_common / "hooks").resolve() if not os.path.isabs(git_common) else Path(git_common) / "hooks"
        for hook_name in ("pre-commit", "pre-push"):
            hp = hooks_dir / hook_name
            if not hp.is_file() or not os.access(hp, os.X_OK):
                errors.append(f"GIT_HOOK_MISSING_OR_NOT_EXEC: {hp}")
    except Exception as exc:
        errors.append(f"GIT_HOOK_CHECK_ERROR: {exc}")
    hooks_file = root / ".agents" / "hooks.json"
    if not hooks_file.is_file():
        errors.append("HOOK_MISSING: Required manifest missing on disk: .agents/hooks.json")
    else:
        hooks_data = json.loads(hooks_file.read_text(encoding="utf-8"))
        hook_scripts = []

        def _collect_hook_scripts(obj):
            if isinstance(obj, dict):
                cmd = obj.get("command")
                if isinstance(cmd, str):
                    hook_scripts.extend(re.findall(r"(?:\.agents/)?scripts/[^\s'\"]+\.py", cmd))
                for val in obj.values():
                    _collect_hook_scripts(val)
            elif isinstance(obj, list):
                for item in obj:
                    _collect_hook_scripts(item)

        _collect_hook_scripts(hooks_data)
        for rel_path in dict.fromkeys(hook_scripts):
            if not (root / rel_path).exists():
                errors.append(f"HOOK_MISSING: Required hook missing on disk: {rel_path}")

    guard_script = root / ".agents" / "scripts" / "pre_tool_guard.py"
    if guard_script.is_file():
        try:
            probe_payload = json.dumps({
                "toolCall": {"name": "read_file", "args": {"Path": "PRESUBMIT.py", "StartLine": 1, "EndLine": 10}}
            })
            res = subprocess.run(
                [sys.executable, str(guard_script)],
                input=probe_payload,
                capture_output=True,
                text=True,
                timeout=10,
                cwd=workspace_root,
            )
            out_json = json.loads(res.stdout.strip().splitlines()[-1]) if res.stdout.strip() else {}
            if out_json.get("decision") not in {"allow", "deny", "ask", "force_ask"}:
                errors.append(f"HOOK_CONTRACT_FAIL: pre_tool_guard.py invalid decision JSON: {res.stdout!r}")
        except Exception as exc:
            errors.append(f"HOOK_CONTRACT_ERROR: pre_tool_guard.py probe failed: {exc}")

    for scan_dir_name in ("services", "production", "base", "net", "util"):
        scan_dir = root / scan_dir_name
        if not scan_dir.is_dir():
            continue
        for py_file in sorted(scan_dir.rglob("*.py")):
            if py_file.name.endswith("_test.py") or py_file.name.startswith("test_"):
                continue
            source = py_file.read_text(encoding="utf-8")
            if "xoxb-" in source or "hooks.slack.com/services/" in source:
                errors.append(f"CIO_SECRET_BAN: Hardcoded Slack credential forbidden in {py_file.relative_to(root)}")

    services_dir = root / "services"
    if services_dir.is_dir():
        for svc_dir in sorted(services_dir.iterdir()):
            if not svc_dir.is_dir() or svc_dir.name == "__pycache__" or svc_dir.name.startswith("."):
                continue
            svc_name = svc_dir.name
            for py_file in sorted(svc_dir.rglob("*.py")):
                if py_file.name.endswith("_test.py") or py_file.name.startswith("test_"):
                    continue
                if "__pycache__" in py_file.parts or any(
                    p.startswith(".") for p in py_file.relative_to(svc_dir).parts
                ):
                    continue
                source = py_file.read_text(encoding="utf-8")
                try:
                    tree = ast.parse(source, filename=str(py_file))
                except SyntaxError as exc:
                    errors.append(f"{svc_name.upper()}_SYNTAX_FAIL: {py_file.name}:{exc.lineno}: {exc.msg}")
                    continue
                for node in ast.walk(tree):
                    if py_file.name == "models.py" and isinstance(node, ast.Name) and node.id == "float":
                        errors.append(
                            f"{svc_name.upper()}_FLOAT_TYPE_BAN: float forbidden in {py_file.relative_to(root)}:{node.lineno}"
                        )
                    if (svc_name == "portfolio" or py_file.name == "models.py") and isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "float":
                        errors.append(
                            f"{svc_name.upper()}_FLOAT_BAN: float() forbidden in {py_file.relative_to(root)}:{node.lineno}"
                        )
                    if svc_name == "portfolio":
                        if isinstance(node, ast.Name) and node.id == "float":
                            errors.append(
                                f"CIO_FLOAT_BAN: float forbidden in {py_file.relative_to(root)}:{node.lineno}"
                            )
                        elif isinstance(node, ast.Constant) and isinstance(node.value, float):
                            if node.value == 84.0:
                                errors.append(
                                    f"CIO_FX_BAN: Hardcoded 84.0 FX forbidden in {py_file.relative_to(root)}:{node.lineno}"
                                )
                            else:
                                errors.append(
                                    f"CIO_FLOAT_LITERAL_BAN: float literal {node.value!r} forbidden in {py_file.relative_to(root)}:{node.lineno}"
                                )

    return errors


def CheckUnguardedLLMCalls(workspace_root):
    """Asserts services/ and production/ contain zero raw LLM client imports outside base.agent_dispatcher."""
    root_str = str(workspace_root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    from base.agent_dispatcher import scan_services_for_unguarded_llm_calls

    violations = scan_services_for_unguarded_llm_calls(Path(workspace_root))
    if violations:
        return [f"RAW_LLM_CLIENT_BAN: {v}" for v in violations]
    return []


def CheckSchemaWireBreaking(
    workspace_root: str,
    changed_files: Optional[List[str]] = None,
) -> List[str]:
    """Asserts modified .proto, .sql, and shared schema/dataclass contracts remain additive-only."""
    root_str = str(workspace_root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    from production.runtime_guards import (
        check_schema_wire_compatibility,
        scan_repo_schema_wire_changes,
    )

    root = Path(workspace_root)
    receipt = scan_repo_schema_wire_changes(root)
    violations: List[str] = list(receipt.violations) if not receipt.passed else []

    diff_covered: Set[str] = set()
    if (root / ".git").exists():
        diff_res = subprocess.run(
            ["git", "diff", "--name-only", "HEAD"],
            cwd=root_str,
            capture_output=True,
            text=True,
            check=False,
        )
        if diff_res.returncode == 0:
            diff_covered = {
                p.strip().replace("\\", "/") for p in diff_res.stdout.splitlines() if p.strip()
            }

    candidate_files = changed_files if changed_files is not None else _get_changed_files(root_str)
    for rel in candidate_files:
        rel_norm = rel.strip().lstrip("./").replace("\\", "/")
        if not rel_norm or rel_norm in diff_covered:
            continue
        base_name = Path(rel_norm).name
        if base_name.endswith("_test.py") or base_name.startswith("test_"):
            continue
        suffix = Path(rel_norm).suffix.lower()
        is_prod_schema = rel_norm.startswith("production/") and (
            suffix in {".sql", ".proto"} or ("schema" in base_name.lower() and suffix == ".py")
        )
        if suffix in {".sql", ".proto"} or is_prod_schema:
            target = root / rel_norm
            if target.is_file():
                content = target.read_text(encoding="utf-8", errors="ignore")
                for v in check_schema_wire_compatibility("", content, rel_norm):
                    if v not in violations:
                        violations.append(v)

    if violations:
        return [f"SCHEMA_WIRE_BREAKING [BLOCKED]: {v}" for v in violations]
    return []


def CheckPackageVisibilityBoundaries(workspace_root):
    """Asserts services/<pkg_a> never imports services.<pkg_b> when pkg_a != pkg_b."""
    root_str = str(workspace_root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    from util.ast_visitor import scan_services_visibility

    return scan_services_visibility(workspace_root)


def _extract_exported_files(build_path: Path):
    """Extracts string entries listed in exports_files(...) from a BUILD.bazel file."""
    tree = ast.parse(build_path.read_text(encoding="utf-8"), filename=str(build_path))
    exported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "exports_files":
            for arg in node.args:
                for sub in ast.walk(arg):
                    if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                        exported.add(sub.value)
            for kw in node.keywords:
                if kw.arg in (None, "srcs"):
                    for sub in ast.walk(kw.value):
                        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                            exported.add(sub.value)
    return exported


def CheckG3docIntegrity(workspace_root):
    """Asserts g3doc manifests exist and all .md/.png/.svg docs are exported and linked in index.md."""
    errors = []
    g3doc_dir = Path(workspace_root) / "g3doc"
    index_file = g3doc_dir / "index.md"
    build_file = g3doc_dir / "BUILD.bazel"
    owners_file = g3doc_dir / "OWNERS"

    for req_name, req_path in (("index.md", index_file), ("BUILD.bazel", build_file), ("OWNERS", owners_file)):
        if not req_path.is_file():
            errors.append(f"G3DOC_MISSING: Required manifest missing: g3doc/{req_name}")

    if not g3doc_dir.is_dir():
        return errors

    exported_files = set()
    build_parsed = False
    if build_file.is_file():
        try:
            exported_files = _extract_exported_files(build_file)
            build_parsed = True
        except SyntaxError as exc:
            errors.append(f"G3DOC_BUILD_SYNTAX: g3doc/BUILD.bazel:{exc.lineno}: {exc.msg}")

    index_text = index_file.read_text(encoding="utf-8") if index_file.is_file() else ""
    doc_suffixes = {".md", ".png", ".svg"}

    for doc_path in sorted(g3doc_dir.rglob("*")):
        if not doc_path.is_file() or doc_path.suffix.lower() not in doc_suffixes:
            continue
        rel = doc_path.relative_to(g3doc_dir).as_posix()
        if build_parsed and rel not in exported_files:
            errors.append(f"G3DOC_UNEXPORTED: g3doc/{rel} missing from g3doc/BUILD.bazel exports_files")
        if rel != "index.md" and index_file.is_file():
            pattern = rf"(?<![A-Za-z0-9_-])(?:\./)?{re.escape(rel)}(?=[#?)\"'\s\]>,]|$)"
            if not re.search(pattern, index_text):
                errors.append(f"G3DOC_UNLINKED: g3doc/{rel} is not referenced/linked in g3doc/index.md")

    presubmit_root = str(Path(__file__).resolve().parent)
    if presubmit_root not in sys.path:
        sys.path.insert(0, presubmit_root)
    from production.runtime_guards import evaluate_runbook_code_drift

    drift_receipt = evaluate_runbook_code_drift(workspace_root)
    if not drift_receipt.passed:
        errors.extend(drift_receipt.violations)

    return errors


def _extract_default_visibility(build_text: str) -> Optional[List[str]]:
    """Extracts default_visibility string entries from package(...) via AST."""
    tree = ast.parse(build_text)
    for node in tree.body:
        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "package"
        ):
            for kw in node.value.keywords:
                if kw.arg == "default_visibility":
                    return [
                        sub.value
                        for sub in ast.walk(kw.value)
                        if isinstance(sub, ast.Constant) and isinstance(sub.value, str)
                    ]
    return None


def _parse_yaml_frontmatter(text: str) -> Tuple[str, str]:
    """Splits leading YAML frontmatter anchored on --- line delimiters."""
    m = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", text, re.DOTALL)
    if not m:
        return "", text
    return m.group(1), text[m.end() :]


def _extract_frontmatter_description(frontmatter: str) -> str:
    """Extracts YAML frontmatter description value including multiline folded/block lines."""
    lines = frontmatter.splitlines()
    for idx, line in enumerate(lines):
        m = re.match(r"^description:\s*(.*)$", line)
        if not m:
            continue
        chunks = [m.group(1)]
        for nxt in lines[idx + 1 :]:
            if nxt.strip() == "" or nxt.startswith((" ", "\t")):
                chunks.append(nxt.strip())
            else:
                break
        return "\n".join(c for c in chunks if c)
    return ""


def check_service_canonical_parity(root: Path) -> bool:
    """Asserts every service under root/services contains the 6 canonical files and private default visibility."""
    services_dir = root / "services"
    if not services_dir.is_dir():
        print(f"SERVICE_PARITY_FAIL: services directory missing at {services_dir}", file=sys.stderr)
        return False

    required_files = ("AGENTS.md", "GEMINI.md", "OWNERS", "BUILD.bazel", "slo.json", "CONTEXT.md")
    missing_entries = []
    empty_entries = []
    missing_refs = []
    visibility_violations = []

    for entry in sorted(services_dir.iterdir()):
        if not entry.is_dir() or entry.name == "__pycache__" or entry.name.startswith("."):
            continue
        for req_name in required_files:
            req_path = entry / req_name
            if not req_path.is_file():
                missing_entries.append(f"services/{entry.name}/{req_name}")
            elif req_path.stat().st_size <= 0:
                empty_entries.append(f"services/{entry.name}/{req_name}")
            elif req_name == "AGENTS.md":
                agents_text = req_path.read_text(encoding="utf-8")
                expected_ref = f"//services/{entry.name}"
                if expected_ref not in agents_text:
                    missing_refs.append(f"services/{entry.name}/AGENTS.md (missing {expected_ref})")
                if "cost_receipt" not in agents_text:
                    missing_refs.append(f"services/{entry.name}/AGENTS.md (missing cost_receipt)")
            elif req_name == "BUILD.bazel":
                build_text = req_path.read_text(encoding="utf-8")
                try:
                    default_vis = _extract_default_visibility(build_text)
                except SyntaxError as exc:
                    visibility_violations.append(f"services/{entry.name}/BUILD.bazel (syntax error: {exc.msg})")
                    continue
                if default_vis is None or "//visibility:private" not in default_vis:
                    visibility_violations.append(f"services/{entry.name}/BUILD.bazel (missing private default_visibility)")
                if default_vis and "//visibility:public" in default_vis:
                    visibility_violations.append(f"services/{entry.name}/BUILD.bazel (contains //visibility:public in default_visibility)")

    for pkg in ("bin", "scripts", ".agents"):
        for req_name in ("BUILD.bazel", "OWNERS"):
            req_path = root / pkg / req_name
            if not req_path.is_file():
                missing_entries.append(f"{pkg}/{req_name}")
            elif req_path.stat().st_size <= 0:
                empty_entries.append(f"{pkg}/{req_name}")

    if missing_entries or empty_entries or missing_refs or visibility_violations:
        if missing_entries:
            print(
                f"SERVICE_PARITY_FAIL: Missing canonical files: {', '.join(missing_entries)}",
                file=sys.stderr,
            )
        if empty_entries:
            print(
                f"SERVICE_PARITY_FAIL: Empty canonical files: {', '.join(empty_entries)}",
                file=sys.stderr,
            )
        if missing_refs:
            print(
                f"SERVICE_PARITY_FAIL: Missing canonical service reference in AGENTS.md: {', '.join(missing_refs)}",
                file=sys.stderr,
            )
        if visibility_violations:
            print(
                f"SERVICE_PARITY_FAIL: Package visibility violations: {', '.join(visibility_violations)}",
                file=sys.stderr,
            )
        return False
    return True


def check_doc_canonical_drift(root: Path) -> bool:
    """Asserts .agents/skills/piper/SKILL.md matches all services under root/services without stale test counts."""
    skill_path = root / ".agents" / "skills" / "piper" / "SKILL.md"
    if not skill_path.is_file():
        print(f"DOC_DRIFT_FAIL: Missing skill file at {skill_path}", file=sys.stderr)
        return False

    content = skill_path.read_text(encoding="utf-8")
    if "91 hermetic tests" in content:
        print("DOC_DRIFT_FAIL: Stale string '91 hermetic tests' found in .agents/skills/piper/SKILL.md", file=sys.stderr)
        return False

    frontmatter, body = _parse_yaml_frontmatter(content)
    description = _extract_frontmatter_description(frontmatter)

    services_dir = root / "services"
    if not services_dir.is_dir():
        print(f"DOC_DRIFT_FAIL: services directory missing at {services_dir}", file=sys.stderr)
        return False

    missing_desc = []
    missing_body = []
    for entry in sorted(services_dir.iterdir()):
        if not entry.is_dir() or entry.name == "__pycache__" or entry.name.startswith("."):
            continue
        if entry.name not in description:
            missing_desc.append(entry.name)
        if entry.name not in body:
            missing_body.append(entry.name)

    if missing_desc or missing_body:
        if missing_desc:
            print(f"DOC_DRIFT_FAIL: Services missing from piper/SKILL.md description: {', '.join(missing_desc)}", file=sys.stderr)
        if missing_body:
            print(f"DOC_DRIFT_FAIL: Services missing from piper/SKILL.md body: {', '.join(missing_body)}", file=sys.stderr)
        return False

    # Enforce canonical .agents/skills/*/SKILL.md (agentskills.io) and ban deprecated workflows
    for skill_name in ("repo-map", "fix", "design", "build"):
        s_path = root / ".agents" / "skills" / skill_name / "SKILL.md"
        if not s_path.is_file():
            print(f"DOC_DRIFT_FAIL: Missing canonical skill .agents/skills/{skill_name}/SKILL.md", file=sys.stderr)
            return False
        s_text = s_path.read_text(encoding="utf-8")
        s_fm, _ = _parse_yaml_frontmatter(s_text)
        if (
            not s_fm
            or not re.search(rf"^name:\s*{re.escape(skill_name)}\s*$", s_fm, re.MULTILINE)
            or not re.search(r"^description:\s*", s_fm, re.MULTILINE)
        ):
            print(f"DOC_DRIFT_FAIL: Invalid YAML frontmatter in .agents/skills/{skill_name}/SKILL.md", file=sys.stderr)
            return False
    for deprecated_wf in ("fix.md", "design.md", "build.md"):
        if (root / ".agents" / "workflows" / deprecated_wf).exists():
            print(f"DOC_DRIFT_FAIL: Deprecated workflow .agents/workflows/{deprecated_wf} must be removed", file=sys.stderr)
            return False

    return True


def CheckLivingArchitectureInvariants(workspace_root: str) -> List[str]:
    """Valve 6: Machine-enforces living architecture SVG XML validity and exact wire density."""
    errors = []
    root = Path(workspace_root)
    compiler_script = root / "util" / "lineage_compiler.py"
    if not compiler_script.is_file():
        return ["LINEAGE_INVARIANT_FAIL: util/lineage_compiler.py missing"]

    try:
        from util.lineage_compiler import (
            discover_services,
            get_piper_engine_import_lines,
            compile_lineage_svg,
            verify_lineage_sync,
            LineageGraph,
        )
        import xml.etree.ElementTree as ET

        services = discover_services(root)
        if len(services) < 5:
            errors.append(f"LINEAGE_INVARIANT_FAIL: Expected at least 5 services, discovered {len(services)}")

        engine_lines = get_piper_engine_import_lines(root)
        graph = LineageGraph(repo_root=root, services=services, engine_lines=engine_lines)
        svg_str = compile_lineage_svg(graph)

        # 1. XML Validity
        try:
            root_el = ET.fromstring(svg_str)
            if not root_el.tag.endswith("svg"):
                errors.append("LINEAGE_INVARIANT_FAIL: Compiled SVG root element is not <svg>")
        except Exception as exc:
            errors.append(f"LINEAGE_INVARIANT_FAIL: Compiled SVG XML is invalid: {exc}")

        # 2. Wire Invariants: Exact 14 canonical cross-zone wires + all service wires must exist!
        required_wires = [
            "w-rule-agents-to-hooks",
            "w-rule-gemini-to-hooks",
            "w-rule-to-guard",
            "w-rule-to-sniper",
            "w-hook-to-resume",
            "w-hook-to-close",
            "w-hook-to-posttool",
            "w-hook-to-guard",
            "w-hook-to-sniper",
            "w-guard-to-sniper",
            "w-guard-to-citc",
            "w-guard-block",
            "w-piper-to-kythe",
            "w-piper-to-sponge",
            "w-piper-to-rosie",
            "w-piper-to-fuse",
            "w-piper-to-proxy",
            "w-piper-to-step1",
            "w-step1-to-step2",
            "w-step2-to-step3",
            "w-step3-to-step4",
            "w-submit-to-presubmit",
            "w-citc-to-services",
        ]
        for w_id in required_wires:
            if f'id="{w_id}"' not in svg_str:
                errors.append(f"LINEAGE_INVARIANT_FAIL: Missing canonical wire '{w_id}' in compiled SVG")

        for svc in services:
            for prefix in ("w-presubmit-to-", "w-rule-to-"):
                wire_id = f"{prefix}{svc.name}"
                if f'id="{wire_id}"' not in svg_str:
                    errors.append(f"LINEAGE_INVARIANT_FAIL: Missing wire '{wire_id}' for {svc.name}")
            for suffix in ("-input-to-engine", "-engine-to-audit", "-audit-to-test"):
                wire_id = f"w-{svc.name}{suffix}"
                if f'id="{wire_id}"' not in svg_str:
                    errors.append(f"LINEAGE_INVARIANT_FAIL: Missing intra-service wire '{wire_id}' for {svc.name}")

        expected_total_wires = 23 + (5 * len(services))
        rendered_wire_count = sum(
            1
            for el in root_el.iter()
            if el.tag.endswith("path") and "wire" in el.attrib.get("class", "").split()
        )
        if rendered_wire_count != expected_total_wires:
            errors.append(
                f"LINEAGE_WIRE_DRIFT: Rendered SVG has {rendered_wire_count} wires, expected {expected_total_wires}"
            )

        sync_ok, sync_errors = verify_lineage_sync(root)
        if not sync_ok:
            errors.extend(e for e in sync_errors if not e.startswith("BUILD_ORPHAN_FILE:"))

    except Exception as e:
        errors.append(f"LINEAGE_INVARIANT_FAIL: Exception evaluating lineage invariants: {e}")

    return errors


def CheckHeadlessHealerLock(workspace_root):
    """Enforces that any CL modifying production/headless_healer.py passes production/outage_e2e_test.py."""
    errors = []
    changed = set()
    for cmd in (
        ["git", "diff", "--name-only", "HEAD"],
        ["git", "diff", "--cached", "--name-only"],
    ):
        res = subprocess.run(cmd, cwd=workspace_root, capture_output=True, text=True)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                if line.strip():
                    changed.add(line.strip())

    if "production/headless_healer.py" in changed:
        e2e_test = Path(workspace_root) / "production" / "outage_e2e_test.py"
        if not e2e_test.is_file():
            errors.append("HEALER_PRESUBMIT_LOCK_FAIL: production/outage_e2e_test.py missing")
            return errors
        res = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", str(e2e_test)],
            cwd=workspace_root,
            capture_output=True,
            text=True,
        )
        healer_out = f"{res.stdout or ''}\n{res.stderr or ''}"
        if _is_zero_tests_pytest(res.returncode, healer_out) or res.returncode != 0:
            errors.append(
                f"HEALER_PRESUBMIT_LOCK_FAIL: production/outage_e2e_test.py failed (exit={res.returncode}):\n{res.stdout}\n{res.stderr}"
            )
    return errors


def CheckDeterministicServiceContract(workspace_root: str) -> List[str]:
    """Enforces zero new silent catches, no tautological asserts, 0/1 test parity, and Monarchy/canary metadata."""
    import ast
    import hashlib
    import json

    root = Path(workspace_root)
    errors: List[str] = []

    # (a) Silent except: pass check against .citc/legacy_silent_catches_baseline.json
    main_root = Path(*root.parts[: root.parts.index(".citc")]) if ".citc" in root.parts else root
    baseline_path = root / ".citc" / "legacy_silent_catches_baseline.json"
    if not baseline_path.exists():
        baseline_path = main_root / ".citc" / "legacy_silent_catches_baseline.json"
    baseline_keys = set()
    if baseline_path.exists():
        try:
            data = json.loads(baseline_path.read_text(encoding="utf-8"))
            for item in data.get("entries", []):
                baseline_keys.add((item.get("file"), item.get("ast_hash")))
        except Exception:
            pass

    services_dir = root / "services"
    if services_dir.is_dir():
        for py_file in sorted(services_dir.rglob("*.py")):
            rel_path = str(py_file.relative_to(root))
            try:
                tree = ast.parse(py_file.read_text(encoding="utf-8", errors="ignore"), filename=rel_path)
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.ExceptHandler):
                    if len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                        node_hash = hashlib.sha256(ast.dump(node).encode()).hexdigest()[:16]
                        if (rel_path, node_hash) not in baseline_keys:
                            errors.append(
                                f"CheckDeterministicServiceContract: New silent except:pass in {rel_path}:{node.lineno} (not in baseline)."
                            )

    # (b) Tautological test assertions in changed/added test files
    changed_res = subprocess.run(
        ["git", "diff", "--name-only", "HEAD"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    changed_files = [f.strip() for f in changed_res.stdout.splitlines() if f.strip()]
    for rel in changed_files:
        p = root / rel
        if not p.is_file() or not p.name.endswith(".py"):
            continue
        if "test" in p.name:
            try:
                t_tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"), filename=rel)
                for node in ast.walk(t_tree):
                    if isinstance(node, ast.Assert):
                        if isinstance(node.test, ast.Constant) and node.test.value is True:
                            errors.append(f"CheckDeterministicServiceContract: Tautological 'assert True' in {rel}:{node.lineno}.")
                        elif (
                            isinstance(node.test, ast.Compare)
                            and len(node.test.ops) == 1
                            and isinstance(node.test.ops[0], ast.Eq)
                            and isinstance(node.test.left, ast.Constant)
                            and len(node.test.comparators) == 1
                            and isinstance(node.test.comparators[0], ast.Constant)
                            and node.test.left.value == node.test.comparators[0].value
                        ):
                            errors.append(f"CheckDeterministicServiceContract: Tautological constant equality assert in {rel}:{node.lineno}.")
            except SyntaxError:
                pass
        if rel != "PRESUBMIT.py":
            try:
                c_tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"), filename=rel)
                for node in ast.walk(c_tree):
                    if isinstance(node, ast.ExceptHandler) and len(node.body) == 1:
                        stmt = node.body[0]
                        if isinstance(stmt, ast.Continue) or (
                            isinstance(stmt, ast.Return)
                            and (stmt.value is None or (isinstance(stmt.value, ast.Constant) and stmt.value.value is None))
                        ):
                            errors.append(
                                f"CheckDeterministicServiceContract: Silent except ({type(stmt).__name__.lower()}) in changed file {rel}:{node.lineno}."
                            )
            except SyntaxError:
                pass
            diff_res = subprocess.run(
                ["git", "diff", "-U0", "HEAD", "--", rel],
                cwd=root,
                capture_output=True,
                text=True,
                check=False,
            )
            for line in diff_res.stdout.splitlines():
                if line.startswith("+") and not line.startswith("+++"):
                    if re.search(r"\b(TODO|FIXME|NotImplementedError)\b", line):
                        errors.append(
                            f"CheckDeterministicServiceContract: Stub/TODO/NotImplementedError added in {rel}: {line[1:].strip()[:80]}"
                        )

    # (c) & (d) Service change parity + Monarchy CL + progressive_rollout.py check
    svc_changed = [f for f in changed_files if f.startswith("services/") and f.endswith(".py") and "test" not in Path(f).name]
    if svc_changed:
        for svc_f in svc_changed:
            svc_dir = (root / svc_f).parent
            if not list(svc_dir.glob("*test*.py")):
                errors.append(f"CheckDeterministicServiceContract: Missing 0/1 test parity file for {svc_f}.")
        main_root = Path(*root.parts[: root.parts.index(".citc")]) if ".citc" in root.parts else root
        active_sess = main_root / ".citc" / "active_session.json"
        if not active_sess.exists():
            errors.append("CheckDeterministicServiceContract: Missing active Monarchy CL metadata (.citc/active_session.json).")
        if not (root / "production" / "progressive_rollout.py").exists():
            errors.append("CheckDeterministicServiceContract: Missing production/progressive_rollout.py canary registration.")

        services_dir = root / "services"
        if services_dir.is_dir():
            for svc_entry in sorted(services_dir.iterdir()):
                if svc_entry.is_dir() and not svc_entry.name.startswith(".") and svc_entry.name != "__pycache__":
                    if not (svc_entry / "rollout_spec.json").is_file():
                        errors.append(f"CheckDeterministicServiceContract: Missing services/{svc_entry.name}/rollout_spec.json.")

    return errors


def _record_pii_gate_audit_and_rotate(
    workspace_root: str,
    errors: List[str],
    *,
    rotation_hook: Optional[Any] = None,
) -> None:
    """Writes redacted PII/Secret block audit to .citc/pii_gate_audit.jsonl and triggers Keychain rotation."""
    root = Path(workspace_root)
    root_str = str(root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    presubmit_dir = str(Path(__file__).resolve().parent)
    if presubmit_dir not in sys.path:
        sys.path.insert(0, presubmit_dir)

    rotation_receipts: Any = []
    rotation_hook_invoked = False
    try:
        if rotation_hook is not None:
            rotation_receipts = rotation_hook(errors, root)
            rotation_hook_invoked = True
        else:
            from base.keychain_vault import invoke_secret_rotation_hook

            rotation_receipts = invoke_secret_rotation_hook(errors, repo_root=root)
            rotation_hook_invoked = bool(rotation_receipts)
    except Exception as exc:
        rotation_receipts = [{"status": "ROTATION_HOOK_ERROR", "error": str(exc)}]
        rotation_hook_invoked = True

    audit_path = root / ".citc" / "pii_gate_audit.jsonl"
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "event": "PII_GATE_BLOCKED",
        "exit_code": 1,
        "finding_count": len(errors),
        "findings": list(errors),
        "rotation_hook_invoked": rotation_hook_invoked,
        "rotation_receipts": rotation_receipts,
    }
    with open(audit_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def CheckDSStoreArtifact(workspace_root: str) -> List[str]:
    """Fail-closed gate blocking any macOS .DS_Store artifact anywhere in the repo."""
    errors: List[str] = []
    root = Path(workspace_root).resolve()
    if not root.is_dir():
        return errors
    found_paths: List[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in (".git", ".citc"))
        if ".DS_Store" in filenames:
            rel = (Path(dirpath) / ".DS_Store").relative_to(root).as_posix()
            found_paths.append(rel)
    for rel_path in sorted(found_paths):
        errors.append(
            f"PRESUBMIT_BLOCKED [DS_STORE_ARTIFACT] macOS .DS_Store artifact detected at {rel_path}"
        )
    return errors


_ARTIFACT_EXCLUDED_DIRS = frozenset({".git", ".citc", ".quarantine", "node_modules"})


def CheckArtifactAndSymlinkGate(root_dir: str = ".") -> List[str]:
    """Fail-closed gate checking broken symlinks and 0-byte tracked/changed artifacts."""
    root = Path(root_dir)
    issues: List[str] = []
    for issue in check_broken_symlinks(root):
        if issue.startswith("BROKEN_SYMLINK: "):
            cand = Path(issue[len("BROKEN_SYMLINK: "):])
            try:
                rel_parts = cand.relative_to(root).parts
            except ValueError:
                rel_parts = cand.parts
            if any(p in _ARTIFACT_EXCLUDED_DIRS for p in rel_parts):
                continue
        issues.append(f"PRESUBMIT_BLOCKED [{issue}]")

    ls_res = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        cwd=str(root), capture_output=True, text=True, check=False,
    )
    if ls_res.returncode == 0:
        rels = [Path(r.strip()) for r in ls_res.stdout.splitlines() if r.strip()]
        target_paths = [
            root / rp for rp in rels
            if not any(p in _ARTIFACT_EXCLUDED_DIRS for p in rp.parts) and not (root / rp).is_symlink()
        ]
    else:
        target_paths = [
            Path(dp) / fn
            for dp, dns, fns in os.walk(root, followlinks=False)
            if not dns.__setitem__(slice(None), sorted(d for d in dns if d not in _ARTIFACT_EXCLUDED_DIRS))
            for fn in sorted(fns)
            if not (Path(dp) / fn).is_symlink()
        ]
    return issues + [f"PRESUBMIT_BLOCKED [{z}]" for z in check_zero_byte_artifacts(target_paths)]


def CheckPIIAndSecretGate(
    workspace_root: str,
    *,
    rotation_hook: Optional[Any] = None,
) -> List[str]:
    """Permanent deterministic gate blocking secrets, financial PII, and hardcoded machine paths."""
    import re
    errors: List[str] = []
    if os.path.isdir(os.path.join(workspace_root, "Users")):
        errors.append(
            "PII_SECRET_BLOCKED [LEAKED_ROOT_USERS_DIR] stray top-level Users/ directory detected in workspace root"
        )
    patterns = [
        ("SLACK_TOKEN", re.compile(r"xox[bap]-[A-Za-z0-9-]+")),
        ("GOOGLE_API_KEY", re.compile(r"AIza[0-9A-Za-z_-]{35}")),
        ("OPENAI_KEY", re.compile(r"sk-[A-Za-z0-9]{20,}")),
        ("GITHUB_PAT", re.compile(r"ghp_[A-Za-z0-9]{30,}")),
        ("AWS_ACCESS_KEY", re.compile(r"AKIA[0-9A-Z]{16}")),
        ("PAN_NUMBER", re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")),
        ("IFSC_CODE", re.compile(r"\b(?!TEST0000001\b)[A-Z]{4}0[A-Z0-9]{6}\b")),
        ("UPI_ID", re.compile(r"\b[a-zA-Z0-9._-]+@(okaxis|okicici|okhdfcbank|oksbi|ybl|ibl|axl|paytm)\b")),
        ("IN_PHONE", re.compile(r"\+91(?!(?:9999999999|9876543210)\b)[6-9]\d{9}\b")),
        ("MACHINE_USER_PATH", re.compile(r"/Users/[a-zA-Z0-9._-]+/")),
    ]
    blocked_ext_rx = re.compile(r"(?:\.db|\.sqlite.*|\.duckdb|\.pdf|\.xlsx|\.xls|\.zip)$", re.IGNORECASE)
    try:
        out = subprocess.check_output(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
            cwd=workspace_root,
            text=True,
            stderr=subprocess.DEVNULL,
        )
        tracked_files = [f for f in out.splitlines() if f and not f.startswith(".citc/")]
    except Exception as exc:
        return [f"PII_GATE_ERROR: Failed to list tracked files: {exc}"]

    for rel_path in tracked_files:
        base_name = os.path.basename(rel_path).lower()
        is_fixture = "fixtures/" in rel_path or "test" in base_name
        if not is_fixture and (
            blocked_ext_rx.search(rel_path)
            or base_name.startswith(".env")
            or ("whatsapp" in base_name and "chat" in base_name and base_name.endswith(".txt"))
        ):
            errors.append(f"PII_SECRET_BLOCKED [BLOCKED_BINARY_OR_RAW_DATA] in {rel_path}")
            continue
        full_path = os.path.join(workspace_root, rel_path)
        if not os.path.isfile(full_path):
            continue
        try:
            with open(full_path, "r", encoding="utf-8", errors="ignore") as f:
                for line_no, line in enumerate(f, start=1):
                    for rule_name, rx in patterns:
                        if rx.search(line):
                            errors.append(
                                f"PII_SECRET_BLOCKED [{rule_name}] in {rel_path}:{line_no} (raw value redacted)"
                            )
        except Exception as exc:
            errors.append(f"PII_GATE_READ_ERROR: {rel_path}: {exc}")
    if errors:
        _record_pii_gate_audit_and_rotate(workspace_root, errors, rotation_hook=rotation_hook)
    return errors


def enforce_pii_and_secret_gate(
    workspace_root: str,
    *,
    rotation_hook: Optional[Any] = None,
) -> int:
    """Runs CheckPIIAndSecretGate and returns deterministic Exit Code 0 (clean) or 1 (blocked)."""
    errors = CheckPIIAndSecretGate(workspace_root, rotation_hook=rotation_hook)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    return 0


def CheckGcpBillingWatchdog(workspace_root: str) -> List[str]:
    """Enforces GCP Billing & Quota Watchdog (₹500 Warn / ₹1,500 Hard Cap / SILENT_EXIT_BAN)."""
    from decimal import Decimal

    root_str = str(workspace_root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    from production.gcp_billing_watchdog import (
        DEFAULT_BILLING_ACCOUNT,
        aggregate_billing_projects,
        evaluate_billing,
        format_slack_alert,
    )

    root = Path(workspace_root)
    main_root = Path(*root.parts[: root.parts.index(".citc")]) if ".citc" in root.parts else root
    raw_env = os.environ.get("GCP_BILLING_SNAPSHOT_JSON", "").strip()
    snapshot: Optional[Dict[str, Any]] = None

    if raw_env:
        try:
            snapshot = json.loads(raw_env)
        except Exception as exc:
            return [f"GCP_BILLING_WATCHDOG_ERROR: Invalid GCP_BILLING_SNAPSHOT_JSON: {exc}"]
    else:
        for candidate in (root / ".citc" / "gcp_billing.json", main_root / ".citc" / "gcp_billing.json"):
            if candidate.is_file():
                try:
                    snapshot = json.loads(candidate.read_text(encoding="utf-8"))
                except Exception as exc:
                    return [f"GCP_BILLING_WATCHDOG_ERROR: Failed to parse {candidate}: {exc}"]
                break

    if snapshot and isinstance(snapshot.get("projects"), list):
        report = aggregate_billing_projects(
            snapshot["projects"],
            billing_account=str(snapshot.get("billing_account", DEFAULT_BILLING_ACCOUNT)),
        )
    elif snapshot:
        report = evaluate_billing(
            project_id=str(snapshot.get("project_id", os.environ.get("CLOUDSDK_CORE_PROJECT", "gen-lang-client-0538492463"))),
            spend_inr=Decimal(str(snapshot.get("spend_inr", "0"))),
            top_culprit=str(snapshot.get("top_culprit", "none")),
            reason=str(snapshot.get("reason", "Within free tier")),
            vm_count=int(snapshot.get("vm_count", 0)),
            sql_count=int(snapshot.get("sql_count", 0)),
            cloud_run_count=int(snapshot.get("cloud_run_count", 6)),
            min_scale_leaks=list(snapshot.get("min_scale_leaks") or []),
            gcs_mib=Decimal(str(snapshot.get("gcs_mib", "13.0"))),
            billing_account=str(snapshot.get("billing_account", DEFAULT_BILLING_ACCOUNT)),
            secret_count=int(snapshot.get("secret_count", 0)),
            scheduler_count=int(snapshot.get("scheduler_count", 0)),
            artifact_registry_gb=Decimal(str(snapshot.get("artifact_registry_gb", "0.0"))),
            unchecked_services=list(snapshot.get("unchecked_services") or []),
            permission_denied=bool(snapshot.get("permission_denied", False)),
        )
    else:
        report = evaluate_billing(
            project_id=os.environ.get("CLOUDSDK_CORE_PROJECT", "gen-lang-client-0538492463"),
            spend_inr=Decimal("0"),
        )

    if report.exit_code != 0:
        alert_text = format_slack_alert(report)
        return [f"GCP_BILLING_WATCHDOG_BREACH ({report.status}): {report.reason}\n{alert_text}"]
    return []


def CheckCloudRunDeployGate(
    workspace_root: str,
    changed_files: Optional[List[str]] = None,
) -> List[str]:
    """Enforces Always-Free Cloud Run spec (min=0, max=1) across services/ and production/."""
    root_str = str(workspace_root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    from production.cloud_run_deploy_gate import (
        CloudRunFreeTierSpec,
        build_free_tier_deploy_cmd,
        build_revision_rollback_cmd,
    )

    errors: List[str] = []
    root = Path(workspace_root)
    project_id = os.environ.get("CLOUDSDK_CORE_PROJECT", "gen-lang-client-0538492463")

    services_dir = root / "services"
    if services_dir.is_dir():
        for svc_dir in sorted(services_dir.iterdir()):
            if not svc_dir.is_dir() or svc_dir.name == "__pycache__" or svc_dir.name.startswith("."):
                continue
            spec_file = svc_dir / "cloud_run_spec.json"
            try:
                if spec_file.is_file():
                    spec_payload = json.loads(spec_file.read_text(encoding="utf-8"))
                    spec = CloudRunFreeTierSpec(**spec_payload)
                else:
                    spec = CloudRunFreeTierSpec(service=svc_dir.name, project=project_id)
                deploy_cmd = build_free_tier_deploy_cmd(spec, f"gcr.io/{spec.project}/{spec.service}:latest")
                rollback_cmd = build_revision_rollback_cmd(spec, f"{spec.service}-00001-rev")
                if "--min-instances=0" not in deploy_cmd or "--max-instances=1" not in deploy_cmd:
                    errors.append(f"CLOUD_RUN_DEPLOY_GATE_FAIL: Free-tier flags missing for services/{svc_dir.name}")
                if not any(arg.startswith("--to-revisions=") for arg in rollback_cmd):
                    errors.append(f"CLOUD_RUN_DEPLOY_GATE_FAIL: Rollback command invalid for services/{svc_dir.name}")
            except Exception as exc:
                errors.append(f"CLOUD_RUN_DEPLOY_GATE_FAIL: services/{svc_dir.name}: {exc}")

    paid_min_rx = re.compile(r"--min-instances(?:=|\s+)0*[1-9]\d*")
    for rel in changed_files or []:
        rel_norm = rel.strip().replace("\\", "/")
        if not (rel_norm.startswith("production/") or rel_norm.startswith("services/")):
            continue
        base_name = Path(rel_norm).name
        if rel_norm == "production/cloud_run_deploy_gate.py" or base_name.endswith("_test.py") or base_name.startswith("test_"):
            continue
        target_path = root / rel_norm
        if not target_path.is_file():
            continue
        content = target_path.read_text(encoding="utf-8", errors="ignore")
        if paid_min_rx.search(content):
            errors.append(f"CLOUD_RUN_DEPLOY_GATE_FAIL: Non-zero --min-instances forbidden in {rel_norm}")

    return errors


def CheckBlindspotsAndLiveness(workspace_root: str) -> List[str]:
    """Enforces timestamp skew, disk/git parity, Kythe sha256, CL ID collision, and daemon/lease liveness."""
    root_str = str(workspace_root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    presubmit_dir = str(Path(__file__).resolve().parent)
    if presubmit_dir not in sys.path:
        sys.path.insert(0, presubmit_dir)

    from production.drift_prober import run_blindspot_and_liveness_checks

    res = run_blindspot_and_liveness_checks(Path(workspace_root), prune_leases=False)
    return list(res.get("violations") or [])


def _handle_presubmit_breach(workspace_root: str, errors: List[str]) -> int:
    """Dispatches production/headless_healer.py and alerts #meta-scuba-ui-watchdog on Exit 1."""
    root_str = str(workspace_root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)

    prev_healing = os.environ.get("PRESUBMIT_HEALING")
    if prev_healing != "1":
        os.environ["PRESUBMIT_HEALING"] = "1"
        print("[PRESUBMIT] ⚠️  Failures detected! Autonomously invoking Headless Healer...", file=sys.stderr)
        try:
            from production.headless_healer import heal_monorepo

            healed = heal_monorepo(repo_root=Path(workspace_root))
            if getattr(healed, "success", False) and getattr(healed, "exit_code", 1) == 0:
                print("[PRESUBMIT] 🟢 Healer successfully repaired failures! Proceeding (Exit Code 0).")
                return 0
        except Exception as exc:
            print(f"[PRESUBMIT] Healer failed to auto-recover: {exc}", file=sys.stderr)
        finally:
            if prev_healing is None:
                os.environ.pop("PRESUBMIT_HEALING", None)
            else:
                os.environ["PRESUBMIT_HEALING"] = prev_healing

    error_msg = "\n".join(errors)
    print(error_msg, file=sys.stderr)
    try:
        from production.slack_notifier import resolve_watchdog_channel_id, send_slack_alert

        ws_path = Path(workspace_root)
        resolved_channel = resolve_watchdog_channel_id(repo_root=ws_path)
        send_slack_alert(
            title="Presubmit Gate Blocked (Exit 1)",
            message=f"*Presubmit Gate Failure (Exit 1):* Code commit blocked in `{ws_path.name}`.\n```\n{error_msg[:1000]}\n```",
            severity="CRITICAL",
            canonical_pillar="Pillar 3 (Chromium PRESUBMIT & TAP)",
            root_cause="Automated production/headless_healer.py pass exhausted; manual review required.",
            channel_id=resolved_channel,
            layer="presubmit",
            repo_root=ws_path,
        )
    except Exception:
        pass
    return 1


def CheckChangeOnCommit():
    """Main presubmit entrypoint run before git commit."""
    workspace_root = os.path.dirname(os.path.abspath(__file__))
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("FDE_IN_PRESUBMIT") == "1":
        return _run_presubmit_gates(workspace_root)
    from base.locks import file_lock

    lock_path = os.path.join(workspace_root, ".citc", "presubmit.lock")
    with file_lock(lock_path, timeout_seconds=300, blocking=True):
        return _run_presubmit_gates(workspace_root)


def _run_presubmit_gates(workspace_root, changed_files: Optional[List[str]] = None):
    os.environ["FDE_IN_PRESUBMIT"] = "1"
    errors = []

    resolved_changed = changed_files if changed_files is not None else _get_changed_files(workspace_root)
    tricorder_plan = route_tricorder_checks(resolved_changed)
    print(
        f"[PRESUBMIT] Tricorder Router ({tricorder_plan['mode']}): "
        f"py={tricorder_plan['run_pytest']} | "
        f"buildifier={tricorder_plan['run_buildifier']} | "
        f"gcp_cloud_run={tricorder_plan['run_gcp_billing_watchdog']} | "
        f"schema_wire={tricorder_plan['run_schema_wire_gate']}"
    )

    print("[PRESUBMIT] 1/5 Running Buildifier Starlark check...")
    errors.extend(CheckBuildifier(workspace_root))

    print("[PRESUBMIT] 2/5 Running Portfolio CIO & Hook Integrity Gate...")
    errors.extend(CheckPortfolioCIOAndHooks(workspace_root))

    print("[PRESUBMIT] 3/5 Running Package Visibility Boundary Gate...")
    errors.extend(CheckPackageVisibilityBoundaries(workspace_root))

    print("[PRESUBMIT] 4/5 Running g3doc Integrity & Export Gate...")
    errors.extend(CheckG3docIntegrity(workspace_root))

    print("[PRESUBMIT] Running Service Canonical Parity Gate...")
    if not check_service_canonical_parity(Path(workspace_root)):
        errors.append("SERVICE_PARITY_FAIL: One or more services missing AGENTS.md, GEMINI.md, OWNERS, or BUILD.bazel")

    print("[PRESUBMIT] Running Doc/Skill Drift Gate...")
    if not check_doc_canonical_drift(Path(workspace_root)):
        errors.append("DOC_DRIFT_FAIL: .agents/skills/piper/SKILL.md has service/doc drift")

    print("[PRESUBMIT] Running Living Architecture Invariant Gate...")
    errors.extend(CheckLivingArchitectureInvariants(workspace_root))

    print("[PRESUBMIT] Running Unguarded LLM Client Scanner Gate...")
    errors.extend(CheckUnguardedLLMCalls(workspace_root))

    if tricorder_plan.get("run_schema_wire_gate", True):
        if tricorder_plan.get("schema_files"):
            print(
                f"[PRESUBMIT] Running SQL Additive-Only & Schema Wire Gate "
                f"({len(tricorder_plan['schema_files'])} schema/SQL file(s))..."
            )
        else:
            print("[PRESUBMIT] Running Schema & Wire Breaking Gate...")
        errors.extend(CheckSchemaWireBreaking(workspace_root, changed_files=resolved_changed))
    else:
        print("[PRESUBMIT] Skipping Schema & Wire Breaking Gate (Tricorder: no schema/SQL/.py diff).")

    print("[PRESUBMIT] Running Headless Healer Outage E2E Lock...")
    errors.extend(CheckHeadlessHealerLock(workspace_root))

    print("[PRESUBMIT] Running Permanent .DS_Store Artifact Blocker Gate...")
    errors.extend(CheckDSStoreArtifact(workspace_root))

    print("[PRESUBMIT] Running Artifact & Symlink Integrity Gate...")
    errors.extend(CheckArtifactAndSymlinkGate(workspace_root))

    print("[PRESUBMIT] Running Permanent PII & Secret Blocker Gate...")
    errors.extend(CheckPIIAndSecretGate(workspace_root))

    print("[PRESUBMIT] Running Deterministic Service Contract Gate...")
    errors.extend(CheckDeterministicServiceContract(workspace_root))

    print("[PRESUBMIT] Running Blind-Spots & Air-Gap Liveness Gate...")
    errors.extend(CheckBlindspotsAndLiveness(workspace_root))

    if tricorder_plan["run_gcp_billing_watchdog"] or os.environ.get("GCP_BILLING_SNAPSHOT_JSON"):
        print("[PRESUBMIT] Running GCP Billing & Quota Watchdog Gate...")
        errors.extend(CheckGcpBillingWatchdog(workspace_root))
    else:
        print("[PRESUBMIT] Skipping GCP Billing Watchdog (Tricorder: no production/|services/ diff).")

    if tricorder_plan["run_cloud_run_deploy_gate"]:
        print("[PRESUBMIT] Running Cloud Run Free-Tier Deploy Gate...")
        errors.extend(CheckCloudRunDeployGate(workspace_root, changed_files=tricorder_plan["infra_files"]))
    else:
        print("[PRESUBMIT] Skipping Cloud Run Free-Tier Deploy Gate (Tricorder: no production/|services/ diff).")

    def CheckGoldenRouterAndG3docParity(workspace_root: str) -> List[str]:
        """Runs golden 0/1 router evals on skill/router changes and warns on public service symbol drift."""
        errors: List[str] = []
        changed = _get_changed_files(workspace_root)
        if not changed:
            return errors
        if any(p.startswith(".agents/skills/") or p == "production/deterministic_router.py" for p in changed):
            eval_proc = subprocess.run(
                [sys.executable, "-m", "pytest", "--disable-socket", "production/deterministic_router_test.py"],
                cwd=workspace_root,
                capture_output=True,
                text=True,
            )
            eval_out = f"{eval_proc.stdout or ''}\n{eval_proc.stderr or ''}"
            if _is_zero_tests_pytest(eval_proc.returncode, eval_out) or eval_proc.returncode != 0:
                errors.append(f"GOLDEN_EVAL_FAIL: deterministic_router_test.py failed:\n{eval_proc.stdout}\n{eval_proc.stderr}")

        g3doc_touched = any(p.startswith("g3doc/") for p in changed)
        svc_py_changed = [
            p for p in changed if p.startswith("services/") and p.endswith(".py") and not p.endswith("_test.py")
        ]
        if svc_py_changed and not g3doc_touched:
            diff_proc = subprocess.run(
                ["git", "diff", "-U0", "--", *svc_py_changed],
                cwd=workspace_root,
                capture_output=True,
                text=True,
            )
            public_def = re.search(r"^\+(?:def|class)\s+[A-Za-z][A-Za-z0-9_]*", diff_proc.stdout, re.MULTILINE)
            if public_def:
                print(
                    f"[PRESUBMIT] ⚠️ G3DOC_PARITY_WARN: Public symbol changed in {svc_py_changed[0]} without g3doc/ update.",
                    file=sys.stderr,
                )
        return errors


    print("[PRESUBMIT] Running Golden Router Eval & g3doc Parity Gate...")
    errors.extend(CheckGoldenRouterAndG3docParity(workspace_root))

    if tricorder_plan["run_pytest"]:
        print("[PRESUBMIT] 5/5 Running Hermetic Unit Test Battery...")
        errors.extend(CheckHermeticTests(workspace_root))
    else:
        print("[PRESUBMIT] 5/5 Skipping Hermetic Unit Test Battery (Tricorder: no *.py diff).")

    if errors:
        return _handle_presubmit_breach(workspace_root, errors)

    print("[PRESUBMIT] ALL VALVES GREEN (Exit Code 0)")
    return 0


if __name__ == "__main__":
    if "--pii-only" in sys.argv:
        target_ws = os.path.dirname(os.path.abspath(__file__))
        if "--workspace" in sys.argv:
            idx = sys.argv.index("--workspace")
            if idx + 1 < len(sys.argv):
                target_ws = sys.argv[idx + 1]
        sys.exit(enforce_pii_and_secret_gate(target_ws))
    sys.exit(CheckChangeOnCommit())
