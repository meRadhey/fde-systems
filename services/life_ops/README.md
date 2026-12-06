# 🏛️ LifeOps Service (`//services/life_ops`)

> **Life Operations & Statutory Due-Date Escalation Subsystem**  
> Tracks car insurance, health policies, utility bills, credit cards, taxes, and high-priority statutory communications with deterministic countdowns and POSIX-locked idempotent dispatch.

---

## 1. Architecture & Components

```
services/life_ops/
├── OWNERS              # Ownership manifest (vishaltuli@local)
├── BUILD.bazel         # Starlark build definitions
├── AGENTS.md           # Subsystem constitution & 5 Invariant Valves
├── GEMINI.md           # Cognitive architecture & reasoning contract
├── README.md           # System handbook & documentation
├── __init__.py         # Package exports
├── models.py           # Pydantic V2 models (LifeOpsItem, ReminderEvent, Enums)
├── life_ops_valves.py  # Deterministic countdown, escalation FSM, and lock-based dedup
└── life_ops_test.py    # Hermetic pytest suite (--disable-socket)
```

---

## 2. Data Models (`models.py`)

- **`LifeOpsCategory`**:
  `CAR_INSURANCE`, `MEDICAL_INSURANCE`, `UTILITY_BILL`, `CREDIT_CARD_BILL`, `TAX_FILING`, `IMPORTANT_EMAIL`.
- **`EscalationStatus`**:
  `PENDING`, `NOTIFIED`, `ESCALATED`, `SETTLED`, `EXPIRED`.
- **`LifeOpsItem`**:
  Strict Decimal currency fields (`amount`, `late_fee`, `total_payable`), RFC3339 timestamps (`due_date`, `created_at`), and status.
  Enforces `amount + late_fee == total_payable` and strict rejection of `float` inputs.
- **`ReminderEvent`**:
  Deterministic event model (`event_id`, `item_id`, `tier`, `scheduled_for`, `dispatched_at`, `status`, `channel`).

---

## 3. Escalation State Machine (`life_ops_valves.py`)

| Days Remaining | Escalation Status | Reminder Tier |
| :--- | :--- | :--- |
| `> 30` | `PENDING` | None |
| `16 .. 30` | `NOTIFIED` | `T-30` |
| `8 .. 15` | `NOTIFIED` | `T-15` |
| `2 .. 7` | `ESCALATED` | `T-7` |
| `0 .. 1` | `ESCALATED` | `T-1` |
| `< 0` | `EXPIRED` | `OVERDUE` |

Settled items (`status == EscalationStatus.SETTLED`) remain settled and bypass escalation alerts.

---

## 4. Hermetic Test Verification

```bash
# Run hermetic unit tests offline
pytest -v services/life_ops/life_ops_test.py --disable-socket

# Run root presubmit verification
python3 PRESUBMIT.py
```
