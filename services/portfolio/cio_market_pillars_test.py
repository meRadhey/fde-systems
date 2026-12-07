# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit tests (--disable-socket safe) for 4 Canonical CIO Market Pillars."""

from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import time
import urllib.request
import pytest

from services.portfolio.cio_market_pillars import (
    AssetRegimeReading,
    BreadthValuationPillar,
    CIOMarketAssessment,
    DeterministicMarketSyncEngine,
    InternalBookSyncPillar,
    LiquidityRatesPillar,
    MarketRegime,
    SourceTier,
    StressLevel,
    StressVolatilityPillar,
    build_asset_reading_from_fred,
    evaluate_cio_market_pillars,
    get_fred_api_key,
    parse_fred_json_observations,
    parse_fred_latest_decimal,
    parse_fred_observations_list,
    parse_nse_all_indices,
    parse_yahoo_chart_reading,
    parse_yahoo_latest_decimal,
)


def _make_fresh_liquidity(fetched_at: int = 1_700_000_000, ttl: int = 3600) -> LiquidityRatesPillar:
    return LiquidityRatesPillar(
        us_10y_yield_pct=Decimal("4.2500"),
        fed_total_assets_usd_m=Decimal("7100000"),
        tga_usd_m=Decimal("750000"),
        rrp_usd_b=Decimal("450"),
        usd_inr_spot=Decimal("84.3150"),
        fetched_at_epoch=fetched_at,
        ttl_seconds=ttl,
    )


def _make_breadth(ndx_above: bool = True, nsei_above: bool = True, btc_above: bool = True) -> BreadthValuationPillar:
    return BreadthValuationPillar(
        readings=[
            AssetRegimeReading(
                symbol="^NDX",
                spot_price=Decimal("20500.00") if ndx_above else Decimal("18000.00"),
                dma_200=Decimal("19200.00"),
                above_200_dma=ndx_above,
                pct_stocks_above_200_dma=Decimal("68.50"),
                forward_pe_percentile=Decimal("74.00"),
            ),
            AssetRegimeReading(
                symbol="^NSEI",
                spot_price=Decimal("24200.00") if nsei_above else Decimal("22100.00"),
                dma_200=Decimal("23100.00"),
                above_200_dma=nsei_above,
            ),
            AssetRegimeReading(
                symbol="BTC-USD",
                spot_price=Decimal("91000.00") if btc_above else Decimal("65000.00"),
                dma_200=Decimal("72000.00"),
                above_200_dma=btc_above,
            ),
        ]
    )


def _make_internal_book(
    total_nav: str = "10000000.00",
    cash: str = "500000.00",
    drawdown: str = "3.25",
    concentration: str = "14.50",
) -> InternalBookSyncPillar:
    return InternalBookSyncPillar(
        total_nav_inr=Decimal(total_nav),
        t_plus_1_cash_inr=Decimal(cash),
        drawdown_pct=Decimal(drawdown),
        top_concentration_pct=Decimal(concentration),
        debits_equal_credits=True,
        atomic_lock_verified=True,
    )


def test_happy_path_risk_on_and_net_liquidity_computation() -> None:
    now_epoch = 1_700_000_500
    liq = _make_fresh_liquidity(fetched_at=1_700_000_000, ttl=3600)
    # (7100000 - 750000) / 1000 - 450 = 6350 - 450 = 5900.0000
    assert liq.fed_net_liquidity_usd_b == Decimal("5900.0000")

    stress = StressVolatilityPillar(
        cboe_vix=Decimal("13.20"),
        india_vix=Decimal("12.80"),
        hy_credit_oas_bps=Decimal("310.00"),
    )
    assert stress.stress_level == StressLevel.NORMAL
    assert stress.hedge_alert is False
    assert stress.cash_drag_alert is True

    assessment = evaluate_cio_market_pillars(
        liquidity=liq,
        stress=stress,
        breadth=_make_breadth(True, True, True),
        internal_book=_make_internal_book(),
        now_epoch=now_epoch,
    )
    assert assessment.composite_regime == MarketRegime.RISK_ON
    assert assessment.stress_level == StressLevel.NORMAL
    assert assessment.hedge_alert is False
    assert assessment.cash_drag_alert is True
    assert "RISK_ON_CONSTRUCTIVE" in assessment.action_flags
    assert "CASH_DRAG_ALERT" in assessment.action_flags


def test_risk_off_and_hedge_alerts() -> None:
    now_epoch = 1_700_000_100
    liq = _make_fresh_liquidity(fetched_at=1_700_000_000, ttl=600)

    # 1. Majority below 200-DMA -> RISK_OFF even with elevated (not critical) stress
    elevated_stress = StressVolatilityPillar(
        cboe_vix=Decimal("19.50"),
        india_vix=Decimal("17.10"),
        hy_credit_oas_bps=Decimal("370.00"),
    )
    assert elevated_stress.stress_level == StressLevel.ELEVATED
    assert elevated_stress.hedge_alert is False
    assert elevated_stress.cash_drag_alert is False

    res_breadth_off = evaluate_cio_market_pillars(
        liquidity=liq,
        stress=elevated_stress,
        breadth=_make_breadth(False, False, True),
        internal_book=_make_internal_book(cash="2000000.00", drawdown="12.00", concentration="28.00"),
        now_epoch=now_epoch,
    )
    assert res_breadth_off.composite_regime == MarketRegime.RISK_OFF
    assert res_breadth_off.concentration_alert is True
    assert res_breadth_off.drawdown_alert is True
    assert "RISK_OFF_DEFENSIVE" in res_breadth_off.action_flags
    assert "CONCENTRATION_ALERT" in res_breadth_off.action_flags
    assert "DRAWDOWN_ALERT" in res_breadth_off.action_flags

    # 2. Critical volatility triggers hedge_alert and forces RISK_OFF even if breadth is bullish
    for critical_kwargs in (
        {"cboe_vix": Decimal("25.00"), "india_vix": Decimal("14.00"), "hy_credit_oas_bps": Decimal("300")},
        {"cboe_vix": Decimal("14.00"), "india_vix": Decimal("22.00"), "hy_credit_oas_bps": Decimal("300")},
        {"cboe_vix": Decimal("14.00"), "india_vix": Decimal("14.00"), "hy_credit_oas_bps": Decimal("450")},
    ):
        crit_stress = StressVolatilityPillar(**critical_kwargs)
        assert crit_stress.stress_level == StressLevel.CRITICAL
        assert crit_stress.hedge_alert is True
        crit_res = evaluate_cio_market_pillars(
            liquidity=liq,
            stress=crit_stress,
            breadth=_make_breadth(True, True, True),
            internal_book=_make_internal_book(),
            now_epoch=now_epoch,
        )
        assert crit_res.composite_regime == MarketRegime.RISK_OFF
        assert crit_res.hedge_alert is True
        assert "HEDGE_ALERT" in crit_res.action_flags


def test_negative_invariants_fail_closed() -> None:
    # 1. Stale feed raises ValueError
    liq = _make_fresh_liquidity(fetched_at=1_700_000_000, ttl=300)
    with pytest.raises(ValueError, match="Stale LiquidityRatesPillar"):
        liq.assert_fresh(1_700_000_301)

    with pytest.raises(ValueError, match="Stale LiquidityRatesPillar"):
        evaluate_cio_market_pillars(
            liquidity=liq,
            stress=StressVolatilityPillar(
                cboe_vix=Decimal("15"),
                india_vix=Decimal("15"),
                hy_credit_oas_bps=Decimal("320"),
            ),
            breadth=_make_breadth(),
            internal_book=_make_internal_book(),
            now_epoch=1_700_000_999,
        )

    # 2. usd_inr_spot <= 0 raises
    with pytest.raises(ValueError):
        LiquidityRatesPillar(
            us_10y_yield_pct=Decimal("4.20"),
            fed_total_assets_usd_m=Decimal("7000000"),
            tga_usd_m=Decimal("700000"),
            rrp_usd_b=Decimal("400"),
            usd_inr_spot=Decimal("0"),
            fetched_at_epoch=1_700_000_000,
            ttl_seconds=600,
        )

    # 3. Net liquidity mismatch raises
    with pytest.raises(ValueError, match="fed_net_liquidity_usd_b mismatch"):
        LiquidityRatesPillar(
            us_10y_yield_pct=Decimal("4.20"),
            fed_total_assets_usd_m=Decimal("7000000"),
            tga_usd_m=Decimal("700000"),
            rrp_usd_b=Decimal("400"),
            fed_net_liquidity_usd_b=Decimal("9999"),
            usd_inr_spot=Decimal("84.25"),
            fetched_at_epoch=1_700_000_000,
            ttl_seconds=600,
        )

    # 4. debits_equal_credits=False raises
    with pytest.raises(ValueError, match="debits_equal_credits"):
        InternalBookSyncPillar(
            total_nav_inr=Decimal("1000000"),
            t_plus_1_cash_inr=Decimal("50000"),
            drawdown_pct=Decimal("2"),
            top_concentration_pct=Decimal("10"),
            debits_equal_credits=False,
            atomic_lock_verified=True,
        )

    # 5. atomic_lock_verified=False raises
    with pytest.raises(ValueError, match="atomic_lock_verified"):
        InternalBookSyncPillar(
            total_nav_inr=Decimal("1000000"),
            t_plus_1_cash_inr=Decimal("50000"),
            drawdown_pct=Decimal("2"),
            top_concentration_pct=Decimal("10"),
            debits_equal_credits=True,
            atomic_lock_verified=False,
        )

    # 6. above_200_dma mismatch raises
    with pytest.raises(ValueError, match="above_200_dma mismatch"):
        AssetRegimeReading(
            symbol="^NDX",
            spot_price=Decimal("20000"),
            dma_200=Decimal("19000"),
            above_200_dma=False,
        )

    # 7. Missing required benchmark raises
    with pytest.raises(ValueError, match="missing required benchmarks"):
        BreadthValuationPillar(
            readings=[
                AssetRegimeReading(
                    symbol="^NDX",
                    spot_price=Decimal("20000"),
                    dma_200=Decimal("19000"),
                    above_200_dma=True,
                )
            ]
        )

    # 8. Float input banned
    with pytest.raises(TypeError):
        StressVolatilityPillar(
            cboe_vix=15.5,  # type: ignore[arg-type]
            india_vix=Decimal("14"),
            hy_credit_oas_bps=Decimal("320"),
        )


def test_fred_csv_parser() -> None:
    csv_payload = (
        "observation_date,DGS10\n"
        "2026-11-21,4.21\n"
        "2026-11-22,.\n"
        "2026-11-25,4.3125\n"
        "2026-11-26,.\n"
    )
    assert parse_fred_latest_decimal(csv_payload) == Decimal("4.3125")

    with pytest.raises(ValueError):
        parse_fred_latest_decimal("observation_date,DGS10\n2026-11-26,.\n")


def _build_yahoo_chart_json(closes: list[str | None], spot: str | None = None) -> str:
    meta = {"regularMarketPrice": Decimal(spot)} if spot is not None else {}
    # Serialize using float-free string replacements via json numbers
    raw_closes = ", ".join("null" if c is None else c for c in closes)
    spot_part = f'"regularMarketPrice": {spot}' if spot is not None else ""
    return (
        '{"chart": {"result": [{'
        f'"meta": {{{spot_part}}}, '
        f'"indicators": {{"quote": [{{"close": [{raw_closes}]}}]}}'
        '}], "error": null}}'
    )


def test_yahoo_chart_200_dma_parser() -> None:
    # 205 valid closes (first 5 = 100, last 200 = 200.00 -> 200-DMA = 200.0000) + None gaps
    closes: list[str | None] = ["100.00"] * 5 + [None, None] + ["200.00"] * 199 + ["220.00"]
    # Last 200 valid closes: 199 * 200.00 + 220.00 = 40020.00 / 200 = 200.1000
    payload = _build_yahoo_chart_json(closes, spot="215.50")
    reading = parse_yahoo_chart_reading(
        symbol="^NDX",
        payload=payload,
        pct_stocks_above_200_dma=Decimal("71.25"),
    )
    assert reading.dma_200 == Decimal("200.1000")
    assert reading.spot_price == Decimal("215.5000")
    assert reading.above_200_dma is True
    assert reading.pct_stocks_above_200_dma == Decimal("71.25")

    # Insufficient history (<200 closes) must fail-closed
    short_payload = _build_yahoo_chart_json(["100.00"] * 50, spot="105.00")
    with pytest.raises(ValueError, match="at least 200 closes"):
        parse_yahoo_chart_reading("^NDX", short_payload)


def test_deterministic_market_sync_engine_atomic_persistence(tmp_path: Path) -> None:
    fixtures: dict[str, str] = {
        "DGS10": "DATE,DGS10\n2026-11-26,4.1850\n",
        "WALCL": "DATE,WALCL\n2026-11-26,7050000\n",
        "WTREGEN": "DATE,WTREGEN\n2026-11-26,800000\n",
        "RRPONTSYD": "DATE,RRPONTSYD\n2026-11-26,350\n",
        "BAMLH0A0HYM2": "DATE,BAMLH0A0HYM2\n2026-11-26,3.20\n",
        "INR=X": _build_yahoo_chart_json(["84.10"] * 5, spot="84.4200"),
        "^VIX": _build_yahoo_chart_json(["13.50"] * 5, spot="13.9000"),
        "^INDIAVIX": _build_yahoo_chart_json(["12.80"] * 5, spot="13.1000"),
        "^NDX": _build_yahoo_chart_json(["19000.00"] * 200, spot="20400.0000"),
        "^NSEI": _build_yahoo_chart_json(["23000.00"] * 200, spot="24100.0000"),
        "BTC-USD": _build_yahoo_chart_json(["70000.00"] * 200, spot="92000.0000"),
    }

    def fake_fetcher(url: str) -> str:
        for key, body in fixtures.items():
            if key in url:
                return body
        raise AssertionError(f"Unexpected URL requested: {url}")

    engine = DeterministicMarketSyncEngine(storage_dir=tmp_path, fetcher=fake_fetcher)
    assessment = engine.fetch_and_sync(
        internal_book=_make_internal_book(),
        now_epoch=1_700_001_000,
        ttl_seconds=3600,
    )
    assert isinstance(assessment, CIOMarketAssessment)
    assert assessment.liquidity.usd_inr_spot == Decimal("84.4200")
    assert assessment.liquidity.fed_net_liquidity_usd_b == Decimal("5900.0000")
    assert assessment.stress.hy_credit_oas_bps == Decimal("320.0000")
    assert assessment.composite_regime == MarketRegime.RISK_ON

    state_file = tmp_path / "cio_market_pillars.json"
    assert state_file.is_file()
    assert not state_file.with_suffix(".tmp").exists()

    loaded = engine.load_latest_assessment()
    assert loaded == assessment
    raw_json = json.loads(state_file.read_text(encoding="utf-8"), parse_float=Decimal)
    assert raw_json["composite_regime"] == "RISK_ON"


def test_dgs10_failure_falls_back_to_yahoo_tnx(tmp_path: Path) -> None:
    fixtures: dict[str, str] = {
        "WALCL": "DATE,WALCL\n2026-11-26,7050000\n",
        "WTREGEN": "DATE,WTREGEN\n2026-11-26,800000\n",
        "RRPONTSYD": "DATE,RRPONTSYD\n2026-11-26,350\n",
        "BAMLH0A0HYM2": "DATE,BAMLH0A0HYM2\n2026-11-26,3.20\n",
        "INR=X": _build_yahoo_chart_json(["84.10"] * 5, spot="84.4200"),
        "^VIX": _build_yahoo_chart_json(["13.50"] * 5, spot="13.9000"),
        "^INDIAVIX": _build_yahoo_chart_json(["12.80"] * 5, spot="13.1000"),
        "^NDX": _build_yahoo_chart_json(["19000.00"] * 200, spot="20400.0000"),
        "^NSEI": _build_yahoo_chart_json(["23000.00"] * 200, spot="24100.0000"),
        "BTC-USD": _build_yahoo_chart_json(["70000.00"] * 200, spot="92000.0000"),
        "%5ETNX": _build_yahoo_chart_json(["48.90", "49.10"], spot="49.10"),
    }
    requested_urls: list[str] = []

    def fake_fetcher(url: str) -> str:
        requested_urls.append(url)
        if "DGS10" in url:
            raise RuntimeError("FRED DGS10 HTTP timeout")
        for key, body in fixtures.items():
            if key in url:
                return body
        raise AssertionError(f"Unexpected URL requested: {url}")

    engine = DeterministicMarketSyncEngine(storage_dir=tmp_path, fetcher=fake_fetcher)
    assessment = engine.fetch_and_sync(
        internal_book=_make_internal_book(),
        now_epoch=1_700_001_000,
        ttl_seconds=3600,
    )
    assert any("%5ETNX" in u for u in requested_urls)
    assert assessment.liquidity.us_10y_yield_pct == Decimal("4.9100")
    assert isinstance(assessment.liquidity.us_10y_yield_pct, Decimal)


def test_storage_dir_env_override_and_readonly_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_dir = tmp_path / "env_portfolio_state"
    monkeypatch.setenv("FDE_PORTFOLIO_STATE_DIR", str(env_dir))
    engine_env = DeterministicMarketSyncEngine(storage_dir=None)
    assert engine_env.storage_dir == env_dir
    assert env_dir.is_dir()

    monkeypatch.delenv("FDE_PORTFOLIO_STATE_DIR", raising=False)
    fake_home = tmp_path / "fake_home"
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(os, "access", lambda _path, _mode: False)

    engine_fallback = DeterministicMarketSyncEngine(storage_dir=None)
    expected_dir = fake_home / ".fde_state" / "portfolio"
    assert engine_fallback.storage_dir == expected_dir
    assert expected_dir.is_dir()


def test_default_http_fetch_retry_and_fred_curl_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleep_calls: list[int] = []
    urlopen_headers: list[dict[str, str]] = []
    curl_cmds: list[list[str]] = []

    monkeypatch.setattr(time, "sleep", lambda secs: sleep_calls.append(int(secs)))

    def failing_urlopen(req: urllib.request.Request, timeout: int = 15):
        urlopen_headers.append(dict(req.header_items()))
        raise TimeoutError("simulated timeout")

    monkeypatch.setattr(urllib.request, "urlopen", failing_urlopen)

    def fake_subprocess_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        curl_cmds.append(cmd)
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout="observation_date,DGS10\n2026-11-26,4.2500\n",
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_subprocess_run)

    fred_url = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10"
    body = DeterministicMarketSyncEngine._default_http_fetch(fred_url)
    assert "4.2500" in body
    assert len(urlopen_headers) == 3
    assert sleep_calls == [1, 2]
    assert all("User-agent" in h or "User-Agent" in h for h in urlopen_headers)
    assert len(curl_cmds) == 1
    assert "--http1.1" in curl_cmds[0]
    assert "-sS" in curl_cmds[0]
    assert "--max-time" in curl_cmds[0]
    assert "20" in curl_cmds[0]
    assert fred_url in curl_cmds[0]

    # Non-FRED URL must not invoke curl fallback
    curl_cmds.clear()
    with pytest.raises(TimeoutError):
        DeterministicMarketSyncEngine._default_http_fetch(
            "https://query1.finance.yahoo.com/v8/finance/chart/%5EVIX"
        )
    assert curl_cmds == []


def test_parse_fred_json_observations_and_missing_dot_skip() -> None:
    payload = json.dumps(
        {
            "observations": [
                {"date": "2026-11-26", "value": "."},
                {"date": "2026-11-25", "value": "4.3125"},
                {"date": "2026-11-24", "value": "4.2900"},
            ]
        }
    )
    assert parse_fred_json_observations(payload) == Decimal("4.3125")

    with pytest.raises(ValueError, match="no valid numeric observations"):
        parse_fred_json_observations(json.dumps({"observations": [{"date": "2026-11-26", "value": "."}]}))

    with pytest.raises(ValueError, match="no observation rows"):
        parse_fred_json_observations(json.dumps({"observations": []}))

    with pytest.raises(ValueError):
        parse_fred_json_observations("{bad-json")


def test_get_fred_api_key_env_and_keychain_mock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRED_API_KEY", "  env-secret-key-123  ")
    assert get_fred_api_key() == "env-secret-key-123"

    monkeypatch.delenv("FRED_API_KEY", raising=False)
    calls: list[list[str]] = []

    def fake_keychain_ok(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="  kc-secret-456 \n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_keychain_ok)
    assert get_fred_api_key() == "kc-secret-456"
    assert calls == [["security", "find-generic-password", "-s", "FRED_API_KEY", "-w"]]

    def fake_keychain_miss(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=cmd, returncode=44, stdout="", stderr="not found")

    monkeypatch.setattr(subprocess, "run", fake_keychain_miss)
    assert get_fred_api_key() is None


def test_fred_json_api_fetch_and_csv_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRED_API_KEY", "test-fred-key")
    json_fixtures: dict[str, str] = {
        "DGS10": json.dumps({"observations": [{"value": "."}, {"value": "4.2250"}]}),
        "WALCL": json.dumps({"observations": [{"value": "7120000"}]}),
        "WTREGEN": json.dumps({"observations": [{"value": "720000"}]}),
        "RRPONTSYD": json.dumps({"observations": [{"value": "400"}]}),
        "BAMLH0A0HYM2": json.dumps({"observations": [{"value": "3.15"}]}),
    }
    yahoo_fixtures: dict[str, str] = {
        "INR=X": _build_yahoo_chart_json(["84.10"] * 5, spot="84.5000"),
        "^VIX": _build_yahoo_chart_json(["13.50"] * 5, spot="14.1000"),
        "^INDIAVIX": _build_yahoo_chart_json(["12.80"] * 5, spot="13.2000"),
        "^NDX": _build_yahoo_chart_json(["19000.00"] * 200, spot="20400.0000"),
        "^NSEI": _build_yahoo_chart_json(["23000.00"] * 200, spot="24100.0000"),
        "BTC-USD": _build_yahoo_chart_json(["70000.00"] * 200, spot="92000.0000"),
    }
    requested_urls: list[str] = []

    def fake_fetcher(url: str) -> str:
        requested_urls.append(url)
        if "api.stlouisfed.org" in url:
            for key, body in json_fixtures.items():
                if f"series_id={key}" in url:
                    return body
        for key, body in yahoo_fixtures.items():
            if key in url:
                return body
        raise AssertionError(f"Unexpected URL: {url}")

    engine = DeterministicMarketSyncEngine(storage_dir=tmp_path, fetcher=fake_fetcher)
    assessment = engine.fetch_and_sync(
        internal_book=_make_internal_book(),
        now_epoch=1_700_002_000,
        ttl_seconds=3600,
    )
    assert any("api.stlouisfed.org/fred/series/observations" in u for u in requested_urls)
    assert assessment.liquidity.us_10y_yield_pct == Decimal("4.2250")
    assert assessment.liquidity.fed_net_liquidity_usd_b == Decimal("6000.0000")
    assert assessment.liquidity.fred_source == "fred_json"
    assert assessment.stress.credit_source == "fred_json"
    assert assessment.fred_source == "fred_json"
    assert assessment.credit_source == "fred_json"


def test_bamlh0a0hym2_failure_falls_back_to_yahoo_hyg_lqd_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    # HYG/LQD 200-DMA = 80/100 = 0.80; spot = 76/100 = 0.76 -> (0.80 - 0.76)/0.80 * 5000 = 250 -> 350 + 250 = 600.00 bps
    fixtures: dict[str, str] = {
        "DGS10": "DATE,DGS10\n2026-11-26,4.2000\n",
        "WALCL": "DATE,WALCL\n2026-11-26,7050000\n",
        "WTREGEN": "DATE,WTREGEN\n2026-11-26,800000\n",
        "RRPONTSYD": "DATE,RRPONTSYD\n2026-11-26,350\n",
        "INR=X": _build_yahoo_chart_json(["84.10"] * 5, spot="84.4200"),
        "^VIX": _build_yahoo_chart_json(["13.50"] * 5, spot="14.0000"),
        "^INDIAVIX": _build_yahoo_chart_json(["12.80"] * 5, spot="13.5000"),
        "^NDX": _build_yahoo_chart_json(["19000.00"] * 200, spot="20400.0000"),
        "^NSEI": _build_yahoo_chart_json(["23000.00"] * 200, spot="24100.0000"),
        "BTC-USD": _build_yahoo_chart_json(["70000.00"] * 200, spot="92000.0000"),
        "chart/HYG": _build_yahoo_chart_json(["80.00"] * 200, spot="76.0000"),
        "chart/LQD": _build_yahoo_chart_json(["100.00"] * 200, spot="100.0000"),
    }

    def fake_fetcher(url: str) -> str:
        if "BAMLH0A0HYM2" in url:
            raise RuntimeError("FRED BAMLH0A0HYM2 timeout")
        for key, body in fixtures.items():
            if key in url:
                return body
        raise AssertionError(f"Unexpected URL: {url}")

    engine = DeterministicMarketSyncEngine(
        storage_dir=tmp_path, fetcher=fake_fetcher, fred_api_key=""
    )
    assessment = engine.fetch_and_sync(
        internal_book=_make_internal_book(),
        now_epoch=1_700_003_000,
        ttl_seconds=3600,
    )
    assert assessment.stress.hy_credit_oas_bps == Decimal("600.0000")
    assert assessment.stress.credit_source == "yahoo_hyg_lqd_proxy"
    assert assessment.credit_source == "yahoo_hyg_lqd_proxy"
    assert assessment.stress.hedge_alert is True
    assert assessment.composite_regime == MarketRegime.RISK_OFF


def test_fed_balance_sheet_cached_fallback_and_strict_fred(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    base_fixtures: dict[str, str] = {
        "DGS10": "DATE,DGS10\n2026-11-26,4.1850\n",
        "WALCL": "DATE,WALCL\n2026-11-26,7050000\n",
        "WTREGEN": "DATE,WTREGEN\n2026-11-26,800000\n",
        "RRPONTSYD": "DATE,RRPONTSYD\n2026-11-26,350\n",
        "BAMLH0A0HYM2": "DATE,BAMLH0A0HYM2\n2026-11-26,3.20\n",
        "INR=X": _build_yahoo_chart_json(["84.10"] * 5, spot="84.4200"),
        "^VIX": _build_yahoo_chart_json(["13.50"] * 5, spot="13.9000"),
        "^INDIAVIX": _build_yahoo_chart_json(["12.80"] * 5, spot="13.1000"),
        "^NDX": _build_yahoo_chart_json(["19000.00"] * 200, spot="20400.0000"),
        "^NSEI": _build_yahoo_chart_json(["23000.00"] * 200, spot="24100.0000"),
        "BTC-USD": _build_yahoo_chart_json(["70000.00"] * 200, spot="92000.0000"),
    }

    # No cache yet + WALCL fails -> must raise
    def failing_fed_fetcher(url: str) -> str:
        if any(s in url for s in ("WALCL", "WTREGEN", "RRPONTSYD", "DGS10")):
            raise RuntimeError("FRED offline")
        if "%5ETNX" in url:
            return _build_yahoo_chart_json(["45.50"], spot="45.50")
        for key, body in base_fixtures.items():
            if key in url:
                return body
        raise AssertionError(f"Unexpected URL: {url}")

    engine = DeterministicMarketSyncEngine(
        storage_dir=tmp_path, fetcher=failing_fed_fetcher, fred_api_key=""
    )
    with pytest.raises(RuntimeError, match="FRED offline"):
        engine.fetch_and_sync(internal_book=_make_internal_book(), now_epoch=1_700_000_000)

    # Seed valid cache first
    def seed_fetcher(url: str) -> str:
        for key, body in base_fixtures.items():
            if key in url:
                return body
        raise AssertionError(f"Unexpected URL: {url}")

    seeder = DeterministicMarketSyncEngine(
        storage_dir=tmp_path, fetcher=seed_fetcher, fred_api_key=""
    )
    seeder.fetch_and_sync(internal_book=_make_internal_book(), now_epoch=1_700_000_100)

    # Now WALCL/WTREGEN/RRPONTSYD/DGS10 fail, but INR=X and ^TNX stay live!
    def cached_fallback_fetcher(url: str) -> str:
        if "INR=X" in url:
            return _build_yahoo_chart_json(["85.10"] * 5, spot="85.2500")
        return failing_fed_fetcher(url)

    resumed_engine = DeterministicMarketSyncEngine(
        storage_dir=tmp_path, fetcher=cached_fallback_fetcher, fred_api_key=""
    )
    assessment = resumed_engine.fetch_and_sync(
        internal_book=_make_internal_book(),
        now_epoch=1_700_001_000,
    )
    assert assessment.liquidity.fed_total_assets_usd_m == Decimal("7050000.0000")
    assert assessment.liquidity.tga_usd_m == Decimal("800000.0000")
    assert assessment.liquidity.rrp_usd_b == Decimal("350.0000")
    assert assessment.liquidity.us_10y_yield_pct == Decimal("4.5500")
    assert assessment.liquidity.usd_inr_spot == Decimal("85.2500")
    assert assessment.liquidity.fred_source == "cached_snapshot"
    assert assessment.fred_source == "cached_snapshot"

    with pytest.raises(RuntimeError, match="FRED offline"):
        resumed_engine.fetch_and_sync(
            internal_book=_make_internal_book(),
            now_epoch=1_700_001_500,
            strict_fred=True,
        )


def test_yahoo_429_rotates_to_query2_and_paces_default_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Hermetic fetcher test: _fetch_yahoo_chart falls back from query1 (429) to query2
    requested_urls: list[str] = []
    expected_payload = _build_yahoo_chart_json(["13.50"] * 5, spot="14.1200")

    def yahoo_429_fetcher(url: str) -> str:
        requested_urls.append(url)
        if "query1.finance.yahoo.com" in url:
            raise urllib.error.HTTPError(
                url=url, code=429, msg="Too Many Requests", hdrs=None, fp=None
            )
        if "query2.finance.yahoo.com" in url:
            return expected_payload
        raise AssertionError(f"Unexpected URL: {url}")

    engine = DeterministicMarketSyncEngine(storage_dir=tmp_path, fetcher=yahoo_429_fetcher)
    body = engine._fetch_yahoo_chart("^VIX")
    assert body == expected_payload
    assert len(requested_urls) == 2
    assert requested_urls[0].startswith("https://query1.finance.yahoo.com/")
    assert requested_urls[1].startswith("https://query2.finance.yahoo.com/")

    # 2. _default_http_fetch 429 exponential backoff (1.5s, 3.0s) + query2 rotation + headers
    sleep_calls: list[Decimal] = []
    seen_urls: list[str] = []
    seen_headers: list[dict[str, str]] = []
    monkeypatch.setattr(time, "sleep", lambda secs: sleep_calls.append(Decimal(str(secs))))

    class _FakeResp:
        def __init__(self, payload: str) -> None:
            self._payload = payload

        def read(self) -> bytes:
            return self._payload.encode("utf-8")

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def fake_urlopen(req: urllib.request.Request, timeout: int = 15) -> _FakeResp:
        seen_urls.append(req.full_url)
        seen_headers.append({k.lower(): v for k, v in req.header_items()})
        if len(seen_urls) < 3:
            raise urllib.error.HTTPError(
                url=req.full_url,
                code=429,
                msg="Too Many Requests",
                hdrs=None,
                fp=None,
            )
        return _FakeResp(expected_payload)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    real_engine = DeterministicMarketSyncEngine(storage_dir=tmp_path)
    paced_body = real_engine._fetch_yahoo_chart("^VIX")
    assert paced_body == expected_payload
    assert sleep_calls == [Decimal("0.4"), Decimal("1.5"), Decimal("3.0")]
    assert seen_urls[0].startswith("https://query1.finance.yahoo.com/")
    assert seen_urls[1].startswith("https://query2.finance.yahoo.com/")
    assert seen_urls[2].startswith("https://query2.finance.yahoo.com/")
    assert all("Chrome/120.0.0.0" in h.get("user-agent", "") for h in seen_headers)
    assert all(h.get("accept") == "application/json,text/csv,*/*" for h in seen_headers)


def test_parse_fred_observations_list_and_build_asset_reading_200_dma() -> None:
    obs = [{"date": "2026-11-26", "value": "."}]
    # Latest 200 valid values: spot=21000.00, next 199=19900.00, plus 10 older=10000.00 (ignored in 200-DMA)
    obs.append({"date": "2026-11-25", "value": "21000.00"})
    obs.extend({"date": f"2026-01-{i:02d}", "value": "19900.00"} for i in range(199))
    obs.extend({"date": f"2025-01-{i:02d}", "value": "10000.00"} for i in range(10))

    parsed = parse_fred_observations_list(json.dumps({"observations": obs}))
    assert len(parsed) == 210
    assert parsed[0] == Decimal("21000.00")
    assert all(isinstance(v, Decimal) for v in parsed)

    # 200-DMA = (21000 + 199 * 19900) / 200 = (21000 + 3960100) / 200 = 3981100 / 200 = 19905.5000
    reading = build_asset_reading_from_fred("^NDX", parsed)
    assert reading.symbol == "^NDX"
    assert reading.spot_price == Decimal("21000.0000")
    assert reading.dma_200 == Decimal("19905.5000")
    assert reading.above_200_dma is True

    # Bearish case below 200-DMA
    bearish_vals = [Decimal("18000.00")] + [Decimal("20000.00")] * 199
    bearish_reading = build_asset_reading_from_fred("^NDX", bearish_vals)
    assert bearish_reading.above_200_dma is False

    with pytest.raises(ValueError, match="cannot be empty"):
        build_asset_reading_from_fred("^NDX", [])


def test_parse_nse_all_indices_and_referer_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nse_payload = json.dumps(
        {
            "data": [
                {"index": "NIFTY BANK", "last": 52100.5},
                {"index": "NIFTY 50", "last": "24,250.75"},
                {"index": "INDIA VIX", "last": 13.45},
            ]
        }
    )
    nifty, india_vix = parse_nse_all_indices(nse_payload)
    assert nifty == Decimal("24250.7500")
    assert india_vix == Decimal("13.4500")

    with pytest.raises(ValueError, match="missing required"):
        parse_nse_all_indices(json.dumps({"data": [{"index": "NIFTY 50", "last": 24000}]}))

    seen_headers: list[dict[str, str]] = []

    class _Resp:
        def __init__(self, body: str) -> None:
            self._body = body

        def read(self) -> bytes:
            return self._body.encode("utf-8")

        def __enter__(self) -> "_Resp":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def fake_urlopen(req: urllib.request.Request, timeout: int = 15) -> _Resp:
        seen_headers.append({k.lower(): v for k, v in req.header_items()})
        return _Resp(nse_payload)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    fetched = DeterministicMarketSyncEngine._default_http_fetch(
        DeterministicMarketSyncEngine.NSE_ALL_INDICES_URL
    )
    assert fetched == nse_payload
    assert seen_headers[0]["referer"] == "https://www.nseindia.com/"


def test_yahoo_429_golden_copy_cascade_to_fred_and_nse_and_lkg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRED_API_KEY", "test-fred-key")
    ndx_obs = [{"value": "20500.00"}] + [{"value": "19000.00"} for _ in range(199)]
    btc_obs = [{"value": "91000.00"}] + [{"value": "70000.00"} for _ in range(199)]

    fred_json_fixtures: dict[str, str] = {
        "DGS10": json.dumps({"observations": [{"value": "4.2000"}]}),
        "WALCL": json.dumps({"observations": [{"value": "7050000"}]}),
        "WTREGEN": json.dumps({"observations": [{"value": "800000"}]}),
        "RRPONTSYD": json.dumps({"observations": [{"value": "350"}]}),
        "BAMLH0A0HYM2": json.dumps({"observations": [{"value": "3.20"}]}),
        "DEXINUS": json.dumps({"observations": [{"value": "."}, {"value": "84.5500"}]}),
        "VIXCLS": json.dumps({"observations": [{"value": "14.2500"}]}),
        "NASDAQ100": json.dumps({"observations": ndx_obs}),
        "CBBTCUSD": json.dumps({"observations": btc_obs}),
    }
    nse_payload = json.dumps(
        {
            "data": [
                {"index": "NIFTY 50", "last": 24300.25},
                {"index": "INDIA VIX", "last": 13.8},
            ]
        }
    )
    requested_urls: list[str] = []

    def cascade_fetcher(url: str) -> str:
        requested_urls.append(url)
        if "finance.yahoo.com" in url:
            raise urllib.error.HTTPError(
                url=url, code=429, msg="Too Many Requests", hdrs=None, fp=None
            )
        if "api.stlouisfed.org" in url:
            for key, body in fred_json_fixtures.items():
                if f"series_id={key}" in url:
                    return body
        if "nseindia.com/api/allIndices" in url:
            return nse_payload
        raise AssertionError(f"Unexpected URL: {url}")

    engine = DeterministicMarketSyncEngine(storage_dir=tmp_path, fetcher=cascade_fetcher)
    assessment = engine.fetch_and_sync(
        internal_book=_make_internal_book(),
        now_epoch=1_700_004_000,
        ttl_seconds=3600,
    )
    assert assessment.liquidity.usd_inr_spot == Decimal("84.5500")
    assert assessment.stress.cboe_vix == Decimal("14.2500")
    assert assessment.stress.india_vix == Decimal("13.8000")
    assert assessment.fallback_used is False
    assert assessment.source_lineage == {
        "USD/INR": SourceTier.TIER_1_FRED,
        "CBOE VIX": SourceTier.TIER_1_FRED,
        "Nasdaq 100": SourceTier.TIER_1_FRED,
        "Bitcoin": SourceTier.TIER_1_FRED,
        "Nifty 50": SourceTier.TIER_3_PROXY,
        "India VIX": SourceTier.TIER_3_PROXY,
    }
    assert any("series_id=NASDAQ100" in u and "limit=250" in u for u in requested_urls)
    assert any("series_id=CBBTCUSD" in u and "limit=250" in u for u in requested_urls)

    # Now NSE also fails -> falls back to TIER_4_LKG from state_file (fallback_used=True)
    def lkg_fetcher(url: str) -> str:
        if "nseindia.com/api/allIndices" in url:
            raise urllib.error.HTTPError(
                url=url, code=403, msg="Forbidden", hdrs=None, fp=None
            )
        return cascade_fetcher(url)

    lkg_engine = DeterministicMarketSyncEngine(storage_dir=tmp_path, fetcher=lkg_fetcher)
    lkg_assessment = lkg_engine.fetch_and_sync(
        internal_book=_make_internal_book(),
        now_epoch=1_700_004_500,
        ttl_seconds=3600,
    )
    assert lkg_assessment.fallback_used is True
    assert lkg_assessment.stress.india_vix == Decimal("13.8000")
    assert lkg_assessment.source_lineage["Nifty 50"] == SourceTier.TIER_4_LKG
    assert lkg_assessment.source_lineage["India VIX"] == SourceTier.TIER_4_LKG

    # Fresh dir with no LKG + NSE failure -> fail-closed
    empty_engine = DeterministicMarketSyncEngine(
        storage_dir=tmp_path / "empty_lkg", fetcher=lkg_fetcher
    )
    with pytest.raises(urllib.error.HTTPError):
        empty_engine.fetch_and_sync(
            internal_book=_make_internal_book(),
            now_epoch=1_700_005_000,
        )


def test_lkg_and_cached_snapshot_preserve_fetched_at_epoch_and_fail_on_ttl_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRED_API_KEY", "test-fred-key")
    ndx_obs = [{"value": "20500.00"}] + [{"value": "19000.00"} for _ in range(199)]
    btc_obs = [{"value": "91000.00"}] + [{"value": "70000.00"} for _ in range(199)]
    fred_json_fixtures: dict[str, str] = {
        "DGS10": json.dumps({"observations": [{"value": "4.2000"}]}),
        "WALCL": json.dumps({"observations": [{"value": "7050000"}]}),
        "WTREGEN": json.dumps({"observations": [{"value": "800000"}]}),
        "RRPONTSYD": json.dumps({"observations": [{"value": "350"}]}),
        "BAMLH0A0HYM2": json.dumps({"observations": [{"value": "3.20"}]}),
        "DEXINUS": json.dumps({"observations": [{"value": "84.5500"}]}),
        "VIXCLS": json.dumps({"observations": [{"value": "14.2500"}]}),
        "NASDAQ100": json.dumps({"observations": ndx_obs}),
        "CBBTCUSD": json.dumps({"observations": btc_obs}),
    }
    yahoo_nsei = _build_yahoo_chart_json(["23000.00"] * 200, spot="24300.2500")
    yahoo_india_vix = _build_yahoo_chart_json(["13.50"] * 5, spot="13.8000")

    def seed_fetcher(url: str) -> str:
        if "^NSEI" in url or "%5ENSEI" in url:
            return yahoo_nsei
        if "^INDIAVIX" in url or "%5EINDIAVIX" in url:
            return yahoo_india_vix
        if "finance.yahoo.com" in url:
            raise urllib.error.HTTPError(
                url=url, code=429, msg="Too Many Requests", hdrs=None, fp=None
            )
        if "api.stlouisfed.org" in url:
            for key, body in fred_json_fixtures.items():
                if f"series_id={key}" in url:
                    return body
        raise AssertionError(f"Unexpected URL: {url}")

    seed_epoch = 1_700_000_000
    engine = DeterministicMarketSyncEngine(storage_dir=tmp_path, fetcher=seed_fetcher)
    seeded = engine.fetch_and_sync(
        internal_book=_make_internal_book(),
        now_epoch=seed_epoch,
        ttl_seconds=3600,
    )
    assert seeded.liquidity.fetched_at_epoch == seed_epoch

    # 1. TIER_4_LKG within TTL preserves original seed_epoch (not overwritten with eval_epoch)
    def lkg_fetcher(url: str) -> str:
        if "nseindia.com/api/allIndices" in url:
            raise urllib.error.HTTPError(
                url=url, code=403, msg="Forbidden", hdrs=None, fp=None
            )
        if "^NSEI" in url or "%5ENSEI" in url or "^INDIAVIX" in url or "%5EINDIAVIX" in url:
            raise urllib.error.HTTPError(
                url=url, code=429, msg="Too Many Requests", hdrs=None, fp=None
            )
        return seed_fetcher(url)

    lkg_engine = DeterministicMarketSyncEngine(storage_dir=tmp_path, fetcher=lkg_fetcher)
    lkg_fresh = lkg_engine.fetch_and_sync(
        internal_book=_make_internal_book(),
        now_epoch=seed_epoch + 1200,
        ttl_seconds=3600,
    )
    assert lkg_fresh.fallback_used is True
    assert lkg_fresh.liquidity.fetched_at_epoch == seed_epoch
    assert lkg_fresh.evaluated_at_epoch == seed_epoch + 1200

    # 2. TIER_4_LKG past TTL MUST fail-closed (no TTL bypass!)
    with pytest.raises(ValueError, match="Stale LiquidityRatesPillar"):
        lkg_engine.fetch_and_sync(
            internal_book=_make_internal_book(),
            now_epoch=seed_epoch + 3601,
            ttl_seconds=3600,
        )

    # 3. cached_snapshot FRED fallback preserves original seed_epoch and fails past TTL
    def cached_fred_fetcher(url: str) -> str:
        if any(s in url for s in ("WALCL", "WTREGEN", "RRPONTSYD")):
            raise RuntimeError("FRED WALCL offline")
        return seed_fetcher(url)

    cached_engine = DeterministicMarketSyncEngine(
        storage_dir=tmp_path, fetcher=cached_fred_fetcher
    )
    cached_fresh = cached_engine.fetch_and_sync(
        internal_book=_make_internal_book(),
        now_epoch=seed_epoch + 900,
        ttl_seconds=3600,
    )
    assert cached_fresh.fred_source == "cached_snapshot"
    assert cached_fresh.liquidity.fetched_at_epoch == seed_epoch

    with pytest.raises(ValueError, match="Stale LiquidityRatesPillar"):
        cached_engine.fetch_and_sync(
            internal_book=_make_internal_book(),
            now_epoch=seed_epoch + 4000,
            ttl_seconds=3600,
        )


def test_missing_lkg_nsei_remains_honest_degraded_not_forced_to_spot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRED_API_KEY", "test-fred-key")
    # Bearish NDX and bearish BTC, while NSEI comes from TIER_3_PROXY with NO LKG 200-DMA
    ndx_obs = [{"value": "17000.00"}] + [{"value": "19000.00"} for _ in range(199)]
    btc_obs = [{"value": "60000.00"}] + [{"value": "70000.00"} for _ in range(199)]
    fred_json_fixtures: dict[str, str] = {
        "DGS10": json.dumps({"observations": [{"value": "4.2000"}]}),
        "WALCL": json.dumps({"observations": [{"value": "7050000"}]}),
        "WTREGEN": json.dumps({"observations": [{"value": "800000"}]}),
        "RRPONTSYD": json.dumps({"observations": [{"value": "350"}]}),
        "BAMLH0A0HYM2": json.dumps({"observations": [{"value": "3.20"}]}),
        "DEXINUS": json.dumps({"observations": [{"value": "84.5500"}]}),
        "VIXCLS": json.dumps({"observations": [{"value": "14.2500"}]}),
        "NASDAQ100": json.dumps({"observations": ndx_obs}),
        "CBBTCUSD": json.dumps({"observations": btc_obs}),
    }
    nse_payload = json.dumps(
        {
            "data": [
                {"index": "NIFTY 50", "last": "24300.25"},
                {"index": "INDIA VIX", "last": "13.80"},
            ]
        }
    )

    def proxy_fetcher(url: str) -> str:
        if "finance.yahoo.com" in url:
            raise urllib.error.HTTPError(
                url=url, code=429, msg="Too Many Requests", hdrs=None, fp=None
            )
        if "api.stlouisfed.org" in url:
            for key, body in fred_json_fixtures.items():
                if f"series_id={key}" in url:
                    return body
        if "nseindia.com/api/allIndices" in url:
            return nse_payload
        raise AssertionError(f"Unexpected URL: {url}")

    engine = DeterministicMarketSyncEngine(storage_dir=tmp_path, fetcher=proxy_fetcher)
    assessment = engine.fetch_and_sync(
        internal_book=_make_internal_book(),
        now_epoch=1_700_000_000,
        ttl_seconds=3600,
    )
    nsei = next(r for r in assessment.breadth.readings if r.symbol == "^NSEI")
    assert nsei.spot_price == Decimal("24300.2500")
    assert nsei.dma_200 is None
    assert nsei.above_200_dma is None
    assert assessment.source_lineage["Nifty 50"] == SourceTier.TIER_3_PROXY

    # If 1 benchmark is bullish, 1 bearish, and ^NSEI has unknown 200-DMA (None),
    # BreadthValuationPillar MUST NOT fabricate a bullish vote -> remains RISK_OFF.
    degraded_breadth = BreadthValuationPillar(
        readings=[
            AssetRegimeReading(
                symbol="^NDX",
                spot_price=Decimal("20000"),
                dma_200=Decimal("19000"),
                above_200_dma=True,
            ),
            AssetRegimeReading(
                symbol="^NSEI",
                spot_price=Decimal("24300.25"),
                dma_200=None,
                above_200_dma=None,
            ),
            AssetRegimeReading(
                symbol="BTC-USD",
                spot_price=Decimal("60000"),
                dma_200=Decimal("70000"),
                above_200_dma=False,
            ),
        ]
    )
    assert degraded_breadth.market_regime == MarketRegime.RISK_OFF

    with pytest.raises(ValueError, match="above_200_dma must be None"):
        AssetRegimeReading(
            symbol="^NSEI",
            spot_price=Decimal("24300.25"),
            dma_200=None,
            above_200_dma=True,
        )


def test_models_reject_float_inputs() -> None:
    from services.portfolio.models import (
        AssetAllocation,
        AssetClass,
        HoldingItem,
        PortfolioSnapshot,
        ValuationMetrics,
    )

    with pytest.raises(TypeError, match="float forbidden"):
        HoldingItem(
            holding_id="H-FLOAT",
            symbol="TCS",
            name="TCS Ltd",
            asset_class=AssetClass.IND_STOCK,
            units=10.0,
            avg_price=Decimal("100.00"),
            current_price=Decimal("100.00"),
            invested_value=Decimal("1000.00"),
            current_value=Decimal("1000.00"),
            unrealized_pnl=Decimal("0.00"),
            unrealized_pnl_pct=Decimal("0.00"),
        )

    with pytest.raises(TypeError, match="float forbidden"):
        AssetAllocation(
            asset_class=AssetClass.IND_STOCK,
            total_current_value=1000.0,
            total_invested_value=Decimal("1000.00"),
            total_unrealized_pnl=Decimal("0.00"),
            percentage_of_networth=Decimal("100.00"),
            holding_count=1,
        )

    item = HoldingItem(
        holding_id="H-DEC",
        symbol="TCS",
        name="TCS Ltd",
        asset_class=AssetClass.IND_STOCK,
        units=Decimal("10.000"),
        avg_price=Decimal("100.00"),
        current_price=Decimal("100.00"),
        invested_value=Decimal("1000.00"),
        current_value=Decimal("1000.00"),
        unrealized_pnl=Decimal("0.00"),
        unrealized_pnl_pct=Decimal("0.00"),
    )
    alloc = AssetAllocation(
        asset_class=AssetClass.IND_STOCK,
        total_current_value=Decimal("1000.00"),
        total_invested_value=Decimal("1000.00"),
        total_unrealized_pnl=Decimal("0.00"),
        percentage_of_networth=Decimal("100.00"),
        holding_count=1,
    )
    with pytest.raises(TypeError, match="float forbidden"):
        PortfolioSnapshot(
            snapshot_id="S-FLOAT",
            account_id="ACC-1",
            total_assets_value=1000.0,
            total_liabilities_value=Decimal("0.00"),
            total_networth=Decimal("1000.00"),
            total_invested=Decimal("1000.00"),
            total_unrealized_pnl=Decimal("0.00"),
            total_unrealized_pnl_pct=Decimal("0.00"),
            holdings=[item],
            allocations=[alloc],
        )

    with pytest.raises(TypeError, match="float forbidden"):
        ValuationMetrics(
            account_id="ACC-1",
            total_networth=1000.0,
            total_invested=Decimal("1000.00"),
            total_unrealized_pnl=Decimal("0.00"),
            total_unrealized_pnl_pct=Decimal("0.00"),
        )


def test_bridges_surface_errors_and_parse_decimal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.portfolio import groww_bridge, kite_bridge

    class _Resp:
        def __init__(self, body: str) -> None:
            self._body = body

        def read(self) -> bytes:
            return self._body.encode("utf-8")

        def __enter__(self) -> "_Resp":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    # Success payloads preserve Decimal (not float)
    monkeypatch.setattr(
        kite_bridge.urllib.request,
        "urlopen",
        lambda *_a, **_k: _Resp(json.dumps({"status": "success", "data": [{"last_price": 1234.56}]})),
    )
    k_holdings = kite_bridge.fetch_kite_holdings("tok")
    assert isinstance(k_holdings[0]["last_price"], Decimal)
    assert k_holdings[0]["last_price"] == Decimal("1234.56")

    monkeypatch.setattr(
        groww_bridge.urllib.request,
        "urlopen",
        lambda *_a, **_k: _Resp(json.dumps({"userHoldings": [{"ltp": 98.75}]})),
    )
    g_stocks = groww_bridge.fetch_groww_stocks("tok")
    assert isinstance(g_stocks[0]["ltp"], Decimal)
    assert g_stocks[0]["ltp"] == Decimal("98.75")

    # Network / error responses raise structured errors instead of silent [] / {}
    def _boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("connection refused")

    monkeypatch.setattr(kite_bridge.urllib.request, "urlopen", _boom)
    with pytest.raises(kite_bridge.KiteBridgeError, match="connection refused"):
        kite_bridge.verify_kite_enctoken("tok")
    with pytest.raises(kite_bridge.KiteBridgeError, match="connection refused"):
        kite_bridge.fetch_kite_holdings("tok")

    monkeypatch.setattr(groww_bridge.urllib.request, "urlopen", _boom)
    with pytest.raises(groww_bridge.GrowwBridgeError, match="connection refused"):
        groww_bridge.fetch_groww_stocks("tok")
    with pytest.raises(groww_bridge.GrowwBridgeError, match="connection refused"):
        groww_bridge.fetch_groww_mutual_funds("tok")


def test_slack_watchdog_honest_health_ist_time_and_ttl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timedelta, timezone
    from services.portfolio import slack_watchdog

    monkeypatch.setenv("FDE_PORTFOLIO_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(slack_watchdog, "KITE_AUTH_FILE", tmp_path / "missing_kite.json")
    monkeypatch.setattr(slack_watchdog, "INDMONEY_AUTH_FILE", tmp_path / "missing_ind.json")

    health = slack_watchdog.get_token_health(now_ts=1_700_000_000)
    assert "UNAVAILABLE" in health["kite"]
    assert "UNAVAILABLE" in health["groww"]
    assert "UNAVAILABLE" in health["indmoney"]
    assert "Vishal Tuli" not in health["groww"]
    assert "Auto-Refresh" not in health["indmoney"]

    # Stale snapshot check (>24h)
    now_dt = datetime(2026, 11, 27, 3, 30, 0, tzinfo=timezone.utc)  # 09:00 AM IST
    stale_snap = {
        "timestamp": "2026-11-25T00:00:00Z",
        "summary": {
            "indmoney_total_networth": "5591639.99",
            "kite_direct_equity_valuation": "530087.05",
            "groww_direct_equity_valuation": "61841.10",
            "groww_mutual_funds_valuation": "3314946.00",
            "us_stocks_valuation": "793683.71",
            "us_wallet_cash": "484159.88",
            "gold_valuation": "125070.00",
        },
    }
    fresh, label = slack_watchdog.check_snapshot_freshness(stale_snap, now_dt=now_dt)
    assert fresh is False
    assert "STALE" in label

    blocks = slack_watchdog.build_portfolio_pulse_blocks(
        stale_snap, {}, custom_dt=now_dt
    )
    rendered = json.dumps(blocks)
    assert "09:00 AM IST" in rendered
    assert "+₹6.24L" not in rendered
    assert "17 MFs" not in rendered
    assert "26 Indian Scrips" not in rendered
    assert "Ready for Market Open" not in rendered
    assert "Pass (Presubmit 0)" not in rendered
    assert "STALE" in rendered

    # Fresh snapshot + real counts render accurately and JSON loader uses Decimal
    snap_file = tmp_path / "unified_portfolio_snapshot.json"
    snap_file.write_text('{"summary": {"indmoney_total_networth": 100.25}}', encoding="utf-8")
    loaded = slack_watchdog.load_unified_snapshot()
    assert isinstance(loaded["summary"]["indmoney_total_networth"], Decimal)
    assert loaded["summary"]["indmoney_total_networth"] == Decimal("100.25")



