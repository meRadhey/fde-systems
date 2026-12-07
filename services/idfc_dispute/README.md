# IDFC Dispute & Financial Reconciliation Engine (`//services/idfc_dispute`)

Deterministic FDE financial ledger, dispute dossier, statutory verification, and Finite State Machine package for IDFC FIRST Bank dispute dossier management.

## Components
1. `dossier_schema.py`: Pydantic V2 models for dispute heads, statutory violations, account identifiers, and FSM states.
2. `statutory_engine.py`: Anti-hallucination verification against statutory registry, with strict competitor bank blocking (HDFC Life allowed).
3. `ledger_reconciliation.py`: Exact paisa integer math via `util.currency`, verifying ₹52,286.00 disputed sum and ₹0.00 principal.
4. `dispute_fsm.py`: 7-state FSM (`S0_INTAKE` to `S6_SETTLED`) with strict transition guards.
5. `idfc_dispute_test.py`: Hermetic test suite covering all 5 pillars.
