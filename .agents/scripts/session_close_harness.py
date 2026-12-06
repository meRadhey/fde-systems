#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""FDE-Systems Canonical Session Close Harness (Piper/CitC Ritual).

Executes the Google-grade presubmit and invariant battery before session close:
1. Valve 1: Git Hygiene & Secret Leak Prevention.
2. Valve 2: Python AST & Syntax Integrity.
3. Valve 3: Chromium PRESUBMIT.py & Buildifier Starlark Check.
4. Valve 4: Blaze SandboxFS Hermetic Test Battery (--disable-socket).
"""

import os
import sys
import json
import ast
import subprocess
import argparse
from pathlib import Path


def run_valve_1_hygiene(repo_root: Path):
    """Valve 1: Assert no secrets or dangerous keys in working tree."""
    res = subprocess.run(["git", "status", "--porcelain"], cwd=str(repo_root), capture_output=True, text=True)
    lines = [l.strip() for l in res.stdout.strip().splitlines() if l.strip()]
    suspicious = [l for l in lines if any(x in l.lower() for x in [".env", "id_rsa", "secret", "private.key"])]
    if suspicious:
        return False, f"Sensitive uncommitted files detected: {suspicious}"
    return True, f"Working tree hygienic ({len(lines)} uncommitted changes detected)"


def run_valve_2_ast(repo_root: Path):
    """Valve 2: Assert all Python files compile cleanly via AST."""
    py_files = list(repo_root.glob("**/*.py"))
    py_files = [f for f in py_files if "bazel-" not in str(f) and ".venv" not in str(f)]
    for f in py_files:
        try:
            with open(f, "r", encoding="utf-8") as fh:
                ast.parse(fh.read(), filename=str(f))
        except SyntaxError as e:
            return False, f"SyntaxError in {f}: {e}"
    return True, f"Verified {len(py_files)} Python files via AST"


def run_valve_3_and_4_presubmit(repo_root: Path):
    """Valves 3 & 4: Run root PRESUBMIT.py (Buildifier + Hermetic Pytest)."""
    presubmit_path = repo_root / "PRESUBMIT.py"
    if not presubmit_path.is_file():
        return False, "PRESUBMIT.py missing at repo root"
    res = subprocess.run([sys.executable, str(presubmit_path)], cwd=str(repo_root), capture_output=True, text=True)
    if res.returncode != 0:
        return False, f"PRESUBMIT failed (Exit {res.returncode}):\n{res.stderr or res.stdout}"
    return True, "PRESUBMIT.py (Buildifier + Hermetic Pytest) passed cleanly (Exit Code 0)"


def main():
    parser = argparse.ArgumentParser(description="FDE-Systems Session Close Harness")
    parser.add_argument("--stream", default="master", help="Git stream / branch")
    parser.add_argument("--session-id", default=None, help="Conversation ID")
    parser.add_argument("--json", action="store_true", help="Output JSON receipt")
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parent.parent.parent

    print("================================================================================")
    print("       FDE-SYSTEMS CANONICAL SESSION CLOSE HARNESS (PIPER/CITC RITUAL)          ")
    print("================================================================================")
    print(f"Target Repository : {repo_root}")
    print(f"Stream Name       : {args.stream}")
    print(f"Session ID        : {args.session_id}")
    print("--------------------------------------------------------------------------------")

    v1_pass, v1_msg = run_valve_1_hygiene(repo_root)
    print(f"[{'PASS' if v1_pass else 'FAIL'}] Valve 1: Hygiene & Secret Leak Prevention: {v1_msg}")

    v2_pass, v2_msg = run_valve_2_ast(repo_root)
    print(f"[{'PASS' if v2_pass else 'FAIL'}] Valve 2: Python AST Syntax Guard: {v2_msg}")

    v34_pass, v34_msg = run_valve_3_and_4_presubmit(repo_root)
    print(f"[{'PASS' if v34_pass else 'FAIL'}] Valve 3 & 4: Chromium PRESUBMIT & Hermetic Pytest: {v34_msg}")

    all_passed = v1_pass and v2_pass and v34_pass
    print("================================================================================")
    if all_passed:
        print(">>> ALL CANONICAL VALVES GREEN. SESSION READY FOR CLEAN HANDOFF (Exit 0) <<<")
        sys.exit(0)
    else:
        print(">>> INVARIANT BREACH DETECTED. SESSION CLOSE BLOCKED (Exit 1) <<<", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
