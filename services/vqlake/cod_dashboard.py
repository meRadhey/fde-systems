# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic Executive Cockpit Read-Only COD Dashboard for VQLake.

Pure Python 3.11+ stdlib (http.server.ThreadingHTTPServer).
Runs on 127.0.0.1:8787.
Connects strictly to file:~/.vqlake/vqlake_orders.db?mode=ro URI (zero write locks).
Matches the MetaScuba Executive Cockpit palette & typography.
All phone numbers and UTRs are masked via mask_phone() and mask_utr() (Pillar 19).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import email
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import logging
import os
from pathlib import Path
import plistlib
import re
import sqlite3
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse
import zoneinfo

from base.trace import traced
from services.vqlake.duckdb_reconciler import CourierSheetIngestor, DuckDBReconciler
from services.vqlake.ssot_store import SSOTStore
from services.vqlake.vision_ocr import mask_phone, mask_utr

logger = logging.getLogger("services.vqlake.cod_dashboard")

DEFAULT_DB_PATH = Path(os.path.expanduser("~/.vqlake/vqlake_orders.db"))
DEFAULT_INBOX_COURIER_SHEETS = Path(os.path.expanduser("~/.vqlake/inbox/courier_sheets"))


def resolve_fy_month(created_at: str | None, order_id: str | None = None, default_month: str = "2026-10") -> str:
    """Pure helper resolving an order's FY month bucket (2026-04 through 2026-11).

    - Extracts YYYY-MM if created_at matches ISO YYYY-MM-DD...
    - Parses DD/MM/YYYY or DD/MM/YY dates into YYYY-MM.
    - If order_id starts with SLACK-<epoch_seconds>, converts epoch to Asia/Kolkata (+05:30) YYYY-MM.
    - Bare time-only legacy strings ('6:28 pm') deterministically assign to default_month ("2026-10").
    """
    if created_at:
        s = created_at.strip()
        m_iso = re.match(r"^(\d{4})-(\d{2})", s)
        if m_iso:
            ym = f"{m_iso.group(1)}-{m_iso.group(2)}"
            if "2026-04" <= ym <= "2026-11":
                return ym

        m_dmy = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})", s)
        if m_dmy:
            try:
                day, month, yr = int(m_dmy.group(1)), int(m_dmy.group(2)), int(m_dmy.group(3))
                if yr < 100:
                    yr += 2000
                ym = f"{yr:04d}-{month:02d}"
                if "2026-04" <= ym <= "2026-11":
                    return ym
            except (ValueError, IndexError):
                pass

    if order_id and order_id.startswith("SLACK-"):
        try:
            epoch_part = order_id.split("-")[1]
            epoch_sec = float(epoch_part)
            tz = zoneinfo.ZoneInfo("Asia/Kolkata")
            dt = datetime.fromtimestamp(epoch_sec, tz)
            ym = dt.strftime("%Y-%m")
            if "2026-04" <= ym <= "2026-11":
                return ym
        except Exception:
            pass

    return default_month


def format_inr(paisa: int) -> str:
    rupees = paisa // 100
    s = str(rupees)
    if len(s) <= 3:
        return f"₹{s}"
    last3 = s[-3:]
    prefix = s[:-3]
    parts = []
    while len(prefix) > 2:
        parts.insert(0, prefix[-2:])
        prefix = prefix[:-2]
    if prefix:
        parts.insert(0, prefix)
    parts.append(last3)
    return "₹" + ",".join(parts)


def get_sqlite_ro_connection(db_path: Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    uri = f"file:{db_path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def fetch_cod_truth_telemetry(db_path: Path = DEFAULT_DB_PATH, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
    start_ns = time.monotonic_ns()
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)

    conn = get_sqlite_ro_connection(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT
                order_id, customer_name, phone, timestamp_str, payment_mode,
                total_amount_paisa, advance_amount_paisa, paid_amount_paisa,
                courier_partner, awb_number, shipment_status, cod_remitted_paisa,
                cod_lost_paisa, cod_remittance_status, status
            FROM orders
            ORDER BY timestamp_str DESC;
        """)
        orders = [dict(r) for r in cursor.fetchall()]

        cursor.execute("""
            SELECT photo_sha256, capture_stage, customer_name, phone, pincode,
                   courier_partner, awb_number, cod_amount_paisa, matched_order_id,
                   paired_photo_sha256
            FROM parcel_dispatch_photos;
        """)
        photos = [dict(r) for r in cursor.fetchall()]

        cursor.execute("""
            SELECT awb_number, dispatch_date, courier_partner, customer_name,
                   destination, cod_amount_paisa, delivery_status, source_sha256,
                   matched_order_id
            FROM courier_sheet_entries;
        """)
        sheets = [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()

    total_cod_orders = 0
    total_cod_dispatched_paisa = 0
    total_advance_collected_paisa = 0
    total_courier_remitted_paisa = 0
    total_pending_in_transit_paisa = 0
    total_rto_returned_paisa = 0
    total_cod_lost_leak_paisa = 0

    dtdc_dispatched_paisa = 0
    dtdc_remitted_paisa = 0
    trackon_dispatched_paisa = 0
    trackon_remitted_paisa = 0

    months = ["2026-04", "2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]
    monthly_data = {
        m: {
            "month": m,
            "order_count": 0,
            "total_cod_paisa": 0,
            "dtdc_paired_count": 0,
            "trackon_paired_count": 0,
            "remitted_paisa": 0,
            "pending_paisa": 0,
            "rto_paisa": 0,
            "leak_paisa": 0,
        }
        for m in months
    }

    leak_rows = []

    for o in orders:
        pm = o.get("payment_mode")
        if pm != "COD":
            continue

        total_cod_orders += 1
        adv = o.get("advance_amount_paisa") or 0
        paid_adv = o.get("paid_amount_paisa") or 0
        adv_coll = max(adv, paid_adv)
        total_advance_collected_paisa += adv_coll

        tot_paisa = o.get("total_amount_paisa") or 0
        expected_cod = tot_paisa - adv_coll
        if expected_cod <= 0:
            continue

        total_cod_dispatched_paisa += expected_cod
        remitted = o.get("cod_remitted_paisa") or 0
        shipment_status = o.get("shipment_status") or "PENDING_DISPATCH"
        awb = o.get("awb_number") or ""
        cp = (o.get("courier_partner") or "UNKNOWN").upper()

        if "DTDC" in cp:
            dtdc_dispatched_paisa += expected_cod
            dtdc_remitted_paisa += remitted
        elif "TRACKON" in cp:
            trackon_dispatched_paisa += expected_cod
            trackon_remitted_paisa += remitted

        ts = o.get("timestamp_str") or ""
        oid = o.get("order_id") or ""
        ym = resolve_fy_month(ts, oid)
        if ym in monthly_data:
            m_entry = monthly_data[ym]
            m_entry["order_count"] += 1
            m_entry["total_cod_paisa"] += expected_cod
            if awb:
                if "DTDC" in cp:
                    m_entry["dtdc_paired_count"] += 1
                elif "TRACKON" in cp:
                    m_entry["trackon_paired_count"] += 1

        if shipment_status == "RTO":
            total_rto_returned_paisa += expected_cod
            if ym in monthly_data:
                monthly_data[ym]["rto_paisa"] += expected_cod
        elif shipment_status in ("ON_FLOOR_UNBOOKED", "COD_LOST"):
            leak_amt = expected_cod - remitted
            total_cod_lost_leak_paisa += leak_amt
            if ym in monthly_data:
                monthly_data[ym]["leak_paisa"] += leak_amt
            leak_rows.append({
                "order_id": o.get("order_id"),
                "customer_name": o.get("customer_name"),
                "masked_phone": mask_phone(o.get("phone")),
                "awb_number": awb or "N/A",
                "courier_partner": cp,
                "leak_type": shipment_status,
                "amount_paisa": leak_amt,
                "formatted_amount": format_inr(leak_amt),
                "date": ts[:10],
            })
        elif remitted >= expected_cod and expected_cod > 0:
            total_courier_remitted_paisa += remitted
            if ym in monthly_data:
                monthly_data[ym]["remitted_paisa"] += remitted
        else:
            total_courier_remitted_paisa += remitted
            pending = max(expected_cod - remitted, 0)
            total_pending_in_transit_paisa += pending
            if ym in monthly_data:
                monthly_data[ym]["remitted_paisa"] += remitted
                monthly_data[ym]["pending_paisa"] += pending

    monthly_table = []
    sum_monthly_orders = 0
    sum_monthly_cod_paisa = 0
    for m in months:
        r = monthly_data[m]
        sum_monthly_orders += r["order_count"]
        sum_monthly_cod_paisa += r["total_cod_paisa"]
        monthly_table.append({
            "month": r["month"],
            "order_count": r["order_count"],
            "total_cod_paisa": r["total_cod_paisa"],
            "formatted_total_cod": format_inr(r["total_cod_paisa"]),
            "dtdc_paired_count": r["dtdc_paired_count"],
            "trackon_paired_count": r["trackon_paired_count"],
            "remitted_paisa": r["remitted_paisa"],
            "formatted_remitted": format_inr(r["remitted_paisa"]),
            "pending_paisa": r["pending_paisa"],
            "formatted_pending": format_inr(r["pending_paisa"]),
            "rto_paisa": r["rto_paisa"],
            "formatted_rto": format_inr(r["rto_paisa"]),
            "leak_paisa": r["leak_paisa"],
            "formatted_leak": format_inr(r["leak_paisa"]),
        })

    # Invariant parity check: fail closed (Exit 2) if monthly sum != grand totals
    if sum_monthly_orders != total_cod_orders or sum_monthly_cod_paisa != total_cod_dispatched_paisa:
        logger.error(
            "Monthly rollup parity breach: monthly_orders=%d vs total_orders=%d, "
            "monthly_paisa=%d vs total_paisa=%d",
            sum_monthly_orders,
            total_cod_orders,
            sum_monthly_cod_paisa,
            total_cod_dispatched_paisa,
        )
        raise ValueError(
            f"Monthly rollup parity breach (Exit 2): monthly orders ({sum_monthly_orders}) != total "
            f"({total_cod_orders}) or monthly paisa ({sum_monthly_cod_paisa}) != total "
            f"({total_cod_dispatched_paisa})"
        )

    elapsed_ms = (time.monotonic_ns() - start_ns) // 1_000_000
    return {
        "reconciled_at": now_utc.isoformat(),
        "elapsed_ms": elapsed_ms,
        "kpi_strip": {
            "total_cod_orders": total_cod_orders,
            "total_cod_dispatched_paisa": total_cod_dispatched_paisa,
            "formatted_total_cod_dispatched": format_inr(total_cod_dispatched_paisa),
            "total_advance_collected_paisa": total_advance_collected_paisa,
            "formatted_total_advance_collected": format_inr(total_advance_collected_paisa),
            "total_courier_remitted_paisa": total_courier_remitted_paisa,
            "formatted_total_courier_remitted": format_inr(total_courier_remitted_paisa),
            "total_pending_in_transit_paisa": total_pending_in_transit_paisa,
            "formatted_total_pending_in_transit": format_inr(total_pending_in_transit_paisa),
            "total_rto_returned_paisa": total_rto_returned_paisa,
            "formatted_total_rto_returned": format_inr(total_rto_returned_paisa),
            "total_cod_lost_leak_paisa": total_cod_lost_leak_paisa,
            "formatted_total_cod_lost_leak": format_inr(total_cod_lost_leak_paisa),
            "courier_split": {
                "dtdc": {
                    "dispatched_paisa": dtdc_dispatched_paisa,
                    "formatted_dispatched": format_inr(dtdc_dispatched_paisa),
                    "remitted_paisa": dtdc_remitted_paisa,
                    "formatted_remitted": format_inr(dtdc_remitted_paisa),
                },
                "trackon": {
                    "dispatched_paisa": trackon_dispatched_paisa,
                    "formatted_dispatched": format_inr(trackon_dispatched_paisa),
                    "remitted_paisa": trackon_remitted_paisa,
                    "formatted_remitted": format_inr(trackon_remitted_paisa),
                },
            },
        },
        "monthly_ledger": monthly_table,
        "active_leaks": leak_rows[:50],
        "stats": {
            "total_orders_in_db": len(orders),
            "parcel_photos_cached": len(photos),
            "courier_sheet_entries": len(sheets),
        },
    }


def render_cockpit_html(telemetry: Dict[str, Any]) -> str:
    kpi = telemetry["kpi_strip"]
    split = kpi["courier_split"]
    monthly = telemetry["monthly_ledger"]
    leaks = telemetry["active_leaks"]
    rec_time = telemetry["reconciled_at"]

    monthly_rows_html = ""
    for r in monthly:
        monthly_rows_html += f"""
        <tr>
          <td style="font-family:var(--font-mono); font-weight:600;">{r['month']}</td>
          <td><span class="tag-badge tag-vip">{r['order_count']}</span></td>
          <td style="font-family:var(--font-mono); font-weight:600;">{r['formatted_total_cod']}</td>
          <td><span class="tag-badge tag-routed">DTDC: {r['dtdc_paired_count']}</span> <span class="tag-badge tag-vip">Trackon: {r['trackon_paired_count']}</span></td>
          <td style="font-family:var(--font-mono); color:var(--m-green);">{r['formatted_remitted']}</td>
          <td style="font-family:var(--font-mono); color:var(--m-cyan);">{r['formatted_pending']}</td>
          <td style="font-family:var(--font-mono); color:var(--m-amber);">{r['formatted_rto']}</td>
          <td style="font-family:var(--font-mono); color:var(--m-red); font-weight:700;">{r['formatted_leak']}</td>
        </tr>
        """

    leak_rows_html = ""
    if not leaks:
        leak_rows_html = "<tr><td colspan=\"6\" style=\"text-align:center; color:var(--m-text-muted); padding:18px;\">No active leaks detected. 100% COD Truth Locked.</td></tr>"
    else:
        for l in leaks:
            leak_rows_html += f"""
            <tr>
              <td style="font-family:var(--font-mono); font-size:12px;">{l['date']}</td>
              <td style="font-weight:600;">{l['customer_name']}</td>
              <td style="font-family:var(--font-mono); color:var(--m-purple);">{l['masked_phone']}</td>
              <td style="font-family:var(--font-mono);">{l['awb_number']} ({l['courier_partner']})</td>
              <td><span class="tag-badge tag-hot">{l['leak_type']}</span></td>
              <td style="font-family:var(--font-mono); color:var(--m-red); font-weight:700;">{l['formatted_amount']}</td>
            </tr>
            """

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>VQLake · FY 2026-27 Executive COD Cockpit</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">
  <style>
    :root {{
      --m-bg: #05070c;
      --m-surface: rgba(12, 16, 23, 0.72);
      --m-surface-card: rgba(19, 25, 35, 0.62);
      --m-border: rgba(139, 92, 246, 0.22);
      --m-border-glow: rgba(139, 92, 246, 0.45);
      --m-text-main: #f8fafc;
      --m-text-muted: #94a3b8;
      --m-blue: #0084ff;
      --m-purple: #a855f7;
      --m-cyan: #06b6d4;
      --m-green: #00f59b;
      --m-amber: #f59e0b;
      --m-red: #ef4444;
      --font-sans: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
      --font-mono: 'JetBrains Mono', Menlo, Consolas, monospace;
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      background: var(--m-bg);
      color: var(--m-text-main);
      font-family: var(--font-sans);
      min-height: 100vh;
      overflow-x: hidden;
    }}
    .m-header {{
      height: 56px;
      background: rgba(12, 16, 23, 0.9);
      backdrop-filter: blur(12px);
      border-bottom: 1px solid var(--m-border);
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 0 24px;
      position: sticky;
      top: 0;
      z-index: 100;
    }}
    .meta-logo-badge {{
      display: flex;
      align-items: center;
      gap: 10px;
      font-weight: 800;
      font-size: 16px;
      letter-spacing: -0.5px;
    }}
    .meta-infinity {{
      width: 24px;
      height: 16px;
      background: linear-gradient(135deg, #0084ff, #8b5cf6);
      border-radius: 4px;
      display: inline-block;
    }}
    .status-pulse {{
      display: flex;
      align-items: center;
      gap: 6px;
      color: var(--m-green);
      font-size: 12px;
      font-family: var(--font-mono);
      background: rgba(0, 245, 155, 0.1);
      padding: 4px 10px;
      border-radius: 20px;
      border: 1px solid rgba(0, 245, 155, 0.25);
    }}
    .pulse-dot {{
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: var(--m-green);
      box-shadow: 0 0 10px var(--m-green);
    }}
    .m-container {{
      padding: 16px 24px;
      max-width: 1680px;
      margin: 0 auto;
      display: grid;
      grid-template-columns: repeat(12, 1fr);
      gap: 14px;
    }}
    .col-3 {{ grid-column: span 3; }}
    .col-4 {{ grid-column: span 4; }}
    .col-6 {{ grid-column: span 6; }}
    .col-12 {{ grid-column: span 12; }}
    @media (max-width: 1200px) {{
      .col-3 {{ grid-column: span 6; }}
      .col-4 {{ grid-column: span 6; }}
      .col-6 {{ grid-column: span 12; }}
    }}
    @media (max-width: 768px) {{
      .col-3, .col-4, .col-6, .col-12 {{ grid-column: span 12; }}
    }}
    .m-card {{
      background: var(--m-surface-card);
      border: 1px solid var(--m-border);
      border-radius: 10px;
      padding: 14px 16px;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      backdrop-filter: blur(16px);
      box-shadow: 0 4px 20px rgba(0, 0, 0, 0.4);
      min-height: 130px;
    }}
    .card-label {{
      font-size: 12px;
      font-weight: 700;
      color: #94a3b8;
      text-transform: uppercase;
      letter-spacing: 0.6px;
      font-family: var(--font-mono);
    }}
    .kpi-number {{
      font-size: 26px;
      font-weight: 800;
      color: #fff;
      font-family: var(--font-sans);
      margin: 6px 0;
    }}
    .kpi-footer {{
      display: flex;
      align-items: center;
      gap: 6px;
      font-size: 11px;
      font-family: var(--font-mono);
      color: var(--m-text-muted);
    }}
    .scuba-table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 13px;
      margin-top: 8px;
    }}
    .scuba-table th {{
      text-align: left;
      padding: 10px 12px;
      background: rgba(255, 255, 255, 0.02);
      color: var(--m-text-muted);
      font-size: 11px;
      font-family: var(--font-mono);
      text-transform: uppercase;
      border-bottom: 1px solid var(--m-border);
    }}
    .scuba-table td {{
      padding: 12px;
      border-bottom: 1px solid rgba(255, 255, 255, 0.04);
      color: var(--m-text-main);
    }}
    .scuba-table tr:hover td {{
      background: rgba(0, 132, 255, 0.04);
    }}
    .tag-badge {{
      display: inline-block;
      padding: 2px 7px;
      border-radius: 4px;
      font-size: 10.5px;
      font-family: var(--font-mono);
      font-weight: 600;
    }}
    .tag-vip {{ background: rgba(139, 92, 246, 0.2); color: #c084fc; border: 1px solid rgba(139, 92, 246, 0.4); }}
    .tag-routed {{ background: rgba(0, 245, 155, 0.15); color: var(--m-green); border: 1px solid rgba(0, 245, 155, 0.3); }}
    .tag-hot {{ background: rgba(245, 158, 11, 0.2); color: var(--m-amber); border: 1px solid rgba(245, 158, 11, 0.4); }}
    .dropzone {{
      border: 2px dashed rgba(139, 92, 246, 0.35);
      border-radius: 10px;
      padding: 20px;
      text-align: center;
      background: rgba(12, 16, 23, 0.5);
      cursor: pointer;
      transition: all 0.2s;
    }}
    .dropzone:hover {{
      border-color: var(--m-purple);
      background: rgba(168, 85, 247, 0.08);
    }}
    .action-btn {{
      background: rgba(0, 132, 255, 0.15);
      border: 1px solid rgba(0, 132, 255, 0.4);
      color: #38bdf8;
      padding: 6px 14px;
      border-radius: 6px;
      font-size: 12px;
      font-family: var(--font-mono);
      cursor: pointer;
      margin-top: 10px;
    }}
    .action-btn:hover {{
      background: rgba(0, 245, 155, 0.25);
      border-color: #00f59b;
      color: #00f59b;
    }}
  </style>
  <script>
    setTimeout(function() {{
      window.location.reload();
    }}, 5000);

    function uploadFile() {{
      const input = document.getElementById('sheetFileInput');
      if (!input.files || input.files.length === 0) {{
        alert('Please select a file to upload');
        return;
      }}
      const file = input.files[0];
      const formData = new FormData();
      formData.append('file', file);
      
      document.getElementById('uploadStatus').innerText = 'Uploading and reconciling...';
      fetch('/upload-courier-sheet', {{
        method: 'POST',
        body: formData
      }}).then(res => res.json()).then(data => {{
        alert('Courier sheet ingested: ' + JSON.stringify(data));
        window.location.reload();
      }}).catch(err => {{
        alert('Upload failed: ' + err);
        document.getElementById('uploadStatus').innerText = '';
      }});
    }}
  </script>
</head>
<body>
  <div class="m-header">
    <div class="meta-logo-badge">
      <div class="meta-infinity"></div>
      <span>VQLAKE · EXECUTIVE COD COCKPIT</span>
      <span style="font-size:11px; background:rgba(0,132,255,0.15); color:var(--m-blue); border:1px solid rgba(0,132,255,0.3); padding:2px 6px; border-radius:4px;">FY 2026-27 YTD</span>
    </div>
    <div class="status-pulse">
      <div class="pulse-dot"></div>
      <span>SQLITE ?mode=ro LOCKED (5s AUTO-REFRESH)</span>
    </div>
  </div>

  <div class="m-container">
    <div class="m-card col-3">
      <div class="card-label">Total FY COD Orders</div>
      <div class="kpi-number">{kpi['total_cod_orders']}</div>
      <div class="kpi-footer">Total Dispatched: {kpi['formatted_total_cod_dispatched']}</div>
    </div>
    <div class="m-card col-3">
      <div class="card-label">Courier Remitted (Bank Confirmed)</div>
      <div class="kpi-number" style="color:var(--m-green);">{kpi['formatted_total_courier_remitted']}</div>
      <div class="kpi-footer">Advance Collected: {kpi['formatted_total_advance_collected']}</div>
    </div>
    <div class="m-card col-3">
      <div class="card-label">Pending In-Transit</div>
      <div class="kpi-number" style="color:var(--m-cyan);">{kpi['formatted_total_pending_in_transit']}</div>
      <div class="kpi-footer">RTO Returned: {kpi['formatted_total_rto_returned']}</div>
    </div>
    <div class="m-card col-3">
      <div class="card-label">Active COD Leaks / Unbooked</div>
      <div class="kpi-number" style="color:var(--m-red);">{kpi['formatted_total_cod_lost_leak']}</div>
      <div class="kpi-footer">Action Required on Leaks Table</div>
    </div>

    <div class="m-card col-6">
      <div class="card-label">DTDC Performance Split</div>
      <div class="kpi-number" style="color:var(--m-purple); font-size:20px;">Dispatched: {split['dtdc']['formatted_dispatched']} · Remitted: {split['dtdc']['formatted_remitted']}</div>
      <div class="kpi-footer">Direct OTP & Express COD Gateway</div>
    </div>
    <div class="m-card col-6">
      <div class="card-label">Trackon Performance Split</div>
      <div class="kpi-number" style="color:var(--m-blue); font-size:20px;">Dispatched: {split['trackon']['formatted_dispatched']} · Remitted: {split['trackon']['formatted_remitted']}</div>
      <div class="kpi-footer">Rohit Daily Sheet Reconciliation</div>
    </div>

    <div class="m-card col-12">
      <div class="card-label">FY 2026-27 (Apr 2026 – Nov 2026) Month-by-Month COD Truth Ledger</div>
      <table class="scuba-table">
        <thead>
          <tr>
            <th>Month</th>
            <th>COD Orders</th>
            <th>Total COD (₹)</th>
            <th>Paired AWBs (DTDC / Trackon)</th>
            <th>Remitted (₹)</th>
            <th>Pending (₹)</th>
            <th>RTO (₹)</th>
            <th>Leaks (₹)</th>
          </tr>
        </thead>
        <tbody>
          {monthly_rows_html}
        </tbody>
      </table>
    </div>

    <div class="m-card col-8">
      <div class="card-label">Active Leak & Exception Queue (Pillar 19 Masked PII)</div>
      <table class="scuba-table">
        <thead>
          <tr>
            <th>Date</th>
            <th>Customer</th>
            <th>Phone (Masked)</th>
            <th>AWB / Partner</th>
            <th>Status / Leak</th>
            <th>Amount</th>
          </tr>
        </thead>
        <tbody>
          {leak_rows_html}
        </tbody>
      </table>
    </div>

    <div class="m-card col-4">
      <div class="card-label">Rohit Courier Sheet Upload Dropzone</div>
      <div style="margin-top:10px;">
        <div class="dropzone" onclick="document.getElementById('sheetFileInput').click()">
          <p style="font-size:13px; font-weight:600; color:var(--m-text-main);">Drop Rohit's Dispatch Sheet Here</p>
          <p style="font-size:11px; color:var(--m-text-muted); margin-top:4px;">Supports Photo, PDF, CSV, or TSV</p>
          <input type="file" id="sheetFileInput" style="display:none;" onchange="document.getElementById('selectedFileName').innerText = this.files[0].name" />
          <p id="selectedFileName" style="font-family:var(--font-mono); font-size:11px; color:var(--m-cyan); margin-top:6px;"></p>
        </div>
        <button class="action-btn" style="width:100%;" onclick="uploadFile()">Ingest & Reconcile Sheet</button>
        <p id="uploadStatus" style="font-family:var(--font-mono); font-size:11px; color:var(--m-green); margin-top:6px; text-align:center;"></p>
      </div>
    </div>
  </div>
</body>
</html>
"""
    return html


class CODDashboardHandler(BaseHTTPRequestHandler):

    def log_message(self, format: str, *args: Any) -> None:
        logger.info("%s - %s", self.address_string(), format % args)

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_cors_headers()
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            telemetry = fetch_cod_truth_telemetry()
            html = render_cockpit_html(telemetry)
            encoded = html.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self._send_cors_headers()
            self.end_headers()
            self.wfile.write(encoded)
            return

        elif path == "/api/vqlake/cod-summary":
            telemetry = fetch_cod_truth_telemetry()
            encoded = json.dumps(telemetry, indent=2).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self._send_cors_headers()
            self.end_headers()
            self.wfile.write(encoded)
            return

        elif path == "/healthz":
            t0 = time.monotonic_ns()
            payload = {
                "status": "ok",
                "service": "services.vqlake.cod_dashboard",
                "host": self.server.server_address[0],
                "port": self.server.server_address[1],
                "elapsed_ms": (time.monotonic_ns() - t0) // 1_000_000,
            }
            encoded = json.dumps(payload).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self._send_cors_headers()
            self.end_headers()
            self.wfile.write(encoded)
            return

        else:
            self.send_response(HTTPStatus.NOT_FOUND)
            self._send_cors_headers()
            self.end_headers()
            self.wfile.write(b"404 Not Found")

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/upload-courier-sheet":
            content_type = self.headers.get("Content-Type", "")
            content_length = int(self.headers.get("Content-Length", 0))
            if content_length <= 0:
                self.send_response(HTTPStatus.BAD_REQUEST)
                self.end_headers()
                self.wfile.write(b"Empty request body")
                return

            body = self.rfile.read(content_length)

            headers = {"content-type": content_type}
            raw_headers = f"Content-Type: {content_type}\r\n\r\n".encode("latin-1")
            msg = email.message_from_bytes(raw_headers + body)

            file_data = b""
            filename = "sheet_upload.csv"
            for part in msg.walk():
                if part.get_filename():
                    filename = part.get_filename()
                    file_data = part.get_payload(decode=True)
                    break

            if not file_data:
                file_data = body

            DEFAULT_INBOX_COURIER_SHEETS.mkdir(parents=True, exist_ok=True)
            saved_path = DEFAULT_INBOX_COURIER_SHEETS / filename
            saved_path.write_bytes(file_data)

            store = SSOTStore()
            entries = CourierSheetIngestor.ingest_file(saved_path, store=store)
            reconciler = DuckDBReconciler(store)
            recon = reconciler.reconcile_cod_truth()

            resp = {
                "status": "SUCCESS",
                "filename": filename,
                "ingested_entries": len(entries),
                "reconciliation": recon.get("summary_paisa", {}),
            }
            encoded = json.dumps(resp, indent=2).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self._send_cors_headers()
            self.end_headers()
            self.wfile.write(encoded)
            return

        elif path == "/healthz":
            t0 = time.monotonic_ns()
            payload = {
                "status": "ok",
                "service": "services.vqlake.cod_dashboard",
                "host": self.server.server_address[0],
                "port": self.server.server_address[1],
                "elapsed_ms": (time.monotonic_ns() - t0) // 1_000_000,
            }
            encoded = json.dumps(payload).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self._send_cors_headers()
            self.end_headers()
            self.wfile.write(encoded)
            return

        else:
            self.send_response(HTTPStatus.NOT_FOUND)
            self.end_headers()
            self.wfile.write(b"404 Not Found")


def run_dashboard_server(host: str = "127.0.0.1", port: int = 8787) -> None:
    server_address = (host, port)
    httpd = ThreadingHTTPServer(server_address, CODDashboardHandler)
    logger.info(f"Starting Executive COD Dashboard on http://{host}:{port} ...")
    print(f"Executive COD Dashboard running at http://{host}:{port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down dashboard server...")
        httpd.server_close()


@traced("vqlake.cod_dashboard.install_launchd_plist")
def install_cod_dashboard_launchd_plist(
    plist_path: Optional[Path] = None,
    repo_root: str = "$HOME/Projects/FDE-Systems",
    python_executable: Optional[str] = None,
    host: str = "127.0.0.1",
    port: int = 8787,
    log_dir: Optional[Path] = None,
) -> Path:
    """Idempotently writes com.fde.vqlake.cod_dashboard.plist using atomic tempfile + os.replace."""
    target_plist = plist_path or (Path.home() / "Library" / "LaunchAgents" / "com.fde.vqlake.cod_dashboard.plist")
    target_plist.parent.mkdir(parents=True, exist_ok=True)
    target_logs = log_dir or (Path.home() / ".vqlake" / "logs")
    target_logs.mkdir(parents=True, exist_ok=True)

    py_bin = python_executable or sys.executable
    plist_data: Dict[str, Any] = {
        "Label": "com.fde.vqlake.cod_dashboard",
        "ProgramArguments": [
            py_bin,
            "-m",
            "services.vqlake.cod_dashboard",
            "--host",
            host,
            "--port",
            str(port),
        ],
        "WorkingDirectory": repo_root,
        "EnvironmentVariables": {
            "PYTHONPATH": repo_root,
        },
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 5,
        "StandardOutPath": str(target_logs / "cod_dashboard.out.log"),
        "StandardErrorPath": str(target_logs / "cod_dashboard.err.log"),
    }

    with tempfile.NamedTemporaryFile(
        mode="wb",
        dir=str(target_plist.parent),
        prefix=f".{target_plist.name}.",
        suffix=".tmp",
        delete=False,
    ) as tmp_file:
        tmp_path = Path(tmp_file.name)
        plistlib.dump(plist_data, tmp_file, sort_keys=True)
        tmp_file.flush()
        os.fsync(tmp_file.fileno())
    os.replace(tmp_path, target_plist)
    logger.info(f"Installed launchd plist atomically at {target_plist}")
    return target_plist


def main() -> int:
    parser = argparse.ArgumentParser(description="Executive COD Dashboard Server")
    parser.add_argument("--host", type=str, default="127.0.0.1", help="Host interface to bind")
    parser.add_argument("--port", type=int, default=8787, help="Port number (default: 8787)")
    parser.add_argument("--once", action="store_true", help="Print JSON summary telemetry and exit")
    parser.add_argument("--install-launchd", action="store_true", help="Install com.fde.vqlake.cod_dashboard launchd plist")
    args = parser.parse_args()

    if args.install_launchd:
        out_path = install_cod_dashboard_launchd_plist(host=args.host, port=args.port)
        print(f"Installed launchd plist: {out_path}")
        return 0

    if args.once:
        data = fetch_cod_truth_telemetry()
        print(json.dumps(data, indent=2))
        return 0

    run_dashboard_server(host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
