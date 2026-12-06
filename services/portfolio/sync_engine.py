import fcntl
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Google Canonical IndMoney Wealth Sync & Snapshot Engine."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from pydantic import BaseModel

from base.locks import file_lock
from services.portfolio.cio_market_pillars import (
    CIOMarketAssessment,
    DeterministicMarketSyncEngine,
    InternalBookSyncPillar,
)
from services.portfolio.cio_valves import (
    CorporateActionType,
    CounterpartyCapReport,
    CurrencyExposureReport,
    LiquidityTier,
    LiquidityWaterfallReport,
    LotDisposalReceipt,
    SettlementJournal,
    TaxLot,
    apply_corporate_action,
    create_t_plus_1_journal,
    deplete_tax_lots_fifo,
    evaluate_counterparty_caps,
    evaluate_currency_exposure,
    evaluate_liquidity_waterfall,
    quantize_for_asset,
    settle_journal_t_plus_1,
)
from services.portfolio.groww_bridge import normalize_groww_holding
from services.portfolio.kite_bridge import normalize_kite_holding
from services.portfolio.models import (
    AssetClass,
    HoldingItem,
    PortfolioSnapshot,
    quantize_money,
)
from services.portfolio.valuation_engine import build_portfolio_snapshot

_GENESIS_HASH = "0" * 64
_LIQUID_MF_KEYWORDS = ("LIQUID", "OVERNIGHT", "MONEY MARKET", "TREASURY")


def _json_decimal_default(obj: Any) -> str:
    if isinstance(obj, Decimal):
        return str(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


class CIORiskEvaluation(BaseModel):
    """Combined CIO risk gate evaluation across counterparty, FX, and liquidity valves."""

    snapshot_id: str
    account_id: str
    counterparty_caps: CounterpartyCapReport
    currency_exposure: CurrencyExposureReport
    liquidity_waterfall: LiquidityWaterfallReport
    all_valves_passed: bool


class ReconciledBrokerResult(BaseModel):
    """Deterministic multi-broker ISIN/symbol reconciliation result without double-counting."""

    holdings: List[HoldingItem]
    duplicates_eliminated: int
    source_counts: Dict[str, int]
    dedup_keys: List[str]
    conflicts: List[Dict[str, Any]]

_MIGRATABLE_STATE_FILES = (
    "portfolio_snapshots.json",
    "unified_portfolio_snapshot.json",
    "groww_holdings.json",
)


def _is_dir_writable(path: Path) -> bool:
    """Returns True if directory exists (or can be created) and accepts file writes."""
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    if not path.is_dir() or not os.access(path, os.W_OK):
        return False
    probe = path / f".fde_write_probe_{os.getpid()}"
    try:
        with open(probe, "w", encoding="utf-8") as handle:
            handle.write("")
        return True
    except OSError:
        return False
    finally:
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            pass


def resolve_writable_state_dir(repo_state_dir: Path | None = None) -> Path:
    """Resolves a writable portfolio state dir, migrating snapshots on read-only fallback."""
    env_dir = (os.environ.get("FDE_PORTFOLIO_STATE_DIR") or "").strip()
    if env_dir:
        target = Path(env_dir).expanduser()
        target.mkdir(parents=True, exist_ok=True)
        return target

    source_dir = (
        Path(repo_state_dir)
        if repo_state_dir is not None
        else Path(__file__).resolve().parent / ".state"
    )
    if _is_dir_writable(source_dir):
        return source_dir

    fallback_dir = Path.home() / ".fde_state" / "portfolio"
    fallback_dir.mkdir(parents=True, exist_ok=True)
    for filename in _MIGRATABLE_STATE_FILES:
        src_file = source_dir / filename
        dst_file = fallback_dir / filename
        if src_file.is_file() and not dst_file.exists():
            try:
                shutil.copy2(src_file, dst_file)
            except OSError as exc:
                logging.getLogger(__name__).warning(
                    "Failed to copy %s to fallback state dir %s: %s",
                    src_file,
                    fallback_dir,
                    exc,
                )
    return fallback_dir


class IndMoneySyncEngine:
    """Manages idempotent wealth synchronization and local persistent caching."""

    def __init__(self, storage_dir: Optional[str | Path] = None):
        if storage_dir is None:
            self.storage_dir = resolve_writable_state_dir()
        else:
            self.storage_dir = Path(storage_dir)
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.snapshots_file = self.storage_dir / "portfolio_snapshots.json"
        self.tax_lots_file = self.storage_dir / "tax_lots.json"
        self.journals_file = self.storage_dir / "settlement_journals.json"
        self.audit_log_file = self.storage_dir / "portfolio_audit_log.jsonl"
        self.lock_file = self.storage_dir / "portfolio_sync.lock"

    @staticmethod
    def _parse_strict_decimal(
        raw_holding: Dict[str, Any],
        keys: Sequence[str],
        field_name: str,
        allow_zero: bool = False,
    ) -> Decimal:
        """Strictly parses a required numeric field into quantized Decimal; fails closed."""
        raw_val: Any = None
        for key in keys:
            if key in raw_holding and raw_holding[key] is not None:
                raw_val = raw_holding[key]
                break
        if raw_val is None or isinstance(raw_val, bool):
            raise ValueError(f"Missing or invalid {field_name} in raw holding")
        if isinstance(raw_val, str) and not raw_val.strip():
            raise ValueError(f"Missing or empty {field_name} in raw holding")
        try:
            dec_val = raw_val if isinstance(raw_val, Decimal) else Decimal(str(raw_val).strip())
        except InvalidOperation as exc:
            raise ValueError(f"Invalid numeric {field_name} in raw holding: {raw_val!r}") from exc
        if not dec_val.is_finite():
            raise ValueError(f"Non-finite {field_name} in raw holding: {raw_val!r}")
        if allow_zero:
            if dec_val < Decimal("0"):
                raise ValueError(f"Negative {field_name} not allowed: {dec_val}")
        else:
            if dec_val <= Decimal("0"):
                raise ValueError(f"{field_name} must be strictly positive, got {dec_val}")
        quantized = quantize_money(dec_val)
        if not allow_zero and quantized <= Decimal("0"):
            raise ValueError(f"{field_name} must be strictly positive after quantization, got {dec_val}")
        return quantized

    def normalize_indmoney_holding(self, raw_holding: Dict[str, Any]) -> HoldingItem:
        """Converts raw INDmoney API holding dictionary into canonical HoldingItem."""
        raw_sym = raw_holding.get("symbol") or raw_holding.get("ind_key")
        if not raw_sym or not str(raw_sym).strip():
            raise ValueError("Missing symbol/ind_key in raw holding")
        symbol = str(raw_sym).strip().upper()
        name = str(raw_holding.get("name") or raw_holding.get("instrument_name") or symbol)

        # Map raw asset types to AssetClass enum
        raw_type = str(raw_holding.get("asset_type") or raw_holding.get("asset_class") or "IND_STOCK").upper()
        type_mapping = {
            "IND_STOCK": AssetClass.IND_STOCK,
            "INDIAN_STOCK": AssetClass.IND_STOCK,
            "EQUITY": AssetClass.IND_STOCK,
            "MUTUAL_FUND": AssetClass.MUTUAL_FUND,
            "MF": AssetClass.MUTUAL_FUND,
            "US_STOCK": AssetClass.US_STOCK,
            "EPF": AssetClass.EPF,
            "NPS": AssetClass.NPS,
            "FIXED_DEPOSIT": AssetClass.FIXED_DEPOSIT,
            "FD": AssetClass.FIXED_DEPOSIT,
            "COMMODITY": AssetClass.COMMODITY,
            "GOLD": AssetClass.COMMODITY,
            "CASH": AssetClass.CASH,
            "LIABILITY": AssetClass.LIABILITY,
        }
        asset_class = type_mapping.get(raw_type, AssetClass.IND_STOCK)

        units = self._parse_strict_decimal(
            raw_holding, ("units", "quantity"), "units", allow_zero=False
        )
        avg_price = self._parse_strict_decimal(
            raw_holding, ("avg_price", "buy_price"), "avg_price", allow_zero=False
        )
        current_price = self._parse_strict_decimal(
            raw_holding, ("current_price", "ltp"), "current_price", allow_zero=True
        )
        invested_value = quantize_money(units * avg_price)
        current_value = quantize_money(units * current_price)
        unrealized_pnl = quantize_money(current_value - invested_value)
        unrealized_pnl_pct = (
            quantize_money((unrealized_pnl / invested_value) * Decimal("100.00"))
            if invested_value > Decimal("0.00")
            else quantize_money(0)
        )
        raw_day_change = raw_holding.get("day_change")
        raw_day_pct = raw_holding.get("day_change_pct")
        if isinstance(raw_day_change, bool) or isinstance(raw_day_pct, bool):
            raise ValueError("Boolean value forbidden for day_change/day_change_pct")
        if raw_day_change is None or (isinstance(raw_day_change, str) and not raw_day_change.strip()):
            day_change = Decimal("0.00")
        else:
            day_change = quantize_money(raw_day_change)
        if raw_day_pct is None or (isinstance(raw_day_pct, str) and not raw_day_pct.strip()):
            day_change_pct = Decimal("0.00")
        else:
            day_change_pct = quantize_money(raw_day_pct)

        holding_id = str(raw_holding.get("holding_id") or f"HOLD-{symbol}-{units}")

        return HoldingItem(
            holding_id=holding_id,
            symbol=symbol,
            name=name,
            asset_class=asset_class,
            units=units,
            avg_price=avg_price,
            current_price=current_price,
            invested_value=invested_value,
            current_value=current_value,
            unrealized_pnl=unrealized_pnl,
            unrealized_pnl_pct=unrealized_pnl_pct,
            day_change=day_change,
            day_change_pct=day_change_pct,
            currency=str(raw_holding.get("currency", "INR")),
            exchange=raw_holding.get("exchange"),
            sector=raw_holding.get("sector"),
        )

    def sync_from_payload(
        self,
        account_id: str,
        raw_holdings: List[Dict[str, Any]],
        snapshot_id: Optional[str] = None,
        liabilities: Decimal | int | str = Decimal("0.00"),
    ) -> PortfolioSnapshot:
        """Ingests raw holdings, normalizes them, and builds a verified PortfolioSnapshot."""
        holdings = [self.normalize_indmoney_holding(h) for h in raw_holdings]
        if not snapshot_id:
            # Deterministic snapshot ID based on content
            content_sig = f"{account_id}-{len(holdings)}-{sum(h.current_value for h in holdings)}"
            h_hash = hashlib.sha256(content_sig.encode("utf-8")).hexdigest()[:8].upper()
            snapshot_id = f"SNAP-{account_id}-{h_hash}"

        snapshot = build_portfolio_snapshot(
            account_id=account_id,
            snapshot_id=snapshot_id,
            holdings=holdings,
            liabilities=quantize_money(liabilities),
        )

        self._persist_snapshot(snapshot)
        return snapshot

    def _read_json_list_locked(self, path: Path) -> List[Dict[str, Any]]:
        """Reads a JSON list from disk, quarantining corrupt payloads under POSIX lock."""
        if not path.is_file():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)
            if not isinstance(data, list):
                raise ValueError(f"JSON file root is not a list: {path}")
            return data
        except Exception as exc:
            corrupt_path = path.with_suffix(f".corrupt.{int(time.time())}.json")
            shutil.move(str(path), str(corrupt_path))
            logging.getLogger(__name__).warning(
                "Quarantined corrupt JSON file to %s: %s", corrupt_path, exc
            )
            raise RuntimeError(
                f"Corrupt JSON file quarantined to {corrupt_path}: {exc}"
            ) from exc

    def _write_json_list_locked(self, path: Path, rows: List[Dict[str, Any]]) -> None:
        """Writes a JSON list atomically via temp file + os.replace under POSIX lock."""
        temp_path = path.with_suffix(".tmp")
        temp_path.write_text(
            json.dumps(rows, indent=2, default=_json_decimal_default),
            encoding="utf-8",
        )
        os.replace(temp_path, path)

    @staticmethod
    def _compute_audit_entry_hash(
        seq: int,
        timestamp: str,
        event_type: str,
        payload: Dict[str, Any],
        prev_hash: str,
    ) -> str:
        canonical = json.dumps(
            {
                "seq": seq,
                "timestamp": timestamp,
                "event_type": event_type,
                "payload": payload,
                "prev_hash": prev_hash,
            },
            sort_keys=True,
            separators=(",", ":"),
            default=_json_decimal_default,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _append_audit_entry_locked(
        self,
        event_type: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Appends a SHA-256 hash-chained audit entry to portfolio_audit_log.jsonl under atomic POSIX file lock."""
        self.audit_log_file.parent.mkdir(parents=True, exist_ok=True)
        with open(self.audit_log_file, "a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                handle.seek(0)
                content = handle.read()
                lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
                seq = 1
                prev_hash = _GENESIS_HASH
                if lines:
                    last_entry = json.loads(lines[-1], parse_float=Decimal)
                    seq = int(last_entry["seq"]) + 1
                    prev_hash = str(last_entry["entry_hash"])

                ts = datetime.now(timezone.utc).isoformat()
                entry_hash = self._compute_audit_entry_hash(seq, ts, event_type, payload, prev_hash)
                record = {
                    "seq": seq,
                    "timestamp": ts,
                    "event_type": event_type,
                    "payload": payload,
                    "prev_hash": prev_hash,
                    "entry_hash": entry_hash,
                }
                handle.seek(0, os.SEEK_END)
                handle.write(
                    json.dumps(record, sort_keys=True, default=_json_decimal_default) + "\n"
                )
                handle.flush()
                os.fsync(handle.fileno())
                return record
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def verify_audit_log(self) -> Tuple[bool, int, Optional[str]]:
        """Verifies SHA-256 hash-chain integrity of portfolio_audit_log.jsonl."""
        with file_lock(str(self.lock_file)):
            if not self.audit_log_file.is_file():
                return True, 0, None
            lines = [
                ln.strip()
                for ln in self.audit_log_file.read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            expected_prev = _GENESIS_HASH
            for idx, line in enumerate(lines, start=1):
                try:
                    entry = json.loads(line, parse_float=Decimal)
                except Exception as exc:
                    return False, idx, f"Invalid JSON at line {idx}: {exc}"
                if entry.get("seq") != idx:
                    return False, idx, f"Sequence mismatch at line {idx}: got {entry.get('seq')}"
                if entry.get("prev_hash") != expected_prev:
                    return False, idx, f"prev_hash mismatch at seq {idx}"
                recomputed = self._compute_audit_entry_hash(
                    seq=int(entry["seq"]),
                    timestamp=str(entry["timestamp"]),
                    event_type=str(entry["event_type"]),
                    payload=dict(entry["payload"]),
                    prev_hash=str(entry["prev_hash"]),
                )
                if entry.get("entry_hash") != recomputed:
                    return False, idx, f"entry_hash tamper detected at seq {idx}"
                expected_prev = recomputed
            return True, len(lines), None

    def assert_audit_log_valid(self) -> int:
        """Fail-closed audit log verification: raises ValueError if hash chain is broken."""
        ok, count, reason = self.verify_audit_log()
        if not ok:
            raise ValueError(f"Audit log integrity breach at entry {count}: {reason}")
        return count

    def _persist_snapshot(self, snapshot: PortfolioSnapshot) -> None:
        """Persists snapshot to disk atomically under a single-writer POSIX file lock."""
        with file_lock(str(self.lock_file)):
            existing = self._read_json_list_locked(self.snapshots_file)
            # Deduplicate by snapshot_id
            filtered = [s for s in existing if s.get("snapshot_id") != snapshot.snapshot_id]
            # Serialize snapshot using Pydantic V2 model_dump(mode="json")
            filtered.append(snapshot.model_dump(mode="json"))
            self._write_json_list_locked(self.snapshots_file, filtered)
            self._append_audit_entry_locked(
                event_type="SNAPSHOT_PERSISTED",
                payload={
                    "snapshot_id": snapshot.snapshot_id,
                    "account_id": snapshot.account_id,
                    "total_networth": str(snapshot.total_networth),
                    "holding_count": len(snapshot.holdings),
                },
            )

    @staticmethod
    def _normalize_utc(dt: datetime) -> datetime:
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def is_snapshot_stale(
        self,
        snapshot: PortfolioSnapshot,
        ttl_seconds: int = 86400,
        now: Optional[datetime] = None,
    ) -> bool:
        """Returns True if snapshot age exceeds ttl_seconds."""
        if ttl_seconds <= 0:
            raise ValueError(f"ttl_seconds must be strictly positive, got {ttl_seconds}")
        ref_now = self._normalize_utc(now or datetime.now(timezone.utc))
        snap_ts = self._normalize_utc(snapshot.timestamp)
        return (ref_now - snap_ts) > timedelta(seconds=ttl_seconds)

    def assert_snapshot_fresh(
        self,
        snapshot: PortfolioSnapshot,
        ttl_seconds: int = 86400,
        now: Optional[datetime] = None,
    ) -> None:
        """Fail-closed snapshot TTL check: raises ValueError when snapshot is stale."""
        if self.is_snapshot_stale(snapshot, ttl_seconds=ttl_seconds, now=now):
            raise ValueError(
                f"Stale portfolio snapshot {snapshot.snapshot_id}: "
                f"timestamp={snapshot.timestamp.isoformat()} exceeds ttl={ttl_seconds}s"
            )

    def load_latest_snapshot(
        self,
        account_id: Optional[str] = None,
        max_age_seconds: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> Optional[PortfolioSnapshot]:
        """Loads most recent snapshot for an account under a POSIX lock."""
        with file_lock(str(self.lock_file)):
            data = self._read_json_list_locked(self.snapshots_file)
            if not data:
                return None
            try:
                if account_id:
                    matches = [s for s in data if s.get("account_id") == account_id]
                    if not matches:
                        return None
                    snap = PortfolioSnapshot(**matches[-1])
                else:
                    snap = PortfolioSnapshot(**data[-1])
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "Failed to load latest snapshot from %s: %s", self.snapshots_file, exc
                )
                raise RuntimeError(
                    f"Corrupt snapshot file at {self.snapshots_file}: {exc}"
                ) from exc
        if max_age_seconds is not None:
            self.assert_snapshot_fresh(snap, ttl_seconds=max_age_seconds, now=now)
        return snap

    def record_buy_lot(
        self,
        lot_id: str,
        instrument_id: str,
        trade_date: date,
        settlement_date: date,
        quantity: Decimal | int | str,
        cost_basis_per_unit: Decimal | int | str,
        currency: str = "INR",
        precision: int = 2,
    ) -> Tuple[TaxLot, SettlementJournal]:
        """Creates and persists a buy TaxLot and T+1 SettlementJournal under file_lock."""
        qty = quantize_for_asset(quantity, precision)
        basis = quantize_for_asset(cost_basis_per_unit, 4)
        total_amount = Decimal(str(quantity)) * Decimal(str(cost_basis_per_unit))
        lot = TaxLot(
            lot_id=lot_id,
            instrument_id=instrument_id,
            open_date=trade_date,
            original_quantity=qty,
            remaining_quantity=qty,
            cost_basis_per_unit=basis,
            currency=currency,
            precision=precision,
        )
        journal = create_t_plus_1_journal(
            journal_id=f"JRN-BUY-{lot_id}",
            trade_date=trade_date,
            settlement_date=settlement_date,
            asset_account=f"ASSET_{instrument_id}",
            amount=total_amount,
            currency=currency,
        )
        with file_lock(str(self.lock_file)):
            lot_rows = self._read_json_list_locked(self.tax_lots_file)
            lot_rows = [r for r in lot_rows if r.get("lot_id") != lot.lot_id]
            lot_rows.append(lot.model_dump(mode="json"))
            self._write_json_list_locked(self.tax_lots_file, lot_rows)

            journal_rows = self._read_json_list_locked(self.journals_file)
            journal_rows = [r for r in journal_rows if r.get("journal_id") != journal.journal_id]
            journal_rows.append(journal.model_dump(mode="json"))
            self._write_json_list_locked(self.journals_file, journal_rows)
        return lot, journal

    def record_sell_fifo(
        self,
        instrument_id: str,
        sell_quantity: Decimal | int | str,
        sell_price_per_unit: Decimal | int | str,
        sell_date: date,
        settlement_date: date,
        currency: str = "INR",
    ) -> Tuple[List[LotDisposalReceipt], SettlementJournal]:
        """Depletes TaxLots FIFO for instrument_id and books a T+1 SettlementJournal."""
        sell_qty = Decimal(str(sell_quantity))
        sell_price = Decimal(str(sell_price_per_unit))
        with file_lock(str(self.lock_file)):
            lot_rows = self._read_json_list_locked(self.tax_lots_file)
            all_lots = [TaxLot(**r) for r in lot_rows]
            target_lots = [lot for lot in all_lots if lot.instrument_id == instrument_id]
            other_lots = [lot for lot in all_lots if lot.instrument_id != instrument_id]

            updated_target_lots, receipts = deplete_tax_lots_fifo(
                lots=target_lots,
                sell_quantity=sell_qty,
                sell_price_per_unit=sell_price,
                sell_date=sell_date,
            )

            journal_rows = self._read_json_list_locked(self.journals_file)
            journal = create_t_plus_1_journal(
                journal_id=f"JRN-SELL-{instrument_id}-{sell_date.isoformat()}-{len(journal_rows) + 1}",
                trade_date=sell_date,
                settlement_date=settlement_date,
                asset_account=f"ASSET_{instrument_id}",
                amount=sell_qty * sell_price,
                currency=currency,
            )

            persisted_lots = [
                lot.model_dump(mode="json") for lot in (other_lots + updated_target_lots)
            ]
            self._write_json_list_locked(self.tax_lots_file, persisted_lots)

            journal_rows.append(journal.model_dump(mode="json"))
            self._write_json_list_locked(self.journals_file, journal_rows)
        return receipts, journal

    def settle_pending_journal(
        self,
        journal_id: str,
        cash_account: str = "CUSTODIAN_CASH",
    ) -> SettlementJournal:
        """Transitions a pending T journal to T+1 settled state and persists under file_lock."""
        with file_lock(str(self.lock_file)):
            journal_rows = self._read_json_list_locked(self.journals_file)
            match = next((r for r in journal_rows if r.get("journal_id") == journal_id), None)
            if match is None:
                raise ValueError(f"Settlement journal not found: {journal_id}")
            pending = SettlementJournal(**match)
            settled = settle_journal_t_plus_1(pending, cash_account=cash_account)
            journal_rows = [r for r in journal_rows if r.get("journal_id") != settled.journal_id]
            journal_rows.append(settled.model_dump(mode="json"))
            self._write_json_list_locked(self.journals_file, journal_rows)
        return settled

    def apply_lot_corporate_action(
        self,
        instrument_id: str,
        action_type: CorporateActionType,
        ratio: Decimal | int | str,
    ) -> List[TaxLot]:
        """Applies a corporate action to all TaxLots of instrument_id under file_lock."""
        ratio_dec = Decimal(str(ratio))
        with file_lock(str(self.lock_file)):
            lot_rows = self._read_json_list_locked(self.tax_lots_file)
            all_lots = [TaxLot(**r) for r in lot_rows]
            updated_target: List[TaxLot] = []
            persisted_lots: List[Dict[str, Any]] = []
            for lot in all_lots:
                if lot.instrument_id == instrument_id:
                    adjusted = apply_corporate_action(lot, action_type, ratio_dec)
                    updated_target.append(adjusted)
                    persisted_lots.append(adjusted.model_dump(mode="json"))
                else:
                    persisted_lots.append(lot.model_dump(mode="json"))
            self._write_json_list_locked(self.tax_lots_file, persisted_lots)
        return updated_target

    @staticmethod
    def _verify_settlement_journals_balance(journal_rows: List[Dict[str, Any]]) -> bool:
        """Verifies every persisted journal satisfies Debits == Credits and schema parity."""
        total_debits = Decimal("0.00")
        total_credits = Decimal("0.00")
        for row in journal_rows:
            postings = row.get("postings")
            if not isinstance(postings, list) or len(postings) < 2:
                return False
            row_debits = Decimal("0.00")
            row_credits = Decimal("0.00")
            for p in postings:
                if not isinstance(p, dict):
                    return False
                try:
                    amt = Decimal(str(p.get("amount")))
                except (InvalidOperation, TypeError):
                    return False
                if amt <= Decimal("0"):
                    return False
                direction = p.get("direction")
                if direction == "DEBIT":
                    row_debits += amt
                elif direction == "CREDIT":
                    row_credits += amt
                else:
                    return False
            if quantize_money(row_debits) != quantize_money(row_credits):
                return False
            try:
                SettlementJournal(**row)
            except Exception:
                return False
            total_debits += row_debits
            total_credits += row_credits
        return quantize_money(total_debits) == quantize_money(total_credits)

    def _derive_internal_book_from_latest_snapshot(self) -> InternalBookSyncPillar:
        """Derives InternalBookSyncPillar deterministically from latest persisted snapshot."""
        latest = self.load_latest_snapshot()
        if latest is None:
            raise ValueError(
                f"No persisted snapshot found in {self.snapshots_file} to derive InternalBookSyncPillar"
            )
        if latest.total_networth <= Decimal("0.00"):
            raise ValueError(
                f"Latest snapshot total_networth must be > 0, got {latest.total_networth}"
            )

        with file_lock(str(self.lock_file)) as lock_handle:
            atomic_lock_verified = bool(
                lock_handle is not None and not lock_handle.closed and self.lock_file.is_file()
            )
            journal_rows = self._read_json_list_locked(self.journals_file)
            debits_equal_credits = self._verify_settlement_journals_balance(journal_rows)

        t_plus_1_cash_inr = quantize_money(
            sum(
                (h.current_value for h in latest.holdings if h.asset_class == AssetClass.CASH),
                Decimal("0.00"),
            )
        )
        if (
            latest.total_unrealized_pnl < Decimal("0.00")
            and latest.total_invested > Decimal("0.00")
        ):
            drawdown_pct = min(
                Decimal("100.00"),
                quantize_money(
                    (abs(latest.total_unrealized_pnl) / latest.total_invested)
                    * Decimal("100.00")
                ),
            )
        else:
            drawdown_pct = Decimal("0.00")

        max_holding_val = max(
            (h.current_value for h in latest.holdings),
            default=Decimal("0.00"),
        )
        top_concentration_pct = min(
            Decimal("100.00"),
            quantize_money((max_holding_val / latest.total_networth) * Decimal("100.00")),
        )
        return InternalBookSyncPillar(
            total_nav_inr=quantize_money(latest.total_networth),
            t_plus_1_cash_inr=t_plus_1_cash_inr,
            drawdown_pct=drawdown_pct,
            top_concentration_pct=top_concentration_pct,
            debits_equal_credits=debits_equal_credits,
            atomic_lock_verified=atomic_lock_verified,
        )

    @staticmethod
    def _classify_liquidity_tier(holding: HoldingItem) -> LiquidityTier:
        if holding.asset_class == AssetClass.CASH:
            return LiquidityTier.T_PLUS_1
        if holding.asset_class == AssetClass.MUTUAL_FUND:
            desc = f"{holding.symbol} {holding.name} {holding.sector or ''}".upper()
            if any(kw in desc for kw in _LIQUID_MF_KEYWORDS):
                return LiquidityTier.T_PLUS_1
            return LiquidityTier.T_PLUS_7
        if holding.asset_class in (AssetClass.IND_STOCK, AssetClass.US_STOCK, AssetClass.COMMODITY):
            return LiquidityTier.T_PLUS_7
        return LiquidityTier.ILLIQUID

    def evaluate_cio_risk_valves(
        self,
        snapshot: Optional[PortfolioSnapshot] = None,
        counterparty_map: Optional[Dict[str, str]] = None,
        max_single_counterparty_pct: Decimal = Decimal("40.00"),
        max_single_fx_pct: Decimal = Decimal("60.00"),
        min_t1_pct: Decimal = Decimal("10.00"),
    ) -> CIORiskEvaluation:
        """Evaluates CP-4 CIO counterparty, FX, and liquidity waterfall valves on a snapshot."""
        snap = snapshot if snapshot is not None else self.load_latest_snapshot()
        if snap is None:
            raise ValueError("No persisted snapshot available for CIO risk valve evaluation.")

        cp_map = counterparty_map or {}
        exposures_inr: Dict[str, Decimal] = {}
        currency_totals_inr: Dict[str, Decimal] = {}
        tier_totals_inr: Dict[LiquidityTier, Decimal] = {
            LiquidityTier.T_PLUS_1: Decimal("0.00"),
            LiquidityTier.T_PLUS_7: Decimal("0.00"),
            LiquidityTier.ILLIQUID: Decimal("0.00"),
        }

        for h in snap.holdings:
            if h.asset_class == AssetClass.LIABILITY:
                continue
            cp_key = cp_map.get(h.symbol) or cp_map.get(h.holding_id) or h.exchange or h.asset_class.value
            exposures_inr[cp_key] = quantize_money(
                exposures_inr.get(cp_key, Decimal("0.00")) + h.current_value
            )
            ccy_key = h.currency.upper()
            currency_totals_inr[ccy_key] = quantize_money(
                currency_totals_inr.get(ccy_key, Decimal("0.00")) + h.current_value
            )
            tier = self._classify_liquidity_tier(h)
            tier_totals_inr[tier] = quantize_money(tier_totals_inr[tier] + h.current_value)

        cp_report = evaluate_counterparty_caps(
            exposures_inr, max_single_pct=max_single_counterparty_pct
        )
        fx_report = evaluate_currency_exposure(
            currency_totals_inr, max_single_fx_pct=max_single_fx_pct
        )
        liq_report = evaluate_liquidity_waterfall(
            tier_totals_inr, min_t1_pct=min_t1_pct
        )
        all_passed = (
            cp_report.cap_passed and fx_report.fx_cap_passed and liq_report.waterfall_passed
        )

        with file_lock(str(self.lock_file)):
            self._append_audit_entry_locked(
                event_type="CIO_VALVES_EVALUATED",
                payload={
                    "snapshot_id": snap.snapshot_id,
                    "cap_passed": cp_report.cap_passed,
                    "fx_cap_passed": fx_report.fx_cap_passed,
                    "waterfall_passed": liq_report.waterfall_passed,
                    "all_valves_passed": all_passed,
                },
            )

        return CIORiskEvaluation(
            snapshot_id=snap.snapshot_id,
            account_id=snap.account_id,
            counterparty_caps=cp_report,
            currency_exposure=fx_report,
            liquidity_waterfall=liq_report,
            all_valves_passed=all_passed,
        )

    def _normalize_broker_holding(self, broker: str, raw: Dict[str, Any]) -> Tuple[str, HoldingItem]:
        """Normalizes raw holding from KITE, GROWW, or INDMONEY and extracts canonical ISIN/symbol key."""
        b = broker.strip().upper()
        if b == "KITE":
            translated = normalize_kite_holding(raw)
            isin = str(translated.get("isin") or "").strip().upper()
            item = self.normalize_indmoney_holding(translated)
        elif b == "GROWW":
            translated = normalize_groww_holding(raw)
            isin = str(translated.get("isin") or "").strip().upper()
            item = self.normalize_indmoney_holding(translated)
        else:
            isin = str(raw.get("isin") or raw.get("ISIN") or "").strip().upper()
            item = self.normalize_indmoney_holding(raw)

        dedup_key = isin if isin else f"SYM:{item.symbol.upper()}"
        return dedup_key, item

    def reconcile_multi_broker_holdings(
        self,
        indmoney_holdings: Optional[List[Dict[str, Any]]] = None,
        kite_holdings: Optional[List[Dict[str, Any]]] = None,
        groww_holdings: Optional[List[Dict[str, Any]]] = None,
        broker_priority: Sequence[str] = ("KITE", "GROWW", "INDMONEY"),
    ) -> ReconciledBrokerResult:
        """Reconciles IndMoney, Kite, and Groww holdings by ISIN/symbol without double-counting."""
        broker_inputs: Dict[str, List[Dict[str, Any]]] = {
            "INDMONEY": list(indmoney_holdings or []),
            "KITE": list(kite_holdings or []),
            "GROWW": list(groww_holdings or []),
        }
        source_counts = {k: len(v) for k, v in broker_inputs.items()}
        canonical_map: Dict[str, Tuple[str, HoldingItem]] = {}
        sym_index: Dict[Tuple[AssetClass, str, str], str] = {}
        duplicates_eliminated = 0
        conflicts: List[Dict[str, Any]] = []

        for broker in broker_priority:
            b_key = broker.strip().upper()
            for raw in broker_inputs.get(b_key, []):
                dedup_key, item = self._normalize_broker_holding(b_key, raw)
                sym_key = (item.asset_class, item.currency.upper(), item.symbol.upper())

                if dedup_key not in canonical_map and sym_key in sym_index:
                    existing_key = sym_index[sym_key]
                    if existing_key.startswith("SYM:") and not dedup_key.startswith("SYM:"):
                        canonical_map[dedup_key] = canonical_map.pop(existing_key)
                        sym_index[sym_key] = dedup_key
                    else:
                        dedup_key = existing_key

                if dedup_key in canonical_map:
                    duplicates_eliminated += 1
                    existing_broker, existing_item = canonical_map[dedup_key]
                    units_diff = existing_item.units != item.units
                    price_diff = abs(existing_item.current_price - item.current_price) > Decimal("0.05")
                    if units_diff or price_diff:
                        conflict_type = (
                            "UNITS_AND_PRICE_MISMATCH"
                            if (units_diff and price_diff)
                            else ("UNITS_MISMATCH" if units_diff else "PRICE_MISMATCH")
                        )
                        conflicts.append(
                            {
                                "dedup_key": dedup_key,
                                "conflict_type": conflict_type,
                                "kept_broker": existing_broker,
                                "kept_units": str(existing_item.units),
                                "kept_price": str(existing_item.current_price),
                                "dropped_broker": b_key,
                                "dropped_units": str(item.units),
                                "dropped_price": str(item.current_price),
                            }
                        )
                    continue
                canonical_map[dedup_key] = (b_key, item)
                sym_index[sym_key] = dedup_key

        reconciled = [pair[1] for pair in canonical_map.values()]
        return ReconciledBrokerResult(
            holdings=reconciled,
            duplicates_eliminated=duplicates_eliminated,
            source_counts=source_counts,
            dedup_keys=sorted(canonical_map.keys()),
            conflicts=conflicts,
        )

    def reconcile_and_sync_brokers(
        self,
        account_id: str,
        indmoney_holdings: Optional[List[Dict[str, Any]]] = None,
        kite_holdings: Optional[List[Dict[str, Any]]] = None,
        groww_holdings: Optional[List[Dict[str, Any]]] = None,
        snapshot_id: Optional[str] = None,
        liabilities: Decimal | int | str = Decimal("0.00"),
    ) -> Tuple[PortfolioSnapshot, ReconciledBrokerResult]:
        """Reconciles multi-broker holdings without double-counting, persists snapshot & audit log."""
        recon = self.reconcile_multi_broker_holdings(
            indmoney_holdings=indmoney_holdings,
            kite_holdings=kite_holdings,
            groww_holdings=groww_holdings,
        )
        if not recon.holdings:
            raise ValueError("Cannot build reconciled portfolio snapshot from empty holdings.")

        if not snapshot_id:
            content_sig = f"{account_id}-{len(recon.holdings)}-{sum(h.current_value for h in recon.holdings)}"
            h_hash = hashlib.sha256(content_sig.encode("utf-8")).hexdigest()[:8].upper()
            snapshot_id = f"SNAP-RECON-{account_id}-{h_hash}"

        snapshot = build_portfolio_snapshot(
            account_id=account_id,
            snapshot_id=snapshot_id,
            holdings=recon.holdings,
            liabilities=quantize_money(liabilities),
        )
        self._persist_snapshot(snapshot)
        with file_lock(str(self.lock_file)):
            self._append_audit_entry_locked(
                event_type="BROKER_RECONCILED",
                payload={
                    "snapshot_id": snapshot.snapshot_id,
                    "account_id": account_id,
                    "duplicates_eliminated": recon.duplicates_eliminated,
                    "source_counts": recon.source_counts,
                    "conflict_count": len(recon.conflicts),
                },
            )
        return snapshot, recon

    def sync_market_pillars(
        self,
        internal_book: InternalBookSyncPillar | None = None,
        now_epoch: int | None = None,
        ttl_seconds: int = 86400,
        fetcher: Any = None,
    ) -> CIOMarketAssessment:
        """Evaluates and persists 4 CIO Market Pillars via DeterministicMarketSyncEngine."""
        resolved_book = (
            internal_book
            if internal_book is not None
            else self._derive_internal_book_from_latest_snapshot()
        )
        return DeterministicMarketSyncEngine(
            storage_dir=self.storage_dir,
            fetcher=fetcher,
        ).fetch_and_sync(
            internal_book=resolved_book,
            now_epoch=now_epoch,
            ttl_seconds=ttl_seconds,
        )

    def run_autonomous_pulse_pipeline(
        self,
        fetcher: Any = None,
        notify_slack: bool = True,
    ) -> dict[str, Any]:
        """Runs Checkpoint 1->2 (4-Pillar sync with LKG fallback) and Checkpoint 3 (Slack pulse)."""
        pillars_synced = False
        pillars_error: Optional[str] = None
        regime: Optional[str] = None

        try:
            assessment = self.sync_market_pillars(fetcher=fetcher)
            pillars_synced = True
            regime = assessment.composite_regime.value
        except Exception as exc:
            pillars_synced = False
            pillars_error = str(exc)
            lkg_assessment = None
            try:
                lkg_assessment = DeterministicMarketSyncEngine(
                    storage_dir=self.storage_dir
                ).load_latest_assessment()
            except Exception as lkg_exc:
                pillars_error = f"{pillars_error}; LKG load failed: {lkg_exc}"
            if lkg_assessment is None:
                return {
                    "pillars_synced": False,
                    "pillars_error": pillars_error,
                    "regime": None,
                    "slack_ok": False,
                    "slack_msg": f"Market pillars sync failed without LKG fallback: {pillars_error}",
                }
            regime = lkg_assessment.composite_regime.value

        slack_ok = True
        slack_msg = "Slack notification skipped (notify_slack=False)"
        if notify_slack:
            from services.portfolio.slack_watchdog import post_portfolio_pulse

            slack_ok, slack_msg = post_portfolio_pulse()

        result: dict[str, Any] = {
            "pillars_synced": pillars_synced,
            "regime": regime,
            "slack_ok": slack_ok,
            "slack_msg": slack_msg,
        }
        if pillars_error is not None:
            result["pillars_error"] = pillars_error
        return result
