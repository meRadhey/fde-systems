# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""WhatsApp Export Ingestor for FY 2026-27 historical records and Vision OCR parcel pairing.

Parses WhatsApp chat exports (_chat.txt) from:
- Business talks only (Customer order placement and payment receipts)
- VISHAL COURIER (Parcel dispatch photos, labels, and booking stickers)

Complies with:
- Python 3.11+ stdlib only
- Explicit now_utc: datetime (+00:00)
- Integer paisa arithmetic (zero float())
- mask_phone() / mask_utr() PII redaction (Pillar 19)
- Time boundary timers via time.monotonic_ns()
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

from base.trace import traced
from services.vqlake.cod_dashboard import resolve_fy_month
from services.vqlake.models import (
    OrderLineItemRecord,
    ParcelDispatchPhoto,
    WhatsAppOrderRecord,
)
from services.vqlake.ssot_store import SSOTStore
from services.vqlake.vision_ocr import (
    ParcelLabelExtractor,
    VisionOCREngine,
    inspect_payment_screenshot,
    mask_phone,
    mask_utr,
)
from services.vqlake.whatsapp_daemon import (
    DEFAULT_MEDIA_DIR,
    WhatsAppNormalizer,
)
from services.vqlake.duckdb_reconciler import DuckDBReconciler

logger = logging.getLogger("services.vqlake.whatsapp_export_ingestor")
IST = timezone(timedelta(hours=5, minutes=30))


class WhatsAppExportIngestor:
    """Deterministic parser and ingestor for historical WhatsApp export folders."""

    # Matches both iOS/macOS and Android exported line timestamps:
    # 1. [DD/MM/YY, HH:MM:SS AM/PM] Sender: Message
    # 2. DD/MM/YY, HH:MM - Sender: Message
    MSG_PATTERN = re.compile(
        r"^(?:\[(\d{1,2}/\d{1,2}/\d{2,4}),?\s+(\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AaPp][Mm])?)\]|"
        r"(\d{1,2}/\d{1,2}/\d{2,4}),?\s+(\d{1,2}:\d{2}(?:\s*[AaPp][Mm])?))\s*(?:-\s*)?([^:]+):\s*(.*)$"
    )

    ATTACHED_FILE_PATTERN = re.compile(
        r"(?:<attached:\s*([^>]+)>|([A-Za-z0-9_.\-]+\.(?:jpg|jpeg|png|webp|pdf|xls|xlsx|csv))\s+\(file attached\))",
        re.IGNORECASE,
    )

    @classmethod
    def parse_timestamp_ist(cls, date_part: str, time_part: str) -> Optional[datetime]:
        """Parses date & time in IST and converts to UTC datetime."""
        time_clean = time_part.replace("\u202f", " ").strip()
        tokens = date_part.split("/")
        if len(tokens) != 3:
            return None
        try:
            day, month, year = int(tokens[0]), int(tokens[1]), int(tokens[2])
            if year < 100:
                year += 2000
        except ValueError:
            return None

        # Try common time formats
        for fmt in ("%I:%M:%S %p", "%I:%M %p", "%H:%M:%S", "%H:%M"):
            try:
                t = datetime.strptime(time_clean, fmt).time()
                dt_ist = datetime(year, month, day, t.hour, t.minute, t.second, tzinfo=IST)
                return dt_ist.astimezone(timezone.utc)
            except ValueError:
                pass
        return None

    @classmethod
    def parse_chat_transcript(
        cls,
        chat_file: Path | str,
    ) -> List[Dict[str, Any]]:
        """Parses multi-line chat messages with timestamps, senders, attachments, and UTC datetime."""
        path = Path(chat_file)
        if not path.is_file():
            # Search for any .txt file in the directory if path is a directory
            if path.is_dir():
                candidates = list(path.glob("*.txt"))
                if not candidates:
                    return []
                path = candidates[0]
            else:
                return []

        entries: List[Dict[str, Any]] = []
        current_entry: Optional[Dict[str, Any]] = None

        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line_str = line.rstrip("\r\n")
                m = cls.MSG_PATTERN.match(line_str)
                if m:
                    if current_entry:
                        entries.append(current_entry)

                    date_part = m.group(1) or m.group(3)
                    time_part = m.group(2) or m.group(4)
                    sender = (m.group(5) or "").strip()
                    body = m.group(6) or ""

                    dt_utc = cls.parse_timestamp_ist(date_part, time_part)
                    time_iso = dt_utc.isoformat() if dt_utc else ""

                    current_entry = {
                        "date_str": date_part,
                        "time_str": time_part,
                        "dt_utc": dt_utc,
                        "time_iso": time_iso,
                        "sender": sender,
                        "lines": [body] if body else [],
                        "attachments": [],
                    }
                    # Check attachment on header line
                    att_m = cls.ATTACHED_FILE_PATTERN.search(body)
                    if att_m:
                        att_name = att_m.group(1) or att_m.group(2)
                        if att_name:
                            current_entry["attachments"].append(att_name.strip())
                else:
                    if current_entry:
                        current_entry["lines"].append(line_str)
                        att_m = cls.ATTACHED_FILE_PATTERN.search(line_str)
                        if att_m:
                            att_name = att_m.group(1) or att_m.group(2)
                            if att_name:
                                current_entry["attachments"].append(att_name.strip())

        if current_entry:
            entries.append(current_entry)

        # Assemble full text
        for e in entries:
            e["raw_text"] = "\n".join(e["lines"]).strip()

        return entries

    @classmethod
    @traced("whatsapp_export_ingestor.ingest_business_orders")
    def ingest_business_orders(
        cls,
        business_dir: Path | str,
        store: SSOTStore,
        fy_start_utc: datetime,
        fy_end_utc: datetime,
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Ingests customer orders and payment slips from Business talks only export folder."""
        start_ns = time.monotonic_ns()
        if now_utc is None:
            now_utc = datetime.now(timezone.utc)

        b_dir = Path(business_dir)
        chat_files = list(b_dir.glob("*.txt"))
        if not chat_files:
            return {"error": f"No chat txt found in {b_dir}", "order_count": 0}

        chat_file = chat_files[0]
        entries = cls.parse_chat_transcript(chat_file)

        orders_ingested = 0
        orders_enriched = 0
        orders_skipped = 0
        payments_verified = 0
        fy_orders: List[WhatsAppOrderRecord] = []
        pre_april_count = 0

        # Build existing orders index for fast dedup by phone + total_amount_paisa
        existing_orders = store.list_orders(limit=5000)
        existing_phone_total = {
            (o.phone, o.total_amount_paisa, o.timestamp_str[:10]): o.order_id
            for o in existing_orders
            if o.timestamp_str
        }
        existing_order_ids = {o.order_id for o in existing_orders}

        for item in entries:
            dt = item.get("dt_utc")
            if not dt:
                continue

            if dt < fy_start_utc:
                pre_april_count += 1
                continue
            if dt > fy_end_utc:
                continue

            raw_text = item["raw_text"]
            sender_str = item["sender"]
            time_str = item["time_iso"]
            clean_date = time_str[:10] if time_str else ""

            # Payment slip OCR check (only for order messages with attached images)
            if WhatsAppNormalizer.is_order(raw_text):
                for att in item.get("attachments", []):
                    att_path = b_dir / att
                    if att_path.is_file() and att_path.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                        slip, credit_conf = inspect_payment_screenshot(att_path, store=store)
                        if slip and credit_conf and credit_conf.credit_confirmed:
                            payments_verified += 1

            if not WhatsAppNormalizer.is_order(raw_text):
                continue

            # Deterministic order ID: WAEXP-<sha256[:16]>
            h = hashlib.sha256()
            h.update(f"{sender_str}:{time_str}:{raw_text}".encode("utf-8"))
            order_id = f"WAEXP-{h.hexdigest()[:16]}"

            # Enrich and normalize
            formatted_order, profile, missing = WhatsAppNormalizer.enrich_and_normalize(
                raw_text, sender=sender_str, store=store
            )
            if missing:
                orders_skipped += 1
                continue

            try:
                order_rec = WhatsAppNormalizer.to_order_record(
                    order_id=order_id,
                    raw_text=raw_text,
                    normalized_text=formatted_order,
                    sender=sender_str,
                    time_str=time_str,
                )
            except Exception as e:
                orders_skipped += 1
                continue
            if not order_rec:
                orders_skipped += 1
                continue

            # Dedup guard against existing live orders (e.g. SLACK-*)
            key = (order_rec.phone, order_rec.total_amount_paisa, clean_date)
            if key in existing_phone_total:
                orders_enriched += 1
                continue

            if order_rec.order_id in existing_order_ids:
                orders_enriched += 1
                continue

            try:
                store.save_order(order_rec)
                existing_order_ids.add(order_rec.order_id)
                existing_phone_total[key] = order_rec.order_id
                orders_ingested += 1
                fy_orders.append(order_rec)
            except Exception as e:
                logger.warning(f"Failed to save historical order {order_rec.order_id}: {e}")
                orders_skipped += 1

        elapsed_ms = (time.monotonic_ns() - start_ns) // 1_000_000
        return {
            "business_dir": str(b_dir),
            "total_messages_parsed": len(entries),
            "pre_april_count": pre_april_count,
            "orders_ingested": orders_ingested,
            "orders_enriched": orders_enriched,
            "orders_skipped": orders_skipped,
            "payments_verified": payments_verified,
            "elapsed_ms": elapsed_ms,
        }

    @classmethod
    def get_courier_fy_images(cls, courier_dir: Path) -> List[Path]:
        chat_files = list(courier_dir.glob("*.txt"))
        if not chat_files:
            return [p for p in courier_dir.iterdir() if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}]
        text = chat_files[0].read_text(encoding="utf-8", errors="replace")
        matches = re.findall(r"(?:\[(\d{1,2}/\d{1,2}/\d{2,4})|(\d{1,2}/\d{1,2}/\d{2,4})).*?([A-Za-z0-9_.\-]+\.(?:jpg|jpeg|png|webp))\s+\(file attached\)", text, re.I)
        seen = set()
        fy_imgs = []
        for m in matches:
            d_str = m[0] or m[1]
            img = m[2]
            tokens = d_str.split("/")
            if len(tokens) == 3:
                try:
                    y = int(tokens[2])
                    if y < 100: y += 2000
                    m_idx = int(tokens[1])
                    if y == 2026 and 4 <= m_idx <= 11:
                        p = courier_dir / img
                        if p.is_file() and p.name not in seen:
                            seen.add(p.name)
                            fy_imgs.append(p)
                except ValueError:
                    pass
        return fy_imgs

    @classmethod
    @traced("whatsapp_export_ingestor.ingest_courier_media_and_pair")
    def ingest_courier_media_and_pair(
        cls,
        courier_dir: Path | str,
        store: SSOTStore,
        media_inbox: Path = DEFAULT_MEDIA_DIR,
        max_window_hours: int = 72,
        now_utc: Optional[datetime] = None,
        max_images: Optional[int] = None,
        log_progress_interval: int = 200,
    ) -> Dict[str, Any]:
        """Copies parcel photos to media inbox, executes Vision OCR, and runs pair_parcel_photos."""
        start_ns = time.monotonic_ns()
        if now_utc is None:
            now_utc = datetime.now(timezone.utc)

        c_dir = Path(courier_dir)
        media_inbox.mkdir(parents=True, exist_ok=True)

        # Collect image files: all images in folder
        image_files = [
            p for p in c_dir.iterdir()
            if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}
        ]
        image_files.sort(key=lambda p: p.name)
        if max_images and len(image_files) > max_images:
            image_files = image_files[:max_images]

        copied_count = 0
        ocr_run_count = 0
        cached_count = 0
        photos: List[ParcelDispatchPhoto] = []

        # Load existing photos from store
        existing_photos = {p.photo_sha256: p for p in store.list_parcel_photos()}

        # 1. First pass: SHA-256 hash and atomic copy into media_inbox
        def _hash_and_stage(img_path: Path) -> Tuple[Path, str, Path]:
            file_bytes = img_path.read_bytes()
            sha = hashlib.sha256(file_bytes).hexdigest()
            target_path = media_inbox / f"{sha}{img_path.suffix.lower()}"
            if not target_path.exists():
                tmp_path = media_inbox / f"{sha}_{time.monotonic_ns()}{img_path.suffix.lower()}.tmp"
                try:
                    with open(img_path, "rb") as sf, open(tmp_path, "wb") as df:
                        data = sf.read()
                        df.write(data)
                        df.flush()
                        os.fsync(df.fileno())
                    os.replace(tmp_path, target_path)
                except Exception:
                    if tmp_path.exists():
                        try:
                            tmp_path.unlink()
                        except Exception:
                            pass
                    if not target_path.exists():
                        raise
            return img_path, sha, target_path

        with ThreadPoolExecutor(max_workers=8) as ex:
            staged = list(ex.map(_hash_and_stage, image_files))

        copied_count = len(staged)

        # 2. Separate into cached vs unindexed needing OCR
        unindexed: List[Tuple[Path, str, Path]] = []
        for img_path, sha, target_path in staged:
            if sha in existing_photos:
                photos.append(existing_photos[sha])
                cached_count += 1
            else:
                unindexed.append((img_path, sha, target_path))

        # 3. Multi-threaded Vision OCR runner for unindexed
        def _ocr_single(item: Tuple[Path, str, Path]) -> ParcelDispatchPhoto:
            _, sha, target_path = item
            lines = VisionOCREngine.recognize_text(target_path)
            parsed = ParcelLabelExtractor.parse_parcel_lines(lines)
            return ParcelDispatchPhoto(
                photo_sha256=sha,
                group_name="VISHAL COURIER",
                capture_stage=parsed["capture_stage"],
                customer_name=parsed["customer_name"],
                phone=parsed["phone"],
                pincode=parsed["pincode"],
                courier_partner=parsed["courier_partner"],
                awb_number=parsed["awb_number"],
                cod_amount_paisa=parsed["cod_amount_paisa"],
                raw_ocr_text=parsed["raw_ocr_text"],
                ingested_at=now_utc.isoformat(),
            )

        if unindexed:
            logger.info("Starting Vision OCR over %d unindexed images...", len(unindexed))
            with ThreadPoolExecutor(max_workers=8) as ex:
                new_photos = []
                for idx, photo_obj in enumerate(ex.map(_ocr_single, unindexed), start=1):
                    store.save_parcel_photo(photo_obj)
                    existing_photos[photo_obj.photo_sha256] = photo_obj
                    photos.append(photo_obj)
                    new_photos.append(photo_obj)
                    ocr_run_count += 1
                    if idx % log_progress_interval == 0 or idx == len(unindexed):
                        masked_p = mask_phone(photo_obj.phone)
                        logger.info(
                            "OCR progress: %d/%d (%0.1f%%) | latest phone=%s stage=%s courier=%s awb=%s",
                            idx,
                            len(unindexed),
                            (idx / len(unindexed)) * 100,
                            masked_p,
                            photo_obj.capture_stage,
                            photo_obj.courier_partner,
                            photo_obj.awb_number or "N/A",
                        )

        # Execute pairing
        paired = ParcelLabelExtractor.pair_parcel_photos(
            photos, store=store, max_window_hours=max_window_hours
        )

        elapsed_ms = (time.monotonic_ns() - start_ns) // 1_000_000
        return {
            "courier_dir": str(c_dir),
            "media_files_found": len(image_files),
            "copied_count": copied_count,
            "ocr_run_count": ocr_run_count,
            "cached_count": cached_count,
            "paired_parcels_count": len(paired),
            "paired_details": paired,
            "elapsed_ms": elapsed_ms,
        }

    @classmethod
    def get_monthly_cod_truth_table(
        cls,
        store: SSOTStore,
        fy_start_str: str = "2026-04",
        fy_end_str: str = "2026-11",
    ) -> List[Dict[str, Any]]:
        """Generates exact month-by-month (2026-04 through 2026-11) COD metrics table."""
        orders = store.list_orders(limit=5000)

        # Generate months list
        months = ["2026-04", "2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]
        monthly_data = {
            m: {
                "month": m,
                "order_count": 0,
                "cod_orders_count": 0,
                "total_cod_paisa": 0,
                "advance_paisa": 0,
                "dtdc_paired_count": 0,
                "trackon_paired_count": 0,
                "remitted_paisa": 0,
                "pending_paisa": 0,
                "rto_paisa": 0,
                "leak_paisa": 0,
            }
            for m in months
        }

        for o in orders:
            # Determine month via resolve_fy_month for 100% parity
            ts = o.timestamp_str or ""
            oid = o.order_id or ""
            ym = resolve_fy_month(ts, oid)
            if ym not in monthly_data:
                continue

            entry = monthly_data[ym]
            entry["order_count"] += 1

            if o.payment_mode == "COD":
                entry["cod_orders_count"] += 1
                adv = o.advance_amount_paisa or 0
                paid_adv = o.paid_amount_paisa or 0
                adv_coll = max(adv, paid_adv)
                entry["advance_paisa"] += adv_coll

                expected_cod = o.total_amount_paisa - adv_coll
                if expected_cod > 0:
                    entry["total_cod_paisa"] += expected_cod

                # Check courier pairing
                cp = (getattr(o, "courier_partner", "") or "").upper()
                awb = getattr(o, "awb_number", "") or ""
                if awb:
                    if "DTDC" in cp:
                        entry["dtdc_paired_count"] += 1
                    elif "TRACKON" in cp:
                        entry["trackon_paired_count"] += 1

                # Check remittance, rto, leak
                remitted = getattr(o, "cod_remitted_paisa", 0) or 0
                shipment_status = getattr(o, "shipment_status", "PENDING_DISPATCH")

                if shipment_status == "RTO":
                    entry["rto_paisa"] += expected_cod
                elif shipment_status in ("ON_FLOOR_UNBOOKED", "COD_LOST"):
                    entry["leak_paisa"] += (expected_cod - remitted)
                elif remitted >= expected_cod and expected_cod > 0:
                    entry["remitted_paisa"] += remitted
                else:
                    entry["remitted_paisa"] += remitted
                    entry["pending_paisa"] += max(expected_cod - remitted, 0)

        return [monthly_data[m] for m in months]


def main() -> int:
    parser = argparse.ArgumentParser(description="WhatsApp Export Ingestor CLI")
    parser.add_argument("--business-dir", type=str, default="", help="Path to Business talks only export folder")
    parser.add_argument("--courier-dir", type=str, default="", help="Path to VISHAL COURIER export folder")
    parser.add_argument("--courier-media-only", action="store_true", help="Only run courier media indexing and pairing")
    parser.add_argument("--fy-start", type=str, default="2026-04-01", help="FY Start date YYYY-MM-DD")
    parser.add_argument("--fy-end", type=str, default="2026-11-30", help="FY End date YYYY-MM-DD")
    args = parser.parse_args()

    store = SSOTStore()

    if args.courier_media_only:
        courier_path = args.courier_dir or os.path.expanduser("~/Downloads/WhatsApp Chat with VISHAL COURIER")
        print(f"=== BATCH VISHAL COURIER MEDIA INDEXING & PAIRING ===")
        print(f"Directory: {courier_path}")
        c_res = WhatsAppExportIngestor.ingest_courier_media_and_pair(
            courier_dir=courier_path,
            store=store,
            log_progress_interval=200,
        )
        print("\n--- VISHAL COURIER MEDIA PAIRING RESULT ---")
        print(json.dumps({k: v for k, v in c_res.items() if k != "paired_details"}, indent=2))

        # Reconcile COD truth
        reconciler = DuckDBReconciler(store)
        recon = reconciler.reconcile_cod_truth()
        print("\n--- COD TRUTH RECONCILIATION ---")
        print(json.dumps(recon.get("summary_paisa", {}), indent=2))

        # Monthly table
        monthly = WhatsAppExportIngestor.get_monthly_cod_truth_table(store)
        print("\n--- FY 2026-27 MONTH-BY-MONTH COD TRUTH TABLE ---")
        print(f"{'Month':<10} | {'Orders':<8} | {'COD Orders':<10} | {'Total COD (₹)':<14} | {'Advance (₹)':<12} | {'DTDC':<6} | {'Trackon':<8} | {'Remitted (₹)':<14} | {'Pending (₹)':<12} | {'RTO (₹)':<10} | {'Leaks (₹)':<10}")
        print("-" * 130)
        for row in monthly:
            print(
                f"{row['month']:<10} | "
                f"{row['order_count']:<8} | "
                f"{row['cod_orders_count']:<10} | "
                f"{row['total_cod_paisa'] // 100:<14} | "
                f"{row['advance_paisa'] // 100:<12} | "
                f"{row['dtdc_paired_count']:<6} | "
                f"{row['trackon_paired_count']:<8} | "
                f"{row['remitted_paisa'] // 100:<14} | "
                f"{row['pending_paisa'] // 100:<12} | "
                f"{row['rto_paisa'] // 100:<10} | "
                f"{row['leak_paisa'] // 100:<10}"
            )
        return 0

    if not args.business_dir or not args.courier_dir:
        parser.error("--business-dir and --courier-dir are required unless --courier-media-only is set")

    fy_start_dt = datetime.strptime(f"{args.fy_start}T00:00:00", "%Y-%m-%dT%H:%M:%S").replace(tzinfo=IST).astimezone(timezone.utc)
    fy_end_dt = datetime.strptime(f"{args.fy_end}T23:59:59", "%Y-%m-%dT%H:%M:%S").replace(tzinfo=IST).astimezone(timezone.utc)

    print(f"=== WHATSAPP EXPORT INGESTION START ===")
    print(f"FY Window UTC: {fy_start_dt.isoformat()} -> {fy_end_dt.isoformat()}")

    # 1. Ingest Business orders
    b_res = WhatsAppExportIngestor.ingest_business_orders(
        business_dir=args.business_dir,
        store=store,
        fy_start_utc=fy_start_dt,
        fy_end_utc=fy_end_dt,
    )
    print("\n--- BUSINESS TALKS ONLY INGESTION RESULT ---")
    print(json.dumps(b_res, indent=2))

    # 2. Ingest Courier media & pair
    c_res = WhatsAppExportIngestor.ingest_courier_media_and_pair(
        courier_dir=args.courier_dir,
        store=store,
    )
    print("\n--- VISHAL COURIER MEDIA PAIRING RESULT ---")
    print(json.dumps({k: v for k, v in c_res.items() if k != "paired_details"}, indent=2))

    # 3. Reconcile COD truth
    reconciler = DuckDBReconciler(store)
    recon = reconciler.reconcile_cod_truth()
    print("\n--- COD TRUTH RECONCILIATION ---")
    print(json.dumps(recon.get("summary_paisa", {}), indent=2))

    # 4. Month-by-month table
    monthly = WhatsAppExportIngestor.get_monthly_cod_truth_table(store)
    print("\n--- FY 2026-27 MONTH-BY-MONTH COD TRUTH TABLE ---")
    print(f"{'Month':<10} | {'Orders':<8} | {'COD Orders':<10} | {'Total COD (₹)':<14} | {'Advance (₹)':<12} | {'DTDC':<6} | {'Trackon':<8} | {'Remitted (₹)':<14} | {'Pending (₹)':<12} | {'RTO (₹)':<10} | {'Leaks (₹)':<10}")
    print("-" * 130)
    for row in monthly:
        print(
            f"{row['month']:<10} | "
            f"{row['order_count']:<8} | "
            f"{row['cod_orders_count']:<10} | "
            f"{row['total_cod_paisa'] // 100:<14} | "
            f"{row['advance_paisa'] // 100:<12} | "
            f"{row['dtdc_paired_count']:<6} | "
            f"{row['trackon_paired_count']:<8} | "
            f"{row['remitted_paisa'] // 100:<14} | "
            f"{row['pending_paisa'] // 100:<12} | "
            f"{row['rto_paisa'] // 100:<10} | "
            f"{row['leak_paisa'] // 100:<10}"
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
