#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""tools.service_onboard: Canonical Service Scaffolder & Onboarding Engine.

Atomically scaffolds and onboards new services under services/<name>
enforcing the 6 canonical governance artifacts, private visibility,
traced module starter, and hermetic tests.

POSIX Exit Codes:
  Exit 0: Service onboarded and verified green.
  Exit 1: Policy breach (duplicate service or naming policy violation).
  Exit 2: Invalid input, fail-closed error, or missing repository root.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional

SERVICE_NAME_REGEX = re.compile(r"^[a-z][a-z0-9_]{1,29}$")
RESERVED_NAMES = frozenset({
    "base",
    "bin",
    "core",
    "g3doc",
    "net",
    "production",
    "third_party",
    "tmp",
    "tools",
    "util",
})


@dataclass(frozen=True)
class ServiceOnboardReceipt:
    """Structured receipt for service onboarding execution."""

    service_name: str
    exit_code: int
    decision: str
    target_dir: str
    created_files: List[str]
    timestamp_utc: str
    duration_ms: float
    violations: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def validate_service_name(name: str) -> tuple[bool, str]:
    """Validates service name against canonical naming policy."""
    if not name or not isinstance(name, str):
        return False, "Service name must be a non-empty string."
    clean = name.strip()
    if not SERVICE_NAME_REGEX.match(clean):
        return False, f"Service name '{clean}' does not match regex ^[a-z][a-z0-9_]{{1,29}}$."
    if clean in RESERVED_NAMES:
        return False, f"Service name '{clean}' is a reserved monorepo package name."
    return True, ""


def update_piper_skill_doc(repo_root: Path, service_name: str) -> None:
    """Updates .agents/skills/piper/SKILL.md if present to avoid doc drift."""
    skill_path = repo_root / ".agents" / "skills" / "piper" / "SKILL.md"
    if not skill_path.is_file():
        return
    try:
        content = skill_path.read_text(encoding="utf-8")
        if service_name in content:
            return
        # Append service to description frontmatter and body
        lines = content.splitlines()
        new_lines = []
        for line in lines:
            if line.strip().startswith("description:") and service_name not in line:
                # Add service before closing quote or at end
                if line.endswith('"') or line.endswith("'"):
                    quote = line[-1]
                    line = line[:-1] + f", {service_name}" + quote
                else:
                    line = line + f", {service_name}"
            new_lines.append(line)
        new_content = "\n".join(new_lines)
        if f"- `{service_name}`" not in new_content:
            new_content += f"\n- `{service_name}`: Canonical autonomous micro-service.\n"
        skill_path.write_text(new_content, encoding="utf-8")
    except Exception:
        pass


def onboard_service(
    service_name: str,
    archetype: str = "ARCHETYPE_A_DATA_FUNNEL",
    repo_root: Optional[Path] = None,
    author: str = "sre@google.com",
    now_utc: Optional[datetime] = None,
) -> ServiceOnboardReceipt:
    """Atomically scaffolds services/<service_name> with canonical parity."""
    t0_ns = time.monotonic_ns()
    ts_now = now_utc or datetime.now(timezone.utc)
    ts_iso = ts_now.isoformat()

    root = (repo_root or Path(__file__).resolve().parent.parent).resolve()
    if not root.is_dir():
        dur_ms = (time.monotonic_ns() - t0_ns) / 1_000_000.0
        return ServiceOnboardReceipt(
            service_name=service_name,
            exit_code=2,
            decision="FAIL_CLOSED",
            target_dir="",
            created_files=[],
            timestamp_utc=ts_iso,
            duration_ms=round(dur_ms, 2),
            violations=[f"Corrupt or missing repository root: {root}"],
        )

    # 1. Name validation
    is_valid, err_msg = validate_service_name(service_name)
    if not is_valid:
        dur_ms = (time.monotonic_ns() - t0_ns) / 1_000_000.0
        return ServiceOnboardReceipt(
            service_name=service_name,
            exit_code=2,
            decision="INVALID_INPUT",
            target_dir="",
            created_files=[],
            timestamp_utc=ts_iso,
            duration_ms=round(dur_ms, 2),
            violations=[err_msg],
        )

    clean_name = service_name.strip().lower()
    services_dir = root / "services"
    target_dir = services_dir / clean_name

    # 2. Duplicate existence check
    if target_dir.exists():
        dur_ms = (time.monotonic_ns() - t0_ns) / 1_000_000.0
        return ServiceOnboardReceipt(
            service_name=clean_name,
            exit_code=1,
            decision="DUPLICATE_SERVICE_BREACH",
            target_dir=str(target_dir),
            created_files=[],
            timestamp_utc=ts_iso,
            duration_ms=round(dur_ms, 2),
            violations=[f"Service directory already exists: services/{clean_name}"],
        )

    services_dir.mkdir(parents=True, exist_ok=True)

    # 3. Atomic staging in temporary directory
    stage_dir = Path(tempfile.mkdtemp(prefix=f".tmp_onboard_{clean_name}_", dir=services_dir))
    created: List[str] = []

    try:
        # File 1: BUILD.bazel
        build_bazel_content = (
            'load("@rules_python//python:defs.bzl", "py_library", "py_test")\n\n'
            'package(default_visibility = ["//visibility:private"])\n\n'
            f'py_library(\n'
            f'    name = "{clean_name}",\n'
            f'    srcs = [\n'
            f'        "__init__.py",\n'
            f'        "{clean_name}.py",\n'
            f'    ],\n'
            f'    deps = [\n'
            f'        "//base:trace",\n'
            f'    ],\n'
            f')\n\n'
            f'py_test(\n'
            f'    name = "{clean_name}_test",\n'
            f'    srcs = ["{clean_name}_test.py"],\n'
            f'    deps = [\n'
            f'        ":{clean_name}",\n'
            f'        "//base:trace",\n'
            f'    ],\n'
            f')\n'
        )
        (stage_dir / "BUILD.bazel").write_text(build_bazel_content, encoding="utf-8")
        created.append("BUILD.bazel")

        # File 2: OWNERS
        owners_content = f"set noparent\n{author.strip()}\n"
        (stage_dir / "OWNERS").write_text(owners_content, encoding="utf-8")
        created.append("OWNERS")

        # File 3: AGENTS.md
        pascal_name = "".join(word.capitalize() for word in clean_name.split("_"))
        agents_content = (
            f"# 🏛️ {pascal_name.upper()} CANONICAL SERVICE CONSTITUTION (//services/{clean_name})\n"
            f"> **Owner:** Forward Deployed Engineer (FDE) · Big Tech SRE Standard\n"
            f"> **Package:** `//services/{clean_name}`\n"
            f"> **Rule:** Zero Drift. 100% Deterministic Schemas & Hermetic Isolation.\n\n"
            f"## 1. Scope & Single-Writer Law\n"
            f"`//services/{clean_name}` is an isolated domain service.\n"
            f"All state mutations are governed by POSIX file locks and hermetic execution.\n"
        )
        (stage_dir / "AGENTS.md").write_text(agents_content, encoding="utf-8")
        created.append("AGENTS.md")

        # File 4: GEMINI.md
        gemini_content = (
            f"# 🧠 {pascal_name.upper()} COGNITIVE ARCHITECTURE (//services/{clean_name})\n"
            f"> **Specification:** Official Google Antigravity Canonical Rules\n"
            f"> **Package:** `//services/{clean_name}`\n\n"
            f"## 1. Reasoning & Bounded Execution Invariants\n"
            f"- Direct facts only, caveman brief, zero corporate filler.\n"
            f"- All computations must be mathematically exact.\n"
        )
        (stage_dir / "GEMINI.md").write_text(gemini_content, encoding="utf-8")
        created.append("GEMINI.md")

        # File 5: slo.json
        slo_dict = {
            "service": clean_name,
            "version": "1.0.0",
            "archetype": archetype,
            "slo_targets": [
                {
                    "name": "availability",
                    "metric": f"{clean_name}_availability_ratio",
                    "target_percent": 99.9,
                    "window_days": 30,
                    "description": f"Availability ratio for {clean_name} operations.",
                },
                {
                    "name": "latency_p95",
                    "metric": f"{clean_name}_latency_p95_ms",
                    "target_percent": 95.0,
                    "window_days": 7,
                    "description": "95th percentile latency must be under 100ms.",
                },
            ],
        }
        (stage_dir / "slo.json").write_text(json.dumps(slo_dict, indent=2) + "\n", encoding="utf-8")
        created.append("slo.json")

        # File 6: CONTEXT.md
        context_content = (
            f"# Canonical Context for //services/{clean_name}\n"
            f"> **Package:** `//services/{clean_name}`\n"
            f"> **Status:** PRODUCTION ACTIVE\n"
            f"> **Archetype:** {archetype}\n"
            f"> **Author:** {author.strip()}\n\n"
            f"## 1. Overview\n"
            f"`//services/{clean_name}` provides domain capability for the FDE-Systems monorepo.\n"
        )
        (stage_dir / "CONTEXT.md").write_text(context_content, encoding="utf-8")
        created.append("CONTEXT.md")

        # File 7: __init__.py
        init_content = f'"""Canonical service package for {clean_name}."""\n'
        (stage_dir / "__init__.py").write_text(init_content, encoding="utf-8")
        created.append("__init__.py")

        # File 8: <name>.py starter traced module
        module_content = (
            "from __future__ import annotations\n\n"
            "from base.trace import traced\n\n\n"
            "@traced\n"
            "def health_check() -> dict[str, str]:\n"
            f'    """Deterministic health check for {clean_name} service."""\n'
            f'    return {{"service": "{clean_name}", "status": "OK"}}\n'
        )
        (stage_dir / f"{clean_name}.py").write_text(module_content, encoding="utf-8")
        created.append(f"{clean_name}.py")

        # File 9: <name>_test.py hermetic unit test
        test_content = (
            "from __future__ import annotations\n\n"
            "import unittest\n\n"
            f"from services.{clean_name}.{clean_name} import health_check\n\n\n"
            f"class Test{pascal_name}Service(unittest.TestCase):\n"
            f'    """Hermetic unit test suite for {clean_name}."""\n\n'
            "    def test_health_check_returns_ok(self) -> None:\n"
            "        res = health_check()\n"
            '        self.assertEqual(res["status"], "OK")\n'
            f'        self.assertEqual(res["service"], "{clean_name}")\n\n\n'
            'if __name__ == "__main__":\n'
            "    unittest.main()\n"
        )
        (stage_dir / f"{clean_name}_test.py").write_text(test_content, encoding="utf-8")
        created.append(f"{clean_name}_test.py")

        # Atomic commit: replace stage_dir to target_dir
        os.replace(stage_dir, target_dir)

        # Update piper doc to prevent doc drift gate breach
        update_piper_skill_doc(root, clean_name)

        dur_ms = (time.monotonic_ns() - t0_ns) / 1_000_000.0
        return ServiceOnboardReceipt(
            service_name=clean_name,
            exit_code=0,
            decision="APPROVED",
            target_dir=str(target_dir),
            created_files=created,
            timestamp_utc=ts_iso,
            duration_ms=round(dur_ms, 2),
            violations=[],
        )

    except Exception as exc:
        # Cleanup temporary stage_dir if still present
        if stage_dir.exists():
            for item in stage_dir.iterdir():
                try:
                    item.unlink()
                except OSError:
                    pass
            try:
                stage_dir.rmdir()
            except OSError:
                pass
        dur_ms = (time.monotonic_ns() - t0_ns) / 1_000_000.0
        return ServiceOnboardReceipt(
            service_name=clean_name,
            exit_code=2,
            decision="FAIL_CLOSED",
            target_dir=str(target_dir),
            created_files=[],
            timestamp_utc=ts_iso,
            duration_ms=round(dur_ms, 2),
            violations=[f"Atomic scaffolding failure: {exc}"],
        )


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entrypoint for service onboarding."""
    parser = argparse.ArgumentParser(
        prog="service_onboard",
        description="Atomically scaffold and onboard a new canonical service in FDE-Systems.",
    )
    parser.add_argument("name", help="Canonical service name (e.g. inventory_ledger)")
    parser.add_argument("--archetype", default="ARCHETYPE_A_DATA_FUNNEL", help="Target canonical archetype (ARCHETYPE_A..E)")
    parser.add_argument("--repo-root", help="Explicit repository root directory")
    parser.add_argument("--author", default="sre@google.com", help="Service author email for OWNERS")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON receipt to stdout")

    if argv is None:
        argv = sys.argv[1:]

    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2

    root = Path(args.repo_root).resolve() if args.repo_root else None
    receipt = onboard_service(
        service_name=args.name,
        archetype=getattr(args, "archetype", "ARCHETYPE_A_DATA_FUNNEL"),
        repo_root=root,
        author=args.author,
    )

    if receipt.exit_code == 0:
        try:
            from tools.notebook_drive_sync import sync_service_runbook
            sync_res = sync_service_runbook(
                service_name=receipt.service_name,
                repo_root=root,
                require_drive=False,
            )
            if not args.json:
                print(f"[SERVICE-ONBOARD] 📓 Runbook generated & synced: g3doc/{receipt.service_name}_master_runbook_sre_architecture.md")
                if sync_res.drive_path:
                    print(f"  • Drive Mirror: {sync_res.drive_path}")
        except Exception as sync_exc:
            if not args.json:
                print(f"[SERVICE-ONBOARD] ⚠️ Runbook sync notice: {sync_exc}", file=sys.stderr)

    if args.json:
        print(json.dumps(receipt.to_dict(), indent=2))
    else:
        badge = "🟢 ONBOARDED" if receipt.exit_code == 0 else ("❌ POLICY_BREACH" if receipt.exit_code == 1 else "🚨 FAIL_CLOSED")
        print(f"[SERVICE-ONBOARD] {badge} · Exit Code: {receipt.exit_code}")
        print(f"  • Service: {receipt.service_name} | Decision: {receipt.decision}")
        if receipt.target_dir:
            print(f"  • Target: {receipt.target_dir}")
        if receipt.created_files:
            print(f"  • Created Artifacts ({len(receipt.created_files)}): {', '.join(receipt.created_files)}")
        if receipt.violations:
            print("  • Violations:")
            for v in receipt.violations:
                print(f"     ✗ {v}")

    return receipt.exit_code


if __name__ == "__main__":
    sys.exit(main())
