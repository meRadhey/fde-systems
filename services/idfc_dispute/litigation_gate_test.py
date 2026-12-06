"""
Hermetic Unit Test Battery for Legal Draft Compiler & Provenance Litigation Gate.
Verifies all 6 non-negotiable adversarial test cases with deterministic now_utc:
1. Full 84-day trail-anchored, RBI-cited draft demanding ₹0 liability + NOC + CIBIL freeze (Exit 0).
2. Draft omitting prior email trail / resetting timeline (Exit 1 + Slack alert).
3. Draft containing even ONE ungrounded/hawa sentence without [FACT:...]/[EVENT:...]/[RBI:...] (Exit 1 + Slack alert).
4. Draft citing an unverified RBI circular (Exit 1 + Slack alert).
5. Partial settlement compromise (net_payable_paise > 0) (Exit 1 + Slack alert).
6. Tampered chronology_ledger.jsonl hash chain (Exit 1).
"""

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shutil
import tempfile
import unittest

from services.idfc_dispute.forensic_gate import evaluate_forensic_gate
from services.idfc_dispute.legal_draft_compiler import (
    LegalDraftCompiler,
    LedgerHashChainIntegrityError,
)
from services.idfc_dispute.sla_watchdog import SLAWatchdog


DETERMINISTIC_NOW = datetime(2026, 11, 28, 10, 0, 0, tzinfo=timezone.utc)


class TestLitigationGateAndCompiler(unittest.TestCase):

    def setUp(self):
        self.compiler = LegalDraftCompiler()
        self.watchdog = SLAWatchdog()
        self.outbox_file = Path(".citc/slack_outbox.jsonl")

    def _get_outbox_count(self) -> int:
        if not self.outbox_file.is_file():
            return 0
        with open(self.outbox_file, "r", encoding="utf-8") as f:
            return sum(1 for line in f if line.strip())

    def test_case_1_full_84day_trail_anchored_rbi_cited_draft_pass(self):
        """Case 1: Full 84-day trail-anchored, RBI-cited draft demanding ₹0 liability passes with Exit 0."""
        # Test Nodal rejoinder compilation and validation
        nodal_draft = self.compiler.compile_nodal_rejoinder(DETERMINISTIC_NOW)
        code, violations = self.compiler.validate_draft(nodal_draft, DETERMINISTIC_NOW)
        self.assertEqual(code, 0, f"Expected Exit 0 for Nodal draft, got {code}: {violations}")
        self.assertEqual(violations, [])

        # Test RBI petition compilation and validation
        rbi_draft = self.compiler.compile_rbi_ombudsman_petition(DETERMINISTIC_NOW)
        code_rbi, violations_rbi = self.compiler.validate_draft(rbi_draft, DETERMINISTIC_NOW)
        self.assertEqual(code_rbi, 0, f"Expected Exit 0 for RBI draft, got {code_rbi}: {violations_rbi}")
        self.assertEqual(violations_rbi, [])

    def test_case_2_draft_omitting_prior_trail_fails_exit_1(self):
        """Case 2: Draft omitting prior email trail / resetting timeline fails with Exit 1 and triggers Slack alert."""
        valid_draft = self.compiler.compile_nodal_rejoinder(DETERMINISTIC_NOW)
        
        # Omit the trail anchor completely
        tampered_draft = valid_draft.replace("CHRONOLOGICAL TRAIL ANCHOR", "DISPUTE SUMMARY")
        tampered_draft = tampered_draft.replace("31-Aug-2026", "RECENTLY")
        tampered_draft = tampered_draft.replace("18-Sep-2026", "IN SEPTEMBER")

        prior_alerts = self._get_outbox_count()
        code, violations = self.compiler.validate_draft(tampered_draft, DETERMINISTIC_NOW)

        self.assertEqual(code, 1)
        self.assertTrue(any("Gate 1 Breach" in v for v in violations))
        # Verify Slack alert was recorded in outbox
        self.assertGreater(self._get_outbox_count(), prior_alerts)

    def test_case_3_draft_with_hawa_uncited_sentence_fails_exit_1(self):
        """Case 3: Draft containing even ONE ungrounded/hawa sentence without ground truth tags fails with Exit 1 and triggers Slack alert."""
        valid_draft = self.compiler.compile_nodal_rejoinder(DETERMINISTIC_NOW)

        # Inject an uncited hawa sentence
        hawa_sentence = "\nThe bank representatives were extremely hostile and promised a refund verbally over phone without keeping notes.\n"
        tampered_draft = valid_draft + hawa_sentence

        prior_alerts = self._get_outbox_count()
        code, violations = self.compiler.validate_draft(tampered_draft, DETERMINISTIC_NOW)

        self.assertEqual(code, 1)
        self.assertTrue(any("Gate 2 Breach (Zero-Hawa Invariant)" in v for v in violations))
        self.assertGreater(self._get_outbox_count(), prior_alerts)

    def test_case_4_draft_citing_unverified_rbi_circular_fails_exit_1(self):
        """Case 4: Draft citing an unverified RBI circular (status != 'VERIFIED') fails with Exit 1 and triggers Slack alert."""
        valid_draft = self.compiler.compile_nodal_rejoinder(DETERMINISTIC_NOW)

        # Cite the unverified property penalty circular RBI-PROPERTY-PENALTY-2023
        unverified_clause = "\nThe Bank must pay INR 5000 per day under circular [RBI:RBI-PROPERTY-PENALTY-2023] [FACT:FACT:008].\n"
        tampered_draft = valid_draft + unverified_clause

        prior_alerts = self._get_outbox_count()
        code, violations = self.compiler.validate_draft(tampered_draft, DETERMINISTIC_NOW)

        self.assertEqual(code, 1)
        self.assertTrue(any("Cited unverified RBI instrument" in v for v in violations))
        self.assertGreater(self._get_outbox_count(), prior_alerts)

    def test_case_5_partial_settlement_compromise_fails_exit_1(self):
        """Case 5: Partial settlement compromise (net_payable_paise > 0) fails with Exit 1 and triggers Slack alert."""
        valid_draft = self.compiler.compile_nodal_rejoinder(DETERMINISTIC_NOW)

        # Propose compromise
        compromise_clause = "\nThe borrower will pay INR 10000 to close this matter amicably [FACT:FACT:014] [RBI:RB-IOS-2021-CLAUSE-15].\n"
        tampered_draft = valid_draft + compromise_clause

        prior_alerts = self._get_outbox_count()
        code, violations = self.compiler.validate_draft(tampered_draft, DETERMINISTIC_NOW)

        self.assertEqual(code, 1)
        self.assertTrue(any("Gate 4 Breach (Compromise Invariant)" in v for v in violations))
        self.assertGreater(self._get_outbox_count(), prior_alerts)

    def test_case_6_tampered_chronology_ledger_fails_exit_1(self):
        """Case 6: Tampered chronology_ledger.jsonl hash chain fails with Exit 1."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            tmp_dispute = tmp_root / "services/idfc_dispute"
            tmp_dispute.mkdir(parents=True, exist_ok=True)

            # Copy facts and dossier
            with open(self.compiler.facts_path, "r", encoding="utf-8") as f:
                facts_data = f.read()
            with open(tmp_dispute / "case_facts.json", "w", encoding="utf-8") as f:
                f.write(facts_data)

            with open(self.compiler.dossier_path, "r", encoding="utf-8") as f:
                dossier_data = f.read()
            with open(tmp_dispute / "research_dossier.json", "w", encoding="utf-8") as f:
                f.write(dossier_data)

            # Create tampered ledger
            with open(self.compiler.ledger_path, "r", encoding="utf-8") as f:
                lines = f.readlines()

            # Tamper the action in line 5
            tampered_entry = json.loads(lines[5])
            tampered_entry["action"] = "TAMPERED: Bank agreed to full waiver."
            lines[5] = json.dumps(tampered_entry) + "\n"

            with open(tmp_dispute / "chronology_ledger.jsonl", "w", encoding="utf-8") as f:
                f.writelines(lines)

            # Verify tampered compiler raises or fails validation
            with self.assertRaises(LedgerHashChainIntegrityError):
                LegalDraftCompiler(repo_root=tmp_root)



    def test_case_7_forensic_gate_exit_0_on_valid_manifest(self):
        """Case 7: evaluate_forensic_gate passes with Exit 0 and ALLOW on valid manifest."""
        report = evaluate_forensic_gate(now_utc=DETERMINISTIC_NOW)
        self.assertEqual(report.exit_code, 0, f"Expected Exit 0, got {report.exit_code}: {report.violations}")
        self.assertEqual(report.decision, "ALLOW")
        self.assertEqual(len(report.valves), 4)
        for v in report.valves:
            self.assertEqual(v.exit_code, 0, f"{v.valve_name} failed: {v.violations}")

def _dispute_asset(filename: str) -> Path:
    local = Path(__file__).resolve().parent / filename
    if local.exists():
        return local
    return Path(__file__).resolve().parents[4] / "services" / "idfc_dispute" / filename


    def test_case_8_forensic_gate_exit_1_on_missing_pdf(self):
        """Case 8: evaluate_forensic_gate fails Exit 1 if a PDF exhibit is missing."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            tmp_manifest = tmp_root / "evidence_manifest.json"
            with open(_dispute_asset("evidence_manifest.json"), "r") as f:
                data = json.load(f)
            data["pdf_exhibits"].append({
                "exhibit_id": "EXHIBIT:999",
                "canonical_filename": "Nonexistent_Exhibit.pdf",
                "relative_path": "nonexistent/path.pdf",
                "byte_size": 1234,
                "sha256": "0" * 64,
                "verified_status": "VERIFIED_ON_DISK"
            })
            with open(tmp_manifest, "w") as f:
                json.dump(data, f)
            report = evaluate_forensic_gate(manifest_path=tmp_manifest, now_utc=DETERMINISTIC_NOW)
            self.assertEqual(report.exit_code, 1)
            self.assertTrue(any("PDF Exhibit missing on disk" in v for v in report.violations))

    def test_case_9_forensic_gate_exit_1_on_tampered_hash_chain(self):
        """Case 9: evaluate_forensic_gate fails Exit 1 on tampered email record hash."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            tmp_manifest = tmp_root / "evidence_manifest.json"
            with open(_dispute_asset("evidence_manifest.json"), "r") as f:
                data = json.load(f)
            data["email_records"][0]["subject"] = "TAMPERED SUBJECT"
            with open(tmp_manifest, "w") as f:
                json.dump(data, f)
            report = evaluate_forensic_gate(manifest_path=tmp_manifest, now_utc=DETERMINISTIC_NOW)
            self.assertEqual(report.exit_code, 1)
            self.assertTrue(any("entry_hash mismatch" in v for v in report.violations))

    def test_case_10_forensic_gate_exit_1_on_grace_date_02_dec(self):
        """Case 10: evaluate_forensic_gate fails Exit 1 if 02-Dec grace date leaks into record."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            tmp_manifest = tmp_root / "evidence_manifest.json"
            with open(_dispute_asset("evidence_manifest.json"), "r") as f:
                data = json.load(f)
            data["email_records"][0]["key_legal_fact"] += " Extension held until 02-Dec."
            with open(tmp_manifest, "w") as f:
                json.dump(data, f)
            report = evaluate_forensic_gate(manifest_path=tmp_manifest, now_utc=DETERMINISTIC_NOW)
            self.assertEqual(report.exit_code, 1)
            self.assertTrue(any("premature grace date 02-Dec" in v for v in report.violations))

    def test_case_11_forensic_gate_exit_1_on_math_mismatch(self):
        """Case 11: evaluate_forensic_gate fails Exit 1 if paise math breaches 26,168."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            tmp_manifest = tmp_root / "evidence_manifest.json"
            with open(_dispute_asset("evidence_manifest.json"), "r") as f:
                data = json.load(f)
            data["paise_accounting"]["residual_demand_paise"] = 3616800
            with open(tmp_manifest, "w") as f:
                json.dump(data, f)
            report = evaluate_forensic_gate(manifest_path=tmp_manifest, now_utc=DETERMINISTIC_NOW)
            self.assertEqual(report.exit_code, 1)
            self.assertTrue(any("Residual demand must be exactly 2616800 paise" in v for v in report.violations))

    def test_case_12_forensic_gate_exit_2_on_missing_manifest(self):
        """Case 12: evaluate_forensic_gate returns Exit 2 and FAIL_CLOSED if manifest missing."""
        report = evaluate_forensic_gate(manifest_path=Path("/nonexistent/manifest.json"), now_utc=DETERMINISTIC_NOW)
        self.assertEqual(report.exit_code, 2)
        self.assertEqual(report.decision, "FAIL_CLOSED")

    def test_case_13_tone_restraint_exit_1_on_provocative_term(self):
        """Case 13: validate_draft returns Exit 1 on provocative term (ERR_PROVOCATIVE_TONE)."""
        compiler = LegalDraftCompiler(repo_root=Path("."))
        draft = compiler.compile_nodal_rejoinder(DETERMINISTIC_NOW)
        inflammatory_draft = draft + "\nThe bank officials are corrupt scammers engaging in extortion."
        code, viols = compiler.validate_draft(inflammatory_draft, DETERMINISTIC_NOW)
        self.assertEqual(code, 1)
        self.assertTrue(any("ERR_PROVOCATIVE_TONE" in v for v in viols))

    def test_case_14_gotcha_exit_1_on_bounced_address(self):
        """Case 14: validate_draft returns Exit 1 on known bounced address (ERR_GOTCHA_VIOLATION)."""
        compiler = LegalDraftCompiler(repo_root=Path("."))
        draft = compiler.compile_nodal_rejoinder(DETERMINISTIC_NOW)
        bounced_draft = draft.replace("pno@idfcfirstbank.com", "compliance@idfcfirstbank.com")
        code, viols = compiler.validate_draft(bounced_draft, DETERMINISTIC_NOW)
        self.assertEqual(code, 1)
        self.assertTrue(any("ERR_GOTCHA_VIOLATION" in v and "compliance@idfcfirstbank.com" in v for v in viols))

    def test_case_15_lineage_exit_1_on_stale_draft_root(self):
        """Case 15: validate_draft returns Exit 1 when draft carries a stale/mismatched lineage root."""
        compiler = LegalDraftCompiler(repo_root=Path("."))
        draft = compiler.compile_nodal_rejoinder(DETERMINISTIC_NOW)
        stale_draft = re.sub(r"\[LINEAGE_ROOT:[a-f0-9]{64}\]", "[LINEAGE_ROOT:0000000000000000000000000000000000000000000000000000000000000000]", draft)
        code, viols = compiler.validate_draft(stale_draft, DETERMINISTIC_NOW)
        self.assertEqual(code, 1)
        self.assertTrue(any("ERR_STALE_DRAFT_LINEAGE" in v for v in viols))

    def test_case_16_lineage_graph_dag_and_root_integrity(self):
        """Case 16: LineageGraphEngine verifies DAG nodes count >= 50 and valid root hash."""
        from services.idfc_dispute.lineage_graph import LineageGraphEngine
        engine = LineageGraphEngine(repo_root=Path("."))
        res = engine.verify_lineage()
        self.assertTrue(res.is_valid)
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(len(res.violations), 0)
        self.assertTrue(len(res.lineage_root_sha256) == 64)

    def test_case_17_gotcha_normalized_date_variants_exit_1(self):
        """Case 17: validate_draft returns Exit 1 on all variants of 02-Dec grace period."""
        compiler = LegalDraftCompiler(repo_root=Path("."))
        draft = compiler.compile_nodal_rejoinder(DETERMINISTIC_NOW)
        variants = [
            "extension granted until 02-dec-2026",
            "agreed grace until 2026-12-02",
            "agreed extension until 02/12/2026",
            "mutually granted grace period until december 2, 2026",
        ]
        for v_phrase in variants:
            leaked_draft = draft + f"\n[FACT:FACT:001] The borrower confirms {v_phrase} as agreed."
            code, viols = compiler.validate_draft(leaked_draft, DETERMINISTIC_NOW)
            self.assertEqual(code, 1, f"Failed to reject variant: {v_phrase}")
            self.assertTrue(any("ERR_UNLAWFUL_BANK_GRACE_PERIOD" in v for v in viols))

    def test_case_18_outbox_sweep_detects_unsealed_draft(self):
        """Case 18: evaluate_forensic_gate fails Exit 1 if an outbox draft lacks valid lineage header."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            tmp_dispute = tmp_root / "services/idfc_dispute"
            tmp_dispute.mkdir(parents=True)
            # Copy required manifest and schema files into temp dispute directory
            for f_name in [
                "case_facts.json", "chronology_ledger.jsonl", "evidence_manifest.json",
                "fight_schedule.json", "gotchas.json", "research_dossier.json", "lineage_graph.json"
            ]:
                shutil.copy(_dispute_asset(f_name), tmp_dispute / f_name)
            
            # Create outbox inside temporary dispute dir and write unsealed rogue draft
            tmp_outbox = tmp_dispute / "outbox"
            tmp_outbox.mkdir()
            rogue_file = tmp_outbox / "unsealed_rogue_draft.txt"
            rogue_file.write_text("WITHOUT PREJUDICE\nUnsealed draft with no lineage header.\n", encoding="utf-8")
            
            report = evaluate_forensic_gate(repo_root=tmp_root, now_utc=DETERMINISTIC_NOW)
            self.assertEqual(report.exit_code, 1)
            self.assertTrue(any("Outbox sweep breach: unsealed_rogue_draft.txt" in v for v in report.violations))

if __name__ == "__main__":
    unittest.main()
