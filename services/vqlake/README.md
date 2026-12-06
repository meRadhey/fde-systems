# VQLake Financial Ledger & Zoho Reconciliation Service

Production-grade double-entry accounting engine with exact paisa integer arithmetic, transactional outbox pattern, SQLite WAL mode, Dead-Letter Queue (DLQ), and Zoho Books invoice reconciliation.

## Architecture & Invariants
1. **Integer Paisa Arithmetic**: `amount_paisa INTEGER NOT NULL CHECK(amount_paisa > 0)` prevents floating point inaccuracy (`1 INR = 100 paisa`).
2. **Double-Entry Balance**: Every journal entry transaction strictly validates $\sum \text{debits} == \sum \text{credits}$.
3. **Transactional Outbox & DLQ**: Ensures reliable event publishing with poison-pill dead-letter isolation.
4. **Hermetic Testing**: Runs entirely offline with `--disable-socket`.
