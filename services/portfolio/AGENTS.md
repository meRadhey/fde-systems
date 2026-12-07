# 🏛️ PORTFOLIO CIO & CORPORATE TREASURY CONSTITUTION (`//services/portfolio`)
> **Authority:** Google Alphabet CIO (Ruth Porat) + Corporate Treasury + GV/CapitalG Standard
> **Rule:** Zero Probabilism. Zero Float (`float` BANNED). 100% Deterministic `Decimal` & Double-Entry Proof.

> 💡 **ELI10 Concept:**
> Jaise Alphabet ki CIO team har ek dollar, rupee, aur bitcoin ka hisaab **pakke tarazu (`Debit == Credit`)** aur **atomic tax-lot passbook** me rakhti hai—waise hi `//services/portfolio` me bina 5 Valves pass kiye koi bhi wealth number valid nahi maana jayega.

---

## 1. One-Rule Mandate (CIO Law)
**Har paisa, har unit, aur har FX conversion `Decimal` minor-unit precision + Double-Entry (`Debits == Credits`) + POSIX single-writer lock se verified hona compulsory hai.**

---

## 2. The 5 Deterministic CIO Valves (Hook-Enforced via `PRESUBMIT.py` & `cio_valves_test.py`)

1. **Valve 1 — Live FX & FX P&L (`FXValuation`):**
   - Hardcoded FX (`84.0`) BANNED in production logic.
   - `realized_fx_pnl` (buy FX vs sell FX) aur `unrealized_fx_pnl` (buy FX vs EOD Spot FX) alag track hoga.
2. **Valve 2 — Tax Lots (`TaxLot` FIFO / STCG / LTCG):**
   - Har buy ek atomic `TaxLot` (`open_date`, `remaining_quantity`, `cost_basis_per_unit`) banayega.
   - Sell hamesha deterministic **FIFO (`open_date ASC`)** se deplete hoga; over-sell hard-reject (`ValueError`).
3. **Valve 3 — T+1 Settlement State Machine (`SettlementJournal`):**
   - `TRADE_DATE_T` (`Dr. Asset / Cr. Due to Broker`) aur `SETTLED_T_PLUS_1` (`Dr. Due to Broker / Cr. Cash`) alag states honge.
   - `Sum(Debits) == Sum(Credits)` hamesha match hona chahiye; 1 paise ka mismatch = hard reject.
4. **Valve 4 — Crypto & Derivatives Precision:**
   - INR/USD = `2` decimals (`0.01`), Bitcoin/Crypto = `8` decimals (`0.00000001` Satoshi).
   - Derivatives/DTX me `units * price * contract_multiplier == notional_value` strict invariant hai.
5. **Valve 5 — Corporate Actions (`SPLIT | BONUS | DIVIDEND | CRYPTO_FORK`):**
   - Stock split/bonus par units badhengi aur `cost_basis_per_unit` ratio se divide hoga — **Total Cost Basis invariant** (`old_qty * old_basis == new_qty * new_basis`) preserve rahega.
6. **Valve 6 — Deterministic Cost Receipt (`tools/cost_receipt.py`):**
   - Har `//services/portfolio` run ke completion par `cost_receipt` (`latest_session_cost_receipt`) audit hona compulsory hai.
