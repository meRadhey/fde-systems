<!-- NOTEBOOK_DRIVE_SYNC_START -->
> **Live Master SHA:** `f1a189f`  
> **Synced At:** `2026-12-12 17:18:40 IST` (`2026-12-12T11:48:40Z`)  
> **Archetype:** `B: Signal/Pattern Engine`  
> **SLO Version:** `1.0.0`  
> **Runbook SHA-256:** `f1ba5e03f6b9ceff5451470213c11c1d4471ee818758ee0ecf399d754e6fce61`  
> **Google Drive Mirror:** `$HOME/Library/CloudStorage/GoogleDrive-tuli@vanquishnutrition.com/My Drive/FDE-Systems/citadel/citadel_master_runbook_sre_architecture.md`
<!-- NOTEBOOK_DRIVE_SYNC_END -->

# Citadel Master Runbook & SRE Architecture (`//services/citadel`)

- **Package:** `//services/citadel`
- **Role:** Read-Only Chief of Staff Command Centre (Iron Triangle: SRE + DORA + FinOps).
- **Memory:** `base/memory_bank.py` (SQLite WAL + FTS5).
- **Sentinel:** `net/slack_master.py` + `net/slack_socket_listener.py`.
