# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""4 Canonical CIO Market Pillars + Deterministic Sync Rule for //services/portfolio."""

import csv
from decimal import Decimal, InvalidOperation
from enum import Enum
import io
import json
import os
from pathlib import Path
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional
import urllib.error
import urllib.parse
import urllib.request

from pydantic import BaseModel, Field, computed_field, field_validator, model_validator

from base.locks import file_lock
from net.http_fetch import build_request
from services.portfolio.cio_valves import quantize_for_asset


# Deterministic Stress & Risk Thresholds (Decimal-only)
CBOE_VIX_CALM = Decimal("15")
CBOE_VIX_ELEVATED = Decimal("18")
CBOE_VIX_CRITICAL = Decimal("25")

INDIA_VIX_CALM = Decimal("15")
INDIA_VIX_ELEVATED = Decimal("16")
INDIA_VIX_CRITICAL = Decimal("22")

HY_OAS_CALM_BPS = Decimal("350")
HY_OAS_ELEVATED_BPS = Decimal("350")
HY_OAS_CRITICAL_BPS = Decimal("450")

CASH_DRAG_PCT_THRESHOLD = Decimal("15.00")
CONCENTRATION_ALERT_PCT = Decimal("25.00")
DRAWDOWN_ALERT_PCT = Decimal("10.00")

REQUIRED_BREADTH_SYMBOLS = frozenset({"^NDX", "^NSEI", "BTC-USD"})


def _to_decimal(val: Any) -> Decimal:
    """Converts Decimal, int, or numeric str into finite Decimal; rejects non-exact types."""
    if isinstance(val, Decimal):
        d = val
    elif isinstance(val, bool) or not isinstance(val, (int, str)):
        raise TypeError(
            f"Exact numeric value (Decimal, int, or str) required; got {type(val).__name__}"
        )
    else:
        try:
            d = Decimal(str(val).strip())
        except InvalidOperation as exc:
            raise ValueError(f"Invalid Decimal value: {val!r}") from exc
    if not d.is_finite():
        raise ValueError(f"Non-finite Decimal value forbidden: {val!r}")
    return d


def get_fred_api_key() -> Optional[str]:
    """Resolves FRED_API_KEY from environment or macOS Keychain."""
    env_key = os.environ.get("FRED_API_KEY", "").strip()
    if env_key:
        return env_key
    try:
        proc = subprocess.run(
            ["security", "find-generic-password", "-s", "FRED_API_KEY", "-w"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode == 0:
        key = proc.stdout.strip()
        if key:
            return key
    return None


class StressLevel(str, Enum):
    NORMAL = "NORMAL"
    ELEVATED = "ELEVATED"
    CRITICAL = "CRITICAL"


class MarketRegime(str, Enum):
    RISK_ON = "RISK_ON"
    RISK_OFF = "RISK_OFF"


class SourceTier(str, Enum):
    TIER_1_FRED = "TIER_1_FRED"
    TIER_2_YAHOO = "TIER_2_YAHOO"
    TIER_3_PROXY = "TIER_3_PROXY"
    TIER_4_LKG = "TIER_4_LKG"


# ---------------------------------------------------------------------------
# Pillar 1: Liquidity & Rates
# ---------------------------------------------------------------------------
class LiquidityRatesPillar(BaseModel):
    """Pillar 1: US Rates, Fed Net Liquidity, and live USD/INR spot FX."""

    us_10y_yield_pct: Decimal
    fed_total_assets_usd_m: Decimal
    tga_usd_m: Decimal
    rrp_usd_b: Decimal
    fed_net_liquidity_usd_b: Decimal
    usd_inr_spot: Decimal = Field(..., gt=Decimal("0"))
    fetched_at_epoch: int = Field(..., ge=0)
    ttl_seconds: int = Field(..., gt=0)
    fred_source: str = Field(default="fred_csv")

    @model_validator(mode="before")
    @classmethod
    def _compute_net_liquidity_if_absent(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        if data.get("fed_net_liquidity_usd_b") is None:
            walcl = _to_decimal(data["fed_total_assets_usd_m"])
            wtregen = _to_decimal(data["tga_usd_m"])
            rrp = _to_decimal(data["rrp_usd_b"])
            computed = quantize_for_asset(
                (walcl - wtregen) / Decimal("1000") - rrp, 4
            )
            updated = dict(data)
            updated["fed_net_liquidity_usd_b"] = computed
            return updated
        return data

    @field_validator(
        "us_10y_yield_pct",
        "fed_total_assets_usd_m",
        "tga_usd_m",
        "rrp_usd_b",
        "fed_net_liquidity_usd_b",
        "usd_inr_spot",
        mode="before",
    )
    @classmethod
    def _parse_and_quantize_4dec(cls, v: Any) -> Decimal:
        return quantize_for_asset(_to_decimal(v), 4)

    @model_validator(mode="after")
    def _validate_net_liquidity_parity(self) -> "LiquidityRatesPillar":
        expected = quantize_for_asset(
            (self.fed_total_assets_usd_m - self.tga_usd_m) / Decimal("1000")
            - self.rrp_usd_b,
            4,
        )
        if abs(self.fed_net_liquidity_usd_b - expected) > Decimal("0.01"):
            raise ValueError(
                f"fed_net_liquidity_usd_b mismatch: expected {expected}, "
                f"got {self.fed_net_liquidity_usd_b}"
            )
        return self

    def assert_fresh(self, now_epoch: int) -> None:
        """Fail-closed staleness guard: raises ValueError when feed age exceeds TTL."""
        if now_epoch < 0:
            raise ValueError(f"now_epoch must be non-negative, got {now_epoch}")
        age_seconds = now_epoch - self.fetched_at_epoch
        if age_seconds > self.ttl_seconds:
            raise ValueError(
                f"Stale LiquidityRatesPillar feed: age={age_seconds}s > ttl={self.ttl_seconds}s"
            )


# ---------------------------------------------------------------------------
# Pillar 2: Stress & Volatility
# ---------------------------------------------------------------------------
class StressVolatilityPillar(BaseModel):
    """Pillar 2: Cross-asset implied volatility and high-yield credit spreads."""

    cboe_vix: Decimal = Field(..., ge=Decimal("0"))
    india_vix: Decimal = Field(..., ge=Decimal("0"))
    hy_credit_oas_bps: Decimal = Field(..., ge=Decimal("0"))
    credit_source: str = Field(default="fred_csv")

    @field_validator("cboe_vix", "india_vix", "hy_credit_oas_bps", mode="before")
    @classmethod
    def _parse_and_quantize_4dec(cls, v: Any) -> Decimal:
        return quantize_for_asset(_to_decimal(v), 4)

    @computed_field
    @property
    def hedge_alert(self) -> bool:
        """True when any volatility or credit spread breaches critical hedge threshold."""
        return (
            self.cboe_vix >= CBOE_VIX_CRITICAL
            or self.india_vix >= INDIA_VIX_CRITICAL
            or self.hy_credit_oas_bps >= HY_OAS_CRITICAL_BPS
        )

    @computed_field
    @property
    def stress_level(self) -> StressLevel:
        """Deterministic stress classification: NORMAL | ELEVATED | CRITICAL."""
        if self.hedge_alert:
            return StressLevel.CRITICAL
        if (
            self.cboe_vix >= CBOE_VIX_ELEVATED
            or self.india_vix >= INDIA_VIX_ELEVATED
            or self.hy_credit_oas_bps >= HY_OAS_ELEVATED_BPS
        ):
            return StressLevel.ELEVATED
        return StressLevel.NORMAL

    @computed_field
    @property
    def cash_drag_alert(self) -> bool:
        """True in calm low-vol regimes where holding idle cash creates opportunity drag."""
        return (
            self.cboe_vix < CBOE_VIX_CALM
            and self.india_vix < INDIA_VIX_CALM
            and self.hy_credit_oas_bps < HY_OAS_CALM_BPS
        )


# ---------------------------------------------------------------------------
# Pillar 3: Breadth & Valuation
# ---------------------------------------------------------------------------
class AssetRegimeReading(BaseModel):
    """Single benchmark asset reading vs its 200-DMA."""

    symbol: str = Field(..., min_length=1)
    spot_price: Decimal = Field(..., gt=Decimal("0"))
    dma_200: Optional[Decimal] = Field(default=None, gt=Decimal("0"))
    above_200_dma: Optional[bool] = None
    pct_stocks_above_200_dma: Optional[Decimal] = Field(
        default=None, ge=Decimal("0"), le=Decimal("100")
    )
    forward_pe_percentile: Optional[Decimal] = Field(
        default=None, ge=Decimal("0"), le=Decimal("100")
    )

    @field_validator("spot_price", mode="before")
    @classmethod
    def _parse_spot_price_4dec(cls, v: Any) -> Decimal:
        return quantize_for_asset(_to_decimal(v), 4)

    @field_validator("dma_200", mode="before")
    @classmethod
    def _parse_dma_200_4dec(cls, v: Any) -> Optional[Decimal]:
        if v is None:
            return None
        return quantize_for_asset(_to_decimal(v), 4)

    @field_validator("pct_stocks_above_200_dma", "forward_pe_percentile", mode="before")
    @classmethod
    def _parse_optional_pct(cls, v: Any) -> Optional[Decimal]:
        if v is None:
            return None
        return quantize_for_asset(_to_decimal(v), 2)

    @model_validator(mode="after")
    def _validate_above_200_dma_invariant(self) -> "AssetRegimeReading":
        if self.dma_200 is None:
            if self.above_200_dma is not None:
                raise ValueError(
                    f"above_200_dma must be None when dma_200 is unavailable for {self.symbol}"
                )
            return self
        expected = self.spot_price >= self.dma_200
        if self.above_200_dma != expected:
            raise ValueError(
                f"above_200_dma mismatch for {self.symbol}: "
                f"spot={self.spot_price}, dma_200={self.dma_200}, "
                f"expected above_200_dma={expected}, got {self.above_200_dma}"
            )
        return self


class BreadthValuationPillar(BaseModel):
    """Pillar 3: Benchmark trend breadth across ^NDX, ^NSEI, and BTC-USD."""

    readings: List[AssetRegimeReading] = Field(..., min_length=1)

    @model_validator(mode="after")
    def _validate_required_benchmarks(self) -> "BreadthValuationPillar":
        symbols = [r.symbol for r in self.readings]
        if len(symbols) != len(set(symbols)):
            raise ValueError("Duplicate benchmark symbols in BreadthValuationPillar")
        missing = sorted(REQUIRED_BREADTH_SYMBOLS - set(symbols))
        if missing:
            raise ValueError(
                f"BreadthValuationPillar missing required benchmarks: {missing}"
            )
        return self

    @computed_field
    @property
    def market_regime(self) -> MarketRegime:
        """Binary MarketRegime: RISK_ON if majority above 200-DMA, else RISK_OFF."""
        above_count = sum(1 for r in self.readings if r.above_200_dma is True)
        if above_count * 2 > len(self.readings):
            return MarketRegime.RISK_ON
        return MarketRegime.RISK_OFF


# ---------------------------------------------------------------------------
# Pillar 4: Internal Book Sync
# ---------------------------------------------------------------------------
class InternalBookSyncPillar(BaseModel):
    """Pillar 4: Internal portfolio book health and double-entry/lock verification."""

    total_nav_inr: Decimal = Field(..., gt=Decimal("0"))
    t_plus_1_cash_inr: Decimal = Field(..., ge=Decimal("0"))
    drawdown_pct: Decimal = Field(..., ge=Decimal("0"), le=Decimal("100"))
    top_concentration_pct: Decimal = Field(..., ge=Decimal("0"), le=Decimal("100"))
    debits_equal_credits: bool
    atomic_lock_verified: bool

    @field_validator("total_nav_inr", "t_plus_1_cash_inr", mode="before")
    @classmethod
    def _parse_inr_2dec(cls, v: Any) -> Decimal:
        return quantize_for_asset(_to_decimal(v), 2)

    @field_validator("drawdown_pct", "top_concentration_pct", mode="before")
    @classmethod
    def _parse_pct_2dec(cls, v: Any) -> Decimal:
        return quantize_for_asset(_to_decimal(v), 2)

    @model_validator(mode="after")
    def _fail_closed_ledger_and_lock(self) -> "InternalBookSyncPillar":
        if not self.debits_equal_credits:
            raise ValueError(
                "InternalBookSyncPillar fail-closed: debits_equal_credits must be True"
            )
        if not self.atomic_lock_verified:
            raise ValueError(
                "InternalBookSyncPillar fail-closed: atomic_lock_verified must be True"
            )
        return self


# ---------------------------------------------------------------------------
# Assessment & Pure Evaluation Function
# ---------------------------------------------------------------------------
class CIOMarketAssessment(BaseModel):
    """Composite deterministic assessment across all 4 CIO Market Pillars."""

    evaluated_at_epoch: int = Field(..., ge=0)
    liquidity: LiquidityRatesPillar
    stress: StressVolatilityPillar
    breadth: BreadthValuationPillar
    internal_book: InternalBookSyncPillar
    composite_regime: MarketRegime
    stress_level: StressLevel
    hedge_alert: bool
    cash_drag_alert: bool
    concentration_alert: bool
    drawdown_alert: bool
    cash_ratio_pct: Decimal
    action_flags: List[str]
    fred_source: str = Field(default="fred_csv")
    credit_source: str = Field(default="fred_csv")
    source_lineage: Dict[str, SourceTier] = Field(default_factory=dict)
    fallback_used: bool = False


def evaluate_cio_market_pillars(
    liquidity: LiquidityRatesPillar,
    stress: StressVolatilityPillar,
    breadth: BreadthValuationPillar,
    internal_book: InternalBookSyncPillar,
    now_epoch: int,
    source_lineage: Optional[Dict[str, SourceTier]] = None,
    fallback_used: bool = False,
) -> CIOMarketAssessment:
    """Evaluates all 4 CIO Market Pillars fail-closed and emits deterministic assessment."""
    liquidity.assert_fresh(now_epoch)

    composite_regime = (
        MarketRegime.RISK_OFF
        if (
            breadth.market_regime == MarketRegime.RISK_OFF
            or stress.stress_level == StressLevel.CRITICAL
            or liquidity.fed_net_liquidity_usd_b <= Decimal("0")
        )
        else MarketRegime.RISK_ON
    )

    cash_ratio_pct = quantize_for_asset(
        (internal_book.t_plus_1_cash_inr / internal_book.total_nav_inr)
        * Decimal("100"),
        2,
    )
    cash_drag_alert = stress.cash_drag_alert or (
        composite_regime == MarketRegime.RISK_ON
        and cash_ratio_pct >= CASH_DRAG_PCT_THRESHOLD
    )
    hedge_alert = stress.hedge_alert
    concentration_alert = internal_book.top_concentration_pct >= CONCENTRATION_ALERT_PCT
    drawdown_alert = internal_book.drawdown_pct >= DRAWDOWN_ALERT_PCT

    action_flags: List[str] = []
    if composite_regime == MarketRegime.RISK_OFF:
        action_flags.append("RISK_OFF_DEFENSIVE")
    else:
        action_flags.append("RISK_ON_CONSTRUCTIVE")
    if hedge_alert:
        action_flags.append("HEDGE_ALERT")
    if cash_drag_alert:
        action_flags.append("CASH_DRAG_ALERT")
    if concentration_alert:
        action_flags.append("CONCENTRATION_ALERT")
    if drawdown_alert:
        action_flags.append("DRAWDOWN_ALERT")

    return CIOMarketAssessment(
        evaluated_at_epoch=now_epoch,
        liquidity=liquidity,
        stress=stress,
        breadth=breadth,
        internal_book=internal_book,
        composite_regime=composite_regime,
        stress_level=stress.stress_level,
        hedge_alert=hedge_alert,
        cash_drag_alert=cash_drag_alert,
        concentration_alert=concentration_alert,
        drawdown_alert=drawdown_alert,
        cash_ratio_pct=cash_ratio_pct,
        action_flags=action_flags,
        fred_source=liquidity.fred_source,
        credit_source=stress.credit_source,
        source_lineage=dict(source_lineage or {}),
        fallback_used=fallback_used,
    )


# ---------------------------------------------------------------------------
# Deterministic Feed Parsers (FRED CSV + Yahoo Finance v8 Chart JSON)
# ---------------------------------------------------------------------------
def parse_fred_csv_observations_list(csv_text: str) -> List[Decimal]:
    """Parses all valid numeric observations from FRED CSV (latest first) as Decimals."""
    reader = csv.reader(io.StringIO(csv_text.strip()))
    rows = list(reader)
    if len(rows) < 2:
        raise ValueError("FRED CSV contains no observation rows")

    values: List[Decimal] = []
    for row in rows[1:]:
        if len(row) < 2:
            continue
        raw_val = row[1].strip()
        if not raw_val or raw_val in {".", "NA", "NaN", "nan"}:
            continue
        values.append(_to_decimal(raw_val))

    if not values:
        raise ValueError("FRED CSV contains no valid numeric observations")
    return list(reversed(values))


def parse_fred_latest_decimal(csv_text: str, precision: int = 4) -> Decimal:
    """Parses latest valid numeric observation from FRED CSV using Decimal only."""
    return quantize_for_asset(parse_fred_csv_observations_list(csv_text)[0], precision)


def parse_fred_observations_list(raw_json: str) -> List[Decimal]:
    """Parses api.stlouisfed.org/fred/series/observations JSON into Decimal list."""
    try:
        data = json.loads(raw_json, parse_float=Decimal)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError(f"Invalid FRED JSON payload: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("FRED JSON payload must be a JSON object")
    observations = data.get("observations")
    if not isinstance(observations, list) or not observations:
        raise ValueError("FRED JSON contains no observation rows")

    values: List[Decimal] = []
    for obs in observations:
        if not isinstance(obs, dict):
            raise ValueError("FRED JSON observation entry must be an object")
        raw_val = obs.get("value")
        if raw_val is None:
            continue
        cleaned = str(raw_val).strip()
        if not cleaned or cleaned in {".", "NA", "NaN", "nan"}:
            continue
        values.append(_to_decimal(cleaned))

    if not values:
        raise ValueError("FRED JSON contains no valid numeric observations")
    return values


def parse_fred_json_observations(raw_json: str) -> Decimal:
    """Parses api.stlouisfed.org/fred/series/observations JSON into Decimal."""
    return parse_fred_observations_list(raw_json)[0]


def build_asset_reading_from_fred(
    symbol: str, values_desc: List[Decimal]
) -> AssetRegimeReading:
    """Computes spot + 200-DMA AssetRegimeReading from desc FRED Decimal values."""
    if not values_desc:
        raise ValueError(f"FRED observations for {symbol} cannot be empty")
    window = [_to_decimal(v) for v in values_desc[:200]]
    spot_price = quantize_for_asset(window[0], 4)
    dma_200 = quantize_for_asset(
        sum(window, Decimal("0")) / Decimal(str(len(window))), 4
    )
    return AssetRegimeReading(
        symbol=symbol,
        spot_price=spot_price,
        dma_200=dma_200,
        above_200_dma=(spot_price >= dma_200),
    )


def parse_nse_all_indices(raw_json: str) -> tuple[Decimal, Decimal]:
    """Parses NSE allIndices JSON and returns (NIFTY 50 last, INDIA VIX last) as Decimals."""
    try:
        data = json.loads(raw_json, parse_float=Decimal)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError(f"Invalid NSE allIndices JSON payload: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("NSE allIndices JSON payload must be a JSON object")
    rows = data.get("data")
    if not isinstance(rows, list) or not rows:
        raise ValueError("NSE allIndices JSON missing 'data' list")

    nifty_last: Optional[Decimal] = None
    india_vix_last: Optional[Decimal] = None
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("index") or row.get("indexSymbol") or "").strip().upper()
        raw_last = row.get("last")
        if raw_last is None:
            continue
        if isinstance(raw_last, str):
            raw_last = raw_last.replace(",", "").strip()
        if name == "NIFTY 50":
            nifty_last = quantize_for_asset(_to_decimal(raw_last), 4)
        elif name == "INDIA VIX":
            india_vix_last = quantize_for_asset(_to_decimal(raw_last), 4)

    if nifty_last is None or india_vix_last is None:
        raise ValueError(
            "NSE allIndices JSON missing required 'NIFTY 50' or 'INDIA VIX' last price"
        )
    return nifty_last, india_vix_last


def _decode_yahoo_chart_result(payload: str | bytes | Dict[str, Any]) -> Dict[str, Any]:
    """Decodes Yahoo Finance v8 chart JSON with parse_float=Decimal (zero float)."""
    if isinstance(payload, bytes):
        data = json.loads(payload.decode("utf-8"), parse_float=Decimal)
    elif isinstance(payload, str):
        data = json.loads(payload, parse_float=Decimal)
    elif isinstance(payload, dict):
        data = payload
    else:
        raise TypeError(f"Unsupported Yahoo payload type: {type(payload).__name__}")

    chart = data.get("chart")
    if not isinstance(chart, dict):
        raise ValueError("Yahoo Finance payload missing 'chart' object")
    if chart.get("error"):
        raise ValueError(f"Yahoo Finance chart error: {chart['error']}")
    results = chart.get("result")
    if not isinstance(results, list) or not results:
        raise ValueError("Yahoo Finance payload missing 'chart.result'")
    return results[0]


def parse_yahoo_latest_decimal(
    payload: str | bytes | Dict[str, Any], precision: int = 4
) -> Decimal:
    """Extracts latest spot price from Yahoo Finance v8 chart JSON as Decimal."""
    result = _decode_yahoo_chart_result(payload)
    meta = result.get("meta") or {}
    if meta.get("regularMarketPrice") is not None:
        return quantize_for_asset(_to_decimal(meta["regularMarketPrice"]), precision)

    quotes = (result.get("indicators") or {}).get("quote") or []
    if not quotes or not isinstance(quotes[0], dict):
        raise ValueError("Yahoo Finance payload missing quote closes")
    closes = [c for c in (quotes[0].get("close") or []) if c is not None]
    if not closes:
        raise ValueError("Yahoo Finance payload contains no valid closes")
    return quantize_for_asset(_to_decimal(closes[-1]), precision)


def parse_yahoo_chart_reading(
    symbol: str,
    payload: str | bytes | Dict[str, Any],
    pct_stocks_above_200_dma: Optional[Decimal] = None,
    forward_pe_percentile: Optional[Decimal] = None,
) -> AssetRegimeReading:
    """Computes spot + 200-DMA AssetRegimeReading from Yahoo v8 chart JSON using Decimal only."""
    result = _decode_yahoo_chart_result(payload)
    quotes = (result.get("indicators") or {}).get("quote") or []
    if not quotes or not isinstance(quotes[0], dict):
        raise ValueError(f"Yahoo Finance payload for {symbol} missing indicators.quote")
    raw_closes = quotes[0].get("close") or []
    valid_closes = [_to_decimal(c) for c in raw_closes if c is not None]
    if len(valid_closes) < 200:
        raise ValueError(
            f"Yahoo Finance payload for {symbol} requires at least 200 closes for 200-DMA, "
            f"got {len(valid_closes)}"
        )

    dma_200 = quantize_for_asset(
        sum(valid_closes[-200:], Decimal("0")) / Decimal("200"), 4
    )
    meta = result.get("meta") or {}
    spot_raw = meta.get("regularMarketPrice")
    spot_price = quantize_for_asset(
        _to_decimal(spot_raw) if spot_raw is not None else valid_closes[-1], 4
    )
    return AssetRegimeReading(
        symbol=symbol,
        spot_price=spot_price,
        dma_200=dma_200,
        above_200_dma=(spot_price >= dma_200),
        pct_stocks_above_200_dma=pct_stocks_above_200_dma,
        forward_pe_percentile=forward_pe_percentile,
    )


# ---------------------------------------------------------------------------
# Deterministic Market Sync Engine
# ---------------------------------------------------------------------------
class DeterministicMarketSyncEngine:
    """Fetches, evaluates, and atomically persists CIOMarketAssessment under POSIX lock."""

    FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    FRED_JSON_URL = (
        "https://api.stlouisfed.org/fred/series/observations"
        "?series_id={series_id}&api_key={api_key}&file_type=json&sort_order=desc&limit=5"
    )
    FRED_JSON_HISTORY_URL = (
        "https://api.stlouisfed.org/fred/series/observations"
        "?series_id={series_id}&api_key={api_key}&file_type=json&sort_order=desc&limit={limit}"
    )
    YAHOO_CHART_URL = (
        "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=1y&interval=1d"
    )
    YAHOO_TNX_FALLBACK_URL = (
        "https://query1.finance.yahoo.com/v8/finance/chart/%5ETNX?range=5d&interval=1d"
    )
    NSE_ALL_INDICES_URL = "https://www.nseindia.com/api/allIndices"

    def __init__(
        self,
        storage_dir: Optional[str | Path] = None,
        fetcher: Optional[Callable[[str], str]] = None,
        fred_api_key: Optional[str] = None,
    ):
        if storage_dir is None:
            env_dir = os.environ.get("FDE_PORTFOLIO_STATE_DIR")
            if env_dir:
                self.storage_dir = Path(env_dir)
            else:
                local_state = Path(__file__).resolve().parent / ".state"
                probe_target = local_state if local_state.exists() else local_state.parent
                if os.access(probe_target, os.W_OK):
                    self.storage_dir = local_state
                else:
                    self.storage_dir = Path.home() / ".fde_state" / "portfolio"
        else:
            self.storage_dir = Path(storage_dir)
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.storage_dir / "cio_market_pillars.json"
        self.lock_file = self.storage_dir / "cio_market_pillars.lock"
        self._fetcher = fetcher or self._default_http_fetch
        self._fred_api_key = fred_api_key
        self._last_fred_sources: Dict[str, str] = {}

    @staticmethod
    def _default_http_fetch(url: str) -> str:
        user_agent = (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        )
        headers = {
            "User-Agent": user_agent,
            "Accept": "application/json,text/csv,*/*",
        }
        parsed = urllib.parse.urlparse(url)
        if parsed.hostname and (
            parsed.hostname == "nseindia.com"
            or parsed.hostname.endswith(".nseindia.com")
        ):
            headers["Referer"] = "https://www.nseindia.com/"
        last_exc: Optional[Exception] = None
        current_url = url
        for attempt in range(3):
            req = build_request(current_url, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return resp.read().decode("utf-8")
            except urllib.error.HTTPError as exc:
                last_exc = exc
                if attempt < 2:
                    if exc.code == 429:
                        if "query1.finance.yahoo.com" in current_url:
                            current_url = current_url.replace(
                                "query1.finance.yahoo.com",
                                "query2.finance.yahoo.com",
                                1,
                            )
                        time.sleep((3 * (2 ** attempt)) / 2)
                    else:
                        time.sleep(attempt + 1)
            except (TimeoutError, urllib.error.URLError, OSError) as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(attempt + 1)

        if parsed.hostname in {"fred.stlouisfed.org", "api.stlouisfed.org"}:
            try:
                proc = subprocess.run(
                    [
                        "curl",
                        "--http1.1",
                        "-sS",
                        "--max-time",
                        "20",
                        "-A",
                        user_agent,
                        url,
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
            except OSError as exc:
                raise RuntimeError(
                    f"FRED curl fallback execution failed for {url}: {exc}"
                ) from last_exc
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout
            raise RuntimeError(
                f"FRED fetch failed after retries and curl fallback for {url}: "
                f"urllib={last_exc!r}, curl_rc={proc.returncode}, stderr={proc.stderr.strip()!r}"
            ) from last_exc

        assert last_exc is not None
        raise last_exc

    def _resolve_fred_api_key(self) -> Optional[str]:
        if self._fred_api_key is not None:
            stripped = self._fred_api_key.strip()
            return stripped or None
        return get_fred_api_key()

    def _fetch_fred_series(self, series_id: str) -> Decimal:
        api_key = self._resolve_fred_api_key()
        if api_key:
            json_url = self.FRED_JSON_URL.format(
                series_id=urllib.parse.quote(series_id, safe=""),
                api_key=urllib.parse.quote(api_key, safe=""),
            )
            try:
                val = parse_fred_json_observations(self._fetcher(json_url))
                self._last_fred_sources[series_id] = "fred_json"
                return val
            except Exception:
                pass
        url = self.FRED_CSV_URL.format(series_id=series_id)
        val = parse_fred_latest_decimal(self._fetcher(url))
        self._last_fred_sources[series_id] = "fred_csv"
        return val

    def _fetch_fred_observations(
        self, series_id: str, limit: int = 250
    ) -> List[Decimal]:
        api_key = self._resolve_fred_api_key()
        if api_key:
            json_url = self.FRED_JSON_HISTORY_URL.format(
                series_id=urllib.parse.quote(series_id, safe=""),
                api_key=urllib.parse.quote(api_key, safe=""),
                limit=limit,
            )
            try:
                vals = parse_fred_observations_list(self._fetcher(json_url))
                self._last_fred_sources[series_id] = "fred_json"
                return vals
            except Exception:
                pass
        url = self.FRED_CSV_URL.format(series_id=series_id)
        vals = parse_fred_csv_observations_list(self._fetcher(url))
        self._last_fred_sources[series_id] = "fred_csv"
        return vals[:limit]

    def _fetch_dgs10_with_yahoo_fallback(self) -> Decimal:
        """Fetches US 10Y yield from FRED DGS10; falls back to Yahoo ^TNX / 10."""
        try:
            return self._fetch_fred_series("DGS10")
        except Exception:
            payload = self._fetcher(self.YAHOO_TNX_FALLBACK_URL)
            raw_tnx = parse_yahoo_latest_decimal(payload, precision=6)
            return quantize_for_asset(raw_tnx / Decimal("10"), 4)

    def _fetch_yahoo_chart(self, symbol: str) -> str:
        url = self.YAHOO_CHART_URL.format(symbol=symbol)
        if self._fetcher == self._default_http_fetch:
            time.sleep(2 / 5)
        try:
            return self._fetcher(url)
        except Exception:
            if "query1.finance.yahoo.com" not in url:
                raise
            fallback_url = url.replace(
                "query1.finance.yahoo.com",
                "query2.finance.yahoo.com",
                1,
            )
            return self._fetcher(fallback_url)

    @staticmethod
    def _extract_yahoo_spot_and_closes(
        symbol: str, payload: str | bytes | Dict[str, Any]
    ) -> tuple[Decimal, List[Decimal]]:
        result = _decode_yahoo_chart_result(payload)
        quotes = (result.get("indicators") or {}).get("quote") or []
        if not quotes or not isinstance(quotes[0], dict):
            raise ValueError(f"Yahoo Finance payload for {symbol} missing indicators.quote")
        raw_closes = quotes[0].get("close") or []
        valid_closes = [_to_decimal(c) for c in raw_closes if c is not None]
        if len(valid_closes) < 200:
            raise ValueError(
                f"Yahoo Finance payload for {symbol} requires at least 200 closes for 200-DMA, "
                f"got {len(valid_closes)}"
            )
        meta = result.get("meta") or {}
        spot_raw = meta.get("regularMarketPrice")
        spot = _to_decimal(spot_raw) if spot_raw is not None else valid_closes[-1]
        return spot, valid_closes

    def _compute_hyg_lqd_credit_oas_bps(self) -> Decimal:
        """Deterministically derives HY credit OAS proxy from Yahoo HYG/LQD ratio vs 200-DMA."""
        hyg_spot, hyg_closes = self._extract_yahoo_spot_and_closes(
            "HYG", self._fetch_yahoo_chart("HYG")
        )
        lqd_spot, lqd_closes = self._extract_yahoo_spot_and_closes(
            "LQD", self._fetch_yahoo_chart("LQD")
        )
        if lqd_spot <= Decimal("0") or any(c <= Decimal("0") for c in lqd_closes[-200:]):
            raise ValueError("LQD prices must be strictly positive for HYG/LQD credit proxy")

        hyg_lqd_ratio = hyg_spot / lqd_spot
        ratios = [h / l for h, l in zip(hyg_closes[-200:], lqd_closes[-200:])]
        hyg_lqd_dma200 = sum(ratios, Decimal("0")) / Decimal("200")
        if hyg_lqd_dma200 <= Decimal("0"):
            raise ValueError("HYG/LQD 200-DMA must be strictly positive")

        stress_delta = max(
            Decimal("0"),
            (hyg_lqd_dma200 - hyg_lqd_ratio) / hyg_lqd_dma200 * Decimal("5000"),
        )
        return quantize_for_asset(Decimal("350") + stress_delta, 2)

    def _load_cached_liquidity(self) -> Optional[LiquidityRatesPillar]:
        """Loads previous LiquidityRatesPillar snapshot under POSIX lock for Fed fallback."""
        with file_lock(str(self.lock_file)):
            if not self.state_file.is_file():
                return None
            raw = self.state_file.read_text(encoding="utf-8")
        data = json.loads(raw, parse_float=Decimal)
        if isinstance(data, dict):
            if isinstance(data.get("liquidity"), dict):
                return LiquidityRatesPillar(**data["liquidity"])
            if isinstance(data.get("liquidity_rates"), dict):
                return LiquidityRatesPillar(**data["liquidity_rates"])
        return None

    def fetch_and_sync(
        self,
        internal_book: InternalBookSyncPillar,
        now_epoch: Optional[int] = None,
        ttl_seconds: int = 3600,
        strict_fred: bool = False,
    ) -> CIOMarketAssessment:
        """Fetches live market feeds, evaluates all 4 pillars, and atomically persists state."""
        eval_epoch = int(time.time()) if now_epoch is None else now_epoch
        effective_fetched_at_epoch = eval_epoch

        us_10y_yield_pct = self._fetch_dgs10_with_yahoo_fallback()
        try:
            fed_total_assets_usd_m = self._fetch_fred_series("WALCL")
            tga_usd_m = self._fetch_fred_series("WTREGEN")
            rrp_usd_b = self._fetch_fred_series("RRPONTSYD")
            fred_source = self._last_fred_sources.get("WALCL", "fred_csv")
        except Exception:
            if strict_fred:
                raise
            cached_liq = self._load_cached_liquidity()
            if cached_liq is None:
                raise
            fed_total_assets_usd_m = cached_liq.fed_total_assets_usd_m
            tga_usd_m = cached_liq.tga_usd_m
            rrp_usd_b = cached_liq.rrp_usd_b
            fred_source = "cached_snapshot"
            effective_fetched_at_epoch = min(
                effective_fetched_at_epoch, cached_liq.fetched_at_epoch
            )

        try:
            hy_oas_pct = self._fetch_fred_series("BAMLH0A0HYM2")
            hy_credit_oas_bps = quantize_for_asset(hy_oas_pct * Decimal("100"), 4)
            credit_source = self._last_fred_sources.get("BAMLH0A0HYM2", "fred_csv")
        except Exception:
            if strict_fred:
                raise
            hy_credit_oas_bps = self._compute_hyg_lqd_credit_oas_bps()
            credit_source = "yahoo_hyg_lqd_proxy"

        source_lineage: Dict[str, SourceTier] = {}
        fallback_used = False

        try:
            usd_inr_spot = parse_yahoo_latest_decimal(self._fetch_yahoo_chart("INR=X"))
            source_lineage["USD/INR"] = SourceTier.TIER_2_YAHOO
        except Exception:
            usd_inr_spot = self._fetch_fred_series("DEXINUS")
            source_lineage["USD/INR"] = SourceTier.TIER_1_FRED

        try:
            cboe_vix = parse_yahoo_latest_decimal(self._fetch_yahoo_chart("^VIX"))
            source_lineage["CBOE VIX"] = SourceTier.TIER_2_YAHOO
        except Exception:
            cboe_vix = self._fetch_fred_series("VIXCLS")
            source_lineage["CBOE VIX"] = SourceTier.TIER_1_FRED

        try:
            ndx_reading = parse_yahoo_chart_reading(
                "^NDX", self._fetch_yahoo_chart("^NDX")
            )
            source_lineage["Nasdaq 100"] = SourceTier.TIER_2_YAHOO
        except Exception:
            ndx_reading = build_asset_reading_from_fred(
                "^NDX", self._fetch_fred_observations("NASDAQ100", limit=250)
            )
            source_lineage["Nasdaq 100"] = SourceTier.TIER_1_FRED

        try:
            btc_reading = parse_yahoo_chart_reading(
                "BTC-USD", self._fetch_yahoo_chart("BTC-USD")
            )
            source_lineage["Bitcoin"] = SourceTier.TIER_2_YAHOO
        except Exception:
            btc_reading = build_asset_reading_from_fred(
                "BTC-USD", self._fetch_fred_observations("CBBTCUSD", limit=250)
            )
            source_lineage["Bitcoin"] = SourceTier.TIER_1_FRED

        india_vix: Optional[Decimal] = None
        nsei_reading: Optional[AssetRegimeReading] = None
        try:
            india_vix = parse_yahoo_latest_decimal(
                self._fetch_yahoo_chart("^INDIAVIX")
            )
            source_lineage["India VIX"] = SourceTier.TIER_2_YAHOO
        except Exception:
            india_vix = None

        try:
            nsei_reading = parse_yahoo_chart_reading(
                "^NSEI", self._fetch_yahoo_chart("^NSEI")
            )
            source_lineage["Nifty 50"] = SourceTier.TIER_2_YAHOO
        except Exception:
            nsei_reading = None

        if india_vix is None or nsei_reading is None:
            lkg_assessment = self.load_latest_assessment()
            lkg_nsei = (
                next(
                    (r for r in lkg_assessment.breadth.readings if r.symbol == "^NSEI"),
                    None,
                )
                if lkg_assessment is not None
                else None
            )
            try:
                nse_nifty, nse_vix = parse_nse_all_indices(
                    self._fetcher(self.NSE_ALL_INDICES_URL)
                )
                if india_vix is None:
                    india_vix = nse_vix
                    source_lineage["India VIX"] = SourceTier.TIER_3_PROXY
                if nsei_reading is None:
                    if lkg_nsei is not None and lkg_nsei.dma_200 is not None:
                        nsei_dma: Optional[Decimal] = lkg_nsei.dma_200
                        nsei_above: Optional[bool] = nse_nifty >= nsei_dma
                    else:
                        nsei_dma = None
                        nsei_above = None
                    nsei_reading = AssetRegimeReading(
                        symbol="^NSEI",
                        spot_price=nse_nifty,
                        dma_200=nsei_dma,
                        above_200_dma=nsei_above,
                    )
                    source_lineage["Nifty 50"] = SourceTier.TIER_3_PROXY
            except Exception:
                if lkg_assessment is None:
                    raise
                if india_vix is None:
                    india_vix = lkg_assessment.stress.india_vix
                    source_lineage["India VIX"] = SourceTier.TIER_4_LKG
                    fallback_used = True
                if nsei_reading is None:
                    if lkg_nsei is None:
                        raise
                    nsei_reading = lkg_nsei
                    source_lineage["Nifty 50"] = SourceTier.TIER_4_LKG
                    fallback_used = True
                effective_fetched_at_epoch = min(
                    effective_fetched_at_epoch,
                    lkg_assessment.liquidity.fetched_at_epoch,
                )

        liquidity = LiquidityRatesPillar(
            us_10y_yield_pct=us_10y_yield_pct,
            fed_total_assets_usd_m=fed_total_assets_usd_m,
            tga_usd_m=tga_usd_m,
            rrp_usd_b=rrp_usd_b,
            usd_inr_spot=usd_inr_spot,
            fetched_at_epoch=effective_fetched_at_epoch,
            ttl_seconds=ttl_seconds,
            fred_source=fred_source,
        )
        stress = StressVolatilityPillar(
            cboe_vix=cboe_vix,
            india_vix=india_vix,
            hy_credit_oas_bps=hy_credit_oas_bps,
            credit_source=credit_source,
        )
        breadth = BreadthValuationPillar(
            readings=[
                ndx_reading,
                nsei_reading,
                btc_reading,
            ]
        )

        assessment = evaluate_cio_market_pillars(
            liquidity=liquidity,
            stress=stress,
            breadth=breadth,
            internal_book=internal_book,
            now_epoch=eval_epoch,
            source_lineage=source_lineage,
            fallback_used=fallback_used,
        )
        self._persist_assessment(assessment)
        return assessment

    def _persist_assessment(self, assessment: CIOMarketAssessment) -> None:
        """Persists assessment atomically via temp file + os.replace under POSIX lock."""
        payload = json.dumps(assessment.model_dump(mode="json"), indent=2)
        with file_lock(str(self.lock_file)):
            temp_path = self.state_file.with_suffix(".tmp")
            temp_path.write_text(payload, encoding="utf-8")
            os.replace(temp_path, self.state_file)

    def load_latest_assessment(self) -> Optional[CIOMarketAssessment]:
        """Loads persisted CIOMarketAssessment under POSIX lock."""
        with file_lock(str(self.lock_file)):
            if not self.state_file.is_file():
                return None
            raw = self.state_file.read_text(encoding="utf-8")
            data = json.loads(raw, parse_float=Decimal)
            return CIOMarketAssessment(**data)
