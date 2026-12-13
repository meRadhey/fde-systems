#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""services/vqlake/order_backfill_pipeline.py
Deterministic Order -> Zoho Invoice -> Bank Reconciliation & 2-Month Historical Backfill Pipeline.

Connects:
  WhatsAppOrderRecord -> ZohoInvoiceEngine (idempotent by order_id + invoice_hash
  in DuckDB LedgerEntry / OutboxEvent) -> ZohoReconciler / DuckDBReconciler
  (BankTransaction -> ReconciliationMatch / ReconciliationReport).

Enforces:
  - 60-day (2-month) historical backfill window with duplicate order_id prevention
  - Currency validation via util.currency (fail-closed ValueError on mismatch)
  - Dynamic Slack & Zoho routing from repo config / macOS Keychain (fail-closed)
  - slo.json error & runtime budget via services.vqlake.slo_budget (fail-closed Exit 1)
"""

from __future__ import annotations

import argparse
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Sequence
import urllib.error
import urllib.request

import duckdb
from pydantic import BaseModel, Field

from base.keychain_vault import get_secret
from base.locks import file_lock
from base.slo_budget import SLOBudgetExceededError
from base.trace import traced
from net.slack_routing import (
    SlackRoutingConfigError,
    load_repo_slack_config,
    resolve_slack_channel_from_sources,
    validate_slack_channel,
)
from services.vqlake.circuit_breaker import run_slo_budget_gate, zoho_circuit_breaker
from services.vqlake.duckdb_reconciler import DuckDBReconciler
from services.vqlake.models import (
    BankTransaction,
    LedgerEntry,
    OutboxEvent,
    ReconciliationMatch,
    ReconciliationReport,
    TransactionPayload,
    WhatsAppOrderRecord,
)
from services.vqlake.pincode_resolver import PincodeResolver
from services.vqlake.sku_resolver import DEFAULT_ZOHO_CATALOG_PATH
from services.vqlake.slo_budget import (
    VQLakeSLOBudgetEnforcer,
    _find_repo_root,
    dispatch_vqlake_slo_alert,
    resolve_vqlake_slack_channel,
)
from services.vqlake.ssot_store import DEFAULT_DB_PATH, SSOTStore
from services.vqlake.whatsapp_export_ingestor import WhatsAppExportIngestor
from services.vqlake.zoho_invoice_engine import ZohoInvoiceEngine
from services.vqlake.zoho_reconciler import ZohoReconciler
from util.currency import clean_currency_to_decimal, verify_line_item

logger = logging.getLogger("vqlake.order_backfill_pipeline")

DEFAULT_BACKFILL_DAYS = 60
DEFAULT_DUCKDB_PATH = Path.home() / ".vqlake" / "vqlake_backfill.duckdb"
DEFAULT_ZOHO_API_BASE = "https://www.zohoapis.in/books/v3"
MAX_RETRIES = 2

_ZOHO_CONFIG_REL_PATHS: tuple[str, ...] = (".agents/zoho_config.json", ".citc/zoho_config.json")
_FOREIGN_CURRENCY_RE = re.compile(
    r"(?:^|\s)(?:USD|EUR|GBP|CAD|AUD|JPY)(?:\s|$)|[$€£]",
    re.IGNORECASE,
)


def _paisa_to_rupee_str(paisa: int) -> str:
    """Converts integer paisa to exact 2-decimal rupee string without float math."""
    return str((Decimal(paisa) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _default_secret_getter(key_name: str) -> str:
    """Reads secret from env in pytest or macOS Keychain -> env in production."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return os.environ.get(key_name, "").strip()
    return get_secret(key_name).strip()


def _load_repo_zoho_config(repo_root: Optional[Path] = None) -> Dict[str, Any]:
    """Loads optional Zoho Books config from .agents/zoho_config.json or .citc/zoho_config.json."""
    root = Path(repo_root).resolve() if repo_root else _find_repo_root()
    for rel in _ZOHO_CONFIG_REL_PATHS:
        cfg_path = root / rel
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Invalid Zoho config at {cfg_path}: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"Invalid Zoho config at {cfg_path}: expected JSON object")
        return data
    return {}


class PipelineRoutingConfig(BaseModel):
    """Validated dynamic routing and credential configuration for Zoho & Slack."""

    zoho_organization_id: str = Field(..., min_length=1)
    zoho_api_base: str = Field(..., min_length=1)
    zoho_access_token: str = Field(default="")
    slack_channel: str = Field(..., min_length=1)
    slack_bot_token: str = Field(default="")


def resolve_pipeline_config(
    *,
    repo_root: Optional[Path] = None,
    dry_run: bool = False,
    slack_channel: Optional[str] = None,
    slack_token: Optional[str] = None,
    zoho_org_id: Optional[str] = None,
    zoho_token: Optional[str] = None,
    zoho_invoice_creator: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    slack_thread_poster: Optional[Callable[..., bool]] = None,
    notify_slack: bool = True,
    secret_getter: Optional[Callable[[str], str]] = None,
) -> PipelineRoutingConfig:
    """Resolves Zoho and Slack config dynamically from repo config, env, or macOS Keychain.

    Fails closed with ValueError if required Zoho or Slack routing config is missing.
    """
    root = Path(repo_root).resolve() if repo_root else _find_repo_root()
    get_kc = secret_getter or _default_secret_getter

    # 1. Resolve Zoho configuration
    zoho_cfg = _load_repo_zoho_config(root)
    resolved_org_id = (zoho_org_id or "").strip()
    if not resolved_org_id:
        for cfg_key in ("organization_id", "zoho_organization_id", "org_id"):
            val = zoho_cfg.get(cfg_key)
            if isinstance(val, str) and val.strip():
                resolved_org_id = val.strip()
                break
    if not resolved_org_id:
        for env_key in ("ZOHO_ORGANIZATION_ID", "ZOHO_ORG_ID"):
            val = os.environ.get(env_key, "").strip()
            if val:
                resolved_org_id = val
                break
    if not resolved_org_id:
        for kc_key in ("ZOHO_ORGANIZATION_ID", "ZOHO_ORG_ID"):
            val = get_kc(kc_key).strip()
            if val:
                resolved_org_id = val
                break
    if not resolved_org_id:
        raise ValueError(
            "Missing Zoho organization_id in .agents/zoho_config.json, .citc/zoho_config.json, env, or macOS Keychain"
        )

    api_base = str(
        zoho_cfg.get("api_base")
        or os.environ.get("ZOHO_API_BASE")
        or get_kc("ZOHO_API_BASE")
        or DEFAULT_ZOHO_API_BASE
    ).strip().rstrip("/")
    if not api_base.startswith("https://"):
        raise ValueError(f"Invalid Zoho API base (must be https://): {api_base!r}")

    resolved_zoho_token = (zoho_token or "").strip()
    if not resolved_zoho_token:
        for env_key in ("ZOHO_ACCESS_TOKEN", "ZOHO_OAUTH_TOKEN"):
            val = os.environ.get(env_key, "").strip()
            if val:
                resolved_zoho_token = val
                break
    if not resolved_zoho_token:
        for kc_key in ("ZOHO_ACCESS_TOKEN", "ZOHO_OAUTH_TOKEN"):
            val = get_kc(kc_key).strip()
            if val:
                resolved_zoho_token = val
                break
    if not dry_run and zoho_invoice_creator is None and not resolved_zoho_token:
        raise ValueError("Missing Zoho access token in env or macOS Keychain for live execution")

    # 2. Resolve Slack channel routing & token
    resolved_slack_channel = ""
    try:
        if secret_getter is not None or os.getenv("PYTEST_CURRENT_TEST"):
            slack_cfg = load_repo_slack_config(root)
            if slack_channel is not None:
                resolved_slack_channel = validate_slack_channel(slack_channel, source="explicit argument")
            else:
                for cfg_key in ("vqlake_channel_id", "watchdog_channel_id", "default_channel_id"):
                    if cfg_key in slack_cfg and slack_cfg[cfg_key] is not None:
                        resolved_slack_channel = validate_slack_channel(
                            slack_cfg[cfg_key], source=f"config.{cfg_key}"
                        )
                        break
                if not resolved_slack_channel:
                    channel_ids = slack_cfg.get("channel_ids") or {}
                    if "vqlake" in channel_ids and channel_ids["vqlake"] is not None:
                        resolved_slack_channel = validate_slack_channel(
                            channel_ids["vqlake"], source="config.channel_ids.vqlake"
                        )
                if not resolved_slack_channel:
                    for env_key in ("VQLAKE_SLACK_CHANNEL_ID", "SLACK_WATCHDOG_CHANNEL_ID", "SLACK_CHANNEL_ID"):
                        val = os.environ.get(env_key, "").strip()
                        if val:
                            resolved_slack_channel = validate_slack_channel(val, source=f"env.{env_key}")
                            break
                if not resolved_slack_channel:
                    for kc_key in ("VQLAKE_SLACK_CHANNEL_ID", "SLACK_WATCHDOG_CHANNEL_ID", "SLACK_CHANNEL_ID"):
                        val = get_kc(kc_key).strip()
                        if val:
                            resolved_slack_channel = validate_slack_channel(val, source=f"keychain.{kc_key}")
                            break
        else:
            resolved_slack_channel = resolve_slack_channel_from_sources(
                explicit_channel=slack_channel,
                repo_root=root,
                config_keys=("vqlake_channel_id", "watchdog_channel_id", "default_channel_id"),
                channel_map_keys=("vqlake",),
                env_keys=("VQLAKE_SLACK_CHANNEL_ID", "SLACK_WATCHDOG_CHANNEL_ID", "SLACK_CHANNEL_ID"),
                keychain_keys=("VQLAKE_SLACK_CHANNEL_ID", "SLACK_WATCHDOG_CHANNEL_ID", "SLACK_CHANNEL_ID"),
                strict=True,
            ) or ""
    except SlackRoutingConfigError:
        resolved_slack_channel = ""

    if not resolved_slack_channel:
        fallback_channel = resolve_vqlake_slack_channel(repo_root=root)
        if fallback_channel and str(fallback_channel).strip():
            resolved_slack_channel = validate_slack_channel(
                str(fallback_channel).strip(),
                source="slo_budget.resolve_vqlake_slack_channel",
            )

    if not resolved_slack_channel:
        raise ValueError(
            "Missing Slack channel routing in .agents/slack_config.json, .citc/slack_config.json, env, or macOS Keychain"
        )

    resolved_slack_token = (slack_token or "").strip()
    slack_token_keys = (
        "VQLAKE_SLACK_BOT_TOKEN",
        "RANCHO_SLACK_BOT_TOKEN",
        "SLACK_BOT_TOKEN",
        "SLACK_MASTER_BOT_TOKEN",
        "META_SCUBA_SLACK_BOT_TOKEN",
    )
    if not resolved_slack_token:
        for env_key in slack_token_keys:
            val = os.environ.get(env_key, "").strip()
            if val:
                resolved_slack_token = val
                break
    if not resolved_slack_token:
        for kc_key in slack_token_keys:
            val = get_kc(kc_key).strip()
            if val:
                resolved_slack_token = val
                break
    if not dry_run and notify_slack and slack_thread_poster is None and not resolved_slack_token:
        raise ValueError("Missing Slack bot token in env or macOS Keychain for live notification")

    return PipelineRoutingConfig(
        zoho_organization_id=resolved_org_id,
        zoho_api_base=api_base,
        zoho_access_token=resolved_zoho_token,
        slack_channel=resolved_slack_channel,
        slack_bot_token=resolved_slack_token,
    )


def _check_currency_code(code: Optional[str], expected: str, context: str) -> None:
    if code is not None and str(code).strip():
        actual = str(code).strip().upper()
        if actual != expected:
            raise ValueError(f"Currency mismatch ({context}): expected {expected}, got {actual}")


def _check_no_foreign_symbols(value: Any, expected: str, context: str) -> None:
    if expected == "INR" and isinstance(value, str) and _FOREIGN_CURRENCY_RE.search(value):
        raise ValueError(f"Currency mismatch ({context}): foreign currency marker detected in {value!r}")


def validate_order_currency(
    order: WhatsAppOrderRecord,
    *,
    expected_currency: str = "INR",
    order_currency: Optional[str] = None,
) -> None:
    """Validates order currency and line-item arithmetic via util.currency (fails closed)."""
    norm_expected = (expected_currency or "INR").strip().upper()
    _check_currency_code(
        order_currency or getattr(order, "currency", None),
        norm_expected,
        f"order:{order.order_id}",
    )
    _check_no_foreign_symbols(order.raw_text, norm_expected, f"order:{order.order_id}.raw_text")
    _check_no_foreign_symbols(order.normalized_text, norm_expected, f"order:{order.order_id}.normalized_text")

    items_sum_paisa = 0
    for idx, li in enumerate(order.line_items, 1):
        rate_dec = clean_currency_to_decimal(Decimal(li.rate_paisa) / Decimal(100))
        amt_dec = clean_currency_to_decimal(Decimal(li.amount_paisa) / Decimal(100))
        if not verify_line_item(li.quantity, rate_dec, amt_dec):
            raise ValueError(
                f"Currency/line-item math mismatch for order {order.order_id} line {idx} ({li.name})"
            )
        items_sum_paisa += li.amount_paisa

    if order.line_items and items_sum_paisa != order.goods_amount_paisa:
        raise ValueError(
            f"Goods amount mismatch for order {order.order_id}: "
            f"line_items sum ({items_sum_paisa}) != goods_amount_paisa ({order.goods_amount_paisa})"
        )

    expected_total_dec = clean_currency_to_decimal(
        Decimal(order.goods_amount_paisa + order.courier_amount_paisa - order.discount_amount_paisa)
        / Decimal(100)
    )
    actual_total_dec = clean_currency_to_decimal(Decimal(order.total_amount_paisa) / Decimal(100))
    if expected_total_dec != actual_total_dec:
        raise ValueError(
            f"Total currency amount mismatch for order {order.order_id}: "
            f"{expected_total_dec} != {actual_total_dec}"
        )


def validate_invoice_currency(
    invoice: Dict[str, Any],
    *,
    order: Optional[WhatsAppOrderRecord] = None,
    expected_currency: str = "INR",
) -> None:
    """Validates Zoho invoice currency and line-item math via util.currency (fails closed)."""
    norm_expected = (expected_currency or "INR").strip().upper()
    inv_id = str(invoice.get("invoice_id") or invoice.get("invoice_number") or "unknown")
    _check_currency_code(
        invoice.get("currency_code") or invoice.get("currency"),
        norm_expected,
        f"invoice:{inv_id}",
    )

    for key in ("total", "balance", "shipping_charge"):
        if key in invoice and invoice[key] is not None:
            _check_no_foreign_symbols(invoice[key], norm_expected, f"invoice:{inv_id}.{key}")
            clean_currency_to_decimal(invoice[key])

    for idx, item in enumerate(invoice.get("line_items", []), 1):
        _check_no_foreign_symbols(item.get("rate"), norm_expected, f"invoice:{inv_id}.line{idx}.rate")
        _check_no_foreign_symbols(item.get("amount"), norm_expected, f"invoice:{inv_id}.line{idx}.amount")
        qty = int(item.get("quantity") or 0)
        d_rate = clean_currency_to_decimal(item.get("rate"))
        d_amount = clean_currency_to_decimal(item.get("amount"))
        d_tax = clean_currency_to_decimal(item.get("tax_amount", "0"))
        d_discount = clean_currency_to_decimal(item.get("discount_amount", "0"))
        d_qty = Decimal(str(qty))
        is_inclusive = bool(invoice.get("is_inclusive_tax"))
        line_ok = verify_line_item(qty, d_rate, d_amount)
        if not line_ok and qty > 0 and (
            is_inclusive or d_tax > Decimal("0.00") or d_discount > Decimal("0.00")
        ):
            gross_diff = (d_amount + d_tax - (d_qty * d_rate - d_discount)).copy_abs()
            if gross_diff <= Decimal("0.02"):
                expected_gross = (d_qty * d_rate).quantize(Decimal("0.01"))
                line_ok = verify_line_item(qty, d_rate, expected_gross)
        if not line_ok:
            raise ValueError(f"Line item math mismatch on invoice {inv_id} line {idx}")

    if order is not None and invoice.get("total") is not None:
        inv_total_paisa = int((clean_currency_to_decimal(invoice["total"]) * Decimal("100")).to_integral_value())
        if inv_total_paisa != order.total_amount_paisa:
            raise ValueError(
                f"Invoice total mismatch for order {order.order_id}: "
                f"invoice ({inv_total_paisa}) != order ({order.total_amount_paisa})"
            )


def compute_invoice_hash(order: WhatsAppOrderRecord, currency: str = "INR") -> str:
    """Computes deterministic SHA-256 invoice idempotency hash for an order."""
    canonical = {
        "order_id": order.order_id,
        "customer_name": order.customer_name,
        "phone": order.phone,
        "currency": currency.strip().upper(),
        "goods_amount_paisa": order.goods_amount_paisa,
        "courier_amount_paisa": order.courier_amount_paisa,
        "discount_amount_paisa": order.discount_amount_paisa,
        "total_amount_paisa": order.total_amount_paisa,
        "line_items": [
            {
                "name": li.name,
                "quantity": li.quantity,
                "rate_paisa": li.rate_paisa,
                "amount_paisa": li.amount_paisa,
            }
            for li in order.line_items
        ],
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def parse_order_timestamp_utc(
    order: WhatsAppOrderRecord,
    *,
    store: Optional[SSOTStore] = None,
    fallback_now_utc: Optional[datetime] = None,
) -> Optional[datetime]:
    """Parses order.timestamp_str (ISO-8601 or WhatsApp IST format) into UTC datetime."""
    raw_ts = (order.timestamp_str or "").strip()
    if raw_ts:
        try:
            dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError as exc:
            logger.debug("Order %s timestamp %r is not ISO-8601: %s", order.order_id, raw_ts, exc)

        if "," in raw_ts:
            date_part, time_part = [p.strip() for p in raw_ts.split(",", 1)]
            parsed_wa = WhatsAppExportIngestor.parse_timestamp_ist(date_part, time_part)
            if parsed_wa is not None:
                return parsed_wa

        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(raw_ts, fmt).replace(tzinfo=timezone.utc)
            except ValueError as exc:
                logger.debug("Order %s timestamp %r did not match %s: %s", order.order_id, raw_ts, fmt, exc)

    if store is not None:
        with store._get_connection() as conn:
            row = conn.execute(
                "SELECT created_at FROM orders WHERE order_id = ?;",
                (order.order_id,),
            ).fetchone()
            if row and row["created_at"]:
                try:
                    dt = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    return dt.astimezone(timezone.utc)
                except ValueError as exc:
                    logger.debug("Order %s created_at %r is not ISO-8601: %s", order.order_id, row["created_at"], exc)

    return fallback_now_utc


class DuckDBBackfillStore:
    """DuckDB idempotent LedgerEntry & OutboxEvent persistence keyed by order_id + invoice_hash."""

    def __init__(self, db_path: Path | str = ":memory:") -> None:
        self.db_path = str(db_path)
        self._mem_conn: Optional[duckdb.DuckDBPyConnection] = None
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
            self.lock_path = Path(f"{self.db_path}.lock")
        else:
            self.lock_path = None
        self._init_schema()

    def _lock(self):
        if self.lock_path is not None:
            return file_lock(str(self.lock_path))
        return nullcontext()

    def _connect(self) -> tuple[duckdb.DuckDBPyConnection, bool]:
        if self.db_path == ":memory:":
            if self._mem_conn is None:
                self._mem_conn = duckdb.connect(database=":memory:")
            return self._mem_conn, False
        return duckdb.connect(database=self.db_path), True

    def _init_schema(self) -> None:
        with self._lock():
            conn, should_close = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS backfill_ledger_entries (
                        transaction_id VARCHAR NOT NULL,
                        order_id VARCHAR NOT NULL,
                        invoice_hash VARCHAR NOT NULL,
                        account_id VARCHAR NOT NULL,
                        entry_type VARCHAR NOT NULL,
                        amount_paisa BIGINT NOT NULL,
                        currency VARCHAR NOT NULL,
                        created_at_utc VARCHAR NOT NULL,
                        PRIMARY KEY (transaction_id, account_id, entry_type)
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS backfill_outbox_events (
                        event_id VARCHAR PRIMARY KEY,
                        aggregate_type VARCHAR NOT NULL,
                        aggregate_id VARCHAR NOT NULL,
                        invoice_hash VARCHAR NOT NULL,
                        invoice_id VARCHAR,
                        invoice_number VARCHAR,
                        payload_json VARCHAR NOT NULL,
                        status VARCHAR NOT NULL,
                        retry_count INTEGER NOT NULL DEFAULT 0,
                        error_message VARCHAR,
                        created_at_utc VARCHAR NOT NULL,
                        UNIQUE (aggregate_id, invoice_hash)
                    );
                    """
                )
            finally:
                if should_close:
                    conn.close()

    def has_invoiced_order(
        self,
        order_id: str,
        invoice_hash: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Returns existing PUBLISHED outbox record if order_id (or order_id + invoice_hash) was already invoiced."""
        with self._lock():
            conn, should_close = self._connect()
            try:
                if invoice_hash:
                    row = conn.execute(
                        """
                        SELECT event_id, aggregate_id, invoice_hash, invoice_id, invoice_number, status
                        FROM backfill_outbox_events
                        WHERE (aggregate_id = ? AND status = 'PUBLISHED')
                           OR (aggregate_id = ? AND invoice_hash = ? AND status = 'PUBLISHED')
                        LIMIT 1;
                        """,
                        [order_id, order_id, invoice_hash],
                    ).fetchone()
                else:
                    row = conn.execute(
                        """
                        SELECT event_id, aggregate_id, invoice_hash, invoice_id, invoice_number, status
                        FROM backfill_outbox_events
                        WHERE aggregate_id = ? AND status = 'PUBLISHED'
                        LIMIT 1;
                        """,
                        [order_id],
                    ).fetchone()
                if not row:
                    return None
                return {
                    "event_id": row[0],
                    "order_id": row[1],
                    "invoice_hash": row[2],
                    "invoice_id": row[3],
                    "invoice_number": row[4],
                    "status": row[5],
                }
            finally:
                if should_close:
                    conn.close()

    def record_invoice_ledger_and_outbox(
        self,
        *,
        order_id: str,
        invoice_hash: str,
        tx_payload: TransactionPayload,
        outbox_event: OutboxEvent,
        invoice_id: str,
        invoice_number: str,
        now_utc: datetime,
    ) -> bool:
        """Atomically and idempotently records balanced LedgerEntry rows and OutboxEvent in DuckDB."""
        iso_now = now_utc.astimezone(timezone.utc).isoformat()
        with self._lock():
            conn, should_close = self._connect()
            try:
                existing = conn.execute(
                    """
                    SELECT 1 FROM backfill_outbox_events
                    WHERE event_id = ? OR (aggregate_id = ? AND status = 'PUBLISHED')
                    LIMIT 1;
                    """,
                    [outbox_event.event_id, order_id],
                ).fetchone()
                if existing is not None:
                    return False

                conn.execute("BEGIN TRANSACTION;")
                try:
                    for entry in tx_payload.entries:
                        conn.execute(
                            """
                            INSERT INTO backfill_ledger_entries (
                                transaction_id, order_id, invoice_hash, account_id,
                                entry_type, amount_paisa, currency, created_at_utc
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                            """,
                            [
                                tx_payload.transaction_id,
                                order_id,
                                invoice_hash,
                                entry.account_id,
                                entry.entry_type,
                                entry.amount_paisa,
                                entry.currency,
                                iso_now,
                            ],
                        )
                    conn.execute(
                        """
                        INSERT INTO backfill_outbox_events (
                            event_id, aggregate_type, aggregate_id, invoice_hash,
                            invoice_id, invoice_number, payload_json, status,
                            retry_count, error_message, created_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        [
                            outbox_event.event_id,
                            outbox_event.aggregate_type,
                            outbox_event.aggregate_id,
                            invoice_hash,
                            invoice_id,
                            invoice_number,
                            outbox_event.payload_json,
                            outbox_event.status,
                            outbox_event.retry_count,
                            outbox_event.error_message,
                            iso_now,
                        ],
                    )
                    conn.execute("COMMIT;")
                    return True
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise
            finally:
                if should_close:
                    conn.close()

    def list_ledger_entries(self, order_id: Optional[str] = None) -> List[LedgerEntry]:
        with self._lock():
            conn, should_close = self._connect()
            try:
                if order_id:
                    rows = conn.execute(
                        """
                        SELECT account_id, entry_type, amount_paisa, currency
                        FROM backfill_ledger_entries
                        WHERE order_id = ?
                        ORDER BY created_at_utc, entry_type;
                        """,
                        [order_id],
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT account_id, entry_type, amount_paisa, currency
                        FROM backfill_ledger_entries
                        ORDER BY created_at_utc, order_id, entry_type;
                        """
                    ).fetchall()
                return [
                    LedgerEntry(
                        account_id=r[0],
                        entry_type=r[1],
                        amount_paisa=int(r[2]),
                        currency=r[3],
                    )
                    for r in rows
                ]
            finally:
                if should_close:
                    conn.close()

    def list_outbox_events(self, aggregate_id: Optional[str] = None) -> List[OutboxEvent]:
        with self._lock():
            conn, should_close = self._connect()
            try:
                if aggregate_id:
                    rows = conn.execute(
                        """
                        SELECT event_id, aggregate_type, aggregate_id, payload_json,
                               status, retry_count, error_message
                        FROM backfill_outbox_events
                        WHERE aggregate_id = ?
                        ORDER BY created_at_utc;
                        """,
                        [aggregate_id],
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT event_id, aggregate_type, aggregate_id, payload_json,
                               status, retry_count, error_message
                        FROM backfill_outbox_events
                        ORDER BY created_at_utc, aggregate_id;
                        """
                    ).fetchall()
                return [
                    OutboxEvent(
                        event_id=r[0],
                        aggregate_type=r[1],
                        aggregate_id=r[2],
                        payload_json=r[3],
                        status=r[4],
                        retry_count=int(r[5]),
                        error_message=r[6],
                    )
                    for r in rows
                ]
            finally:
                if should_close:
                    conn.close()


class OrderBackfillResult(BaseModel):
    """Structured binary execution receipt for Order -> Zoho -> Bank backfill pipeline."""

    exit_code: int = Field(..., ge=0, le=1)
    status: str = Field(..., min_length=1)
    days_window: int = Field(..., ge=1)
    dry_run: bool
    currency: str = Field(..., min_length=1)
    slack_channel: str = Field(..., min_length=1)
    zoho_organization_id: str = Field(..., min_length=1)
    total_orders_scanned: int = Field(default=0, ge=0)
    orders_in_window: int = Field(default=0, ge=0)
    out_of_window_skipped_count: int = Field(default=0, ge=0)
    duplicate_skipped_count: int = Field(default=0, ge=0)
    invoiced_count: int = Field(default=0, ge=0)
    held_count: int = Field(default=0, ge=0)
    quarantined_orders: List[Dict[str, Any]] = Field(default_factory=list)
    failed_count: int = Field(default=0, ge=0)
    failed_orders: List[Dict[str, Any]] = Field(default_factory=list)
    reconciled_count: int = Field(default=0, ge=0)
    ledger_entries_count: int = Field(default=0, ge=0)
    outbox_events_count: int = Field(default=0, ge=0)
    zoho_reconciler_discrepancies: Dict[str, List[str]] = Field(default_factory=dict)
    reconciliation_report: ReconciliationReport
    reconciliation_matches: List[ReconciliationMatch] = Field(default_factory=list)
    slo_compliant: bool = Field(default=True)
    slo_report: Optional[Dict[str, Any]] = None
    alert_receipt: Optional[Dict[str, Any]] = None
    duration_ms: Decimal = Field(default=Decimal("0.00"))


def _build_live_zoho_creator(
    *,
    api_base: str,
    organization_id: str,
    access_token: str,
    token_refresher: Optional[Callable[[], str]] = None,
) -> Callable[[Dict[str, Any]], Dict[str, Any]]:
    """Builds a circuit-breaker + retry-guarded Zoho Books POST /invoices creator."""
    import urllib.parse

    headers = {
        "Authorization": f"Zoho-oauthtoken {access_token}",
        "Content-Type": "application/json; charset=utf-8",
    }
    refreshed_once = False

    def _request_json(url: str, *, method: str = "GET", data: Optional[bytes] = None) -> Dict[str, Any]:
        nonlocal refreshed_once
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and token_refresher is not None and not refreshed_once:
                refreshed_once = True
                new_token = token_refresher().strip()
                if not new_token:
                    raise RuntimeError("token_refresher returned empty token") from exc
                headers["Authorization"] = f"Zoho-oauthtoken {new_token}"
                retry_req = urllib.request.Request(url, data=data, headers=headers, method=method)
                try:
                    with urllib.request.urlopen(retry_req, timeout=15.0) as resp:
                        return json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as retry_exc:
                    exc = retry_exc
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                err_body = str(exc)
            raise RuntimeError(f"Zoho HTTP {exc.code}: {err_body}") from exc

    def _resolve_or_create_customer_id(customer_name: str, phone: str) -> str:
        q_name = urllib.parse.quote(customer_name or "Walk-in Customer")
        lookup_url = f"{api_base}/contacts?organization_id={organization_id}&contact_name={q_name}"
        found = _request_json(lookup_url, method="GET")
        contacts = found.get("contacts") or []
        if contacts and isinstance(contacts[0], dict) and contacts[0].get("contact_id"):
            return str(contacts[0]["contact_id"])
        create_url = f"{api_base}/contacts?organization_id={organization_id}"
        contact_payload = json.dumps(
            {
                "contact_name": customer_name or "Walk-in Customer",
                "phone": phone or "",
            }
        ).encode("utf-8")
        created = _request_json(create_url, method="POST", data=contact_payload)
        contact = created.get("contact") if isinstance(created.get("contact"), dict) else created
        cid = str(contact.get("contact_id") or "").strip()
        if not cid:
            raise RuntimeError(f"Zoho contact creation returned no contact_id: {created}")
        return cid

    def _create(payload: Dict[str, Any]) -> Dict[str, Any]:
        effective_payload = dict(payload)
        if not str(effective_payload.get("customer_id") or "").strip():
            cname = str(effective_payload.get("customer_name") or "").strip()
            cphone = str(effective_payload.get("phone") or "").strip()
            effective_payload["customer_id"] = _resolve_or_create_customer_id(cname, cphone)

        for internal_key in (
            "endpoint",
            "contact_endpoint",
            "organization_id",
            "order_id",
            "customer_name",
            "phone",
            "email",
            "address",
            "pincode",
            "tax_type",
            "courier_partner",
            "contact_payload",
            "billing_address",
            "shipping_address",
        ):
            effective_payload.pop(internal_key, None)

        url = f"{api_base}/invoices?organization_id={organization_id}"
        body = json.dumps(effective_payload).encode("utf-8")
        last_exc: Optional[Exception] = None
        for attempt in range(MAX_RETRIES + 1):
            try:
                def _send() -> Dict[str, Any]:
                    data = _request_json(url, method="POST", data=body)
                    inv = data.get("invoice") if isinstance(data.get("invoice"), dict) else data
                    return dict(inv)

                return zoho_circuit_breaker.execute(_send)
            except (urllib.error.URLError, TimeoutError, ValueError, RuntimeError) as exc:
                last_exc = exc
                if attempt >= MAX_RETRIES:
                    raise
        raise RuntimeError(f"Zoho invoice creation failed after {MAX_RETRIES + 1} attempts: {last_exc}")

    return _create


def _normalize_zoho_invoice_dict(
    raw_inv: Dict[str, Any],
    order: WhatsAppOrderRecord,
    *,
    currency: str,
) -> Dict[str, Any]:
    """Produces a complete Zoho invoice dict suitable for currency and GST verification."""
    inv_id = str(raw_inv.get("invoice_id") or order.zoho_invoice_id or "")
    inv_num = str(raw_inv.get("invoice_number") or order.zoho_invoice_number or "")
    normalized = dict(raw_inv)
    normalized.setdefault("invoice_id", inv_id)
    normalized.setdefault("invoice_number", inv_num)
    normalized.setdefault("customer_name", order.customer_name)
    normalized.setdefault("currency_code", currency)
    normalized.setdefault("status", "sent")
    normalized.setdefault("total", _paisa_to_rupee_str(order.total_amount_paisa))
    normalized.setdefault("balance", _paisa_to_rupee_str(max(0, order.total_amount_paisa - order.paid_amount_paisa)))
    normalized.setdefault("shipping_charge", _paisa_to_rupee_str(order.courier_amount_paisa))
    if "line_items" not in normalized or not normalized["line_items"]:
        normalized["line_items"] = [
            {
                "item_id": f"sku_{idx}",
                "name": li.name,
                "quantity": li.quantity,
                "rate": _paisa_to_rupee_str(li.rate_paisa),
                "amount": _paisa_to_rupee_str(li.amount_paisa),
            }
            for idx, li in enumerate(order.line_items, 1)
        ]
    return normalized


@traced("vqlake.order_backfill_pipeline.run_order_backfill_pipeline")
def run_order_backfill_pipeline(
    *,
    store: Optional[SSOTStore] = None,
    db_path: Optional[Path | str] = None,
    duckdb_path: Path | str = ":memory:",
    duckdb_store: Optional[DuckDBBackfillStore] = None,
    orders: Optional[Sequence[WhatsAppOrderRecord]] = None,
    bank_transactions: Optional[Sequence[BankTransaction]] = None,
    order_currencies: Optional[Dict[str, str]] = None,
    expected_currency: str = "INR",
    days: int = DEFAULT_BACKFILL_DAYS,
    dry_run: bool = False,
    now_utc: Optional[datetime] = None,
    repo_root: Optional[Path] = None,
    catalog_path: Optional[Path] = None,
    held_state_path: Optional[Path] = None,
    slo_path: Optional[Path | str] = None,
    slo_enforcer: Optional[VQLakeSLOBudgetEnforcer] = None,
    max_runtime_ms: Optional[Decimal] = None,
    slack_channel: Optional[str] = None,
    slack_token: Optional[str] = None,
    zoho_org_id: Optional[str] = None,
    zoho_token: Optional[str] = None,
    zoho_invoice_creator: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    slack_thread_poster: Optional[Callable[..., bool]] = None,
    slack_client: Optional[Any] = None,
    http_post: Optional[Any] = None,
    secret_getter: Optional[Callable[[str], str]] = None,
    notify_slack: bool = True,
    limit: int = 5000,
) -> OrderBackfillResult:
    """Executes Order -> Zoho Invoice -> Bank Reconciliation & 60-day backfill pipeline."""
    start_ns = time.monotonic_ns()
    if days <= 0:
        raise ValueError(f"days must be >= 1, got {days}")

    effective_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff_utc = effective_now - timedelta(days=days)
    norm_currency = (expected_currency or "INR").strip().upper()
    resolved_root = Path(repo_root).resolve() if repo_root else _find_repo_root()

    # 1. Fail-closed dynamic Zoho & Slack config resolution (zero hardcoded tokens/channels)
    config = resolve_pipeline_config(
        repo_root=resolved_root,
        dry_run=dry_run,
        slack_channel=slack_channel,
        slack_token=slack_token,
        zoho_org_id=zoho_org_id,
        zoho_token=zoho_token,
        zoho_invoice_creator=zoho_invoice_creator,
        slack_thread_poster=slack_thread_poster,
        notify_slack=notify_slack,
        secret_getter=secret_getter,
    )

    active_store = store or SSOTStore(db_path=db_path or DEFAULT_DB_PATH)
    active_duckdb = duckdb_store or DuckDBBackfillStore(db_path=duckdb_path)

    # 2. Initialize SLO budget enforcer
    slo_load_error: Optional[str] = None
    active_slo: Optional[VQLakeSLOBudgetEnforcer] = slo_enforcer
    if active_slo is None:
        try:
            active_slo = VQLakeSLOBudgetEnforcer(slo_path=slo_path)
        except Exception as exc:
            slo_load_error = str(exc)

    # 3. Collect orders & bank transactions
    raw_orders = list(orders) if orders is not None else active_store.list_orders(limit=limit)
    if bank_transactions is not None and not dry_run:
        for tx in bank_transactions:
            active_store.save_bank_transaction(tx)

    # 4. Validate currency (fail-closed ValueError), apply 60-day window, & deduplicate order_id
    seen_order_ids: set[str] = set()
    eligible_orders: List[WhatsAppOrderRecord] = []
    out_of_window_skipped = 0
    duplicate_skipped = 0
    quarantined_orders: List[Dict[str, Any]] = []
    currency_map = order_currencies or {}

    for order in raw_orders:
        try:
            validate_order_currency(
                order,
                expected_currency=norm_currency,
                order_currency=currency_map.get(order.order_id),
            )
        except ValueError as exc:
            if "Goods amount mismatch" in str(exc):
                quarantined_orders.append(
                    {
                        "order_id": order.order_id,
                        "line_items_paisa": sum(li.amount_paisa for li in order.line_items),
                        "goods_amount_paisa": order.goods_amount_paisa,
                        "reason": "GOODS_AMOUNT_MISMATCH",
                    }
                )
                continue
            raise
        order_dt = parse_order_timestamp_utc(
            order,
            store=active_store,
            fallback_now_utc=effective_now,
        )
        if order_dt is None or order_dt < cutoff_utc or order_dt > effective_now:
            out_of_window_skipped += 1
            continue

        if order.order_id in seen_order_ids:
            duplicate_skipped += 1
            continue
        seen_order_ids.add(order.order_id)
        eligible_orders.append(order)

    if limit and limit > 0:
        eligible_orders = eligible_orders[:limit]

    # 5. Wire ZohoInvoiceEngine with captured invoice details for ZohoReconciler verification
    captured_responses: Dict[str, Dict[str, Any]] = {}
    effective_creator = zoho_invoice_creator
    if not dry_run and effective_creator is None:
        from services.vqlake.zoho_invoice_engine import _default_zoho_token_refresher

        effective_creator = _build_live_zoho_creator(
            api_base=config.zoho_api_base,
            organization_id=config.zoho_organization_id,
            access_token=config.zoho_access_token,
            token_refresher=_default_zoho_token_refresher,
        )

    def _wrapped_creator(payload: Dict[str, Any]) -> Dict[str, Any]:
        assert effective_creator is not None
        resp = effective_creator(payload)
        captured_responses[str(payload.get("order_id") or "")] = dict(resp or {})
        return resp

    resolved_held_path = held_state_path or (
        Path(active_store.db_path).with_name("zoho_held_notified.json")
        if str(active_store.db_path) != ":memory:"
        else None
    )
    def _build_monotonic_invoice_number_provider() -> Optional[Callable[[], str]]:
        if dry_run:
            return None
        import re as _re

        max_seq = 1097
        with active_store._get_connection() as conn:
            rows = conn.execute(
                "SELECT zoho_invoice_number FROM orders WHERE zoho_invoice_number LIKE 'VQ/26-27/%';"
            ).fetchall()
        for row in rows:
            val = str(row[0] or "").strip()
            m = _re.search(r"VQ/26-27/(\d+)$", val)
            if m:
                max_seq = max(max_seq, int(m.group(1)))

        if zoho_invoice_creator is None and config.zoho_access_token:
            from services.vqlake.zoho_invoice_engine import _default_zoho_token_refresher

            list_url = (
                f"{config.zoho_api_base.rstrip('/')}/invoices"
                f"?organization_id={config.zoho_organization_id}"
                "&sort_column=invoice_number&sort_order=D&per_page=5"
            )
            token = config.zoho_access_token
            for attempt in range(2):
                req = urllib.request.Request(
                    list_url,
                    headers={"Authorization": f"Zoho-oauthtoken {token}"},
                    method="GET",
                )
                try:
                    with urllib.request.urlopen(req, timeout=10.0) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                    for inv in data.get("invoices") or []:
                        m = _re.search(r"VQ/26-27/(\d+)$", str(inv.get("invoice_number") or ""))
                        if m:
                            max_seq = max(max_seq, int(m.group(1)))
                    break
                except urllib.error.HTTPError as exc:
                    if exc.code == 401 and attempt == 0:
                        token = _default_zoho_token_refresher().strip()
                        continue
                    break
                except Exception:
                    break

        state = {"seq": max_seq}

        def _next_invoice_number() -> str:
            state["seq"] += 1
            return f"VQ/26-27/{state['seq']:04d}"

        return _next_invoice_number

    invoice_engine = ZohoInvoiceEngine(
        store=active_store,
        catalog_path=catalog_path or DEFAULT_ZOHO_CATALOG_PATH,
        zoho_invoice_creator=_wrapped_creator if effective_creator is not None else None,
        slack_thread_poster=slack_thread_poster,
        organization_id=config.zoho_organization_id,
        held_state_path=resolved_held_path,
        invoice_number_provider=_build_monotonic_invoice_number_provider(),
    )

    invoiced_count = 0
    held_count = 0
    failed_count = 0
    failed_orders: List[Dict[str, Any]] = []
    built_invoices: List[Dict[str, Any]] = []

    if active_slo is not None:
        active_slo.record_zero_float_compliance(True)

    for order in eligible_orders:
        inv_hash = compute_invoice_hash(order, currency=norm_currency)
        existing_outbox = active_duckdb.has_invoiced_order(order.order_id, inv_hash)
        ssot_existing = active_store.get_order(order.order_id)

        already_invoiced = (
            bool(existing_outbox)
            or bool(order.zoho_invoice_id or order.zoho_invoice_number)
            or (
                ssot_existing is not None
                and bool(ssot_existing.zoho_invoice_id or ssot_existing.zoho_invoice_number)
            )
        )
        if already_invoiced:
            duplicate_skipped += 1
            continue

        if dry_run:
            # Verify pincode/SKU resolution read-only without Zoho API mutation
            pin_info = PincodeResolver.resolve(pincode=order.pincode, text=order.address)
            if not str(pin_info.get("pincode") or "").strip():
                held_count += 1
            continue

        if order.order_id.startswith("TEST-"):
            held_count += 1
            continue

        if ssot_existing is None:
            active_store.save_order(order)

        engine_order = order.model_copy(
            update={"slack_channel": order.slack_channel or config.slack_channel}
        )
        res = invoice_engine.process_order(engine_order)
        res_status = str(res.get("status") or "")

        if res_status == "INVOICE_BUILT":
            raw_inv = captured_responses.get(order.order_id, {})
            inv_dict = _normalize_zoho_invoice_dict(
                {
                    **raw_inv,
                    "invoice_id": res.get("invoice_id") or raw_inv.get("invoice_id"),
                    "invoice_number": res.get("invoice_number") or raw_inv.get("invoice_number"),
                },
                engine_order,
                currency=norm_currency,
            )
            validate_invoice_currency(
                inv_dict,
                order=engine_order,
                expected_currency=norm_currency,
            )
            built_invoices.append(inv_dict)

            tx_payload = TransactionPayload(
                transaction_id=f"inv-{order.order_id}-{inv_hash[:12]}",
                description=f"Zoho Invoice {inv_dict['invoice_number']} for {order.order_id}",
                entries=[
                    LedgerEntry(
                        account_id=f"accounts_receivable:{order.order_id}",
                        entry_type="DEBIT",
                        amount_paisa=order.total_amount_paisa,
                        currency=norm_currency,
                    ),
                    LedgerEntry(
                        account_id="sales:zoho_invoiced",
                        entry_type="CREDIT",
                        amount_paisa=order.total_amount_paisa,
                        currency=norm_currency,
                    ),
                ],
            )
            outbox_event = OutboxEvent(
                event_id=f"zoho-inv:{order.order_id}:{inv_hash}",
                aggregate_type="ZohoInvoice",
                aggregate_id=order.order_id,
                payload_json=json.dumps(
                    {
                        "order_id": order.order_id,
                        "invoice_hash": inv_hash,
                        "invoice_id": inv_dict["invoice_id"],
                        "invoice_number": inv_dict["invoice_number"],
                        "total_amount_paisa": order.total_amount_paisa,
                        "currency": norm_currency,
                    },
                    sort_keys=True,
                ),
                status="PUBLISHED",
            )
            active_duckdb.record_invoice_ledger_and_outbox(
                order_id=order.order_id,
                invoice_hash=inv_hash,
                tx_payload=tx_payload,
                outbox_event=outbox_event,
                invoice_id=str(inv_dict["invoice_id"]),
                invoice_number=str(inv_dict["invoice_number"]),
                now_utc=effective_now,
            )
            invoiced_count += 1
            if active_slo is not None:
                active_slo.record_double_entry_equality(True)
                active_slo.record_zoho_reconciliation(True)
        elif res_status == "HELD" or (res_status == "SKIPPED" and res.get("reason") == "no_line_items"):
            held_count += 1
        else:
            failed_count += 1
            failed_orders.append(
                {
                    "order_id": order.order_id,
                    "status": res_status,
                    "error": str(res.get("error") or res.get("message") or res),
                }
            )

    # 6. Verify built Zoho invoices via ZohoReconciler & DuckDBReconciler + Bank Reconciliation
    duckdb_reconciler = DuckDBReconciler(active_store)
    zoho_discrepancies: Dict[str, List[str]] = {}
    if built_invoices:
        zoho_recon = duckdb_reconciler.reconcile_zoho_invoices(built_invoices)
        zoho_discrepancies = dict(zoho_recon.get("discrepancies") or {})
        if zoho_discrepancies and active_slo is not None:
            for _inv in zoho_discrepancies:
                active_slo.record_zoho_reconciliation(False)

    reconciliation_report = duckdb_reconciler.audit_reconciliation()
    reconciled_count = 0
    if not dry_run and reconciliation_report.confirmed_matches:
        applied = duckdb_reconciler.execute_reconciliation(
            reconciliation_report,
            notify_slack=notify_slack,
            slack_token=config.slack_bot_token,
            channel=config.slack_channel,
        )
        reconciled_count = len(applied)

    # 7. Enforce slo.json runtime & error budget (fail-closed Exit 1)
    dur_ms_dec = (
        Decimal(time.monotonic_ns() - start_ns) / Decimal("1000000")
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    runtime_breached = False
    if active_slo is not None:
        for target in active_slo.spec.slo_targets:
            if target.threshold_ms is not None:
                within = active_slo.record_latency(target.metric, dur_ms_dec, target.threshold_ms)
                if not within:
                    runtime_breached = True
    if max_runtime_ms is not None and dur_ms_dec > max_runtime_ms:
        runtime_breached = True

    if slo_load_error is not None:
        exit_code = 1
        slo_compliant = False
        slo_report_dict = {"compliant": False, "error": slo_load_error}
        alert_receipt = {"status": "SLO_LOAD_ERROR", "error": slo_load_error}
    else:
        assert active_slo is not None
        gate_code, slo_report_obj, alert_receipt = run_slo_budget_gate(
            slo_enforcer=active_slo,
            slo_path=slo_path,
            repo_root=resolved_root,
            mode="dry_run" if dry_run else "live",
            channel=config.slack_channel,
            slack_client=slack_client,
            http_post=http_post,
            now_utc=effective_now,
        )
        slo_report_dict = slo_report_obj.model_dump(mode="json") if slo_report_obj else None
        if runtime_breached and gate_code == 0 and slo_report_obj is not None:
            gate_code = 1
            alert_receipt = dispatch_vqlake_slo_alert(
                title="VQLake Order Backfill Runtime Budget Exceeded",
                report=slo_report_obj,
                severity="DANGER",
                now_utc=effective_now,
                mode="dry_run" if dry_run else "live",
                repo_root=resolved_root,
                channel=config.slack_channel,
                slack_client=slack_client,
                http_post=http_post,
            )
        exit_code = 1 if (gate_code != 0 or runtime_breached or failed_count > 0) else 0
        slo_compliant = exit_code == 0

    status_str = "SLO_BREACHED" if exit_code != 0 else ("DRY_RUN_READY" if dry_run else "COMPLETED")

    return OrderBackfillResult(
        exit_code=exit_code,
        status=status_str,
        days_window=days,
        dry_run=dry_run,
        currency=norm_currency,
        slack_channel=config.slack_channel,
        zoho_organization_id=config.zoho_organization_id,
        total_orders_scanned=len(raw_orders),
        orders_in_window=len(eligible_orders),
        out_of_window_skipped_count=out_of_window_skipped,
        duplicate_skipped_count=duplicate_skipped,
        invoiced_count=invoiced_count,
        held_count=held_count + len(quarantined_orders),
        quarantined_orders=quarantined_orders,
        failed_count=failed_count,
        failed_orders=failed_orders,
        reconciled_count=reconciled_count,
        ledger_entries_count=len(active_duckdb.list_ledger_entries()),
        outbox_events_count=len(active_duckdb.list_outbox_events()),
        zoho_reconciler_discrepancies=zoho_discrepancies,
        reconciliation_report=reconciliation_report,
        reconciliation_matches=list(reconciliation_report.confirmed_matches),
        slo_compliant=slo_compliant,
        slo_report=slo_report_dict,
        alert_receipt=alert_receipt,
        duration_ms=dur_ms_dec,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Deterministic CLI entrypoint for Order -> Zoho Invoice -> Bank Reconciliation backfill."""
    parser = argparse.ArgumentParser(
        description="VQLake Order -> Zoho Invoice -> Bank Reconciliation & 60-Day Backfill Pipeline"
    )
    parser.add_argument("--days", type=int, default=DEFAULT_BACKFILL_DAYS, help="Historical backfill window in days")
    parser.add_argument("--dry-run", action="store_true", help="Run read-only validation and audit without mutating state")
    parser.add_argument("--limit", type=int, default=0, help="Max eligible orders to process (0 = all)")
    parser.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON result on stdout")
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH, help="Path to SQLite SSOT DB")
    parser.add_argument("--duckdb-path", type=str, default=str(DEFAULT_DUCKDB_PATH), help="Path to DuckDB backfill DB")
    parser.add_argument("--catalog-path", type=Path, default=DEFAULT_ZOHO_CATALOG_PATH, help="Path to Zoho SKU catalog")
    parser.add_argument("--slo-path", type=Path, default=None, help="Path to slo.json")
    parser.add_argument("--repo-root", type=Path, default=None, help="Repository root for .agents/.citc config")
    parser.add_argument("--slack-channel", type=str, default=None, help="Explicit Slack channel override")
    parser.add_argument("--zoho-org-id", type=str, default=None, help="Explicit Zoho organization_id override")
    parser.add_argument("--currency", type=str, default="INR", help="Expected currency code (default: INR)")
    parser.add_argument("--now-utc", type=str, default=None, help="ISO-8601 UTC timestamp for deterministic execution")

    args = parser.parse_args(list(argv) if argv is not None else None)

    parsed_now: Optional[datetime] = None
    if args.now_utc:
        parsed_now = datetime.fromisoformat(args.now_utc.replace("Z", "+00:00"))
        if parsed_now.tzinfo is None:
            parsed_now = parsed_now.replace(tzinfo=timezone.utc)

    try:
        result = run_order_backfill_pipeline(
            db_path=args.db_path,
            duckdb_path=args.duckdb_path,
            expected_currency=args.currency,
            days=args.days,
            dry_run=args.dry_run,
            limit=args.limit,
            now_utc=parsed_now,
            repo_root=args.repo_root,
            catalog_path=args.catalog_path,
            slo_path=args.slo_path,
            slack_channel=args.slack_channel,
            zoho_org_id=args.zoho_org_id,
        )
    except (ValueError, SlackRoutingConfigError, SLOBudgetExceededError) as exc:
        err_payload = {"exit_code": 1, "status": "FAILED_CLOSED", "error": str(exc)}
        if args.json_output:
            print(json.dumps(err_payload, sort_keys=True))
        else:
            print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    if args.json_output:
        print(json.dumps(result.model_dump(mode="json"), indent=2, sort_keys=True))
    else:
        print(
            f"[{result.status}] days={result.days_window} dry_run={result.dry_run} "
            f"in_window={result.orders_in_window} invoiced={result.invoiced_count} "
            f"dup_skipped={result.duplicate_skipped_count} reconciled={result.reconciled_count} "
            f"exit={result.exit_code}"
        )
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
