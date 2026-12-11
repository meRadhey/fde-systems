"""Unit test battery for production.runtime_guards (Pillars 14-17)."""

from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest

from production.runtime_guards import (
    DeadlineHopSpec,
    DriftGuardSpec,
    LockOrderSpec,
    MetricLabelsSpec,
    QueueCapacitySpec,
    evaluate_anti_drift_guard,
    evaluate_deadline_hop,
    evaluate_lock_ordering,
    evaluate_metric_labels,
    evaluate_queue_capacity,
    evaluate_runbook_code_drift,
    evaluate_runtime_guards_suite,
    main,
)


class TestRuntimeGuards(unittest.TestCase):
    def setUp(self):
        self.now_utc = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)

    # -------------------------------------------------------------------------
    # Pillar 14: Bounded Queues & Concurrency Caps
    # -------------------------------------------------------------------------
    def test_pillar_14_queue_capacity_exit_0(self):
        spec = QueueCapacitySpec(
            max_queue_depth=100,
            max_in_flight=10,
            current_queue_depth=20,
            current_in_flight=5,
        )
        res = evaluate_queue_capacity(spec)
        self.assertTrue(res.passed)
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.decision, "CAPACITY_PERMITTED")

    def test_pillar_14_queue_saturation_exit_1(self):
        # Saturated queue
        spec = QueueCapacitySpec(
            max_queue_depth=10,
            max_in_flight=10,
            current_queue_depth=10,
            current_in_flight=2,
        )
        res = evaluate_queue_capacity(spec)
        self.assertFalse(res.passed)
        self.assertEqual(res.exit_code, 1)
        self.assertEqual(res.decision, "BACKPRESSURE_REJECTED")

        # Concurrency limit reached
        spec_c = QueueCapacitySpec(
            max_queue_depth=10,
            max_in_flight=5,
            current_queue_depth=2,
            current_in_flight=5,
        )
        res_c = evaluate_queue_capacity(spec_c)
        self.assertFalse(res_c.passed)
        self.assertEqual(res_c.exit_code, 1)
        self.assertEqual(res_c.decision, "BACKPRESSURE_REJECTED")

    def test_pillar_14_corrupt_spec_exit_2(self):
        spec = QueueCapacitySpec(
            max_queue_depth=0,  # Invalid
            max_in_flight=-1,
            current_queue_depth=0,
            current_in_flight=0,
        )
        res = evaluate_queue_capacity(spec)
        self.assertFalse(res.passed)
        self.assertEqual(res.exit_code, 2)
        self.assertEqual(res.decision, "INVALID_INPUT")

    # -------------------------------------------------------------------------
    # Pillar 15: Per-Hop Deadlines & Cancellation
    # -------------------------------------------------------------------------
    def test_pillar_15_deadline_exit_0(self):
        future_dl = datetime(2026, 11, 28, 12, 5, 0, tzinfo=timezone.utc)
        spec = DeadlineHopSpec(hop_name="hop-1", deadline_utc=future_dl, timeout_ms=500.0)
        res = evaluate_deadline_hop(spec, now_utc=self.now_utc, elapsed_ns=100_000_000)
        self.assertTrue(res.passed)
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.decision, "DEADLINE_VALID")

    def test_pillar_15_deadline_expired_exit_1(self):
        past_dl = datetime(2026, 11, 28, 11, 59, 59, tzinfo=timezone.utc)
        spec = DeadlineHopSpec(hop_name="hop-past", deadline_utc=past_dl)
        res = evaluate_deadline_hop(spec, now_utc=self.now_utc)
        self.assertFalse(res.passed)
        self.assertEqual(res.exit_code, 1)
        self.assertEqual(res.decision, "DEADLINE_EXPIRED")

        # Exceeded relative timeout
        future_dl = datetime(2026, 11, 28, 12, 5, 0, tzinfo=timezone.utc)
        spec_to = DeadlineHopSpec(hop_name="hop-to", deadline_utc=future_dl, timeout_ms=100.0)
        res_to = evaluate_deadline_hop(spec_to, now_utc=self.now_utc, elapsed_ns=200_000_000)
        self.assertFalse(res_to.passed)
        self.assertEqual(res_to.exit_code, 1)
        self.assertEqual(res_to.decision, "DEADLINE_EXPIRED")

    def test_pillar_15_naive_datetime_exit_2(self):
        naive_now = datetime(2026, 11, 28, 12, 0, 0)
        future_dl = datetime(2026, 11, 28, 12, 5, 0, tzinfo=timezone.utc)
        spec = DeadlineHopSpec(hop_name="hop-naive", deadline_utc=future_dl)
        res = evaluate_deadline_hop(spec, now_utc=naive_now)
        self.assertFalse(res.passed)
        self.assertEqual(res.exit_code, 2)
        self.assertEqual(res.decision, "INVALID_INPUT")

    # -------------------------------------------------------------------------
    # Pillar 16: Canonical Lock Ordering & Timeout Guard
    # -------------------------------------------------------------------------
    def test_pillar_16_canonical_lock_ordering_exit_0(self):
        spec = LockOrderSpec(
            canonical_order=["lock_a", "lock_b", "lock_c"],
            acquired_locks=["lock_a", "lock_c"],
            acquisition_durations_ns={"lock_a": 1000, "lock_c": 2000},
        )
        res = evaluate_lock_ordering(spec)
        self.assertTrue(res.passed)
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.decision, "LOCK_ORDER_COMPLIANT")

    def test_pillar_16_lock_inversion_and_timeout_exit_1(self):
        # Inversion
        spec_inv = LockOrderSpec(
            canonical_order=["lock_a", "lock_b", "lock_c"],
            acquired_locks=["lock_c", "lock_a"],  # Inversion!
        )
        res_inv = evaluate_lock_ordering(spec_inv)
        self.assertFalse(res_inv.passed)
        self.assertEqual(res_inv.exit_code, 1)
        self.assertEqual(res_inv.decision, "LOCK_ORDER_BREACH")

        # Unknown lock
        spec_unk = LockOrderSpec(
            canonical_order=["lock_a", "lock_b"],
            acquired_locks=["lock_x"],
        )
        res_unk = evaluate_lock_ordering(spec_unk)
        self.assertFalse(res_unk.passed)
        self.assertEqual(res_unk.exit_code, 1)

        # Timeout
        spec_to = LockOrderSpec(
            canonical_order=["lock_a", "lock_b"],
            acquired_locks=["lock_a"],
            acquisition_durations_ns={"lock_a": 6_000_000_000},
            max_lock_timeout_ns=5_000_000_000,
        )
        res_to = evaluate_lock_ordering(spec_to)
        self.assertFalse(res_to.passed)
        self.assertEqual(res_to.exit_code, 1)

    def test_pillar_16_corrupt_order_exit_2(self):
        spec = LockOrderSpec(
            canonical_order=[],
            acquired_locks=[],
        )
        res = evaluate_lock_ordering(spec)
        self.assertFalse(res.passed)
        self.assertEqual(res.exit_code, 2)
        self.assertEqual(res.decision, "INVALID_INPUT")

    # -------------------------------------------------------------------------
    # Pillar 17: High-Cardinality Metric Label Guardrail
    # -------------------------------------------------------------------------
    def test_pillar_17_metric_labels_exit_0(self):
        spec = MetricLabelsSpec(
            metric_name="rpc_requests_total",
            labels={"service": "vqlake", "gate": "gate_runner", "exit_code": "0", "tier": "canary"},
        )
        res = evaluate_metric_labels(spec)
        self.assertTrue(res.passed)
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.decision, "LABELS_COMPLIANT")

    def test_pillar_17_forbidden_and_unbounded_labels_exit_1(self):
        # Forbidden key (trace_id)
        spec_f = MetricLabelsSpec(
            metric_name="rpc_requests_total",
            labels={"service": "vqlake", "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736"},
        )
        res_f = evaluate_metric_labels(spec_f)
        self.assertFalse(res_f.passed)
        self.assertEqual(res_f.exit_code, 1)
        self.assertEqual(res_f.decision, "CARDINALITY_BREACH")

        # Unknown un-whitelisted key
        spec_u = MetricLabelsSpec(
            metric_name="rpc_requests_total",
            labels={"random_tag": "val"},
        )
        res_u = evaluate_metric_labels(spec_u)
        self.assertFalse(res_u.passed)
        self.assertEqual(res_u.exit_code, 1)

        # Excessively long value
        spec_l = MetricLabelsSpec(
            metric_name="rpc_requests_total",
            labels={"service": "x" * 200},
            max_allowed_cardinality_value_len=128,
        )
        res_l = evaluate_metric_labels(spec_l)
        self.assertFalse(res_l.passed)
        self.assertEqual(res_l.exit_code, 1)

    def test_pillar_17_empty_metric_name_exit_2(self):
        spec = MetricLabelsSpec(metric_name="", labels={})
        res = evaluate_metric_labels(spec)
        self.assertFalse(res.passed)
        self.assertEqual(res.exit_code, 2)
        self.assertEqual(res.decision, "INVALID_INPUT")

    # -------------------------------------------------------------------------
    # Combined Suite & CLI Tests (Exit 0, Exit 1, Exit 2)
    # -------------------------------------------------------------------------
    def test_suite_combined_exit_0(self):
        payload = {
            "queue": {"max_queue_depth": 50, "max_in_flight": 10, "current_queue_depth": 2},
            "deadline": {"hop_name": "h1", "deadline_utc": "2026-11-28T12:10:00+00:00"},
            "locks": {"canonical_order": ["A", "B"], "acquired_locks": ["A", "B"]},
            "metrics": {"metric_name": "ops", "labels": {"service": "botmart", "tier": "prod"}},
        }
        res = evaluate_runtime_guards_suite(payload, now_utc=self.now_utc)
        self.assertTrue(res["passed"])
        self.assertEqual(res["exit_code"], 0)

    def test_cli_exit_0_exit_1_exit_2(self):
        # Exit 0
        p0 = {
            "queue": {"max_queue_depth": 10, "max_in_flight": 5, "current_queue_depth": 1},
        }
        code_0 = main(["--spec-json", json.dumps(p0)])
        self.assertEqual(code_0, 0)

        # Exit 1 (Breach)
        p1 = {
            "queue": {"max_queue_depth": 10, "max_in_flight": 5, "current_queue_depth": 15},
        }
        code_1 = main(["--spec-json", json.dumps(p1)])
        self.assertEqual(code_1, 1)

        # Exit 2 (Invalid schema / missing file)
        code_2 = main(["--spec-file", "/nonexistent/path/spec.json"])
        self.assertEqual(code_2, 2)

    # -------------------------------------------------------------------------
    # Pillar 18: Anti-Drift Lineage, Kythe & Coverage Guard
    # -------------------------------------------------------------------------
    def _build_valid_repo(self, root: Path) -> None:
        for pkg in ("base", "net", "util", "production", "scripts", "tools", "bin", "g3doc", ".agents"):
            d = root / pkg
            d.mkdir(parents=True, exist_ok=True)
            (d / "OWNERS").write_text("sre@google.com\n", encoding="utf-8")
            (d / "BUILD.bazel").write_text("# pkg\n", encoding="utf-8")
        (root / "bin" / "piper").write_text("#!/usr/bin/env python3\n", encoding="utf-8")

        for svc in ("botmart", "idfc_dispute", "life_ops", "portfolio", "vqlake"):
            sd = root / "services" / svc
            sd.mkdir(parents=True, exist_ok=True)
            (sd / "OWNERS").write_text("sre@google.com\n", encoding="utf-8")
            (sd / "BUILD.bazel").write_text(
                'package(default_visibility = ["//visibility:private"])\n# engine.py engine_test.py\n',
                encoding="utf-8",
            )
            (sd / "AGENTS.md").write_text(f"# //services/{svc}\n", encoding="utf-8")
            (sd / "GEMINI.md").write_text("# Gemini\n", encoding="utf-8")
            (sd / "engine.py").write_text("def run(): return 0\n", encoding="utf-8")
            (sd / "engine_test.py").write_text("def test_run(): assert True\n", encoding="utf-8")

        from util.lineage_compiler import compile_lineage_html
        compile_lineage_html(root, root / ".agents" / "fde_monorepo_master_architecture.html")

    def test_pillar_18_anti_drift_pass_and_hard_failures(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._build_valid_repo(root)
            ok = evaluate_anti_drift_guard(
                DriftGuardSpec(repo_root=str(root), edited_files=["services/vqlake/engine.py"])
            )
            self.assertTrue(ok.passed)
            self.assertEqual(ok.exit_code, 0)

            # 1. Missing OWNERS -> hard Exit 1
            (root / "services" / "vqlake" / "OWNERS").unlink()
            miss_owners = evaluate_anti_drift_guard(DriftGuardSpec(repo_root=str(root)))
            self.assertFalse(miss_owners.passed)
            self.assertEqual(miss_owners.exit_code, 1)
            self.assertTrue(any("OWNERS_MISSING" in v for v in miss_owners.violations))

            # 2. Stale / missing lineage artifact -> hard Exit 1
            (root / "services" / "vqlake" / "OWNERS").write_text("sre@google.com\n", encoding="utf-8")
            (root / ".agents" / "fde_monorepo_master_architecture.html").unlink()
            stale = evaluate_anti_drift_guard(DriftGuardSpec(repo_root=str(root)))
            self.assertFalse(stale.passed)
            self.assertEqual(stale.exit_code, 1)
            self.assertTrue(any("LINEAGE_STALE" in v for v in stale.violations))

            # 3. Missing test coverage on edited file -> hard Exit 1
            from util.lineage_compiler import compile_lineage_html
            compile_lineage_html(root, root / ".agents" / "fde_monorepo_master_architecture.html")
            (root / "services" / "vqlake" / "engine_test.py").unlink()
            no_cov = evaluate_anti_drift_guard(
                DriftGuardSpec(repo_root=str(root), edited_files=["services/vqlake/engine.py"])
            )
            self.assertFalse(no_cov.passed)
            self.assertEqual(no_cov.exit_code, 1)
            self.assertTrue(any("TEST_COVERAGE_MISSING" in v for v in no_cov.violations))

            # 4. Verify scripts/post_invocation_guard.py fails hard (Exit 1) on stale/broken repo
            import subprocess, sys
            guard_script = Path(__file__).resolve().parent.parent / "scripts" / "post_invocation_guard.py"
            proc = subprocess.run(
                [sys.executable, str(guard_script)],
                input=json.dumps({"agent": "test-guard", "repo_root": str(root), "edited_files": ["services/vqlake/engine.py"]}),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 1)
            out_data = json.loads(proc.stdout.strip())
            self.assertEqual(out_data["status"], "drift_blocked")

    # -------------------------------------------------------------------------
    # G3doc Runbook-to-Code Drift Guard
    # -------------------------------------------------------------------------
    def test_runbook_code_drift_clean_pass_exit_0(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._build_valid_repo(root)
            (root / "services" / "vqlake" / "engine.py").write_text(
                "class Engine:\n    def execute(self):\n        return 0\n\ndef run():\n    return 0\n",
                encoding="utf-8",
            )
            (root / "g3doc" / "vqlake_master_runbook_sre_architecture.md").write_text(
                "\n".join([
                    "# Vqlake Master Runbook",
                    "> **Package:** `//services/vqlake`",
                    "<!-- NOTEBOOK_DRIVE_SYNC_START -->",
                    "> **Google Drive Mirror:** `$HOME/Library/CloudStorage/GoogleDrive-tuli@vanquishnutrition.com/My Drive/FDE-Systems/vqlake/missing.md`",
                    "<!-- NOTEBOOK_DRIVE_SYNC_END -->",
                    "See `services/vqlake/engine.py`, `//services/vqlake/OWNERS`, and `bin/piper`.",
                    "External URL https://example.com/services/missing/path and email alice@vanquishnutrition.com.",
                    "Invoke `services.vqlake.engine.run`, `services.vqlake.engine.Engine`, and `services.vqlake.engine.Engine.execute`.",
                    "Local file `engine.py` and stdlib `os.fsync` and `Mail.app`.",
                ]) + "\n",
                encoding="utf-8",
            )
            res = evaluate_runbook_code_drift(root)
            self.assertTrue(res.passed, msg=f"Unexpected violations: {res.violations}")
            self.assertEqual(res.exit_code, 0)
            self.assertEqual(res.violations, [])

            suite_res = evaluate_runtime_guards_suite({"runbook_drift": {"repo_root": str(root)}})
            self.assertTrue(suite_res["passed"])
            self.assertEqual(suite_res["exit_code"], 0)

    def test_runbook_code_drift_dead_path_exit_1(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._build_valid_repo(root)
            (root / "g3doc" / "vqlake_master_runbook_sre_architecture.md").write_text(
                "# Vqlake\n> **Package:** `//services/vqlake`\nBroken `services/vqlake/ghost_file.py` and `//production/MISSING_DIR`.\n",
                encoding="utf-8",
            )
            res = evaluate_runbook_code_drift(root)
            self.assertFalse(res.passed)
            self.assertEqual(res.exit_code, 1)
            self.assertTrue(any("services/vqlake/ghost_file.py" in v for v in res.violations))
            self.assertTrue(any("production/MISSING_DIR" in v for v in res.violations))

            # Verify post_invocation_guard.py fails hard (Exit 1)
            import subprocess, sys
            guard_script = Path(__file__).resolve().parent.parent / "scripts" / "post_invocation_guard.py"
            proc = subprocess.run(
                [sys.executable, str(guard_script)],
                input=json.dumps({"agent": "test-guard", "repo_root": str(root)}),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 1)
            out_data = json.loads(proc.stdout.strip())
            self.assertEqual(out_data["status"], "drift_blocked")
            self.assertTrue(any("services/vqlake/ghost_file.py" in v for v in out_data["violations"]))

    def test_runbook_code_drift_broken_kythe_symbol_and_module_exit_1(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._build_valid_repo(root)
            (root / "g3doc" / "vqlake_master_runbook_sre_architecture.md").write_text(
                "# Vqlake\n"
                "> **Package:** `//services/vqlake`\n"
                "Broken symbol `services.vqlake.engine.missing_symbol` and module `util.ghost_module`.\n",
                encoding="utf-8",
            )
            res = evaluate_runbook_code_drift(root)
            self.assertFalse(res.passed)
            self.assertEqual(res.exit_code, 1)
            self.assertTrue(any("missing_symbol" in v for v in res.violations))
            self.assertTrue(any("util.ghost_module" in v for v in res.violations))

    def test_runbook_code_drift_presubmit_fails_on_drift(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._build_valid_repo(root)
            (root / "g3doc" / "index.md").write_text(
                "# Index\n- [Vqlake](vqlake_master_runbook_sre_architecture.md)\n",
                encoding="utf-8",
            )
            (root / "g3doc" / "BUILD.bazel").write_text(
                'exports_files(["index.md", "vqlake_master_runbook_sre_architecture.md"])\n',
                encoding="utf-8",
            )
            (root / "g3doc" / "vqlake_master_runbook_sre_architecture.md").write_text(
                "# Vqlake\nBroken `services/vqlake/dead_script.py`.\n",
                encoding="utf-8",
            )
            import PRESUBMIT
            errors = PRESUBMIT.CheckG3docIntegrity(str(root))
            self.assertTrue(any("services/vqlake/dead_script.py" in err for err in errors))

    def test_schema_wire_breaking_gate_blocks_proto_sql_and_dataclass_breaks(self):
        from production.runtime_guards import SchemaWireSpec, evaluate_schema_wire_guard

        # 1. Breaking .proto field deletion & type change -> Exit Code 1
        old_proto = "syntax = \"proto3\";\nmessage Order {\n  int64 order_id = 1;\n  string sku = 2;\n}\n"
        bad_proto = "syntax = \"proto3\";\nmessage Order {\n  string order_id = 1;\n}\n"

        # 2. Breaking .sql DROP COLUMN -> Exit Code 1
        old_sql = "CREATE TABLE invoices (id INT, amount BIGINT);"
        bad_sql = "ALTER TABLE invoices DROP COLUMN amount;"

        # 3. Breaking dataclass field deletion & type change -> Exit Code 1
        old_py = (
            "from dataclasses import dataclass\n"
            "@dataclass(frozen=True)\n"
            "class WireEvent:\n"
            "    amount: int\n"
            "    currency: str\n"
        )
        bad_py = (
            "from dataclasses import dataclass\n"
            "@dataclass(frozen=True)\n"
            "class WireEvent:\n"
            "    amount: str\n"
        )

        res = evaluate_runtime_guards_suite(
            {
                "schema_wire": {
                    "schema_pairs": [
                        {"path": "order.proto", "old_content": old_proto, "new_content": bad_proto},
                        {"path": "migrations/001.sql", "old_content": old_sql, "new_content": bad_sql},
                        {"path": "models.py", "old_content": old_py, "new_content": bad_py},
                    ]
                }
            }
        )
        self.assertFalse(res["passed"])
        self.assertEqual(res["exit_code"], 1)
        joined = "\n".join(res["violations"])
        self.assertIn("PROTO_TYPE_CHANGED", joined)
        self.assertIn("PROTO_FIELD_DELETED", joined)
        self.assertIn("SQL_DESTRUCTIVE_DDL", joined)
        self.assertIn("SCHEMA_FIELD_TYPE_CHANGED", joined)
        self.assertIn("SCHEMA_FIELD_DELETED", joined)

        # Compatible additive changes -> Exit Code 0
        good_proto = "syntax = \"proto3\";\nmessage Order {\n  int64 order_id = 1;\n  string sku = 2;\n  string note = 3;\n}\n"
        good_sql = "CREATE TABLE invoices (id INT, amount BIGINT, note TEXT);"
        good_py = (
            "from dataclasses import dataclass\n"
            "@dataclass(frozen=True)\n"
            "class WireEvent:\n"
            "    amount: int\n"
            "    currency: str\n"
            "    note: str = ''\n"
        )
        ok_rec = evaluate_schema_wire_guard(
            SchemaWireSpec(
                schema_pairs=[
                    {"path": "order.proto", "old_content": old_proto, "new_content": good_proto},
                    {"path": "migrations/001.sql", "old_content": old_sql, "new_content": good_sql},
                    {"path": "models.py", "old_content": old_py, "new_content": good_py},
                ]
            )
        )
        self.assertTrue(ok_rec.passed)
        self.assertEqual(ok_rec.exit_code, 0)

    def test_presubmit_check_schema_wire_breaking_blocks_git_diff(self):
        import subprocess
        import tempfile
        import PRESUBMIT

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-b", "master"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "sre@google.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "SRE"], cwd=repo, check=True)
            (repo / "models.py").write_text(
                "from dataclasses import dataclass\n@dataclass\nclass Payload:\n    total: int\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)

            # Clean tree -> no violations
            self.assertEqual(PRESUBMIT.CheckSchemaWireBreaking(str(repo)), [])

            # Mutate dataclass field type incompatibly -> blocked!
            (repo / "models.py").write_text(
                "from dataclasses import dataclass\n@dataclass\nclass Payload:\n    total: str\n",
                encoding="utf-8",
            )
            errs = PRESUBMIT.CheckSchemaWireBreaking(str(repo))
            self.assertTrue(any("SCHEMA_FIELD_TYPE_CHANGED" in e for e in errs))

    def test_presubmit_blocks_production_sql_drop_column_and_allows_additive(self):
        import io
        import subprocess
        import tempfile
        from unittest.mock import patch
        import PRESUBMIT

        plan = PRESUBMIT.route_tricorder_checks(["production/migrations/001.sql"])
        self.assertTrue(plan["run_schema_wire_gate"])
        self.assertIn("production/migrations/001.sql", plan["schema_files"])

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-b", "master"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "sre@google.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "SRE"], cwd=repo, check=True)

            prod_mig = repo / "production" / "migrations"
            prod_mig.mkdir(parents=True, exist_ok=True)
            sql_file = prod_mig / "001.sql"
            sql_file.write_text("CREATE TABLE invoices (id INT, amount BIGINT);\n", encoding="utf-8")
            schema_py = repo / "production" / "schema.py"
            schema_py.write_text(
                "from dataclasses import dataclass\n@dataclass\nclass LedgerRow:\n    id: int\n    amount: int\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)

            # 1. Additive-only SQL change -> Exit 0
            sql_file.write_text(
                "CREATE TABLE invoices (id INT, amount BIGINT, note TEXT);\n",
                encoding="utf-8",
            )
            self.assertEqual(PRESUBMIT.CheckSchemaWireBreaking(str(repo)), [])
            with (
                patch.object(PRESUBMIT, "CheckBuildifier", return_value=[]),
                patch.object(PRESUBMIT, "CheckPortfolioCIOAndHooks", return_value=[]),
                patch.object(PRESUBMIT, "CheckPackageVisibilityBoundaries", return_value=[]),
                patch.object(PRESUBMIT, "CheckG3docIntegrity", return_value=[]),
                patch.object(PRESUBMIT, "check_service_canonical_parity", return_value=True),
                patch.object(PRESUBMIT, "check_doc_canonical_drift", return_value=True),
                patch.object(PRESUBMIT, "CheckLivingArchitectureInvariants", return_value=[]),
                patch.object(PRESUBMIT, "CheckUnguardedLLMCalls", return_value=[]),
                patch.object(PRESUBMIT, "CheckHeadlessHealerLock", return_value=[]),
                patch.object(PRESUBMIT, "CheckPIIAndSecretGate", return_value=[]),
                patch.object(PRESUBMIT, "CheckDeterministicServiceContract", return_value=[]),
                patch.object(PRESUBMIT, "CheckGcpBillingWatchdog", return_value=[]),
                patch.object(PRESUBMIT, "CheckCloudRunDeployGate", return_value=[]),
                patch.object(PRESUBMIT, "CheckHermeticTests", return_value=[]),
            ):
                rc_ok = PRESUBMIT._run_presubmit_gates(str(repo))
            self.assertEqual(rc_ok, 0)

            # 2. Modified tracked production/*.sql with DROP COLUMN -> Exit 1 (BLOCKED)
            sql_file.write_text(
                "ALTER TABLE invoices DROP COLUMN amount;\n",
                encoding="utf-8",
            )
            errs_mod = PRESUBMIT.CheckSchemaWireBreaking(str(repo))
            self.assertTrue(any("BLOCKED" in e and "DROP COLUMN" in e for e in errs_mod), errs_mod)

            stderr_buf = io.StringIO()
            with (
                patch.object(PRESUBMIT, "CheckBuildifier", return_value=[]),
                patch.object(PRESUBMIT, "CheckPortfolioCIOAndHooks", return_value=[]),
                patch.object(PRESUBMIT, "CheckPackageVisibilityBoundaries", return_value=[]),
                patch.object(PRESUBMIT, "CheckG3docIntegrity", return_value=[]),
                patch.object(PRESUBMIT, "check_service_canonical_parity", return_value=True),
                patch.object(PRESUBMIT, "check_doc_canonical_drift", return_value=True),
                patch.object(PRESUBMIT, "CheckLivingArchitectureInvariants", return_value=[]),
                patch.object(PRESUBMIT, "CheckUnguardedLLMCalls", return_value=[]),
                patch.object(PRESUBMIT, "CheckHeadlessHealerLock", return_value=[]),
                patch.object(PRESUBMIT, "CheckPIIAndSecretGate", return_value=[]),
                patch.object(PRESUBMIT, "CheckDeterministicServiceContract", return_value=[]),
                patch.object(PRESUBMIT, "CheckGcpBillingWatchdog", return_value=[]),
                patch.object(PRESUBMIT, "CheckCloudRunDeployGate", return_value=[]),
                patch.object(PRESUBMIT, "CheckHermeticTests", return_value=[]),
                patch("production.headless_healer.heal_monorepo", return_value=False),
                patch("production.slack_notifier.send_slack_alert"),
                patch("sys.stderr", stderr_buf),
            ):
                rc_blocked = PRESUBMIT._run_presubmit_gates(str(repo))
            self.assertEqual(rc_blocked, 1)
            self.assertIn("BLOCKED", stderr_buf.getvalue())
            self.assertIn("DROP COLUMN", stderr_buf.getvalue())

            # 3. Untracked new production/*.sql with DROP COLUMN -> Exit 1 (BLOCKED)
            sql_file.write_text("CREATE TABLE invoices (id INT, amount BIGINT);\n", encoding="utf-8")
            untracked_sql = prod_mig / "002_drop.sql"
            untracked_sql.write_text("ALTER TABLE invoices DROP COLUMN amount;\n", encoding="utf-8")
            errs_untracked = PRESUBMIT.CheckSchemaWireBreaking(str(repo))
            self.assertTrue(any("BLOCKED" in e and "DROP COLUMN" in e for e in errs_untracked), errs_untracked)

            # 4. Modified production/schema.py dropping a field -> BLOCKED
            untracked_sql.unlink()
            schema_py.write_text(
                "from dataclasses import dataclass\n@dataclass\nclass LedgerRow:\n    id: int\n",
                encoding="utf-8",
            )
            errs_py = PRESUBMIT.CheckSchemaWireBreaking(str(repo))
            self.assertTrue(any("BLOCKED" in e and "SCHEMA_FIELD_DELETED" in e for e in errs_py), errs_py)

    # -------------------------------------------------------------------------
    # Pillar 20: Human-Owner Lock Boundaries & --service Guard CLI
    # -------------------------------------------------------------------------
    def test_pillar_20_human_owner_locks_and_service_cli(self):
        from production.runtime_guards import (
            evaluate_human_owner_locks,
            evaluate_service_guards,
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._build_valid_repo(root)
            idfc_dir = root / "services" / "idfc_dispute"
            (idfc_dir / "case_facts.json").write_text("{}\n", encoding="utf-8")
            (idfc_dir / "forensic_gate.py").write_text("def check(): return 0\n", encoding="utf-8")
            (idfc_dir / "dispute_fsm.py").write_text("def step(): return 0\n", encoding="utf-8")
            (root / "g3doc" / "idfc_dispute_master_runbook_sre_architecture.md").write_text(
                "# IDFC Dispute\n"
                "> **Package:** `//services/idfc_dispute`\n"
                "```text\n"
                "# AI Agent Mutation Boundaries:\n"
                "# Autonomous AI Agents are STRICTLY PROHIBITED from directly modifying:\n"
                "#   - case_facts.json (Evidentiary facts baseline)\n"
                "#   - gotchas.json (Regulatory & procedural traps)\n"
                "#   - research_dossier.json (Verified RBI statutory registry)\n"
                "#   - *_gate.py (Litigation & forensic gates)\n"
                "```\n",
                encoding="utf-8",
            )

            # Locked files -> Exit 1
            blocked = evaluate_human_owner_locks(
                [
                    "services/idfc_dispute/case_facts.json",
                    "services/idfc_dispute/forensic_gate.py",
                ],
                repo_root=root,
            )
            self.assertFalse(blocked.passed)
            self.assertEqual(blocked.exit_code, 1)
            self.assertEqual(blocked.decision, "HUMAN_OWNER_LOCK_VIOLATION")

            # Non-locked file -> Exit 0
            allowed = evaluate_human_owner_locks(["services/idfc_dispute/dispute_fsm.py"], repo_root=root)
            self.assertTrue(allowed.passed)
            self.assertEqual(allowed.exit_code, 0)

            # --service CLI flag -> Exit 0 on clean service
            svc_res = evaluate_service_guards("idfc_dispute", repo_root=root)
            self.assertTrue(svc_res["passed"])
            self.assertEqual(svc_res["exit_code"], 0)
            cli_code = main(["--service", "idfc_dispute", "--repo-root", str(root), "--json"])
            self.assertEqual(cli_code, 0)


if __name__ == "__main__":
    unittest.main()
