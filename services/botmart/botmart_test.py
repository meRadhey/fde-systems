from __future__ import annotations

from decimal import Decimal
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from pydantic import ValidationError

from base.locks import file_lock as real_file_lock
from util.dapper import SpanRecorder, TraceContext

from services.botmart.models import BuyLeadItem
from services.botmart.buylead_filter import BuyLeadFilter
from services.botmart.intent_scorer import IntentScorer, LeadSignalPayload
from services.botmart.lead_sink import SQLiteLeadSink, calculate_latency_sec
from services.botmart.pipeline import BotmartPipeline
from services.botmart.slo_budget import (
    SLOBudgetEnforcer,
    SLOBudgetExceededError,
    load_slo_spec,
)


class TestBotmartPackage(unittest.TestCase):
    def setUp(self) -> None:
        self.filter_engine = BuyLeadFilter()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "test_leads.db")
        self.sink = SQLiteLeadSink(db_path=self.db_path)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_geo_blacklist(self) -> None:
        item = BuyLeadItem(
            lead_id="GLID001",
            product_name="mephentermine injection",
            city="New Delhi",
            state="Delhi",
            quantity=10,
            age_minutes=5.0,
        )
        res = self.filter_engine.evaluate(item)
        self.assertFalse(res.is_eligible)
        self.assertIn("blacklisted_location", res.reason)

    def test_freshness_gate(self) -> None:
        item = BuyLeadItem(
            lead_id="GLID002",
            product_name="mephentermine injection",
            city="Mumbai",
            state="Maharashtra",
            quantity=10,
            age_minutes=45.0,  # > 30m
        )
        res = self.filter_engine.evaluate(item)
        self.assertFalse(res.is_eligible)
        self.assertIn("stale_lead", res.reason)

    def test_target_keywords_and_quantity(self) -> None:
        item = BuyLeadItem(
            lead_id="GLID003",
            product_name="mephentermine injection 15ml",
            city="Bengaluru",
            state="Karnataka",
            quantity=15,
            age_minutes=10.0,
        )
        res = self.filter_engine.evaluate(item)
        self.assertTrue(res.is_eligible)
        self.assertEqual(res.reason, "passed_filter")
        self.assertGreaterEqual(res.score, 80)

    def test_buylead_filter_rejects_unvalidated_raw_dict(self) -> None:
        raw_invalid_dict = {"junk_key": "junk_val"}
        with self.assertRaises(ValidationError):
            self.filter_engine.evaluate(raw_invalid_dict)

    def test_intent_scoring_vip(self) -> None:
        lead = LeadSignalPayload(
            lead_id="L001",
            phone="9876543210",
            buyer_name="Apex Pharma Store",
            query_text="Urgent requirement of 20 boxes ready stock GST invoice",
            location="Mumbai, Maharashtra",
            deal_value_estimate=50000.0,
            has_gst=True,
            call_attempted=True,
        )
        scored = IntentScorer.score(lead)
        self.assertEqual(scored.tier, "VIP")
        self.assertGreaterEqual(scored.p_buy, 0.70)
        self.assertTrue(scored.call_attempted)
        self.assertTrue(scored.store_detected)

    def test_intent_scoring_cold(self) -> None:
        lead = LeadSignalPayload(
            lead_id="L002",
            phone="9123456789",
            buyer_name="Student John",
            query_text="Free sample only single stripe timepass",
            location="Pune, Maharashtra",
            deal_value_estimate=500.0,
            has_gst=False,
            call_attempted=False,
        )
        scored = IntentScorer.score(lead)
        self.assertEqual(scored.tier, "COLD")
        self.assertLess(scored.p_buy, 0.35)

    def test_sqlite_lead_sink_and_latency(self) -> None:
        now = datetime.now(timezone.utc)
        first_seen = (now - timedelta(seconds=120)).isoformat()
        served = now.isoformat()

        lead_data = {
            "glid": "TEST_GLID_999",
            "buyer_name": "Test Chemist",
            "phone": "9988776655",
            "city": "Chennai",
            "state": "Tamil Nadu",
            "product_name": "mephentermine injection",
            "query_text": "Need 10 vials",
            "call_attempted": 1,
            "p_buy": 0.85,
            "tier": "VIP",
            "first_seen_at": first_seen,
            "served_at": served,
        }

        success = self.sink.insert_lead(lead_data)
        self.assertTrue(success)

        retrieved = self.sink.get_lead("TEST_GLID_999")
        self.assertIsNotNone(retrieved)
        self.assertEqual(retrieved["buyer_name"], "Test Chemist")
        self.assertEqual(retrieved["tier"], "VIP")
        self.assertEqual(retrieved["response_latency_sec"], 120)

        # Test latency helper function directly
        lat = calculate_latency_sec(first_seen, served)
        self.assertEqual(lat, 120)

    def test_file_backed_write_acquires_file_lock(self) -> None:
        expected_lock = f"{self.db_path}.lock"
        with patch("services.botmart.lead_sink.file_lock", wraps=real_file_lock) as mock_lock:
            self.assertTrue(
                self.sink.insert_lead(
                    {
                        "glid": "LOCK_TEST_001",
                        "buyer_name": "Lock Chemist",
                        "phone": "9988776655",
                        "product_name": "mephentermine injection",
                    }
                )
            )
            self.sink.mark_served("LOCK_TEST_001")
            mock_lock.assert_any_call(expected_lock)
            self.assertEqual(mock_lock.call_count, 2)
        self.assertTrue(os.path.exists(expected_lock))

        with patch("services.botmart.lead_sink.file_lock", wraps=real_file_lock) as mem_lock:
            mem_sink = SQLiteLeadSink(db_path=":memory:")
            self.assertTrue(mem_sink.insert_lead({"glid": "MEM_001", "buyer_name": "Mem Buyer"}))
            mem_lock.assert_not_called()

    def test_negative_unvalidated_dict_rejected_by_pydantic(self) -> None:
        with self.assertRaises((ValidationError, ValueError)):
            IntentScorer.score_lead({})

        with self.assertRaises((ValidationError, ValueError)):
            IntentScorer.score({"lead_id": "L_BAD", "phone": "999", "buyer_name": "X", "query_text": "q", "location": "loc", "deal_value_estimate": "not_a_float"})

        with self.assertRaises((ValidationError, ValueError)):
            self.sink.insert_lead({"buyer_name": "Missing GLID"})

        with self.assertRaises((ValidationError, ValueError)):
            self.sink.insert_lead({"glid": "   ", "buyer_name": "Blank GLID"})

        with self.assertRaises((ValidationError, ValueError)):
            self.sink.insert_lead({"glid": "GLID_BAD_PBUY", "buyer_name": "Bad PBuy", "p_buy": 1.5})

        valid_dict_scored = IntentScorer.score_lead(
            {
                "lead_id": "L_VALID_DICT",
                "phone": "9876543210",
                "buyer_name": "Apex Pharma Store",
                "query_text": "20 boxes urgent",
                "location": "Mumbai, Maharashtra",
                "deal_value_estimate": 10000.0,
                "has_gst": True,
            }
        )
        self.assertEqual(valid_dict_scored.tier, "VIP")

    def test_dapper_trace_id_propagation_end_to_end(self) -> None:
        recorder = SpanRecorder()
        enforcer = SLOBudgetEnforcer()
        pipeline = BotmartPipeline(
            filter_engine=BuyLeadFilter(slo_enforcer=enforcer),
            sink=self.sink,
            slo_enforcer=enforcer,
            recorder=recorder,
        )
        explicit_trace_id = "deadbeefcafebabe0123456789abcdef"

        result = pipeline.process_lead(
            buy_lead={
                "lead_id": "GLID_TRACE_001",
                "product_name": "mephentermine injection 15ml",
                "city": "Bengaluru",
                "state": "Karnataka",
                "quantity": 15,
                "buyer_name": "Apex Pharma Store",
                "order_value": "25000",
                "age_minutes": "8.0",
                "trace_id": explicit_trace_id,
            },
            signal_payload={
                "lead_id": "GLID_TRACE_001",
                "phone": "9876543210",
                "buyer_name": "Apex Pharma Store",
                "query_text": "Urgent 20 boxes GST invoice",
                "location": "Bengaluru, Karnataka",
                "deal_value_estimate": "25000",
                "has_gst": True,
                "call_attempted": True,
            },
            enforce_slo=True,
        )

        self.assertEqual(result.trace_id, explicit_trace_id)
        self.assertEqual(result.filter_result.trace_id, explicit_trace_id)
        self.assertIsNotNone(result.scoring_result)
        self.assertEqual(result.scoring_result.trace_id, explicit_trace_id)
        self.assertTrue(result.persisted)
        self.assertTrue(result.slo_report.compliant)

        stored = self.sink.get_lead("GLID_TRACE_001")
        self.assertIsNotNone(stored)
        self.assertEqual(stored["trace_id"], explicit_trace_id)
        raw_payload = json.loads(stored["raw_payload"])
        self.assertEqual(raw_payload["trace_id"], explicit_trace_id)

        self.sink.mark_served("GLID_TRACE_001", recorder=recorder)
        spans = recorder.get_trace(explicit_trace_id)
        ops = [s.operation for s in spans]
        self.assertEqual(
            ops,
            [
                "buylead_filter.evaluate",
                "intent_scorer.score",
                "lead_sink.insert_lead",
                "botmart_pipeline.process_lead",
                "lead_sink.mark_served",
            ],
        )
        root_span = next(s for s in spans if s.operation == "botmart_pipeline.process_lead")
        child_ops = {"buylead_filter.evaluate", "intent_scorer.score", "lead_sink.insert_lead"}
        for s in spans:
            self.assertEqual(s.trace_id, explicit_trace_id)
            if s.operation in child_ops:
                self.assertEqual(s.parent_span_id, root_span.span_id)

    def test_dapper_trace_blank_normalized_and_generated(self) -> None:
        item = BuyLeadItem(
            lead_id="GLID_BLANK_TRACE",
            product_name="protein isolate",
            city="Pune",
            state="Maharashtra",
            quantity=5,
            age_minutes=5,
            trace_id="   ",
        )
        self.assertIsNone(item.trace_id)
        res = self.filter_engine.evaluate(item)
        self.assertTrue(res.is_eligible)
        self.assertIsNotNone(res.trace_id)
        self.assertEqual(len(res.trace_id), 32)
        self.assertIsNotNone(res.span_id)

        duck_lead = SimpleNamespace(
            contact_glid="DUCK_900",
            buyer_name="Star Chemist",
            prod_name="mephentermine",
            query_text="10 boxes urgent",
            city="Pune",
            state="Maharashtra",
            contact_mobile="9876500000",
            call_attempted=True,
            has_gst=True,
            deal_value_estimate=12000,
            trace_id="trace_duck_900",
        )
        scored = IntentScorer.score_lead(duck_lead)
        self.assertEqual(scored.trace_id, "trace_duck_900")

    def test_slo_json_budget_enforcement_and_breaches(self) -> None:
        spec = load_slo_spec()
        self.assertEqual(spec.service, "botmart")
        self.assertEqual(len(spec.slo_targets), 3)

        # 1. Schema validation SLO (100.0% target -> 0.0% error budget)
        enforcer = SLOBudgetEnforcer(spec=spec)
        enforcer.record_schema_validation(True)
        enforcer.record_schema_validation(True)
        self.assertTrue(enforcer.enforce(fail_on_breach=True).compliant)

        enforcer.record_schema_validation(False)
        with self.assertRaises(SLOBudgetExceededError) as ctx_err:
            enforcer.enforce(fail_on_breach=True)
        self.assertIn("lead_schema_validation_ratio", ctx_err.exception.report.breached_slos)

        # 2. Freshness SLO (99.5% target -> 0.5% error budget)
        freshness_enforcer = SLOBudgetEnforcer(spec=spec)
        for _ in range(199):
            self.assertTrue(freshness_enforcer.record_freshness(Decimal("12.5")))
        self.assertFalse(freshness_enforcer.record_freshness(Decimal("35.0")))
        report_exact = freshness_enforcer.enforce(fail_on_breach=True)
        self.assertTrue(report_exact.compliant)

        # Adding 1 more stale -> 199/201 = 99.00% < 99.5% -> breach
        freshness_enforcer.record_freshness(Decimal("40.0"))
        with self.assertRaises(SLOBudgetExceededError) as fresh_err:
            freshness_enforcer.enforce(fail_on_breach=True)
        self.assertIn("sniper_freshness_sla", fresh_err.exception.report.breached_slos)

        # 3. Intent scoring latency p95 SLO (95.0% target <= 200ms) via Dapper SpanRecorder
        rec = SpanRecorder()
        for i, lat_ms in enumerate([10.0, 250.0, 250.0]):
            ctx = TraceContext.root("botmart", "intent_scorer.score", trace_id=f"t{i}")
            rec.record_span(ctx, latency_ms=lat_ms)
        lat_enforcer = SLOBudgetEnforcer(spec=spec)
        ingested = lat_enforcer.ingest_spans(rec)
        self.assertEqual(ingested, 3)
        with self.assertRaises(SLOBudgetExceededError) as lat_err:
            lat_enforcer.enforce(fail_on_breach=True)
        self.assertIn("intent_scoring_latency_p95", lat_err.exception.report.breached_slos)

    def test_pipeline_default_slo_pass_exit_0_and_breach_fail_closed_exit_1(self) -> None:
        enforcer = SLOBudgetEnforcer()
        pipeline = BotmartPipeline(
            filter_engine=BuyLeadFilter(slo_enforcer=enforcer),
            sink=self.sink,
            slo_enforcer=enforcer,
        )
        ok_code, ok_res, ok_report = pipeline.execute_with_exit_code(
            buy_lead={
                "lead_id": "GLID_SLO_PASS",
                "product_name": "mephentermine injection 15ml",
                "city": "Bengaluru",
                "state": "Karnataka",
                "quantity": 10,
                "buyer_name": "Apex Pharma Store",
                "order_value": "15000",
                "age_minutes": "5.0",
            }
        )
        self.assertEqual(ok_code, 0)
        self.assertIsNotNone(ok_res)
        self.assertIsNotNone(ok_report)
        self.assertTrue(ok_report.compliant)
        self.assertEqual(ok_report.exit_code, 0)

        # Default process_lead must enforce slo.json fail-closed on stale freshness breach
        stale_enforcer = SLOBudgetEnforcer()
        stale_pipeline = BotmartPipeline(
            filter_engine=BuyLeadFilter(slo_enforcer=stale_enforcer),
            sink=self.sink,
            slo_enforcer=stale_enforcer,
        )
        with self.assertRaises(SLOBudgetExceededError) as breach_exc:
            stale_pipeline.process_lead(
                buy_lead={
                    "lead_id": "GLID_SLO_STALE",
                    "product_name": "mephentermine injection 15ml",
                    "city": "Bengaluru",
                    "state": "Karnataka",
                    "quantity": 10,
                    "age_minutes": "45.0",
                }
            )
        self.assertEqual(breach_exc.exception.exit_code, 1)
        self.assertEqual(breach_exc.exception.report.exit_code, 1)
        self.assertIn("sniper_freshness_sla", breach_exc.exception.report.breached_slos)

        # execute_with_exit_code returns Exit 1 fail-closed on latency/freshness breach
        stale_enforcer_2 = SLOBudgetEnforcer()
        stale_pipeline_2 = BotmartPipeline(
            filter_engine=BuyLeadFilter(slo_enforcer=stale_enforcer_2),
            sink=self.sink,
            slo_enforcer=stale_enforcer_2,
        )
        fail_code, fail_res, fail_report = stale_pipeline_2.execute_with_exit_code(
            buy_lead={
                "lead_id": "GLID_SLO_STALE_2",
                "product_name": "mephentermine injection 15ml",
                "city": "Bengaluru",
                "state": "Karnataka",
                "quantity": 10,
                "age_minutes": "45.0",
            }
        )
        self.assertEqual(fail_code, 1)
        self.assertIsNone(fail_res)
        self.assertIsNotNone(fail_report)
        self.assertFalse(fail_report.compliant)
        self.assertEqual(fail_report.exit_code, 1)

    def test_buylead_filter_deterministic_edge_cases(self) -> None:
        # Exact 30.0m boundary is eligible; 30.01m is stale
        at_boundary = BuyLeadItem(
            lead_id="EDGE_30M",
            product_name="mephentermine",
            city="Surat",
            state="Gujarat",
            quantity=1,
            age_minutes=Decimal("30.0"),
        )
        res_ok = self.filter_engine.evaluate(at_boundary)
        self.assertTrue(res_ok.is_eligible)
        self.assertEqual(res_ok.quantity_score, 95)

        over_boundary = at_boundary.model_copy(update={"age_minutes": Decimal("30.01")})
        res_stale = self.filter_engine.evaluate(over_boundary)
        self.assertFalse(res_stale.is_eligible)
        self.assertIn("stale_lead", res_stale.reason)

        # Junk keyword beats target keyword
        mixed_junk = BuyLeadItem(
            lead_id="EDGE_JUNK",
            product_name="sildenafil protein booster",
            city="Surat",
            state="Gujarat",
            quantity=10,
            age_minutes=5,
        )
        res_junk = self.filter_engine.evaluate(mixed_junk)
        self.assertFalse(res_junk.is_eligible)
        self.assertIn("non_target_product", res_junk.reason)

        # Word boundary geo check: "Delhipur" must NOT match "delhi"
        non_blacklisted = BuyLeadItem(
            lead_id="EDGE_GEO",
            product_name="protein powder",
            city="Delhipur",
            state="Gujarat",
            quantity=25,
            age_minutes=5,
        )
        res_geo = self.filter_engine.evaluate(non_blacklisted)
        self.assertTrue(res_geo.is_eligible)
        self.assertEqual(res_geo.quantity_score, 85)

        # Bulk (>50) and zero/negative qty fallback
        bulk = non_blacklisted.model_copy(update={"quantity": 100})
        self.assertEqual(self.filter_engine.evaluate(bulk).quantity_score, 60)
        zero_qty = non_blacklisted.model_copy(update={"quantity": 0})
        self.assertEqual(self.filter_engine.evaluate(zero_qty).quantity_score, 50)

    def test_intent_scorer_clamping_and_tier_boundaries(self) -> None:
        # Upper clamp 0.99
        max_lead = LeadSignalPayload(
            lead_id="CLAMP_MAX",
            phone="9999999999",
            buyer_name="Apex Pharma Store Enterprise",
            query_text="Urgent 50 boxes ready stock",
            location="Mumbai",
            deal_value_estimate=Decimal("1000.00"),
            has_gst=True,
            is_verified_buyer=True,
            call_attempted=True,
        )
        max_res = IntentScorer.score(max_lead)
        self.assertEqual(max_res.p_buy, Decimal("0.99"))
        self.assertEqual(max_res.expected_revenue_score, Decimal("990.00"))
        self.assertEqual(max_res.tier, "VIP")

        # Lower clamp 0.01
        min_lead = LeadSignalPayload(
            lead_id="CLAMP_MIN",
            phone="9999999999",
            buyer_name="Random",
            query_text="free sample only timepass",
            location="Pune",
            deal_value_estimate=Decimal("1000.00"),
        )
        min_res = IntentScorer.score(min_lead)
        self.assertEqual(min_res.p_buy, Decimal("0.01"))
        self.assertEqual(min_res.tier, "COLD")

        # CATALOG boundary: base 0.20 + 0.15 (verified) = 0.35 -> CATALOG
        cat_lead = LeadSignalPayload(
            lead_id="TIER_CAT",
            phone="9999999999",
            buyer_name="Individual",
            query_text="need quote",
            location="Pune",
            is_verified_buyer=True,
        )
        cat_res = IntentScorer.score(cat_lead)
        self.assertEqual(cat_res.p_buy, Decimal("0.35"))
        self.assertEqual(cat_res.tier, "CATALOG")

        # call_attempted=True forces VIP even if p_buy < 0.70 (0.20 + 0.40 = 0.60)
        call_lead = LeadSignalPayload(
            lead_id="TIER_CALL_VIP",
            phone="9999999999",
            buyer_name="Individual",
            query_text="hello",
            location="Pune",
            call_attempted=True,
        )
        call_res = IntentScorer.score(call_lead)
        self.assertEqual(call_res.p_buy, Decimal("0.60"))
        self.assertEqual(call_res.tier, "VIP")

    def test_pipeline_short_circuit_and_sqlite_migration_and_latency_edges(self) -> None:
        # 1. Pipeline short-circuits ineligible lead while preserving trace_id & recording SLO
        recorder = SpanRecorder()
        enforcer = SLOBudgetEnforcer()
        pipeline = BotmartPipeline(
            filter_engine=BuyLeadFilter(slo_enforcer=enforcer),
            sink=self.sink,
            slo_enforcer=enforcer,
            recorder=recorder,
        )
        out = pipeline.process_lead(
            {
                "lead_id": "GLID_SKIP_001",
                "product_name": "mephentermine",
                "city": "New Delhi",
                "state": "Delhi",
                "quantity": 5,
                "age_minutes": 10,
            },
            trace_id="trace_skip_001",
        )
        self.assertFalse(out.filter_result.is_eligible)
        self.assertIsNone(out.scoring_result)
        self.assertFalse(out.persisted)
        self.assertIsNone(self.sink.get_lead("GLID_SKIP_001"))

        # 2. Legacy SQLite DB without trace_id column gets migrated cleanly
        legacy_db = os.path.join(self.temp_dir.name, "legacy_leads.db")
        conn = sqlite3.connect(legacy_db)
        conn.execute(
            """
            CREATE TABLE indiamart_leads (
                glid TEXT PRIMARY KEY,
                buyer_name TEXT,
                phone TEXT,
                city TEXT,
                state TEXT,
                product_name TEXT,
                query_text TEXT,
                call_attempted INTEGER,
                p_buy REAL,
                tier TEXT,
                first_seen_at TEXT,
                served_at TEXT,
                raw_payload TEXT,
                response_latency_sec INTEGER
            );
            """
        )
        conn.commit()
        conn.close()

        migrated_sink = SQLiteLeadSink(db_path=legacy_db)
        migrated_sink.insert_lead(
            {"glid": "MIG_001", "buyer_name": "Migrated Store", "trace_id": "trace_mig_001"}
        )
        mig_row = migrated_sink.get_lead("MIG_001")
        self.assertIsNotNone(mig_row)
        self.assertEqual(mig_row["trace_id"], "trace_mig_001")

        # 3. calculate_latency_sec edge cases
        self.assertIsNone(calculate_latency_sec(None, "2026-12-06T10:00:00Z"))
        self.assertIsNone(calculate_latency_sec("not-a-date", "2026-12-06T10:00:00Z"))
        # Negative delta clamped to 0
        self.assertEqual(
            calculate_latency_sec("2026-12-06T10:05:00Z", "2026-12-06T10:00:00Z"),
            0,
        )
        # Mixed naive + aware timestamp
        self.assertEqual(
            calculate_latency_sec("2026-12-06T10:00:00", "2026-12-06T10:01:30Z"),
            90,
        )


if __name__ == "__main__":
    unittest.main()


def test_botmart_headless_cdp_bootstrap() -> None:
    from services.botmart.cdp_bootstrap import ensure_headless_cdp

    captured = []
    ensure_headless_cdp(port=9222, runner=lambda cmd: captured.append(cmd))
    assert captured == [[
        "open",
        "-a",
        "Google Chrome",
        "--args",
        "--headless",
        "--remote-debugging-port=9222",
        "--user-data-dir=.citc/cdp_botmart",
    ]]
