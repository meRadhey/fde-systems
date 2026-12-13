"""services.citadel.aggregator: Read-only (?mode=ro) Iron Triangle aggregator."""

from __future__ import annotations

import os
import sqlite3
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional

from base.memory_bank import MemoryBank
from services.citadel.slo_budget import CitadelSLOBudgetEnforcer

DEFAULT_SERVICE_DBS: Dict[str, Path] = {
    "vqlake": Path(os.path.expanduser("~/.vqlake/vqlake_orders.db")),
    "botmart": Path(os.path.expanduser("~/.botmart/botmart.db")),
    "portfolio": Path(os.path.expanduser("~/.portfolio/portfolio.db")),
    "idfc_dispute": Path(os.path.expanduser("~/.idfc_dispute/disputes.db")),
    "life_ops": Path(os.path.expanduser("~/.life_ops/life_ops.db")),
}


def probe_sqlite_readonly(db_path: Path) -> Dict[str, object]:
    """Probes a SQLite DB strictly via ?mode=ro URI; marks missing DBs as NO_DATA (Exit 1)."""
    if not db_path.exists():
        return {"status": "NO_DATA", "exit_code": 1, "tables": 0, "readonly_uri": True}
    uri = f"file:{db_path.resolve()}?mode=ro"
    is_readonly_uri = "?mode=ro" in uri
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
            ).fetchone()
            tables = int(row[0]) if row else 0
            return {
                "status": "OK",
                "exit_code": 0,
                "tables": tables,
                "readonly_uri": is_readonly_uri,
            }
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return {
            "status": f"ERROR:{exc}",
            "exit_code": 1,
            "tables": 0,
            "readonly_uri": is_readonly_uri,
        }


def _collect_tier1_slo_summary(services_root: Optional[Path] = None) -> Dict[str, object]:
    """Reads Tier-1 slo.json specs read-only across botmart, citadel, life_ops, and portfolio."""
    import json

    root = services_root or (Path(__file__).resolve().parents[1])
    tier1_services = ("botmart", "citadel", "life_ops", "portfolio")
    results: Dict[str, Dict[str, object]] = {}
    all_valid = True
    for svc in tier1_services:
        slo_path = root / svc / "slo.json"
        if not slo_path.is_file():
            results[svc] = {"valid": False, "reason": "missing_slo_json"}
            all_valid = False
            continue
        try:
            payload = json.loads(slo_path.read_text(encoding="utf-8"))
            slo_list = next(
                (payload.get(k) for k in ("slos", "slo_targets", "targets") if isinstance(payload.get(k), list)),
                None,
            )
            valid = isinstance(payload, dict) and bool(payload.get("service")) and slo_list is not None
            results[svc] = {"valid": valid, "slo_count": len(slo_list) if slo_list is not None else 0}
            if not valid:
                all_valid = False
        except Exception:
            results[svc] = {"valid": False, "reason": "invalid_json"}
            all_valid = False
    return {
        "compliant": all_valid,
        "exit_code": 0 if all_valid else 1,
        "services": results,
    }


def collect_iron_triangle(
    service_dbs: Optional[Dict[str, Path]] = None,
    memory_db_path: Optional[Path] = None,
    cost_usd: Decimal = Decimal("0.000000"),
    *,
    slo_enforcer: Optional[CitadelSLOBudgetEnforcer] = None,
    elapsed_ms_override: Optional[Decimal] = None,
    tier1_services_root: Optional[Path] = None,
) -> Dict[str, object]:
    """Collects deterministic Iron Triangle snapshot across all services."""
    t0 = time.monotonic()
    dbs = service_dbs or DEFAULT_SERVICE_DBS
    probes: Dict[str, Dict[str, object]] = {}
    failed_services: List[str] = []
    enforcer = slo_enforcer if slo_enforcer is not None else CitadelSLOBudgetEnforcer()

    for svc, path in sorted(dbs.items()):
        res = probe_sqlite_readonly(path)
        probes[svc] = res
        enforcer.record_readonly_uri_compliance(bool(res.get("readonly_uri", True)))
        if res["exit_code"] != 0:
            failed_services.append(svc)

    mem_hits: List[Dict[str, object]] = []
    if memory_db_path is None or memory_db_path.exists():
        bank = MemoryBank(memory_db_path)
        mem_hits = bank.search_memories("citadel OR paisa OR slo", limit=5)

    elapsed_ms = (
        elapsed_ms_override
        if elapsed_ms_override is not None
        else Decimal(str(round((time.monotonic() - t0) * 1000.0, 3)))
    )
    enforcer.record_digest_latency(elapsed_ms)
    slo_report = enforcer.evaluate()
    tier1_slo_summary = _collect_tier1_slo_summary(tier1_services_root)

    now = datetime.now(timezone.utc)
    return {
        "timestamp_utc": now.isoformat(),
        "day": now.strftime("%A"),
        "probes": probes,
        "failed_services": failed_services,
        "memory_hits": len(mem_hits),
        "cost_usd_str": f"{Decimal(cost_usd):.6f}",
        "slo_report": slo_report.model_dump(mode="json"),
        "tier1_slo_summary": tier1_slo_summary,
        "exit_code": 1 if (failed_services or not slo_report.compliant or not tier1_slo_summary["compliant"]) else 0,
    }
