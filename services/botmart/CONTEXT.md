# Botmart Lead Ingress & Buy-Lead Sniper Context Record
> **Package:** `//services/botmart`  
> **Status:** AUDITED / PRODUCTION BASELINE  
> **Rule:** Strict Pydantic V2 Schemas. 30m Freshness Window. Zero Unvalidated Dicts.

---

## 1. Domain & Scope
`//services/botmart` ingests, scores, filters, and snipes inbound B2B buy-leads:
- **IndiaMART Buy-Lead Ingress**: Polled via CDP / API into `indiamart_leads` SQLite WAL repository.
- **Freshness & Geo Filtering**: Rejects stale leads (>30m) and blacklisted locations (`buylead_filter.py`).
- **Intent Scoring**: Calculates deterministic `pBuy` (0.01 - 0.99) and assigns `VIP`, `CATALOG`, or `COLD` tiers (`intent_scorer.py`).
- **Lead Sink Repository**: Single-writer repository with deduplication and response latency tracking (`lead_sink.py`).

---

## 2. Invariants & Guardrails
- All raw inputs must be validated by `models.py` Pydantic V2 models.
- Concurrent writes serialized via `base.locks.FileLock`.
- Hermetic unit tests run offline with `--disable-socket`.
