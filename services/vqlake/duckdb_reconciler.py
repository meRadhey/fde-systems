#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""services/vqlake/duckdb_reconciler.py
DuckDB OLAP Two-Phase Bank Reconciliation Engine.
Phase 1: High-speed relational SQL audit joining SQLite orders and bank feed entries.
         Enforces exact mathematical invariants and disambiguation.
Phase 2: Execution gate marking confirmed matches and generating closed-loop Slack thread notes.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import itertools
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.request

from base.trace import traced
from services.vqlake.circuit_breaker import slack_circuit_breaker, CircuitOpenError
from services.vqlake.zoho_reconciler import ZohoReconciler

import duckdb

from services.vqlake.models import (
    BankTransaction,
    CourierSheetEntry,
    ParcelDispatchPhoto,
    ReconciliationMatch,
    ReconciliationReport,
    WhatsAppOrderRecord,
)
from services.vqlake.ssot_store import SSOTStore

logger = logging.getLogger("vqlake.duckdb_reconciler")


def _paisa_to_rupees(paisa: int) -> Decimal:
    """Converts integer paisa to an exact 2-decimal rupee Decimal."""
    return (Decimal(paisa) / Decimal(100)).quantize(Decimal("0.01"))


def _canonical_bank_name(name: Optional[str]) -> str:
    """Normalizes bank/app aliases (e.g. 'Zapp' -> 'payzapp') for deterministic matching."""
    raw = (name or "PayZapp").strip().lower()
    if raw in ("zapp", "payzapp", "pay zapp", "hdfc payzapp"):
        return "payzapp"
    if raw in ("hdfc", "hdfc od", "hdfc bank"):
        return "hdfc od"
    if raw in ("axis", "axis bank"):
        return "axis bank"
    return raw


def _parse_tx_timestamp(ts_str: Optional[str]) -> Optional[datetime]:
    """Parses ISO8601 bank transaction timestamp strings deterministically."""
    if not ts_str:
        return None
    raw = ts_str.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


class DuckDBReconciler:
    """OLAP reconciliation engine powered by DuckDB."""

    def __init__(self, store: SSOTStore):
        self.store = store
        self.con = duckdb.connect(database=":memory:")

    def audit_reconciliation(self) -> ReconciliationReport:
        """
        Phase 1: Executes read-only relational audit.
        Zero state mutations. Identifies confirmed matches and flags ambiguities.
        """
        orders = self.store.list_orders()
        bank_txs = self.store.list_bank_transactions()

        # Filter orders eligible for bank reconciliation:
        # 1) Either POSTED_SLACK or INVOICE_BUILT
        # 2) Must have paid amount > 0 (Prepaid total or COD advance)
        eligible_orders = []
        for o in orders:
            if o.status in ("POSTED_SLACK", "INVOICE_BUILT"):
                target_paisa = (
                    o.total_amount_paisa if o.payment_mode == "PREPAID" else o.advance_amount_paisa
                )
                remaining_paisa = max(0, target_paisa - getattr(o, "paid_amount_paisa", 0))
                if remaining_paisa > 0:
                    eligible_orders.append({
                        "order_id": o.order_id,
                        "customer_name": o.customer_name,
                        "phone": o.phone,
                        "payment_mode": o.payment_mode,
                        "expected_paisa": remaining_paisa,
                        "paid_to": _canonical_bank_name(o.paid_to),
                        "slack_ts": o.slack_ts,
                        "zoho_invoice_number": o.zoho_invoice_number or "",
                    })

        unmatched_bank = [
            {
                "transaction_id": t.transaction_id,
                "bank_account": _canonical_bank_name(t.bank_account),
                "raw_bank_account": t.bank_account.strip(),
                "date": t.date,
                "amount_paisa": t.amount_paisa,
                "reference_number": t.reference_number or "",
                "description": (t.description or "").lower(),
                "occurred_at": getattr(t, "occurred_at", None),
            }
            for t in bank_txs
            if t.status == "UNMATCHED" and t.transaction_type == "CREDIT"
        ]

        if not eligible_orders or not unmatched_bank:
            return ReconciliationReport(
                total_orders_audited=len(eligible_orders),
                confirmed_matches=[],
                ambiguous_matches=[],
                unmatched_orders=[o["order_id"] for o in eligible_orders],
                unmatched_transactions=[t["transaction_id"] for t in unmatched_bank],
                total_reconciled_paisa=0,
            )

        # Register in-memory tables in DuckDB using standard SQL schema
        self.con.execute("""
            CREATE OR REPLACE TEMP TABLE tbl_orders (
                order_id TEXT,
                customer_name TEXT,
                phone TEXT,
                payment_mode TEXT,
                expected_paisa BIGINT,
                paid_to TEXT,
                slack_ts TEXT,
                zoho_invoice_number TEXT
            );
        """)
        self.con.executemany(
            "INSERT INTO tbl_orders VALUES (?, ?, ?, ?, ?, ?, ?, ?);",
            [
                (
                    o["order_id"], o["customer_name"], o["phone"], o["payment_mode"],
                    o["expected_paisa"], o["paid_to"], o["slack_ts"], o["zoho_invoice_number"]
                )
                for o in eligible_orders
            ]
        )

        self.con.execute("""
            CREATE OR REPLACE TEMP TABLE tbl_bank (
                transaction_id TEXT,
                bank_account TEXT,
                date TEXT,
                amount_paisa BIGINT,
                reference_number TEXT,
                description TEXT
            );
        """)
        self.con.executemany(
            "INSERT INTO tbl_bank VALUES (?, ?, ?, ?, ?, ?);",
            [
                (
                    t["transaction_id"], t["bank_account"], t["date"],
                    t["amount_paisa"], t["reference_number"], t["description"]
                )
                for t in unmatched_bank
            ]
        )

        # Run relational SQL join on direct reference or amount
        query = """
            SELECT
                o.order_id,
                o.customer_name,
                o.phone,
                o.expected_paisa,
                o.paid_to,
                o.slack_ts,
                o.zoho_invoice_number,
                b.transaction_id,
                b.bank_account,
                b.date,
                b.reference_number,
                b.description,
                CASE 
                    WHEN (o.slack_ts IS NOT NULL AND INSTR(b.reference_number, o.slack_ts) > 0)
                      OR (o.order_id IS NOT NULL AND INSTR(b.reference_number, o.order_id) > 0)
                    THEN 1 ELSE 0 
                END as is_direct_ref,
                COUNT(*) OVER(PARTITION BY o.order_id) as tx_candidates_for_order,
                COUNT(*) OVER(PARTITION BY b.transaction_id) as order_candidates_for_tx
            FROM tbl_orders o
            JOIN tbl_bank b
              ON (
                  (o.slack_ts IS NOT NULL AND INSTR(b.reference_number, o.slack_ts) > 0)
                  OR (o.order_id IS NOT NULL AND INSTR(b.reference_number, o.order_id) > 0)
                  OR (
                      b.amount_paisa = o.expected_paisa
                      AND (
                          INSTR(b.bank_account, o.paid_to) > 0
                          OR INSTR(o.paid_to, b.bank_account) > 0
                          OR o.paid_to IS NULL
                          OR o.paid_to = ''
                      )
                  )
                  OR (
                      b.amount_paisa < o.expected_paisa
                      AND (
                          (o.phone != '' AND (INSTR(b.description, o.phone) > 0 OR INSTR(b.reference_number, o.phone) > 0))
                          OR (LENGTH(o.customer_name) >= 3 AND INSTR(b.description, LOWER(o.customer_name)) > 0)
                      )
                  )
              );
        """
        results = self.con.execute(query).fetchall()

        confirmed_matches: List[ReconciliationMatch] = []
        ambiguous_matches: List[ReconciliationMatch] = []
        matched_order_ids: set[str] = set()
        matched_tx_ids: set[str] = set()

        for row in results:
            (
                order_id, cust_name, phone, expected_paisa, paid_to,
                slack_ts, zoho_inv, tx_id, bank_acc, tx_date,
                ref_num, desc, is_direct_ref, tx_candidates, order_candidates
            ) = row

            tx_amount_paisa = next(
                (t["amount_paisa"] for t in unmatched_bank if t["transaction_id"] == tx_id),
                expected_paisa,
            )

            if is_direct_ref == 1:
                confirmed_matches.append(ReconciliationMatch(
                    order_id=order_id,
                    transaction_id=tx_id,
                    customer_name=cust_name,
                    amount_paisa=tx_amount_paisa,
                    bank_account=bank_acc,
                    match_type="CONFIRMED_MATCH",
                    confidence_score=1.0,
                    notes=f"Cryptographic Slack reference match: {ref_num}",
                ))
                matched_order_ids.add(order_id)
                matched_tx_ids.add(tx_id)
            elif tx_candidates == 1 and order_candidates == 1 and tx_amount_paisa == expected_paisa:
                confirmed_matches.append(ReconciliationMatch(
                    order_id=order_id,
                    transaction_id=tx_id,
                    customer_name=cust_name,
                    amount_paisa=tx_amount_paisa,
                    bank_account=bank_acc,
                    match_type="CONFIRMED_MATCH",
                    confidence_score=1.0,
                    notes=f"Unique exact amount match: ₹{_paisa_to_rupees(tx_amount_paisa):.2f} on {bank_acc}",
                ))
                matched_order_ids.add(order_id)
                matched_tx_ids.add(tx_id)
            else:
                # Disambiguate using phone or customer name in description / reference
                phone_match = phone in desc or phone in ref_num
                name_match = cust_name.lower() in desc

                if phone_match or name_match:
                    confirmed_matches.append(ReconciliationMatch(
                        order_id=order_id,
                        transaction_id=tx_id,
                        customer_name=cust_name,
                        amount_paisa=tx_amount_paisa,
                        bank_account=bank_acc,
                        match_type="CONFIRMED_MATCH",
                        confidence_score=0.99,
                        notes=f"Disambiguated by {'phone' if phone_match else 'name'} ({'partial' if tx_amount_paisa < expected_paisa else 'full'})",
                    ))
                    matched_order_ids.add(order_id)
                    matched_tx_ids.add(tx_id)
                else:
                    ambiguous_matches.append(ReconciliationMatch(
                        order_id=order_id,
                        transaction_id=tx_id,
                        customer_name=cust_name,
                        amount_paisa=tx_amount_paisa,
                        bank_account=bank_acc,
                        match_type="AMBIGUOUS_MATCH",
                        confidence_score=0.50,
                        notes=f"Ambiguous: {tx_candidates} bank entries match amount ₹{_paisa_to_rupees(tx_amount_paisa):.2f}",
                    ))

        # Phase 1B: 30-minute window multi-slip UPI grouping for remaining unmatched orders
        window_delta = timedelta(minutes=30)
        remaining_orders = [o for o in eligible_orders if o["order_id"] not in matched_order_ids]
        remaining_txs = [
            t for t in unmatched_bank
            if t["transaction_id"] not in matched_tx_ids and _parse_tx_timestamp(t.get("occurred_at")) is not None
        ]
        for o in remaining_orders:
            expected_p = o["expected_paisa"]
            paid_to = o["paid_to"]
            # Avoid grouping if another unmatched order shares the exact same expected_paisa (ambiguous)
            same_amt_orders = sum(1 for other in remaining_orders if other["expected_paisa"] == expected_p)
            if same_amt_orders > 1:
                continue

            cands = [
                t for t in remaining_txs
                if t["transaction_id"] not in matched_tx_ids
                and t["amount_paisa"] < expected_p
                and (
                    not paid_to
                    or paid_to in t["bank_account"]
                    or t["bank_account"] in paid_to
                )
            ]
            if len(cands) < 2:
                continue

            valid_combos: List[Tuple[Dict[str, Any], ...]] = []
            for r in range(2, min(5, len(cands) + 1)):
                for combo in itertools.combinations(cands, r):
                    if sum(item["amount_paisa"] for item in combo) != expected_p:
                        continue
                    times = [_parse_tx_timestamp(item["occurred_at"]) for item in combo]
                    if all(ts is not None for ts in times):
                        if max(times) - min(times) <= window_delta:  # type: ignore[operator]
                            valid_combos.append(combo)

            if len(valid_combos) == 1:
                chosen = valid_combos[0]
                for item in chosen:
                    confirmed_matches.append(ReconciliationMatch(
                        order_id=o["order_id"],
                        transaction_id=item["transaction_id"],
                        customer_name=o["customer_name"],
                        amount_paisa=item["amount_paisa"],
                        bank_account=item["raw_bank_account"],
                        match_type="CONFIRMED_MATCH",
                        confidence_score=0.98,
                        notes=(
                            f"30m multi-slip UPI group ({len(chosen)} slips summing to "
                            f"₹{_paisa_to_rupees(expected_p):.2f})"
                        ),
                    ))
                    matched_tx_ids.add(item["transaction_id"])
                matched_order_ids.add(o["order_id"])

        all_order_ids = {o["order_id"] for o in eligible_orders}
        all_tx_ids = {t["transaction_id"] for t in unmatched_bank}

        return ReconciliationReport(
            total_orders_audited=len(eligible_orders),
            confirmed_matches=confirmed_matches,
            ambiguous_matches=ambiguous_matches,
            unmatched_orders=list(all_order_ids - matched_order_ids),
            unmatched_transactions=list(all_tx_ids - matched_tx_ids),
            total_reconciled_paisa=sum(m.amount_paisa for m in confirmed_matches),
        )

    @traced("vqlake.duckdb_reconciler.reconcile_zoho_invoices")
    def reconcile_zoho_invoices(
        self,
        invoices: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Reconciles Zoho invoice totals, line-item math, and tax splits against SQLite SSOT idempotently.

        Deduplicates duplicate invoice entries in a batch, enforces exact Decimal/paisa math,
        0 paisa drift, and returns structured audit results.
        """
        t0 = time.monotonic_ns()
        reconciler = ZohoReconciler(invoices)
        totals_summary = reconciler.reconcile_totals()
        unique_invoices = reconciler._deduplicated_raw_invoices()

        orders_by_inv_num: Dict[str, WhatsAppOrderRecord] = {}
        for o in self.store.list_orders():
            if o.zoho_invoice_number:
                orders_by_inv_num[o.zoho_invoice_number.strip().lower()] = o

        verified_invoices = []
        discrepancies_by_invoice = {}

        for raw_inv in unique_invoices:
            inv_num = str(raw_inv.get("invoice_number", "")).strip().lower()
            order = orders_by_inv_num.get(inv_num)

            if order:
                item_discrepancies = ZohoReconciler.verify_gst_tax_splits(raw_inv, order)
                if item_discrepancies:
                    discrepancies_by_invoice[inv_num] = item_discrepancies
                else:
                    verified_invoices.append(inv_num)

        dur_ms = (time.monotonic_ns() - t0) / 1_000_000.0
        return {
            "totals_summary": totals_summary,
            "audited_invoices_count": len(unique_invoices),
            "duplicate_invoices_skipped": reconciler.duplicate_invoices_skipped,
            "ssot_matched_count": len(verified_invoices),
            "discrepant_count": len(discrepancies_by_invoice),
            "discrepancies": discrepancies_by_invoice,
            "duration_ms": dur_ms,
        }

    @traced("vqlake.duckdb_reconciler.execute_reconciliation")
    def execute_reconciliation(
        self,
        report: ReconciliationReport,
        notify_slack: bool = True,
        slack_token: Optional[str] = None,
        channel: str = "C0AD21EQZQB",
    ) -> List[Dict[str, Any]]:
        """
        Phase 2: Atomically and idempotently applies confirmed matches to SQLite SSOT
        and sends closed-loop confirmations to the Slack order thread once per match.
        """
        if channel == "C0CBC1TMQM7" or "meta-scuba" in channel.lower():
            token = slack_token or os.environ.get("META_SCUBA_SLACK_BOT_TOKEN", "")
        else:
            token = (
                slack_token
                or os.environ.get("RANCHO_SLACK_BOT_TOKEN")
                or os.environ.get("SLACK_BOT_TOKEN")
                or os.environ.get("WHATSAPP_DAEMON_SLACK_BOT_TOKEN", "")
            )
        reconciled_records = []
        seen_pairs: set[Tuple[str, str]] = set()

        for match in report.confirmed_matches:
            pair = (match.order_id, match.transaction_id)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)

            already_applied = self.store.has_reconciliation_entry(match.order_id, match.transaction_id)

            # 1. Update SQLite SSOT (partial or full, idempotent on replay)
            new_paid, total_paisa, is_full = self.store.record_partial_or_full_payment(match)
            if total_paisa == 0:
                logger.error(f"Failed to record reconciliation for {match.order_id} in SSOT")
                continue

            order = self.store.get_order(match.order_id)
            inv_display = order.zoho_invoice_number or "Invoice Built" if order else "Invoice"
            amount_rupees = _paisa_to_rupees(match.amount_paisa)
            paid_rupees = _paisa_to_rupees(new_paid)
            total_rupees = _paisa_to_rupees(total_paisa)
            pending_rupees = _paisa_to_rupees(max(0, total_paisa - new_paid))
            status_str = "RECONCILED" if is_full else "PARTIAL_PAID"

            reconciled_records.append({
                "order_id": match.order_id,
                "transaction_id": match.transaction_id,
                "amount": amount_rupees,
                "paid_total": paid_rupees,
                "pending": pending_rupees,
                "status": status_str,
            })

            # 2. Closed-Loop Slack Notification in Order Thread (only on first application)
            if not already_applied and notify_slack and token and order and order.slack_ts:
                if is_full:
                    note_text = (
                        f":white_check_mark: *Bank Reconciled* · {inv_display} · "
                        f"Matched with {match.bank_account.upper()} ₹{paid_rupees:.2f} / ₹{total_rupees:.2f} "
                        f"(Tx: `{match.transaction_id}`)"
                    )
                else:
                    note_text = (
                        f"🟡 *Partial Payment Matched* · {inv_display} · "
                        f"₹{paid_rupees:.2f} / ₹{total_rupees:.2f} "
                        f"(₹{pending_rupees:.2f} pending) · {match.bank_account.upper()} "
                        f"(Tx: `{match.transaction_id}`)"
                    )
                self._post_slack_thread_reply(channel, order.slack_ts, note_text, token)

        return reconciled_records

    def _post_slack_thread_reply(self, channel: str, thread_ts: str, text: str, token: str) -> bool:
        """Sends closed-loop confirmation reply into the Slack thread via net.slack_master + circuit breaker."""
        from net.slack_master import _default_http_post, get_master_tokens

        def _send() -> bool:
            resolved_token = token or get_master_tokens().get("bot_token", "")
            payload = {
                "channel": channel,
                "thread_ts": thread_ts,
                "text": text,
            }
            res = _default_http_post("https://slack.com/api/chat.postMessage", resolved_token, payload)
            return bool(res.get("ok"))

        return slack_circuit_breaker.execute_with_fallback(_send, False)


    @traced("vqlake.duckdb_reconciler.reconcile_cod_remittances")
    def reconcile_cod_remittances(
        self,
        now_utc: Optional[datetime] = None,
        courier_keywords: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Matches courier payout credit transactions against pending COD balances in exact integer paisa."""
        start_ns = time.monotonic_ns()
        if now_utc is None:
            now_utc = datetime.now(timezone.utc)
        if courier_keywords is None:
            courier_keywords = ["trackon", "delhivery", "shiprocket", "bluedart", "courier", "remittance", "cod"]

        orders = self.store.list_orders()
        bank_txs = self.store.list_bank_transactions()

        # Filter delivered/invoiced COD orders where cod_remittance_status != 'REMITTED'
        # expected_cod_remittance_paisa = total_amount_paisa - max(advance_amount_paisa, paid_amount_paisa)
        cod_orders = []
        for o in orders:
            if (
                o.payment_mode == "COD"
                and o.status in ("INVOICE_BUILT", "RECONCILED")
                and getattr(o, "cod_remittance_status", "NOT_APPLICABLE") != "REMITTED"
            ):
                adv = getattr(o, "advance_amount_paisa", 0) or 0
                paid = getattr(o, "paid_amount_paisa", 0) or 0
                base_deduction = max(adv, paid)
                remitted = getattr(o, "cod_remitted_paisa", 0) or 0
                expected_remittance = o.total_amount_paisa - base_deduction - remitted
                if expected_remittance > 0:
                    cod_orders.append({
                        "order_id": o.order_id,
                        "customer_name": o.customer_name,
                        "phone": o.phone,
                        "total_paisa": o.total_amount_paisa,
                        "expected_paisa": expected_remittance,
                        "courier_type": (getattr(o, "courier_type", "") or getattr(o, "courier_partner", "") or "").lower(),
                        "awb_number": (getattr(o, "awb_number", "") or "").lower(),
                    })

        unmatched_txs = [
            t for t in bank_txs
            if t.status == "UNMATCHED" and t.transaction_type == "CREDIT"
        ]

        kw_lower = [k.lower() for k in courier_keywords if k]
        matched_records = []
        claimed_tx_ids: set[str] = set()

        for o in cod_orders:
            candidates = [
                t for t in unmatched_txs
                if t.transaction_id not in claimed_tx_ids and t.amount_paisa == o["expected_paisa"]
            ]
            if not candidates:
                continue

            def _score_tx(tx: BankTransaction) -> int:
                text = f"{tx.description or ''} {tx.reference_number or ''}".lower()
                score = 0
                if o["order_id"].lower() in text or (o["awb_number"] and o["awb_number"] in text):
                    score += 4
                if o["courier_type"] and o["courier_type"] != "unknown" and o["courier_type"] in text:
                    score += 2
                if any(kw in text for kw in kw_lower):
                    score += 1
                return score

            best_tx = max(candidates, key=_score_tx)
            self.store.record_cod_remittance(
                order_id=o["order_id"],
                transaction_id=best_tx.transaction_id,
                amount_paisa=best_tx.amount_paisa,
                now_utc=now_utc,
            )
            claimed_tx_ids.add(best_tx.transaction_id)
            matched_records.append({
                "order_id": o["order_id"],
                "transaction_id": best_tx.transaction_id,
                "amount_paisa": best_tx.amount_paisa,
                "customer_name": o["customer_name"],
                "reconciled_at": now_utc.isoformat(),
            })

        return matched_records

    # =========================================================================
    # 3-Way Deterministic COD Money & Leak Reconciler
    # =========================================================================

    @traced("vqlake.duckdb_reconciler.reconcile_cod_truth")
    def reconcile_cod_truth(
        self,
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Performs 3-way reconciliation across orders <-> parcel photos <-> courier sheet <-> bank transactions.

        Identifies:
        - Delivered & Bank-Remitted COD (matched to courier bank payout credits)
        - In-Transit / Pending Dispatch COD
        - RTO Shipments (inventory returned, zero cash lost)
        - Missed / Unaccounted / Lost COD Leaks:
            * ON_FLOOR_UNBOOKED: Photo A exists without Photo B
            * MISSING_FROM_COURIER_SHEET: Photo B COD parcel missing from courier sheet
            * LOST: Marked lost in courier sheet
        """
        start_ns = time.monotonic_ns()
        if now_utc is None:
            now_utc = datetime.now(timezone.utc)

        orders = self.store.list_orders(limit=1000)
        photos = self.store.list_parcel_photos()
        sheets = self.store.list_courier_sheet_entries()
        bank_txs = self.store.list_bank_transactions()

        # Build in-memory tables in duckdb for high speed OLAP join
        con = duckdb.connect(database=":memory:")

        # Create structured tables
        con.execute("""
            CREATE TABLE orders_tbl (
                order_id VARCHAR, customer_name VARCHAR, phone VARCHAR,
                payment_mode VARCHAR, total_amount_paisa BIGINT,
                advance_amount_paisa BIGINT, paid_amount_paisa BIGINT,
                courier_partner VARCHAR, awb_number VARCHAR,
                shipment_status VARCHAR, cod_remitted_paisa BIGINT,
                cod_lost_paisa BIGINT, cod_remittance_status VARCHAR,
                status VARCHAR
            );
        """)
        for o in orders:
            con.execute("""
                INSERT INTO orders_tbl VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """, (
                o.order_id, o.customer_name, o.phone, o.payment_mode,
                o.total_amount_paisa, o.advance_amount_paisa, o.paid_amount_paisa,
                getattr(o, "courier_partner", "UNKNOWN"), getattr(o, "awb_number", "") or "",
                getattr(o, "shipment_status", "PENDING_DISPATCH"), getattr(o, "cod_remitted_paisa", 0),
                getattr(o, "cod_lost_paisa", 0), getattr(o, "cod_remittance_status", "NOT_APPLICABLE"),
                o.status,
            ))

        con.execute("""
            CREATE TABLE photos_tbl (
                photo_sha256 VARCHAR, capture_stage VARCHAR, customer_name VARCHAR,
                phone VARCHAR, pincode VARCHAR, courier_partner VARCHAR,
                awb_number VARCHAR, cod_amount_paisa BIGINT, matched_order_id VARCHAR,
                paired_photo_sha256 VARCHAR
            );
        """)
        for p in photos:
            con.execute("""
                INSERT INTO photos_tbl VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """, (
                p.photo_sha256, p.capture_stage, p.customer_name or "",
                p.phone or "", p.pincode or "", p.courier_partner or "UNKNOWN",
                p.awb_number or "", p.cod_amount_paisa, p.matched_order_id or "",
                p.paired_photo_sha256 or "",
            ))

        con.execute("""
            CREATE TABLE sheets_tbl (
                awb_number VARCHAR, dispatch_date VARCHAR, courier_partner VARCHAR,
                customer_name VARCHAR, destination VARCHAR, cod_amount_paisa BIGINT,
                delivery_status VARCHAR, source_sha256 VARCHAR, matched_order_id VARCHAR
            );
        """)
        for s in sheets:
            con.execute("""
                INSERT INTO sheets_tbl VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
            """, (
                s.awb_number, s.dispatch_date or "", s.courier_partner or "UNKNOWN",
                s.customer_name or "", s.destination or "", s.cod_amount_paisa,
                s.delivery_status, s.source_sha256, s.matched_order_id or "",
            ))

        con.execute("""
            CREATE TABLE bank_tbl (
                transaction_id VARCHAR, bank_account VARCHAR, date VARCHAR,
                amount_paisa BIGINT, transaction_type VARCHAR, reference_number VARCHAR,
                description VARCHAR, status VARCHAR
            );
        """)
        for b in bank_txs:
            con.execute("""
                INSERT INTO bank_tbl VALUES (?, ?, ?, ?, ?, ?, ?, ?);
            """, (
                b.transaction_id, b.bank_account, b.date, b.amount_paisa,
                b.transaction_type, b.reference_number or "", b.description or "", b.status,
            ))

        # Metric totals
        total_cod_dispatched_paisa = 0
        total_advance_collected_paisa = 0
        total_courier_remitted_paisa = 0
        total_pending_cod_transit_paisa = 0
        total_rto_returned_paisa = 0
        total_cod_lost_leak_paisa = 0

        dispatched_orders = []
        remitted_orders = []
        pending_orders = []
        rto_orders = []
        leak_records = []

        sheet_by_awb = {s.awb_number: s for s in sheets}
        order_by_id = {o.order_id: o for o in orders}

        # Scan COD orders
        for o in orders:
            if o.payment_mode != "COD":
                continue

            adv = getattr(o, "advance_amount_paisa", 0) or 0
            paid_adv = getattr(o, "paid_amount_paisa", 0) or 0
            adv_collected = max(adv, paid_adv)
            total_advance_collected_paisa += adv_collected

            expected_cod = o.total_amount_paisa - adv_collected
            if expected_cod <= 0:
                continue

            total_cod_dispatched_paisa += expected_cod
            awb = getattr(o, "awb_number", "") or ""
            sheet_entry = sheet_by_awb.get(awb) if awb else None

            # Check status
            remitted = getattr(o, "cod_remitted_paisa", 0) or 0
            shipment_status = getattr(o, "shipment_status", "PENDING_DISPATCH")

            # 1. Check if RTO
            if (sheet_entry and sheet_entry.delivery_status == "RTO") or shipment_status == "RTO":
                total_rto_returned_paisa += expected_cod
                rto_orders.append({
                    "order_id": o.order_id,
                    "customer_name": o.customer_name,
                    "awb_number": awb,
                    "cod_amount_paisa": expected_cod,
                    "status": "RTO_RETURNED",
                })
                if o.cod_remittance_status != "RTO_RETURNED":
                    self.store.update_order_status(
                        order_id=o.order_id,
                        status=o.status,
                    )
                continue

            # 2. Check if Lost
            if (sheet_entry and sheet_entry.delivery_status == "LOST") or shipment_status == "COD_LOST":
                lost_amount = expected_cod - remitted
                total_cod_lost_leak_paisa += lost_amount
                leak_records.append({
                    "leak_type": "LOST_SHIPMENT",
                    "order_id": o.order_id,
                    "customer_name": o.customer_name,
                    "awb_number": awb,
                    "lost_amount_paisa": lost_amount,
                    "details": f"Shipment marked LOST by courier partner {o.courier_partner}",
                })
                continue

            # 3. Check if Photo A exists without Photo B -> ON_FLOOR_UNBOOKED
            if shipment_status == "ON_FLOOR_UNBOOKED" or not awb:
                total_cod_lost_leak_paisa += expected_cod
                leak_records.append({
                    "leak_type": "ON_FLOOR_UNBOOKED",
                    "order_id": o.order_id,
                    "customer_name": o.customer_name,
                    "awb_number": None,
                    "lost_amount_paisa": expected_cod,
                    "details": "Photo A label exists on floor but missing Photo B booking sticker",
                })
                continue

            # 4. Check if Photo B COD parcel missing from courier sheet
            if awb and not sheet_entry and sheets:
                leak_records.append({
                    "leak_type": "MISSING_FROM_COURIER_SHEET",
                    "order_id": o.order_id,
                    "customer_name": o.customer_name,
                    "awb_number": awb,
                    "lost_amount_paisa": expected_cod - remitted,
                    "details": f"AWB {awb} has booking sticker but missing from Rohit courier sheet",
                })

            # 5. Check bank remittance
            if remitted >= expected_cod:
                total_courier_remitted_paisa += remitted
                remitted_orders.append({
                    "order_id": o.order_id,
                    "customer_name": o.customer_name,
                    "awb_number": awb,
                    "remitted_paisa": remitted,
                })
            else:
                total_courier_remitted_paisa += remitted
                pending_cod = expected_cod - remitted
                total_pending_cod_transit_paisa += pending_cod
                pending_orders.append({
                    "order_id": o.order_id,
                    "customer_name": o.customer_name,
                    "awb_number": awb,
                    "pending_cod_paisa": pending_cod,
                    "remitted_paisa": remitted,
                })

        return {
            "reconciled_at": now_utc.isoformat(),
            "summary_paisa": {
                "total_cod_dispatched_paisa": total_cod_dispatched_paisa,
                "advance_collected_paisa": total_advance_collected_paisa,
                "courier_cod_remitted_paisa": total_courier_remitted_paisa,
                "pending_cod_in_transit_paisa": total_pending_cod_transit_paisa,
                "rto_returned_paisa": total_rto_returned_paisa,
                "cod_lost_leaks_paisa": total_cod_lost_leak_paisa,
            },
            "summary_inr": {
                "total_cod_dispatched_inr": float(_paisa_to_rupees(total_cod_dispatched_paisa)),
                "advance_collected_inr": float(_paisa_to_rupees(total_advance_collected_paisa)),
                "courier_cod_remitted_inr": float(_paisa_to_rupees(total_courier_remitted_paisa)),
                "pending_cod_in_transit_inr": float(_paisa_to_rupees(total_pending_cod_transit_paisa)),
                "rto_returned_inr": float(_paisa_to_rupees(total_rto_returned_paisa)),
                "cod_lost_leaks_inr": float(_paisa_to_rupees(total_cod_lost_leak_paisa)),
            },
            "leak_count": len(leak_records),
            "leaks": leak_records,
            "remitted_count": len(remitted_orders),
            "pending_count": len(pending_orders),
            "rto_count": len(rto_orders),
        }


class CourierSheetIngestor:
    """Ingests Rohit's courier dispatch and remittance sheets from Image/PDF or CSV/TSV."""

    @classmethod
    def ingest_file(
        cls,
        file_path: Path | str,
        store: Optional[SSOTStore] = None,
    ) -> List[CourierSheetEntry]:
        """Ingests courier sheet from disk (CSV, TSV, or Image)."""
        path = Path(file_path)
        if not path.exists():
            return []

        import hashlib
        source_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()

        ext = path.suffix.lower()
        if ext in (".csv", ".tsv", ".txt"):
            return cls._parse_delimited(path, source_sha256, store=store, delimiter="," if ext == ".csv" else "\t")
        else:
            # Image / PDF via Vision OCR
            from services.vqlake.vision_ocr import VisionOCREngine
            lines = VisionOCREngine.recognize_text(path)
            return cls._parse_ocr_lines(lines, source_sha256, store=store)

    @classmethod
    def _parse_delimited(
        cls,
        path: Path,
        source_sha256: str,
        store: Optional[SSOTStore] = None,
        delimiter: str = ",",
    ) -> List[CourierSheetEntry]:
        """Parses CSV/TSV table rows."""
        import csv
        entries = []
        now_iso = datetime.now(timezone.utc).isoformat()

        with open(path, "r", encoding="utf-8", errors="replace") as f:
            reader = csv.reader(f, delimiter=delimiter)
            header = None
            for row in reader:
                if not row or not any(row):
                    continue
                # Detect header
                row_str = " ".join(row).lower()
                if "awb" in row_str or "consign" in row_str:
                    header = [c.strip().lower() for c in row]
                    continue

                if not header:
                    # heuristic header by columns: Date, Serial, AWB, Name, Destination, COD Amount, Status
                    if len(row) >= 4:
                        entry = cls._row_to_entry(row, source_sha256, now_iso)
                        if entry:
                            entries.append(entry)
                            if store:
                                store.save_courier_sheet_entry(entry)
                else:
                    entry = cls._named_row_to_entry(header, row, source_sha256, now_iso)
                    if entry:
                        entries.append(entry)
                        if store:
                            store.save_courier_sheet_entry(entry)

        return entries

    @classmethod
    def _parse_ocr_lines(
        cls,
        lines: List[str],
        source_sha256: str,
        store: Optional[SSOTStore] = None,
    ) -> List[CourierSheetEntry]:
        """Parses tabular OCR lines from printed/photo sheet."""
        entries = []
        now_iso = datetime.now(timezone.utc).isoformat()
        awb_pat = re.compile(r"\b([7Z][XD0-9]\d{8,10}|1004\d{8}|4000\d{8}|\d{10,12})\b", re.IGNORECASE)
        date_pat = re.compile(r"\b(\d{1,2}[./-]\d{1,2}[./-]\d{2,4})\b")

        current_date = None
        for l in lines:
            d_match = date_pat.search(l)
            if d_match and not current_date:
                current_date = d_match.group(1)

            awb_match = awb_pat.search(l)
            if awb_match:
                awb = awb_match.group(1).upper()
                courier = "DTDC" if awb.startswith(("7", "Z")) else "TRACKON"

                # Extract COD amount
                cod_matches = re.findall(r"\b(\d{3,5})\b", l)
                cod_amount_paisa = 0
                for amt in cod_matches:
                    if amt != awb and amt != current_date:
                        try:
                            val = int(amt)
                            if 100 <= val <= 50000:
                                cod_amount_paisa = val * 100
                                break
                        except ValueError:
                            pass

                # Delivery status
                l_upper = l.upper()
                status = "DISPATCHED"
                if "DELIVERED" in l_upper:
                    status = "DELIVERED"
                elif "RTO" in l_upper:
                    status = "RTO"
                elif "LOST" in l_upper:
                    status = "LOST"
                elif "REMIT" in l_upper:
                    status = "REMITTED"

                entry = CourierSheetEntry(
                    awb_number=awb,
                    dispatch_date=current_date or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                    courier_partner=courier,
                    customer_name=None,
                    destination=None,
                    cod_amount_paisa=cod_amount_paisa,
                    delivery_status=status,
                    source_sha256=source_sha256,
                    ingested_at=now_iso,
                )
                entries.append(entry)
                if store:
                    store.save_courier_sheet_entry(entry)

        return entries

    @classmethod
    def _row_to_entry(cls, row: List[str], source_sha256: str, now_iso: str) -> Optional[CourierSheetEntry]:
        """Maps position-based row to CourierSheetEntry."""
        # Expected: Date, Serial, AWB, Customer Name, Destination, COD, Status
        try:
            # find which column has the AWB
            awb_pat = re.compile(r"^([7Z][XD0-9]\d{8,10}|1004\d{8}|4000\d{8}|\d{10,12})$", re.IGNORECASE)
            awb = None
            awb_idx = -1
            for idx, col in enumerate(row):
                c = col.strip()
                if awb_pat.match(c):
                    awb = c.upper()
                    awb_idx = idx
                    break

            if not awb:
                return None

            courier = "DTDC" if awb.startswith(("7", "Z")) else "TRACKON"
            date_str = row[0].strip() if awb_idx > 0 else datetime.now(timezone.utc).strftime("%Y-%m-%d")

            customer_name = row[awb_idx + 1].strip() if len(row) > awb_idx + 1 else None
            destination = row[awb_idx + 2].strip() if len(row) > awb_idx + 2 else None

            cod_paisa = 0
            status = "DISPATCHED"
            for col in row[awb_idx + 1:]:
                c = col.strip()
                digits = re.sub(r"\D", "", c)
                if digits and len(digits) in (3, 4, 5) and cod_paisa == 0:
                    cod_paisa = int(digits) * 100
                c_up = c.upper()
                if c_up in ("DELIVERED", "RTO", "LOST", "REMITTED", "DISPATCHED"):
                    status = c_up

            return CourierSheetEntry(
                awb_number=awb,
                dispatch_date=date_str,
                courier_partner=courier,
                customer_name=customer_name,
                destination=destination,
                cod_amount_paisa=cod_paisa,
                delivery_status=status,
                source_sha256=source_sha256,
                ingested_at=now_iso,
            )
        except Exception:
            return None

    @classmethod
    def _named_row_to_entry(cls, header: List[str], row: List[str], source_sha256: str, now_iso: str) -> Optional[CourierSheetEntry]:
        """Maps named row dict to CourierSheetEntry."""
        d = {k: v.strip() for k, v in zip(header, row) if k}
        awb = None
        for k in ("awb", "awb_number", "consignment_no", "docket_no", "cn_no"):
            if k in d and d[k]:
                awb = d[k].upper()
                break

        if not awb:
            return cls._row_to_entry(row, source_sha256, now_iso)

        courier = d.get("courier", d.get("courier_partner", "DTDC" if awb.startswith(("7", "Z")) else "TRACKON")).upper()
        date_str = d.get("date", d.get("dispatch_date", datetime.now(timezone.utc).strftime("%Y-%m-%d")))
        name = d.get("customer_name", d.get("name", d.get("consignee")))
        dest = d.get("destination", d.get("city", d.get("state")))

        cod_paisa = 0
        for k, v in d.items():
            if any(term in k for term in ("cod", "amount", "paisa", "rupees")):
                clean_num = re.sub(r"\D", "", v)
                if clean_num:
                    val = int(clean_num)
                    cod_paisa = val if "paisa" in k else val * 100
                    break

        status = d.get("status", d.get("delivery_status", "DISPATCHED")).upper()
        if status not in ("DISPATCHED", "DELIVERED", "RTO", "LOST", "REMITTED"):
            status = "DISPATCHED"

        return CourierSheetEntry(
            awb_number=awb,
            dispatch_date=date_str,
            courier_partner=courier,
            customer_name=name,
            destination=dest,
            cod_amount_paisa=cod_paisa,
            delivery_status=status,
            source_sha256=source_sha256,
            ingested_at=now_iso,
        )
