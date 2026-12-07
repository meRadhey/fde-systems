#!/usr/bin/env python3
"""
Deterministic hardening tests for DisputeFSM, SLAWatchdog, and SovereignVoiceValidator.
"""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest

from services.idfc_dispute.dispute_fsm import DisputeFSM
from services.idfc_dispute.dossier_schema import DisputeState
from services.idfc_dispute.draft_generator import generate_bank_sovereign_notice
from services.idfc_dispute.sla_watchdog import IST, SLAWatchdog
from services.idfc_dispute.sovereign_voice_validator import (
    CANONICAL_EVIDENCE_PDFS,
    SovereignVoiceValidationError,
    SovereignVoiceValidator,
)


def _make_compliant_html() -> str:
    notice = generate_bank_sovereign_notice()
    imgs = "\n".join(
        f'<img src="data:image/png;base64,AAAA{i}" alt="ev{i}"/>' for i in range(6)
    )
    return f"<html><body><table><tr><td>{notice}</td></tr></table>{imgs}</body></html>"


class TestDisputeFSMHardening(unittest.TestCase):
    def test_init_rejects_gated_state_without_parity_and_bad_types(self):
        with self.assertRaises(ValueError):
            DisputeFSM(DisputeState.S6_ACTIVE_SETTLEMENT_WINDOW, rbi_parity_filed=False)
        with self.assertRaises(TypeError):
            DisputeFSM(DisputeState.S0_PHYSICAL_LODGED, rbi_parity_filed="yes")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            DisputeFSM("INVALID_STATE")  # type: ignore[arg-type]

    def test_atomic_transition_failure_preserves_state_and_parity(self):
        fsm = DisputeFSM(DisputeState.S5_REGULATORY_PARITY_DOCKET, rbi_parity_filed=True)
        with self.assertRaises(ValueError):
            fsm.transition(DisputeState.S6_ACTIVE_SETTLEMENT_WINDOW, rbi_parity_filed=False)
        self.assertEqual(fsm.get_state(), DisputeState.S5_REGULATORY_PARITY_DOCKET)
        self.assertTrue(fsm.rbi_parity_filed)
        self.assertEqual(len(fsm.transition_history), 0)

    def test_hold_fire_closure_guards_and_terminal_lock(self):
        fsm = DisputeFSM(DisputeState.S6_ACTIVE_SETTLEMENT_WINDOW, rbi_parity_filed=True)
        fsm.transition(DisputeState.S7_STAGE2_REBUTTAL_SQUEEZE)

        allowed, reason = fsm.can_transition(
            DisputeState.S8_PRE_LITIGATION_LEGAL_NOTICE, hold_expired=False
        )
        self.assertFalse(allowed)
        self.assertIn("Hold-Fire", reason)

        with self.assertRaises(ValueError):
            fsm.transition(DisputeState.S8_PRE_LITIGATION_LEGAL_NOTICE, hold_expired=False)

        with self.assertRaises(ValueError):
            fsm.transition(DisputeState.S9_ZERO_BALANCE_CLOSED_CLEAN, zero_balance_confirmed=False)
        with self.assertRaises(ValueError):
            fsm.transition(DisputeState.S9_ZERO_BALANCE_CLOSED_CLEAN, zero_balance_confirmed=True, noc_issued=False)

        self.assertEqual(fsm.get_state(), DisputeState.S7_STAGE2_REBUTTAL_SQUEEZE)
        fsm.transition(
            DisputeState.S9_ZERO_BALANCE_CLOSED_CLEAN,
            zero_balance_confirmed=True,
            noc_issued=True,
        )
        self.assertEqual(fsm.get_state(), DisputeState.S9_ZERO_BALANCE_CLOSED_CLEAN)
        self.assertEqual(len(fsm.transition_history), 2)

        # Terminal state lock & self-transition block
        with self.assertRaises(ValueError):
            fsm.transition(DisputeState.S9_ZERO_BALANCE_CLOSED_CLEAN)

    def test_from_json_file_loads_live_and_rejects_corrupt_parity(self):
        live_fsm = DisputeFSM.from_json_file()
        self.assertEqual(live_fsm.get_state(), DisputeState.S7_STAGE2_REBUTTAL_SQUEEZE)
        self.assertTrue(live_fsm.rbi_parity_filed)

        with tempfile.TemporaryDirectory() as tmpdir:
            bad_path = Path(tmpdir) / "bad_fsm.json"
            bad_path.write_text(
                json.dumps({"current_state": "S7_STAGE2_REBUTTAL_SQUEEZE", "rbi_parity_filed": False}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                DisputeFSM.from_json_file(str(bad_path))


class TestSLAWatchdogHardening(unittest.TestCase):
    def setUp(self):
        self.dog = SLAWatchdog()

    def test_ist_hold_deadline_boundary(self):
        before_deadline = datetime(2026, 12, 2, 18, 29, 59, tzinfo=timezone.utc)  # 23:59:59 IST
        res_before = self.dog.evaluate_sla(before_deadline)
        self.assertTrue(res_before["bank_case_hold"]["hold_active"])
        self.assertEqual(res_before["fight_schedule"]["current_phase"], "PHASE_CURRENT_HOLD_FIRE")
        self.assertFalse(self.dog.can_dispatch_escalation(before_deadline)["allowed"])

        after_deadline = datetime(2026, 12, 2, 18, 30, 0, tzinfo=timezone.utc)  # 2026-12-03 00:00:00 IST
        res_after = self.dog.evaluate_sla(after_deadline)
        self.assertFalse(res_after["bank_case_hold"]["hold_active"])
        self.assertEqual(res_after["fight_schedule"]["current_phase"], "MILESTONE_1_CLAUSE_15_EXECUTION")
        self.assertTrue(self.dog.can_dispatch_escalation(after_deadline)["allowed"])

    def test_milestone_escalation_progression(self):
        m1_dt = datetime(2026, 12, 3, 9, 30, 0, tzinfo=IST)
        m1 = self.dog.evaluate_sla(m1_dt)["fight_schedule"]
        self.assertEqual(m1["current_phase"], "MILESTONE_1_CLAUSE_15_EXECUTION")
        self.assertEqual(m1["escalation_tier"], "CLAUSE_15_READY")
        self.assertEqual(m1["next_milestone"], "MILESTONE_2_CRPC_ESCALATION")

        m2_dt = datetime(2026, 12, 10, 17, 30, 0, tzinfo=IST)
        m2 = self.dog.evaluate_sla(m2_dt)["fight_schedule"]
        self.assertEqual(m2["current_phase"], "MILESTONE_2_CRPC_ESCALATION")
        self.assertEqual(m2["escalation_tier"], "CRPC_APPELLATE_ESCALATION")
        self.assertEqual(m2["next_milestone"], "MILESTONE_3_CICRA_AUDIT")

        m3_dt = datetime(2026, 12, 25, 17, 30, 0, tzinfo=IST)
        m3 = self.dog.evaluate_sla(m3_dt)["fight_schedule"]
        self.assertEqual(m3["current_phase"], "MILESTONE_3_CICRA_AUDIT")
        self.assertEqual(m3["escalation_tier"], "CICRA_DAMAGES_AUDIT")
        self.assertIsNone(m3["next_milestone"])

    def test_statutory_penalty_naive_datetime_and_pre_genesis_rejection(self):
        naive_dt = datetime(2026, 11, 23, 12, 0, 0)
        metrics = self.dog.evaluate_sla(naive_dt)
        self.assertEqual(metrics["days_elapsed_since_closure"], 84)
        self.assertEqual(metrics["rb_ios_clause_10"]["overdue_days"], 36)
        self.assertEqual(metrics["rb_ios_clause_10"]["accrued_statutory_penalty_paise"], 36 * 500000)

        with self.assertRaises(ValueError):
            self.dog.evaluate_sla(datetime(2026, 8, 30, 0, 0, tzinfo=timezone.utc))

    def test_mode_validation_and_post_hold_danger_severity(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dog = SLAWatchdog(repo_root=Path(tmpdir))
            with self.assertRaises(ValueError):
                dog.audit_and_alert(datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc), mode="invalid_mode")

            res = dog.audit_and_alert(datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc), mode="dry_run")
            self.assertEqual(res["severity"], "DANGER")


class TestSovereignVoiceValidatorHardening(unittest.TestCase):
    def test_blocks_zero_width_obfuscation_and_inflected_provocation(self):
        base = generate_bank_sovereign_notice()
        for bad_word in ("f\u200braud", "fraudulent", "scammers", "cheating", "blackmail"):
            with self.assertRaises(SovereignVoiceValidationError):
                SovereignVoiceValidator.validate_draft(f"{base}\nNote: {bad_word}", is_bank_settlement=True)

    def test_rejects_weak_reservation_and_short_ultimatums(self):
        base = generate_bank_sovereign_notice()
        weak = base.replace(
            "WITH FULL RESERVATION OF ALL STATUTORY AND LEGAL RIGHTS AND REMEDIES",
            "Seats are reserved for audit",
        )
        with self.assertRaises(SovereignVoiceValidationError):
            SovereignVoiceValidator.validate_draft(weak, is_bank_settlement=True)

        with self.assertRaises(SovereignVoiceValidationError):
            SovereignVoiceValidator.validate_draft(
                f"{base}\nThis is our 48-hour ultimatum.", is_bank_settlement=True
            )
        with self.assertRaises(SovereignVoiceValidationError):
            SovereignVoiceValidator.validate_draft(
                f"{base}\nConsider this a final ultimatum.", is_bank_settlement=True
            )

    def test_blocks_script_tag_non_pdf_and_recipient_smuggling(self):
        html_ok = _make_compliant_html()
        valid_to = [
            "ceo@idfcfirstbank.com",
            "pno@idfcfirstbank.com",
            "secretarial@idfcfirstbank.com",
        ]

        # XSS / script tag blocked
        with self.assertRaises(SovereignVoiceValidationError):
            SovereignVoiceValidator.validate_email_package(
                html_ok + "<script>alert(1)</script>",
                CANONICAL_EVIDENCE_PDFS,
                valid_to,
            )

        # Non-PDF attachment blocked
        with self.assertRaises(SovereignVoiceValidationError):
            SovereignVoiceValidator.validate_email_package(
                html_ok,
                CANONICAL_EVIDENCE_PDFS + ["script.exe"],
                valid_to,
            )

        # Comma-smuggled banned recipient blocked
        with self.assertRaises(SovereignVoiceValidationError):
            SovereignVoiceValidator.validate_email_package(
                html_ok,
                CANONICAL_EVIDENCE_PDFS,
                ["ceo@idfcfirstbank.com, compliance@idfcfirstbank.com", "pno@idfcfirstbank.com", "secretarial@idfcfirstbank.com"],
            )

        # CRLF header injection blocked
        with self.assertRaises(SovereignVoiceValidationError):
            SovereignVoiceValidator.validate_email_package(
                html_ok,
                CANONICAL_EVIDENCE_PDFS,
                ["ceo@idfcfirstbank.com\r\nBcc: evil@example.com", "pno@idfcfirstbank.com", "secretarial@idfcfirstbank.com"],
            )


if __name__ == "__main__":
    unittest.main()
