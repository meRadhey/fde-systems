# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit and boundary tests for base.agent_dispatcher."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from base.agent_dispatcher import (
    MAX_DISPATCH_HOPS,
    MAX_RETRIES_LIMIT,
    dispatch_request,
    scan_services_for_unguarded_llm_calls,
)
from base.trace import TraceContext, reset_current_span, set_current_span
from production.session_cost import attribute_span_cost


class TestAgentDispatcher(unittest.TestCase):
    def test_deterministic_short_circuit_exit_0(self):
        """Exit 0: 80% deterministic task short-circuited with 0 tokens and $0 cost."""
        def mock_hook():
            return True, "Matched AST pattern"

        res = dispatch_request(
            service="vqlake",
            intent="check tax invoice status",
            deterministic_hook=mock_hook,
        )
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.decision, "SHORT_CIRCUIT_DETERMINISTIC")
        self.assertEqual(res.tokens_consumed, 0)
        self.assertEqual(res.tier, "deterministic_0_token")
        self.assertEqual(res.cost_usd, Decimal("0"))
        self.assertEqual(res.selected_model, "none")

    def test_deterministic_task_type_without_hook(self):
        """Exit 0: Deterministic task type (SCHEMA/AST/REGEX) automatically short-circuits."""
        for t_type in ("SCHEMA", "AST", "REGEX", "DETERMINISTIC"):
            res = dispatch_request(
                service="botmart",
                intent="validate lead schema",
                task_type=t_type,
            )
            self.assertEqual(res.exit_code, 0)
            self.assertEqual(res.decision, "SHORT_CIRCUIT_DETERMINISTIC")
            self.assertEqual(res.tokens_consumed, 0)
            self.assertEqual(res.tier, "deterministic_0_token")
            self.assertEqual(res.cost_usd, Decimal("0"))

    def test_hop_limit_breach_block_and_reset_exit_1(self):
        """Exit 1: Hop limit breached triggers BLOCK_AND_RESET."""
        res = dispatch_request(
            service="botmart",
            intent="recursive retry loop",
            current_hop=MAX_DISPATCH_HOPS + 1,
        )
        self.assertEqual(res.exit_code, 1)
        self.assertEqual(res.decision, "BLOCK_AND_RESET")
        self.assertIn("Hop limit breached", res.details)

    def test_deadline_expired_blocks_exit_1(self):
        """Exit 1: Expired deadline triggers BLOCK_AND_RESET immediately."""
        now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
        past_deadline = now - timedelta(seconds=1)

        res = dispatch_request(
            service="production",
            intent="check canary health",
            now_utc=now,
            deadline_utc=past_deadline,
        )
        self.assertEqual(res.exit_code, 1)
        self.assertEqual(res.decision, "BLOCK_AND_RESET")
        self.assertIn("Per-hop deadline expired", res.details)

    def test_retry_budget_exceeded_blocks_exit_1(self):
        """Exit 1: Retry count exceeding MAX_RETRIES_LIMIT (2) triggers BLOCK_AND_RESET."""
        res = dispatch_request(
            service="portfolio",
            intent="retry valuation calculation",
            retry_count=MAX_RETRIES_LIMIT + 1,
        )
        self.assertEqual(res.exit_code, 1)
        self.assertEqual(res.decision, "BLOCK_AND_RESET")
        self.assertIn("Retry budget exceeded", res.details)

    def test_retry_storm_ratio_exceeded_blocks_exit_1(self):
        """Exit 1: Retry storm exceeding retry_budget_ratio triggers BLOCK_AND_RESET."""
        res = dispatch_request(
            service="vqlake",
            intent="retry bank reconciler",
            current_hop=2,
            retry_count=1,
            retry_budget_ratio=0.10,  # 1/2 = 0.50 > 0.10 -> blocked
        )
        self.assertEqual(res.exit_code, 1)
        self.assertEqual(res.decision, "BLOCK_AND_RESET")
        self.assertIn("Retry storm budget ratio exceeded", res.details)

    def test_high_risk_design_without_justification_blocks_exit_1(self):
        """Exit 1: HIGH_RISK_DESIGN without explicit justification triggers BLOCK_AND_RESET."""
        res = dispatch_request(
            service="production",
            intent="design root key management architecture",
            task_type="HIGH_RISK_DESIGN",
            justification=None,
        )
        self.assertEqual(res.exit_code, 1)
        self.assertEqual(res.decision, "BLOCK_AND_RESET")
        self.assertIn("requires explicit justification", res.details)

    def test_high_risk_design_with_low_budget_blocks_exit_1(self):
        """Exit 1: HIGH_RISK_DESIGN with remaining budget < 15% triggers BLOCK_AND_RESET."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            citc_dir = root / ".citc"
            citc_dir.mkdir(parents=True, exist_ok=True)
            ledger = citc_dir / "session_usage.jsonl"
            # Create a ledger with $1.90 spent out of $2.00 (remaining = 5% < 15%)
            from production.session_cost import record_turn_usage
            record_turn_usage(
                ledger_path=ledger,
                model="gemini-3.1-pro",
                uncached_input_tokens=1_200_000,
                cached_input_tokens=0,
                output_tokens=80_000,
                thinking_tokens=0,
            )
            # Copy model_routing_policy.json
            src_policy = Path(__file__).resolve().parent.parent / "production" / "model_routing_policy.json"
            prod_dir = root / "production"
            prod_dir.mkdir(parents=True, exist_ok=True)
            (prod_dir / "model_routing_policy.json").write_text(src_policy.read_text(encoding="utf-8"), encoding="utf-8")

            res = dispatch_request(
                service="production",
                intent="design multi-cloud replication architecture",
                repo_root=root,
                task_type="HIGH_RISK_DESIGN",
                justification="CRITICAL: Approved by Principal SRE for failover drill",
            )
            self.assertEqual(res.exit_code, 1)
            self.assertEqual(res.decision, "BLOCK_AND_RESET")
            self.assertIn("remaining budget ratio", res.details)

    def test_routed_llm_dispatch_flash_lite_and_flash(self):
        """Exit 0: Routed LLM dispatches RECON -> flash_lite and SERVICE_IMPL -> flash."""
        def mock_hook():
            return False, "Complex generative drafting required"

        # RECON -> flash_lite
        res_recon = dispatch_request(
            service="botmart",
            intent="recon AST call graph",
            deterministic_hook=mock_hook,
            task_type="RECON",
            estimated_input_tokens=800,
            estimated_output_tokens=200,
        )
        self.assertEqual(res_recon.exit_code, 0)
        self.assertEqual(res_recon.decision, "ROUTED_LLM")
        self.assertIn("lite", res_recon.tier.lower())
        self.assertEqual(res_recon.tokens_consumed, 1000)

        # SERVICE_IMPL -> flash
        res_impl = dispatch_request(
            service="vqlake",
            intent="implement tax invoice handler",
            deterministic_hook=mock_hook,
            task_type="SERVICE_IMPL",
            estimated_input_tokens=1200,
            estimated_output_tokens=400,
        )
        self.assertEqual(res_impl.exit_code, 0)
        self.assertEqual(res_impl.decision, "ROUTED_LLM")
        self.assertIn("flash", res_impl.tier.lower())
        self.assertEqual(res_impl.tokens_consumed, 1600)

    def test_ast_bypass_scanner_detects_raw_llm_imports(self):
        """Exit 1: AST scanner detects raw LLM client imports in services/ or production/."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            svc_dir = root / "services" / "bad_svc"
            svc_dir.mkdir(parents=True, exist_ok=True)
            bad_file = svc_dir / "rogue_client.py"
            bad_file.write_text("import google.genai\nclient = google.genai.Client()\n", encoding="utf-8")

            violations = scan_services_for_unguarded_llm_calls(root)
            self.assertTrue(len(violations) >= 1)
            self.assertIn("Raw LLM import 'google.genai' forbidden", violations[0])

    def test_ast_bypass_scanner_passes_clean_repo(self):
        """Exit 0: AST scanner finds zero violations on the actual monorepo."""
        repo_root = Path(__file__).resolve().parent.parent
        violations = scan_services_for_unguarded_llm_calls(repo_root)
        self.assertEqual(violations, [])

    def test_dapper_span_attribution_on_active_span_dispatch(self):
        """Exit 0: Every dispatch automatically invokes attribute_span_cost with active Dapper trace_id/span_id."""
        active_ctx = TraceContext(
            trace_id="a" * 32,
            span_id="b" * 16,
            parent_span_id="c" * 16,
        )
        token = set_current_span(active_ctx)
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                src_policy = Path(__file__).resolve().parent.parent / "production" / "model_routing_policy.json"
                prod_dir = root / "production"
                prod_dir.mkdir(parents=True, exist_ok=True)
                (prod_dir / "model_routing_policy.json").write_text(
                    src_policy.read_text(encoding="utf-8"),
                    encoding="utf-8",
                )

                with patch(
                    "base.agent_dispatcher.attribute_span_cost",
                    wraps=attribute_span_cost,
                ) as mock_attr:
                    res_det = dispatch_request(
                        service="vqlake",
                        intent="validate schema",
                        repo_root=root,
                        task_type="SCHEMA",
                    )
                    res_llm = dispatch_request(
                        service="botmart",
                        intent="implement crm lead workflow",
                        repo_root=root,
                        task_type="SERVICE_IMPL",
                        estimated_input_tokens=400,
                        estimated_output_tokens=100,
                    )

                self.assertEqual(res_det.exit_code, 0)
                self.assertEqual(res_llm.exit_code, 0)
                self.assertEqual(mock_attr.call_count, 2)
                for call in mock_attr.call_args_list:
                    self.assertEqual(call.kwargs.get("trace_id"), "a" * 32)
                    self.assertEqual(call.kwargs.get("span_id"), "b" * 16)
                    self.assertEqual(call.kwargs.get("parent_span_id"), "c" * 16)

                span_ledger = root / ".citc" / "span_cost_ledger.jsonl"
                self.assertTrue(span_ledger.is_file())
                rows = [json.loads(line) for line in span_ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[0]["trace_id"], "a" * 32)
                self.assertEqual(rows[0]["span_id"], "b" * 16)
                self.assertEqual(rows[0]["subagent_role"], "vqlake")
                self.assertEqual(rows[1]["subagent_role"], "botmart")
        finally:
            reset_current_span(token)

    def test_dapper_span_attribution_invoked_on_blocked_dispatch_exit_1(self):
        """Exit 1 (Negative): Blocked dispatches still invoke attribute_span_cost with active Dapper IDs."""
        active_ctx = TraceContext(
            trace_id="d" * 32,
            span_id="e" * 16,
        )
        token = set_current_span(active_ctx)
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                with patch(
                    "base.agent_dispatcher.attribute_span_cost",
                    wraps=attribute_span_cost,
                ) as mock_attr:
                    res = dispatch_request(
                        service="portfolio",
                        intent="recursive retry loop",
                        repo_root=root,
                        current_hop=MAX_DISPATCH_HOPS + 1,
                    )

                self.assertEqual(res.exit_code, 1)
                self.assertEqual(res.decision, "BLOCK_AND_RESET")
                mock_attr.assert_called_once()
                self.assertEqual(mock_attr.call_args.kwargs.get("trace_id"), "d" * 32)
                self.assertEqual(mock_attr.call_args.kwargs.get("span_id"), "e" * 16)

                span_ledger = root / ".citc" / "span_cost_ledger.jsonl"
                rows = [json.loads(line) for line in span_ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["trace_id"], "d" * 32)
                self.assertEqual(rows[0]["span_id"], "e" * 16)
                self.assertEqual(rows[0]["subagent_role"], "portfolio")
        finally:
            reset_current_span(token)

    def test_dapper_span_attribution_without_active_span_mints_valid_ids(self):
        """Exit 0 (Negative/Fallback): Missing active span auto-mints valid Dapper trace_id/span_id."""
        token = set_current_span(None)
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                with patch(
                    "base.agent_dispatcher.attribute_span_cost",
                    wraps=attribute_span_cost,
                ) as mock_attr:
                    res = dispatch_request(
                        service="idfc_dispute",
                        intent="regex check",
                        repo_root=root,
                        task_type="REGEX",
                    )

                self.assertEqual(res.exit_code, 0)
                mock_attr.assert_called_once()
                self.assertIsNone(mock_attr.call_args.kwargs.get("trace_id"))
                self.assertIsNone(mock_attr.call_args.kwargs.get("span_id"))

                span_ledger = root / ".citc" / "span_cost_ledger.jsonl"
                rows = [json.loads(line) for line in span_ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertEqual(len(rows), 1)
                self.assertEqual(len(rows[0]["trace_id"]), 32)
                self.assertEqual(len(rows[0]["span_id"]), 16)
                self.assertNotEqual(rows[0]["trace_id"], "0" * 32)
                self.assertNotEqual(rows[0]["span_id"], "0" * 16)
        finally:
            reset_current_span(token)


if __name__ == "__main__":
    unittest.main()
