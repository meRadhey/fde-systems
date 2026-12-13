"""Contract tests for the 24-Lock Hermetic Air-Gap Control Plane & Topo Attestation."""
from __future__ import annotations

import ast
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


class HermeticAirgapContractTest(unittest.TestCase):
    """Red-Green-Refactor F2P contract tests for all 24 control-plane locks."""

    def test_01_schemas_module_and_pydantic_v2_extra_forbid(self) -> None:
        from base import schemas

        for model_name in (
            "IntentContract",
            "RedProofContract",
            "GateReceipt",
            "CostMatrix",
            "TopoAttestation",
        ):
            self.assertTrue(hasattr(schemas, model_name), f"Missing {model_name}")
            cls = getattr(schemas, model_name)
            self.assertEqual(cls.model_config.get("extra"), "forbid")

    def test_02_cost_matrix_hard_stop_exit_2(self) -> None:
        from base.schemas import CostMatrix

        cm = CostMatrix(max_heal_budget_usd=1.0, spent_usd=1.5)
        self.assertTrue(cm.is_exhausted())
        self.assertEqual(cm.exit_code_on_breach(), 2)

    def test_03_sponge_pii_redaction(self) -> None:
        from base import sponge

        self.assertTrue(hasattr(sponge, "redact_pii"))
        raw = "token=" + "xoxb-" + "1234567890-abcdef email=user@example.com"
        redacted = sponge.redact_pii(raw)
        self.assertNotIn("xoxb-" + "1234567890-abcdef", redacted)
        self.assertNotIn("user@example.com", redacted)

    def test_04_sniper_ast_guards_and_kythe_index(self) -> None:
        from util import sniper

        self.assertTrue(hasattr(sniper, "scan_tier2_money_ast"))
        self.assertTrue(hasattr(sniper, "build_symbol_caller_index"))
        bad_code = "def calc():\n    return float('1.5')\n"
        violations = sniper.scan_tier2_money_ast(bad_code, "services/vqlake/calc.py")
        self.assertTrue(any("float(" in v for v in violations))

    def test_05_piper_canonicalize_topo_sort_attest(self) -> None:
        res = subprocess.run(
            [sys.executable, "bin/piper", "canonicalize", "--topo-sort", "--attest"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        data = json.loads(res.stdout)
        self.assertIn("nodes", data)
        self.assertIn("root_sha256", data)
        self.assertGreaterEqual(len(data["nodes"]), 8)

    def test_06_piper_test_unified_runner(self) -> None:
        res = subprocess.run(
            [
                sys.executable,
                "bin/piper",
                "test",
                "tests.test_hermetic_airgap.HermeticAirgapContractTest.test_07_agents_and_gemini_md_budgets_and_no_yaml",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)

    def test_07_agents_and_gemini_md_budgets_and_no_yaml(self) -> None:
        agents = (REPO_ROOT / "AGENTS.md").read_bytes()
        gemini = (REPO_ROOT / "GEMINI.md").read_bytes()
        self.assertLess(len(agents), 24000)
        self.assertLess(len(gemini), 8000)
        self.assertFalse(agents.startswith(b"---"))
        self.assertFalse(gemini.startswith(b"---"))

    def test_08_piper_test_namespace_dir_without_init_py(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tfile = Path(tmpdir) / "sample_test.py"
            tfile.write_text("def test_ok():\n    assert 1 + 1 == 2\n", encoding="utf-8")
            res = subprocess.run(
                [sys.executable, "bin/piper", "test", tmpdir],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
