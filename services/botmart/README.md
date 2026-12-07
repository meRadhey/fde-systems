# BOTMART Autonomous Lead Ingress & Sniper Package
> **Owner**: Forward Deployed Engineering (FDE) · Big Tech SRE Standard  
> **Package**: `//services/botmart`

---

## Architecture & Components
1. **`models.py`**: Pydantic V2 strict models (`LeadSignalPayload`, `BuyLeadItem`, `FilterResult`, `ScoringResult`).
2. **`buylead_filter.py`**: Buy-lead sniper filter checking geo blacklists, 30m freshness gates, target keywords, quantity scores, and total score calculation (0-100).
3. **`intent_scorer.py`**: Pydantic V2 intent scoring engine calculating `pBuy` (0.0-1.0), tier routing (`VIP`, `CATALOG`, `COLD`), commercial buyer bonus, call attempted bonus, and cold sample filter.
4. **`lead_sink.py`**: SQLite WAL mode repository with thread-safe file locking (`base.locks.FileLock`), response latency tracking, deduplication, and schema initialization.
5. **`botmart_test.py`**: Hermetic unit tests covering geo blacklist, freshness, keywords, intent scoring VIP/COLD, and SQLite sink persistence & latency.
