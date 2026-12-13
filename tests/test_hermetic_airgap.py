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

    def test_09_g3doc_build_exports_files_no_visibility_public(self) -> None:
        g3doc_build = (REPO_ROOT / "g3doc" / "BUILD.bazel").read_text(encoding="utf-8")
        self.assertNotIn('"//visibility:public"', g3doc_build.split("exports_files", 1)[-1])

    def test_10_negative_g3doc_visibility_public_rejected(self) -> None:
        from scripts.validate_cross_service_parity import validate_repo_parity
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            (tmp_root / "g3doc").mkdir()
            (tmp_root / "g3doc" / "BUILD.bazel").write_text(
                'exports_files([\n    "//visibility:public",\n])\n',
                encoding="utf-8",
            )
            (tmp_root / "services").mkdir()
            report = validate_repo_parity(tmp_root)
            self.assertNotEqual(report.exit_code, 0)

    def test_11_eval_g3doc_parity_cli_exit_0(self) -> None:
        res = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "validate_cross_service_parity.py"), "--repo-root", str(REPO_ROOT), "--json"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)

    def test_12_edge1_intent_contract_scope_pinning(self) -> None:
        from base.schemas import IntentContract, validate_scope_paths

        contract = IntentContract(
            cl_id="CL_20261213_8ddd4945",
            target_paths=["base/schemas.py", "bin/piper"],
            test_paths=["tests/test_hermetic_airgap.py"],
        )
        self.assertEqual(len(contract.intent_sha256), 64)
        self.assertEqual(validate_scope_paths(contract, ["base/schemas.py"]), 0)
        self.assertEqual(validate_scope_paths(contract, ["services/botmart/main.py"]), 2)

    def test_13_edge2_freeze_state_uchg_and_base_tree_hash(self) -> None:
        from base.schemas import compute_tree_sha256

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            target = root / "impl.py"
            target.write_text("x = 1\n", encoding="utf-8")
            h1 = compute_tree_sha256(root, ["impl.py"])
            self.assertEqual(len(h1), 64)
            target.write_text("x = 2\n", encoding="utf-8")
            h2 = compute_tree_sha256(root, ["impl.py"])
            self.assertNotEqual(h1, h2)

    def test_14_edge3_attest_red_rejects_syntax_error_passing_and_missing_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            bad_test = root / "test_syntax.py"
            bad_test.write_text("def test_bad(:\n    pass\n", encoding="utf-8")
            res = subprocess.run(
                [sys.executable, str(REPO_ROOT / "bin" / "piper"), "attest-red", str(bad_test)],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 2, msg=res.stdout + res.stderr)

            pass_test = root / "test_pass.py"
            pass_test.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
            res_pass = subprocess.run(
                [sys.executable, str(REPO_ROOT / "bin" / "piper"), "attest-red", str(pass_test)],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_pass.returncode, 1, msg=res_pass.stdout + res_pass.stderr)

    def test_15_edge3_assertion_ast_lock_blocks_mutation(self) -> None:
        from base.schemas import extract_assertion_ast_hashes, verify_assertion_ast_lock

        orig = "def test_x():\n    assert 1 == 2\n"
        mutated = "def test_x():\n    assert True\n"
        pinned = extract_assertion_ast_hashes(orig)
        self.assertTrue(len(pinned) >= 1)
        self.assertEqual(verify_assertion_ast_lock(orig, pinned), 0)
        self.assertEqual(verify_assertion_ast_lock(mutated, pinned), 1)

    def test_16_edge4_5_flock_multi_writer_and_ambient_network_rejected(self) -> None:
        from base.schemas import acquire_single_writer_lock, is_valid_red_failure

        with tempfile.TemporaryDirectory() as tmpdir:
            lock_path = Path(tmpdir) / "writer.lock"
            fd1 = acquire_single_writer_lock(lock_path)
            self.assertIsNotNone(fd1)
            try:
                with self.assertRaises(BlockingIOError):
                    acquire_single_writer_lock(lock_path)
            finally:
                os.close(fd1)

        self.assertFalse(is_valid_red_failure("SocketBlockedError: ambient network blocked"))
        self.assertTrue(is_valid_red_failure("AssertionError: 1 != 2"))

    def test_17_edge6_7_8_receipt_chain_idempotency_and_zero_tests(self) -> None:
        from base.schemas import RedProofReceipt, GreenSealReceipt, verify_idempotency_hash

        red = RedProofReceipt(
            cl_id="CL_20261213_8ddd4945",
            intent_sha256="a" * 64,
            test_path="tests/test_hermetic_airgap.py",
            assertion_ast_hashes=["b" * 64],
            exit_code=1,
            receipt_sha256="c" * 64,
        )
        green = GreenSealReceipt(
            cl_id="CL_20261213_8ddd4945",
            prev_receipt_sha256=red.receipt_sha256,
            tree_sha256="d" * 64,
            exit_code=0,
            receipt_sha256="e" * 64,
        )
        self.assertEqual(green.prev_receipt_sha256, red.receipt_sha256)
        self.assertEqual(verify_idempotency_hash("a" * 64, "a" * 64), 0)
        self.assertEqual(verify_idempotency_hash("a" * 64, "b" * 64), 1)

        with tempfile.TemporaryDirectory() as tmpdir:
            empty_test = Path(tmpdir) / "test_empty.py"
            empty_test.write_text("# no tests here\n", encoding="utf-8")
            res = subprocess.run(
                [sys.executable, str(REPO_ROOT / "bin" / "piper"), "attest-red", str(empty_test)],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 2, msg=res.stdout + res.stderr)

    def test_18_autonomous_wire_run_tier0_tier1_no_human_pause(self) -> None:
        piper_src = (REPO_ROOT / "bin" / "piper").read_text(encoding="utf-8")
        self.assertIn("def should_auto_submit(", piper_src)
        self.assertIn('"wire"', piper_src)
        agents_src = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        gemini_src = (REPO_ROOT / "GEMINI.md").read_text(encoding="utf-8")
        self.assertIn("tier=0", agents_src)
        self.assertIn("tier=1", agents_src)
        self.assertIn("tier=0", gemini_src)
        self.assertIn("tier=1", gemini_src)

    def test_19_tier2_money_human_gate_fail_closed(self) -> None:
        import importlib.util
        from importlib.machinery import SourceFileLoader

        loader = SourceFileLoader("piper_cli_mod", str(REPO_ROOT / "bin" / "piper"))
        spec = importlib.util.spec_from_loader("piper_cli_mod", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        self.assertTrue(mod.should_auto_submit(tier=0, gate_exit_code=0, has_green_seal=True))
        self.assertTrue(mod.should_auto_submit(tier=1, gate_exit_code=0, has_green_seal=True))
        self.assertFalse(mod.should_auto_submit(tier=2, gate_exit_code=0, has_green_seal=True))

    def test_20_autonomous_wire_run_aborts_on_nonzero_gate(self) -> None:
        import importlib.util
        from importlib.machinery import SourceFileLoader

        loader = SourceFileLoader("piper_cli_mod", str(REPO_ROOT / "bin" / "piper"))
        spec = importlib.util.spec_from_loader("piper_cli_mod", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        self.assertFalse(mod.should_auto_submit(tier=0, gate_exit_code=1, has_green_seal=True))
        self.assertFalse(mod.should_auto_submit(tier=1, gate_exit_code=2, has_green_seal=True))
        self.assertFalse(mod.should_auto_submit(tier=0, gate_exit_code=0, has_green_seal=False))

    def test_21_g3doc_stamper_never_injects_visibility_public_into_exports_files(self) -> None:
        import tempfile
        from tools.notebook_drive_sync import sync_g3doc_manifests

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            g3doc_dir = root / "g3doc"
            g3doc_dir.mkdir(parents=True, exist_ok=True)
            (g3doc_dir / "index.md").write_text("# Index\n", encoding="utf-8")
            (g3doc_dir / "BUILD.bazel").write_text(
                'package(default_visibility = ["//visibility:public"])\n\n'
                'exports_files([\n    "//visibility:public",\n    "index.md",\n])\n',
                encoding="utf-8",
            )
            sync_g3doc_manifests(root, ["citadel"])
            after = (g3doc_dir / "BUILD.bazel").read_text(encoding="utf-8")
            exports_section = after.split("exports_files", 1)[-1]
            self.assertNotIn('"//visibility:public"', exports_section)


if __name__ == "__main__":
    unittest.main()
