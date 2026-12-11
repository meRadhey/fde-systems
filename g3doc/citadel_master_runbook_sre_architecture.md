# Citadel Master Runbook & SRE Architecture (`//services/citadel`)

- **Package:** `//services/citadel`
- **Role:** Read-Only Chief of Staff Command Centre (Iron Triangle: SRE + DORA + FinOps).
- **Memory:** `base/memory_bank.py` (SQLite WAL + FTS5).
- **Sentinel:** `net/slack_master.py` + `net/slack_socket_listener.py`.
