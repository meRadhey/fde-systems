# Portfolio CIO & Corporate Treasury Context Record
> **Package:** `//services/portfolio`  
> **Status:** AUDITED / PRODUCTION BASELINE  
> **Archetype:** Archetype C: Transactional Core  
> **Rule:** Zero Float (`float` strictly BANNED). 100% Deterministic `Decimal`.

---

## 1. Domain & Scope
`//services/portfolio` manages corporate treasury, wealth synchronization, and investment portfolios:
- **Broker Bridges**: Synchronizes holdings and trades from Zerodha Kite, Groww, and IndMoney (`kite_bridge.py`, `groww_bridge.py`, `sync_engine.py`).
- **Valuation Engine**: Deterministic multi-asset pricing (Equities, Mutual Funds, Fixed Deposits, Crypto) (`valuation_engine.py`).
- **5 CIO Invariant Valves**:
  - Valve 1: Live FX & FX P&L tracking (hardcoded `84.0` strictly banned).
  - Valve 2: Tax lots FIFO depletion & capital gains classification (STCG / LTCG).
  - Valve 3: T+1 settlement journal double-entry balancing (`cio_valves.py`).
  - Valve 4: Minor unit precision (2 decimals for fiat, 8 for crypto).
  - Valve 5: Corporate action cost-basis invariants (`old_qty * old_basis == new_qty * new_basis`).

---

## 2. Invariants & Guardrails
- Archetype Classification: `Archetype C: Transactional Core`.
- All numeric arithmetic uses `decimal.Decimal` or minor integer units.
- State persisted with atomic writes and POSIX locks under `services/portfolio/.state/`.
- Hermetic unit tests run offline with `--disable-socket`.
