# CITADEL Executive Command Centre (`//services/citadel`)
> **Owner**: Forward Deployed Engineering (FDE) · Big Tech SRE Standard  
> **Package**: `//services/citadel`  
> **Role**: Read-Only Chief of Staff (CoS) Command Centre & Iron Triangle Aggregator

---

## Architecture & Invariants
1. **Strict Read-Only Aggregation (`?mode=ro`)**: Probes sibling service SQLite databases (`vqlake`, `botmart`, `portfolio`, `idfc_dispute`, `life_ops`) strictly via `?mode=ro` URI. Never writes to sibling service databases.
2. **Memory Bank SSOT**: All persistent memory reads and writes route exclusively through `base/memory_bank.py`.
3. **Zero `float` Arithmetic**: All currency and unit-economics metrics use integer paisa or `decimal.Decimal` (`cost_usd_str`).
4. **Slack Pro Executive Digest**: Routes formatted Iron Triangle digests and alerts exclusively via `net/slack_master.py` (`Keychain SSOT`).

## Components
1. **`aggregator.py`**: Read-only SQLite probe (`probe_sqlite_readonly`) and Iron Triangle snapshot collector (`collect_iron_triangle`).
2. **`digest.py`**: Slack executive digest formatter (`format_digest_text`), Slack dispatcher (`send_slack_digest`), and CLI entrypoint (`main`).
3. **`citadel_test.py`**: Hermetic unit tests covering canonical parity files, `?mode=ro` missing-DB `NO_DATA` handling, Iron Triangle collection, and Slack digest routing.
4. **`slo.json` & `rollout_spec.json`**: Tier-0 executive SLO definitions (`citadel_readonly_uri_compliance`, `citadel_digest_latency_p95_ms`) and progressive rollout configuration (`[1, 5, 25, 100]`, `max_retries: 2`).
