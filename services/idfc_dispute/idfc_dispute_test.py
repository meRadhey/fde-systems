"""
Hermetic Unit Test Suite for IDFC Dispute & Financial Reconciliation Engine (`//services/idfc_dispute`).
Tests 10-state statutory transitions, parity gate, dispatch parser regex, competitor firewall, and exact ledger math.
"""

import unittest
from pathlib import Path
from services.idfc_dispute.dossier_schema import (
    AccountIdentifier,
    DisputeHeadItem,
    StatutoryViolation,
    DisputeDossier,
    DisputeState
)
from services.idfc_dispute.statutory_engine import StatutoryEngine
from services.idfc_dispute.ledger_reconciliation import LedgerReconciliation, rupees_to_paise
from services.idfc_dispute.dispute_fsm import DisputeFSM
from services.idfc_dispute.dispatch_parser import parse_text_content
from services.idfc_dispute.sovereign_voice_validator import (
    BANNED_RECIPIENTS,
    CANONICAL_EVIDENCE_PDFS,
    SovereignVoiceValidator,
    SovereignVoiceValidationError,
)
from services.idfc_dispute.draft_generator import (
    generate_bank_sovereign_notice,
    generate_rbi_clause15_petition,
)


class TestIDFCDistputeEngine(unittest.TestCase):

    def setUp(self):
        self.stat_engine = StatutoryEngine()

    def test_pillar1_statutory_verification(self):
        """Pillar 1: Protobuf & Schema Contract / Statutory Registry Verification."""
        circ = self.stat_engine.verify_circular("RBI/2023-24/60")
        self.assertEqual(circ["circular_code"], "RBI/2023-24/60")

        # Test new Google Legal Sovereign additions
        cicra = self.stat_engine.verify_circular("CICRA-2005")
        self.assertEqual(cicra["circular_code"], "CICRA-2005")
        cco = self.stat_engine.verify_circular("RBI-CCO-2020")
        self.assertEqual(cco["circular_code"], "RBI-CCO-2020")
        bsa = self.stat_engine.verify_circular("BSA-2023-SEC63")
        self.assertEqual(bsa["circular_code"], "BSA-2023-SEC63")

        with self.assertRaises(ValueError):
            self.stat_engine.verify_circular("RBI/9999-00/00")

    def test_anti_leak_cage(self):
        """Verify competitor banks are banned while IDFC and HDFC Life are permitted."""
        self.assertTrue(self.stat_engine.validate_entity_name("HDFC Life"))
        
        with self.assertRaises(ValueError):
            self.stat_engine.validate_entity_name("HDFC Bank")

        with self.assertRaises(ValueError):
            self.stat_engine.validate_entity_name("ICICI Bank")

    def test_pillar2_ledger_reconciliation(self):
        """Pillar 2: Exact Paisa Integer Math & Ledger Reconciliation (₹52,286.00 across 5 heads, ₹0.00 principal)."""
        heads_rupees = [10000.00, 12286.00, 15000.00, 10000.00, 5000.00]
        heads_paise = [rupees_to_paise(r) for r in heads_rupees]
        principal_paise = rupees_to_paise(0.00)

        ledger = LedgerReconciliation(heads_paise, principal_paise)
        self.assertTrue(ledger.verify_reconciliation())
        self.assertEqual(ledger.compute_total_disputed(), rupees_to_paise(52286.00))

    def test_ledger_reconciliation_mismatch(self):
        """Verify ledger reconciliation fails on incorrect sums or principal."""
        bad_heads = [rupees_to_paise(1000.00)] * 5
        ledger = LedgerReconciliation(bad_heads, 0)
        with self.assertRaises(AssertionError):
            ledger.verify_reconciliation()

    def test_ten_state_statutory_fsm_and_parity_gate(self):
        """Verify 10 statutory states and fail-closed behavior on S6+ without RBI parity."""
        fsm = DisputeFSM(DisputeState.S0_PHYSICAL_LODGED, rbi_parity_filed=False)
        self.assertEqual(fsm.get_state(), DisputeState.S0_PHYSICAL_LODGED)

        fsm.transition(DisputeState.S1_STAFF_TARGET_ADMISSION)
        fsm.transition(DisputeState.S2_OMBUDSMAN_REGISTERED)
        fsm.transition(DisputeState.S3_OMBUDSMAN_CLAUSE14_ORDER)
        fsm.transition(DisputeState.S4_STAGE1_BANK_DISPATCHED)
        fsm.transition(DisputeState.S5_REGULATORY_PARITY_DOCKET)

        # Attempting S6 without setting rbi_parity_filed=True should fail if parity is False,
        # but here we set rbi_parity_filed=True upon entering S5
        fsm.rbi_parity_filed = True
        fsm.transition(DisputeState.S6_ACTIVE_SETTLEMENT_WINDOW)
        self.assertEqual(fsm.get_state(), DisputeState.S6_ACTIVE_SETTLEMENT_WINDOW)

        # Test fail-closed without parity
        fsm2 = DisputeFSM(DisputeState.S4_STAGE1_BANK_DISPATCHED, rbi_parity_filed=False)
        with self.assertRaises(ValueError):
            fsm2.transition(DisputeState.S6_ACTIVE_SETTLEMENT_WINDOW)

    def test_dispatch_parser_regex(self):
        """Test extraction of Bank CRM Cases, RBI complaints, CMS IDs, and Clauses."""
        sample_text = (
            "Dear Customer, your Case ID: 1234567890 regarding complaint "
            "RB-IOS-N202627014022399 and Clause 14(8)(e) has been noted under CMS Case: 9876543210."
        )
        parsed = parse_text_content(sample_text)
        self.assertIn("1234567890", parsed["bank_cases"])
        self.assertIn("RB-IOS-N202627014022399", parsed["rbi_complaints"])
        self.assertIn("9876543210", parsed["cms_cases"])
        self.assertIn("Clause 14(8)(e)", parsed["clauses"])

    def test_dossier_schema_validation(self):
        """Test Pydantic V2 DisputeDossier model instantiation and validation with 10 states."""
        account = AccountIdentifier(
            bank_name="IDFC FIRST Bank",
            account_number_masked="XXXX-1234",
            customer_id="CUST-999",
            ifsc_code="TEST0000001"
        )
        head = DisputeHeadItem(
            head_id="HEAD-01",
            description="Unlawful penal charges capitalization",
            disputed_amount_paise=5228600,
            statutory_reference="RBI/2023-24/102"
        )
        violation = StatutoryViolation(
            circular_code="RBI/2023-24/102",
            violation_nature="Capitalization of penal charges",
            penal_amount_paise=0
        )
        dossier = DisputeDossier(
            dossier_id="DOSSIER-IDFC-001",
            account=account,
            dispute_heads=[head],
            statutory_violations=[violation],
            total_disputed_paise=5228600,
            principal_outstanding_paise=0,
            current_state=DisputeState.S0_PHYSICAL_LODGED,
            rbi_parity_filed=False
        )
        self.assertEqual(dossier.total_disputed_paise, 5228600)
        self.assertEqual(dossier.current_state, DisputeState.S0_PHYSICAL_LODGED)
        self.assertFalse(dossier.rbi_parity_filed)

    def test_sovereign_voice_validator_passes_compliant_notice(self):
        """Test that SovereignVoiceValidator passes a compliant notice with all 8 valves green."""
        bank_notice = generate_bank_sovereign_notice()
        valid, msgs = SovereignVoiceValidator.validate_draft(bank_notice, is_bank_settlement=True)
        self.assertTrue(valid)
        self.assertIn("All 8 Sovereign Legal Voice Valves Green", msgs)

        rbi_petition = generate_rbi_clause15_petition()
        valid_rbi, _ = SovereignVoiceValidator.validate_draft(rbi_petition, is_bank_settlement=True)
        self.assertTrue(valid_rbi)

    def test_sovereign_voice_validator_rejects_provocative_language(self):
        """Test that provocative/aggressive terms (fraud, scam, jail, looting) are blocked."""
        hostile_text = (
            "WITHOUT PREJUDICE — WITH RESERVATION OF ALL RIGHTS\n"
            "This is a massive fraud committed by your staff. You are looting money.\n"
            "Section 10, SR 1165870943, 14(8)(e), Clause 15, Consumer Protection Act, Citizen's Charter, 84 days.\n"
            "Account: 10265860663, Customer: 6615598907, Sum: 52,286.\n"
            "SR 1169636017, 16,118, 10,000, 36,108.\n"
            "CIBIL reporting.\n"
            "ANNEXURE index.\n"
        )
        with self.assertRaises(SovereignVoiceValidationError) as ctx:
            SovereignVoiceValidator.validate_draft(hostile_text, is_bank_settlement=True)
        self.assertIn("Valve 1 Breach: Contains provocative/retaliatory term 'fraud'", str(ctx.exception))

    def test_sovereign_voice_validator_rejects_missing_without_prejudice(self):
        """Test that settlement drafts missing 'WITHOUT PREJUDICE' privileged header are blocked."""
        no_privilege = (
            "Section 10, SR 1165870943, 14(8)(e), Clause 15, Consumer Protection Act, Citizen's Charter, 84 days.\n"
            "Account: 10265860663, Customer: 6615598907, Sum: 52,286.\n"
            "SR 1169636017, 16,118, 10,000, 36,108.\n"
            "CIBIL annexure\n"
        )
        with self.assertRaises(SovereignVoiceValidationError) as ctx:
            SovereignVoiceValidator.validate_draft(no_privilege, is_bank_settlement=True)
        self.assertIn("Valve 2 Breach", str(ctx.exception))

    def test_sovereign_voice_validator_rejects_hostile_ultimatum(self):
        """Test that aggressive short ultimatums ('24 hours or else') are blocked."""
        ultimatum_text = (
            "WITHOUT PREJUDICE — RESERVATION OF ALL RIGHTS\n"
            "Section 10, SR 1165870943, 14(8)(e), Clause 15, Consumer Protection Act, Citizen's Charter, 84 days.\n"
            "Account: 10265860663, Customer: 6615598907, Sum: 52,286.\n"
            "SR 1169636017, 16,118, 10,000, 36,108.\n"
            "CIBIL reporting annexure\n"
            "Do this within 24 hours or else face consequences."
        )
        with self.assertRaises(SovereignVoiceValidationError) as ctx:
            SovereignVoiceValidator.validate_draft(ultimatum_text, is_bank_settlement=True)
        self.assertIn("Valve 5 Breach", str(ctx.exception))

    def test_sovereign_voice_validator_rejects_missing_cibil_protection(self):
        """Test that settlement drafts missing CIBIL/CICRA protection are blocked by Valve 6."""
        no_cibil_text = (
            "WITHOUT PREJUDICE — RESERVATION OF ALL RIGHTS\n"
            "Section 10, SR 1165870943, 14(8)(e), Clause 15, Consumer Protection Act, Citizen's Charter, 84 days.\n"
            "Account: 10265860663, Customer: 6615598907, Sum: 52,286.\n"
            "SR 1169636017, 16,118, 10,000, 36,108.\n"
            "Annexure schedule.\n"
        )
        with self.assertRaises(SovereignVoiceValidationError) as ctx:
            SovereignVoiceValidator.validate_draft(no_cibil_text, is_bank_settlement=True)
        self.assertIn("Valve 6 Breach", str(ctx.exception))

    def _build_compliant_html(self, inline_img_count: int = 6, include_table: bool = True) -> str:
        notice_text = generate_bank_sovereign_notice().replace("\n", "<br/>")
        table_html = (
            "<table><tr><th>Item</th><th>Amount</th></tr>"
            "<tr><td>Disputed Fees</td><td>52,286.00</td></tr></table>"
            if include_table
            else ""
        )
        imgs_html = "".join(
            f'<img src="data:image/png;base64,AAAA{i}" alt="exhibit-{i}"/>'
            if i % 2 == 0
            else f'<img src="cid:exhibit_{i}" alt="exhibit-{i}"/>'
            for i in range(inline_img_count)
        )
        return f"<html><body>{table_html}<div>{notice_text}</div>{imgs_html}</body></html>"

    def test_validate_email_package_passes_all_11_valves(self):
        """Positive test: Valves 1-11 pass for both Bank escalation and RBI submission."""
        html_body = self._build_compliant_html(inline_img_count=6, include_table=True)
        attachments = [f"/evidence/docket/{name}" for name in CANONICAL_EVIDENCE_PDFS]
        self.assertEqual(len(attachments), 8)
        self.assertIn("compliance@idfcfirstbank.com", BANNED_RECIPIENTS)

        ok_bank, msgs_bank = SovereignVoiceValidator.validate_email_package(
            html_body=html_body,
            attachments=attachments,
            to_recipients=[
                "ceo@idfcfirstbank.com",
                "pno@idfcfirstbank.com",
                "secretarial@idfcfirstbank.com",
            ],
            is_rbi=False,
        )
        self.assertTrue(ok_bank)
        self.assertIn("All 11 Sovereign Legal Voice & Evidence Valves Green", msgs_bank)

        ok_rbi, msgs_rbi = SovereignVoiceValidator.validate_email_package(
            html_body=html_body,
            attachments=attachments,
            to_recipients=["crpc@rbi.org.in"],
            cc_recipients=["pno@idfcfirstbank.com"],
            is_rbi=True,
        )
        self.assertTrue(ok_rbi)
        self.assertIn("All 11 Sovereign Legal Voice & Evidence Valves Green", msgs_rbi)

    def test_validate_email_package_rejects_valve9_html_and_inline_images(self):
        """Negative test (Valve 9): Rejects missing <table>/<tr>/<td> or <6 inline images."""
        attachments = list(CANONICAL_EVIDENCE_PDFS)
        recipients = ["ceo@idfcfirstbank.com", "pno@idfcfirstbank.com", "secretarial@idfcfirstbank.com"]

        no_table_html = self._build_compliant_html(inline_img_count=6, include_table=False)
        with self.assertRaises(SovereignVoiceValidationError) as ctx_tbl:
            SovereignVoiceValidator.validate_email_package(
                html_body=no_table_html, attachments=attachments, to_recipients=recipients, is_rbi=False
            )
        self.assertIn("Valve 9 Breach", str(ctx_tbl.exception))

        few_imgs_html = self._build_compliant_html(inline_img_count=5, include_table=True)
        with self.assertRaises(SovereignVoiceValidationError) as ctx_img:
            SovereignVoiceValidator.validate_email_package(
                html_body=few_imgs_html, attachments=attachments, to_recipients=recipients, is_rbi=False
            )
        self.assertIn("Valve 9 Breach", str(ctx_img.exception))

    def test_validate_email_package_rejects_valve10_missing_canonical_pdfs(self):
        """Negative test (Valve 10): Rejects payload missing any of the 8 CANONICAL_EVIDENCE_PDFS."""
        html_body = self._build_compliant_html(inline_img_count=6, include_table=True)
        incomplete_attachments = list(CANONICAL_EVIDENCE_PDFS[:-1])

        with self.assertRaises(SovereignVoiceValidationError) as ctx:
            SovereignVoiceValidator.validate_email_package(
                html_body=html_body,
                attachments=incomplete_attachments,
                to_recipients=[
                    "ceo@idfcfirstbank.com",
                    "pno@idfcfirstbank.com",
                    "secretarial@idfcfirstbank.com",
                ],
                is_rbi=False,
            )
        self.assertIn("Valve 10 Breach", str(ctx.exception))
        self.assertIn(CANONICAL_EVIDENCE_PDFS[-1], str(ctx.exception))

    def test_validate_email_package_rejects_valve11_recipient_contract_breaches(self):
        """Negative test (Valve 11): Enforces banned compliance@, RBI direct To:, and Bank To: routing."""
        html_body = self._build_compliant_html(inline_img_count=6, include_table=True)
        attachments = list(CANONICAL_EVIDENCE_PDFS)

        # 1. Banned compliance@idfcfirstbank.com in CC
        with self.assertRaises(SovereignVoiceValidationError) as ctx_banned:
            SovereignVoiceValidator.validate_email_package(
                html_body=html_body,
                attachments=attachments,
                to_recipients=["ceo@idfcfirstbank.com", "pno@idfcfirstbank.com", "secretarial@idfcfirstbank.com"],
                cc_recipients=["compliance@idfcfirstbank.com"],
                is_rbi=False,
            )
        self.assertIn("Valve 11 Breach", str(ctx_banned.exception))

        # 2. RBI email with crpc@rbi.org.in in BCC instead of To
        with self.assertRaises(SovereignVoiceValidationError) as ctx_rbi_bcc:
            SovereignVoiceValidator.validate_email_package(
                html_body=html_body,
                attachments=attachments,
                to_recipients=["pno@idfcfirstbank.com"],
                bcc_recipients=["crpc@rbi.org.in"],
                is_rbi=True,
            )
        self.assertIn("Valve 11 Breach", str(ctx_rbi_bcc.exception))

        # 3. Bank escalation missing secretarial@ in To
        with self.assertRaises(SovereignVoiceValidationError) as ctx_bank_missing:
            SovereignVoiceValidator.validate_email_package(
                html_body=html_body,
                attachments=attachments,
                to_recipients=["ceo@idfcfirstbank.com", "pno@idfcfirstbank.com"],
                is_rbi=False,
            )
        self.assertIn("Valve 11 Breach", str(ctx_bank_missing.exception))


if __name__ == "__main__":
    unittest.main()


def test_idfc_dispute_slo_json_pass_exit_0_and_breach_fail_closed_exit_1(
    tmp_path: Path, monkeypatch
) -> None:
    from datetime import datetime, timezone
    import json
    from unittest.mock import patch

    from services.idfc_dispute.forensic_gate import evaluate_forensic_gate
    from services.idfc_dispute.sla_watchdog import SLAWatchdog
    from services.idfc_dispute.slo_budget import IDFCDisputeSLOBudgetEnforcer, load_slo_spec

    spec = load_slo_spec()
    assert spec.service == "idfc_dispute"
    assert len(spec.slo_targets) == 3

    # Setup dynamic repo Slack config (no hardcoded tokens)
    agents_dir = tmp_path / ".agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / "slack_config.json").write_text(
        json.dumps({"channel_ids": {"idfc_dispute": "C_IDFC_WATCHDOG"}}),
        encoding="utf-8",
    )

    now = datetime(2026, 11, 28, 10, 0, 0, tzinfo=timezone.utc)

    # 1. Compliant Watchdog SLO check -> Exit 0
    dog = SLAWatchdog(repo_root=tmp_path)
    enforcer_ok = IDFCDisputeSLOBudgetEnforcer(spec=spec)
    enforcer_ok.record_ledger_lineage_integrity(True)
    enforcer_ok.record_mathematical_identity(True)
    enforcer_ok.record_forensic_gate_pass(True)
    ok_res = dog.evaluate_slo_budget(slo_enforcer=enforcer_ok, now_utc=now, mode="dry_run")
    assert ok_res["exit_code"] == 0
    assert ok_res["compliant"] is True
    assert ok_res["slo_report"]["exit_code"] == 0

    # 2. Compliant Forensic Gate run -> Exit 0
    fg_ok = evaluate_forensic_gate(now_utc=now)
    assert fg_ok.exit_code == 0
    assert fg_ok.decision == "ALLOW"
    assert fg_ok.slo_report is not None
    assert fg_ok.slo_report["compliant"] is True

    # 3. SLO Breach in Watchdog -> Exit 1 fail-closed + dynamic Slack alert via net.slack_master
    sent_calls = []

    def fake_post(url: str, payload: dict, headers: dict) -> dict:
        sent_calls.append((url, payload, headers))
        return {"ok": True, "ts": "1797000000.000100"}

    monkeypatch.setattr(
        "net.slack_master.get_master_tokens",
        lambda: {"bot_token": "test-bot-token-hermetic", "user_token": "", "app_token": ""},
    )

    enforcer_bad = IDFCDisputeSLOBudgetEnforcer(spec=spec)
    enforcer_bad.record_mathematical_identity(False)
    breach_res = dog.evaluate_slo_budget(
        slo_enforcer=enforcer_bad,
        now_utc=now,
        mode="live",
        http_post=fake_post,
    )
    assert breach_res["exit_code"] == 1
    assert breach_res["compliant"] is False
    assert "mathematical_identity_invariant" in breach_res["slo_report"]["breached_slos"]
    assert len(sent_calls) == 1
    assert sent_calls[0][1]["channel"] == "C_IDFC_WATCHDOG"
    assert sent_calls[0][2]["Authorization"] == "Bearer test-bot-token-hermetic"

    # 4. SLO Breach in Forensic Gate -> Exit 1 fail-closed + Slack alert via net.slack_master
    with patch(
        "net.slack_master.get_master_tokens",
        return_value={"bot_token": "test-bot-token-hermetic", "user_token": "", "app_token": ""},
    ):
        breached_fg_enforcer = IDFCDisputeSLOBudgetEnforcer(spec=spec)
        breached_fg_enforcer.record_forensic_gate_pass(False)
        fg_bad = evaluate_forensic_gate(
            now_utc=now,
            slo_enforcer=breached_fg_enforcer,
            slack_alert=True,
            slack_mode="live",
            slack_channel="C_IDFC_WATCHDOG",
            http_post=fake_post,
        )
    assert fg_bad.exit_code == 1
    assert fg_bad.decision == "DENY"
    assert fg_bad.slo_report is not None
    assert fg_bad.slo_report["compliant"] is False
    assert len(sent_calls) == 2

    # 5. Missing explicit slo.json path fails closed (Exit 1)
    missing_slo = tmp_path / "missing_slo.json"
    fg_missing = evaluate_forensic_gate(now_utc=now, slo_path=missing_slo)
    assert fg_missing.exit_code == 1
    assert fg_missing.decision == "DENY"


def test_idfc_dispute_headless_cdp_bootstrap() -> None:
    from services.idfc_dispute.cdp_bootstrap import ensure_headless_cdp

    captured = []
    ensure_headless_cdp(port=9222, runner=lambda cmd: captured.append(cmd))
    assert captured == [[
        "open",
        "-a",
        "Google Chrome",
        "--args",
        "--headless",
        "--remote-debugging-port=9222",
        "--user-data-dir=.citc/cdp_idfc_dispute",
    ]]
