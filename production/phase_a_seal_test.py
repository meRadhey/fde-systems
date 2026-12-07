"""Positive (0) and Negative (1) deterministic tests for Phase A Control-Plane Seal & Freeze."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import PRESUBMIT
from scripts.pre_tool_guard import check_control_plane_and_read_receipts


class PhaseASealTest(unittest.TestCase):
    def test_01_forensic_gate_path_expansion_positive(self) -> None:
        fg = Path(__file__).resolve().parents[1] / "services" / "idfc_dispute" / "forensic_gate.py"
        src = fg.read_text(encoding="utf-8")
        self.assertIn("Path.home()", src)
        self.assertNotIn("Path('$HOME", src)

    def test_02_deterministic_service_contract_allows_baseline_36_positive(self) -> None:
        root = Path(__file__).resolve().parents[1]
        baseline = root / ".citc" / "legacy_silent_catches_baseline.json"
        if not baseline.exists() and root.parent.name == ".citc":
            baseline = root.parent.parent / ".citc" / "legacy_silent_catches_baseline.json"
            root = root.parent.parent
        self.assertTrue(baseline.exists())
        data = json.loads(baseline.read_text(encoding="utf-8"))
        self.assertGreaterEqual(data["count"], 36)
        errors = PRESUBMIT.CheckDeterministicServiceContract(str(root))
        silent_errs = [e for e in errors if "New silent except:pass" in e]
        self.assertEqual(silent_errs, [])

    def test_03_deterministic_service_contract_rejects_37th_silent_catch_negative(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".citc").mkdir()
            (root / ".citc" / "legacy_silent_catches_baseline.json").write_text(
                json.dumps({"count": 0, "entries": []}), encoding="utf-8"
            )
            svc = root / "services" / "demo"
            svc.mkdir(parents=True)
            (svc / "bad.py").write_text("def f():\n    try:\n        x = 1\n    except Exception:\n        pass\n")
            errors = PRESUBMIT.CheckDeterministicServiceContract(str(root))
            self.assertTrue(any("New silent except:pass" in e for e in errors))

    def test_04_pre_tool_guard_services_unlocked_and_control_plane_frozen_0_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".citc").mkdir()
            # Positive (0): services/* unlocked even without unlock_metadata
            ok, _ = check_control_plane_and_read_receipts(Path("services/botmart/app.py"), root)
            self.assertTrue(ok)

            # Negative (1): control-plane blocked without POSTMORTEM or ROI token
            blocked, reason = check_control_plane_and_read_receipts(Path("bin/piper"), root)
            self.assertFalse(blocked)
            self.assertIn("CONTROL_PLANE_FREEZE", reason)

            # Positive (0): control-plane unlocked with POSTMORTEM-001
            (root / ".citc" / "active_session.json").write_text(
                json.dumps({"unlock_metadata": "POSTMORTEM-001"}), encoding="utf-8"
            )
            unlocked, _ = check_control_plane_and_read_receipts(Path("bin/piper"), root)
            self.assertTrue(unlocked)


if __name__ == "__main__":
    unittest.main()
