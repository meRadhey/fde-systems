# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit tests for production.service_pillar_auditor & headless healing loop."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest

from production.service_pillar_auditor import (
    ARCHETYPE_B_SIGNAL_PATTERN_ENGINE,
    ARCHETYPE_C_TRANSACTIONAL_CORE,
    audit_service,
    classify_service_archetype,
)
from production.headless_healer import (
    heal_service_parity,
    is_protected_file,
)


class ServicePillarAuditorTest(unittest.TestCase):
    """Deterministic Unit Tests for Service Pillar Auditor and Autonomous Heal Loop."""

    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parent.parent
        self.now_utc = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
        self.sent_alerts: list[dict] = []

    def mock_alert_transport(self, req, timeout: float) -> tuple[int, str]:
        """Hermetic in-memory alert transport."""
        data = json.loads(req.data.decode("utf-8"))
        self.sent_alerts.append(data)
        return 200, json.dumps({"ok": True})

    def test_audit_compliant_life_ops_passes_exit_0(self) -> None:
        """Universal Pillars & Archetype B gates pass cleanly with Exit 0 on services/life_ops."""
        target_path = "services/life_ops"
        if not (self.repo_root / "services/life_ops" / "life_ops_engine.py").is_file():
            citc_base = self.repo_root.parent if self.repo_root.parent.name == ".citc" else self.repo_root / ".citc"
            stream_life_ops = citc_base / "stream_cl_20261128_life_ops" / "services" / "life_ops"
            if stream_life_ops.is_dir() and (stream_life_ops / "life_ops_engine.py").is_file():
                target_path = str(stream_life_ops)
        report = audit_service(
            service_path=target_path,
            cl_id="CL_20261128_00000031",
            now_utc=self.now_utc,
            repo_root=self.repo_root,
            alert_transport=self.mock_alert_transport,
        )
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.decision, "APPROVED")
        self.assertEqual(report.archetype, ARCHETYPE_B_SIGNAL_PATTERN_ENGINE)
        self.assertEqual(len(report.violations), 0)

        # Check pillar names
        pillars = {r.pillar for r in report.pillar_results}
        self.assertIn("Niche Archetype Classification", pillars)
        self.assertIn("Governance & Hermetic Build", pillars)
        self.assertIn("Live AST & Runtime Execution Wiring", pillars)
        self.assertIn("Archetype B: Signal/Pattern Engine Gates", pillars)

    def test_audit_compliant_portfolio_passes_exit_0(self) -> None:
        """Universal Pillars & Archetype C gates pass cleanly with Exit 0 on services/portfolio."""
        report = audit_service(
            service_path="services/portfolio",
            cl_id="CL_20261128_958038cb",
            now_utc=self.now_utc,
            repo_root=self.repo_root,
            alert_transport=self.mock_alert_transport,
        )
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.decision, "APPROVED")
        self.assertEqual(report.archetype, ARCHETYPE_C_TRANSACTIONAL_CORE)
        self.assertEqual(len(report.violations), 0)

        pillars = {r.pillar for r in report.pillar_results}
        self.assertIn("Niche Archetype Classification", pillars)
        self.assertIn("Governance & Hermetic Build", pillars)
        self.assertIn("Live AST & Runtime Execution Wiring", pillars)
        self.assertIn("Archetype C: Transactional Core Gates", pillars)

    def test_unknown_archetype_fails_closed_exit_2(self) -> None:
        """Missing or unclassified archetype triggers fail-closed Exit 2 and MetaScuba alert."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            svc_dir = Path(tmp_dir) / "services" / "unknown_svc"
            svc_dir.mkdir(parents=True, exist_ok=True)
            # Create slo.json without archetype
            (svc_dir / "slo.json").write_text(json.dumps({"service": "unknown_svc"}), encoding="utf-8")
            (svc_dir / "CONTEXT.md").write_text("# Ambiguous Context without archetype\n", encoding="utf-8")

            report = audit_service(
                service_path=str(svc_dir),
                cl_id="CL_20261128_00000031",
                now_utc=self.now_utc,
                repo_root=Path(tmp_dir),
                alert_transport=self.mock_alert_transport,
            )
            self.assertEqual(report.exit_code, 2)
            self.assertEqual(report.decision, "FAIL_CLOSED_EXIT_2")
            self.assertIn("UNKNOWN_ARCHETYPE", report.violations[0])

            # Verify MetaScuba alert was dispatched
            self.assertTrue(any("UNKNOWN_ARCHETYPE" in str(a) for a in self.sent_alerts))

    def test_bypass_token_fails_exit_1(self) -> None:
        """Forbidden SRE bypass token (BYPASS_PIPER) causes immediate Exit 1 breach."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            svc_dir = Path(tmp_dir) / "services" / "leaky_svc"
            svc_dir.mkdir(parents=True, exist_ok=True)
            (svc_dir / "slo.json").write_text(json.dumps({"service": "leaky_svc", "archetype": "B: Signal/Pattern Engine"}), encoding="utf-8")
            (svc_dir / "CONTEXT.md").write_text("# Context Archetype B: Signal/Pattern Engine\n", encoding="utf-8")
            (svc_dir / "OWNERS").write_text("sre@google.com\n", encoding="utf-8")
            (svc_dir / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
            (svc_dir / "GEMINI.md").write_text("# Gemini\n", encoding="utf-8")
            (svc_dir / "BUILD.bazel").write_text('package(default_visibility = ["//visibility:private"])\n', encoding="utf-8")

            # Source file with bypass token
            (svc_dir / "engine.py").write_text(
                "from base.trace import traced\n"
                "# BYPASS_PIPER = True\n"
                "@traced()\n"
                "def main(argv=None) -> int:\n"
                "    return 0\n",
                encoding="utf-8",
            )

            report = audit_service(
                service_path=str(svc_dir),
                cl_id="CL_20261128_00000031",
                now_utc=self.now_utc,
                repo_root=Path(tmp_dir),
                alert_transport=self.mock_alert_transport,
            )
            self.assertEqual(report.exit_code, 1)
            self.assertEqual(report.decision, "BREACH_EXIT_1")
            self.assertTrue(any("BYPASS_PIPER" in v for v in report.violations))

    def test_dummy_return_zero_fails_exit_1(self) -> None:
        """Entrypoint with dummy return 0 without routing fails anti-stub check."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            svc_dir = Path(tmp_dir) / "services" / "stub_svc"
            svc_dir.mkdir(parents=True, exist_ok=True)
            (svc_dir / "slo.json").write_text(json.dumps({"service": "stub_svc", "archetype": "B: Signal/Pattern Engine"}), encoding="utf-8")
            (svc_dir / "CONTEXT.md").write_text("# Context Archetype B: Signal/Pattern Engine\n", encoding="utf-8")
            (svc_dir / "OWNERS").write_text("sre@google.com\n", encoding="utf-8")
            (svc_dir / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
            (svc_dir / "GEMINI.md").write_text("# Gemini\n", encoding="utf-8")
            (svc_dir / "BUILD.bazel").write_text('package(default_visibility = ["//visibility:private"])\n', encoding="utf-8")

            # Source file with dummy return 0
            (svc_dir / "engine.py").write_text(
                "from base.trace import traced\n"
                "@traced()\n"
                "def main(argv=None) -> int:\n"
                "    return 0\n",
                encoding="utf-8",
            )

            report = audit_service(
                service_path=str(svc_dir),
                cl_id="CL_20261128_00000031",
                now_utc=self.now_utc,
                repo_root=Path(tmp_dir),
                alert_transport=self.mock_alert_transport,
            )
            self.assertEqual(report.exit_code, 1)
            self.assertTrue(any("Anti-Stub Violation" in v for v in report.violations))

    def test_headless_heal_service_parity_and_confirmation(self) -> None:
        """Autonomous self-heal completes bounded repairs, passes gates, and dispatches HEAL_CONFIRMED."""
        if os.environ.get("_HEADLESS_HEAL_ACTIVE") == "1":
            return
        target_dir = self.repo_root / "services/life_ops"
        import subprocess
        from unittest.mock import patch
        mock_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout="OK", stderr="")
        with patch("production.headless_healer.subprocess.run", return_value=mock_proc):
            receipt = heal_service_parity(
                service_dir=target_dir,
                repo_root=self.repo_root,
                max_attempts=2,
                now_utc=self.now_utc,
                alert_transport=self.mock_alert_transport,
            )
        self.assertTrue(receipt.success)
        self.assertEqual(receipt.exit_code, 0)
        self.assertIn("HEAL_CONFIRMED", receipt.reason)

        # Verify HEAL_CONFIRMED alert was dispatched to MetaScuba
        self.assertTrue(any("HEAL_CONFIRMED" in str(a) for a in self.sent_alerts))

    def test_protected_path_violation_triggers_escalation(self) -> None:
        """Attempting to mutate protected files (OWNERS, bin/piper) immediately escalates to Exit 1."""
        receipt = heal_service_parity(
            service_dir=self.repo_root / "services/life_ops",
            repo_root=self.repo_root,
            max_attempts=2,
            now_utc=self.now_utc,
            alert_transport=self.mock_alert_transport,
            target_paths=["OWNERS", "bin/piper"],
        )
        self.assertFalse(receipt.success)
        self.assertEqual(receipt.exit_code, 1)
        self.assertIn("Protected path mutation attempt blocked", receipt.reason)

        # Verify HEAL_ESCALATED alert was dispatched to MetaScuba
        self.assertTrue(any("HEAL_ESCALATED" in str(a) for a in self.sent_alerts))


if __name__ == "__main__":
    unittest.main()
