# IndMoney Wealth Sync & Portfolio Valuation Engine (`//services/portfolio`)

Production-grade wealth synchronization and portfolio valuation subsystem for the Google Canonical FDE-Systems monorepo. Enforces exact Decimal currency precision, single-writer POSIX file locks, and multi-asset class portfolio analytics across Indian Equities, Mutual Funds, US Stocks, EPFO, and NPS.

## 🏛️ Architecture & Invariant Pillars
1. **Pillar 1 — Strict Decimal Currency Parity**:
   - `units * avg_price == invested_value`
   - `units * current_price == current_value`
   - `unrealized_pnl == current_value - invested_value`
   - Zero floating-point rounding errors (`Decimal("0.01")` quantization).
2. **Pillar 2 — Hermetic Isolation**:
   - Pure valuation engine operates hermetically offline with `--disable-socket`.
   - Zero ambient network egress or database socket dependencies.
3. **Pillar 3 — Single-Writer POSIX Advisory Locks**:
   - State caching and snapshot persistence enforce POSIX advisory locks via `base/locks.py`.
4. **Pillar 4 — Single-Writer Boundary Law**:
   - Package visibility restricted to `//services/portfolio:__pkg__`.
   - Cross-package mutations require OWNERS approval.

## 📦 Package Layout
- `models.py`: Pydantic V2 schemas for `HoldingItem`, `AssetAllocation`, `PortfolioSnapshot`, and `ValuationMetrics`.
- `valuation_engine.py`: Pure mathematical valuation functions, allocation breakdowns, and portfolio risk metrics.
- `sync_engine.py`: Wealth sync engine with idempotent snapshot deduplication and POSIX file locking.
- `portfolio_test.py`: Hermetic unit test battery covering all mathematical and invariant contracts.
- `fixtures/golden_portfolio.json`: Deterministic golden snapshot fixture.
