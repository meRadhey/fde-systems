# 🏛️ LifeOps Sentinel: Master SRE Architecture & 8-Edge Lineage Runbook

> **Service:** `//services/life_ops`  
> **Archetype:** `B: Signal/Pattern Engine`  
> **Classification:** Life-Critical Operational Deadline & Settlement Subsystem (`B: Signal/Pattern Engine`)  
> **Authority:** Google SRE Standard & Monorepo Deterministic Invariant Contract

---

<!-- NOTEBOOK_DRIVE_SYNC_START -->
> **Live Master SHA:** `62e10e6`  
> **Synced At:** `2026-12-12 18:58:23 IST` (`2026-12-12T13:28:23Z`)  
> **Archetype:** `B: Signal/Pattern Engine`  
> **SLO Version:** `1.0.0`  
> **Runbook SHA-256:** `a8b9aa2bdb7299fbe9d07071f218d51c945a222fab480f8e81723853f6df2897`  
> **Google Drive Mirror:** `$HOME/Library/CloudStorage/GoogleDrive-tuli@vanquishnutrition.com/My Drive/FDE-Systems/life_ops/life_ops_master_runbook_sre_architecture.md`
<!-- NOTEBOOK_DRIVE_SYNC_END -->

## 1. Subsystem Overview & Core Mission
`//services/life_ops` automates life-critical personal and enterprise deadlines:
- **Vehicle & Car Insurance**: Policy renewal countdowns, IDV values, and premium payments.
- **Medical & Health Insurance**: Claim documentation, coverage continuity, and T-30 alerts.
- **Statutory Bills & Utilities**: Zero late-fee tracking for electricity, water, and statutory dues.
- **Credit Card Billing**: Dynamic statement ingestion (`STATEMENT_PENDING` -> `STATEMENT_GENERATED`).
- **Recurring EMIs & Loans**: Auto-debit monitoring and NACH bounce detection.
- **Government ID Renewals**: Passport, PAN-Aadhaar, and bank Re-KYC deadlines (`T-180`..`T-1`).
- **Subscription Traps**: Annual cloud, domain, and SaaS auto-renewals.

---

## 2. SLO Targets, Rollout Spec & Governance Parity

| SLO Name | Metric Target | Goal | Window | Description |
| :--- | :--- | :---: | :---: | :--- |
| `policy_fsm_integrity_ratio` | `life_ops_fsm_transition_ratio` | **100.0%** | 30d | 100% of policy and bill renewal items must follow canonical T-30/T-15/T-7 escalation FSM. |
| `zero_drift_schema_ratio` | `life_ops_pydantic_v2_schema_compliance` | **100.0%** | 30d | All tracked operational records must conform to strict LifeOpsItem schema. |
| `hermetic_test_pass_ratio` | `life_ops_hermetic_test_ratio` | **100.0%** | 7d | All unit tests must pass hermetically with zero ambient network access. |

- **Deterministic Budget Enforcer:** `services/life_ops/slo_budget.py` (`services.life_ops.slo_budget.LifeOpsSLOBudgetEnforcer`) loads `services/life_ops/slo.json`.
- **Governance & Rollout Manifests:**
  - `services/life_ops/AGENTS.md` (5 invariant valves & `cost_receipt`)
  - `services/life_ops/GEMINI.md` (cognitive runtime contract)
  - `services/life_ops/CONTEXT.md` (audited operational baseline)
  - `services/life_ops/slo.json` & `services/life_ops/rollout_spec.json` (`stages: [1, 5, 25, 100]`, `max_retries: 2`, `production.progressive_rollout`)

---

## 2.1. 8-Edge Complete Data Lineage & Hardware Topology Graph

The following directed lineage graph illustrates the end-to-end data flow and hardware fail-safes:

```
[ macOS ~/Library/Messages/chat.db ]
               │
       (Edge 1: chat_db_tcc)
               ▼
[ LifeOpsReconciler (15-min Quarantine / NACH Bounce Detector) ]
               │
       (Edge 2: reconciler_module)
               ▼
[ models.py (Pydantic V2 / Decimal Strict Invariants) ]
               │
       (Edge 3: models_schema)
               ▼
[ life_ops_valves.py (Persistent FileLock Ledger / 7-Gen .bak Snapshots) ]
               │
       (Edge 4: valves_file_lock)
               ▼
[ life_ops_engine.py (@traced Telemetry & Missed-Wake Catch-Up) ]
               │
       (Edge 5: engine_traced)
               ▼
[ LifeOpsNotifier (Dedicated #life-ops / @tuli DM Failover) ]
               │
       (Edge 6: notifier_slack)
               ▼
[ production/headless_healer.py (Autonomous Recovery Loop <= 2 attempts) ]
               │
       (Edge 7: headless_healer)
               ▼
[ LaunchD Daemons (com.fde.life_ops.pulse & standby plists) ]
               │
       (Edge 8: launchd_plists)
               ▼
[ 08:30 IST Pre-Login Sweep & Home MacBook Active-Passive Standby ]
```

---

## 3. Data Lineage Edges & Verification Contracts

| Edge # | Identifier | Origin -> Target | Contract & Invariant Gate |
| :---: | :--- | :--- | :--- |
| **Edge 1** | `chat_db_tcc` | macOS `chat.db` -> TCC Sensor | `SELECT 1 FROM message LIMIT 1`. Fails closed with `Exit 2` if FDA denied. |
| **Edge 2** | `reconciler_module` | SMS/iMessage -> Reconciler | 15-min reversal quarantine window; instant Boss Fight on NACH bounce. |
| **Edge 3** | `models_schema` | Reconciler -> Pydantic V2 | Exact `Decimal` currency math (`ROUND_HALF_UP`, 2 decimal places). Zero float. |
| **Edge 4** | `valves_file_lock` | Models -> Persistent Ledger | Single-writer POSIX `FileLock` + rolling 7-generation checksummed `.bak` snapshots. |
| **Edge 5** | `engine_traced` | Ledger -> Engine Control-Plane | `@traced` execution, `.citc/session_usage.jsonl`, and `.citc/life_ops_heartbeat.json`. |
| **Edge 6** | `notifier_slack` | Engine -> Slack Dispatch | 5 Block Kit templates. Refuses MetaScuba (`C0CBC1TMQM7`). Anti-spam `@tuli` DM failover. |
| **Edge 7** | `headless_healer` | Alerts -> Self-Healing | Bounded self-healing (`max_heal_attempts <= 2`) with Pattern 4 revival notice. |
| **Edge 8** | `launchd_plists` | Engine -> LaunchD Daemons | `pulse.plist` (Pre-Login 08:30 IST) + `standby.plist` (09:00 IST MacBook failover). |

---

## 4. Operational Runbook & Hardware Procedures

### 4.1. Hardware Power-Loss & Headless Boot Configuration
To ensure unattended survival across office power cuts without requiring GUI login:
```bash
# 1. Verify FileVault is disabled (Required for pre-login daemons)
fdesetup status

# 2. Configure kernel autorestart and disable idle sleep
sudo pmset -a autorestart 1 sleep 0 displaysleep 10

# 3. Install Pre-Login LaunchDaemon
sudo cp production/com.fde.life_ops.pulse.plist /Library/LaunchDaemons/
sudo launchctl load -w /Library/LaunchDaemons/com.fde.life_ops.pulse.plist
```

### 4.2. Verification & Lineage Diagnostics
```bash
# Verify all 8 Data Lineage edges
python3 -m services.life_ops.life_ops_engine --verify-lineage

# Run full hermetic test suite
python3 -m unittest discover -s services/life_ops -p "*_test.py" -v

# Run SRE Service Pillar Audit
python3 -m production.service_pillar_auditor --service services/life_ops
```

---

## 5. Headless Slack App Manifest Provisioning & Secret Sealing

To eliminate manual configuration drift and copy-pasting tokens into interactive shell profiles, `//services/life_ops` includes an automated manifest provisioner:

```bash
# 1. Provision or update Slack App Manifest directly via Slack API
python3 -m services.life_ops.life_ops_manifest_bootstrap --provision-manifest --config-token "xoxe.xoxp-..."

# 2. Bootstrap Bot Auth, create private #life-ops channel, and seal secrets into ~/.fde_life_ops/.env (0600)
python3 -m services.life_ops.life_ops_manifest_bootstrap --bootstrap-auth --bot-token "xoxb-..." --app-token "xapp-..."
```

### 5.1. Persistent Storage Hierarchy
- **File Level**: `~/.fde_life_ops/.env` (Strict POSIX permission `0600`).
- **Daemon Level**: Automatically injected into `production/com.fde.life_ops.pulse.plist` `EnvironmentVariables` dictionary.
- **Runtime Level**: Auto-loaded on startup by `life_ops_notifier.py` and `life_ops_engine.py`.

---

## 6. Ground-Truth Dual Email Sensor Wiring (`Apple Mail Envelope Index` + `Outlook SQLite`)

`//services/life_ops` features a deterministic read-only dual email sensor:
- **Primary Store**: Apple Mail `Envelope Index` SQLite database (`~/Library/Mail/V10/MailData/Envelope Index`) opened strictly in read-only mode (`?mode=ro`, `timeout=2.0`). Joins `messages`, `subjects`, `addresses`, and `mailboxes`.
- **Secondary Fallback**: Microsoft Outlook SQLite database (`~/Library/Group Containers/UBF8T346G9.Office/Outlook/Outlook 15 Profiles/Main Profile/Data/Outlook.sqlite`) opened read-only (`?mode=ro`).
- **Target Invariant**: Reads financial receipts for `vtuli1990@gmail.com` and `tuli@vanquishnutrition.com`, extracting mailbox recipient from `mailboxes.url` and redacting 4+ digit sequences across both Apple Mail and Outlook.
- **Domain Gate**: Strict whitelist matching bank/card/insurance/utility/tax domains (`hdfcbank`, `icicibank`, `axisbank`, `sbi`, `idfcfirstbank`, `kotak`, `razorpay`, `billdesk`, `licindia`, `incometax`, `tatapower`, etc.). Reversal/decline emails are blocked from settlement, and NACH bounce emails trigger instant Boss Fight escalation.
- **Zero Cross-Service Bleed & Privacy**: Raw email bodies and plaintext credentials are never printed to stdout. Emits only masked counts, redacted proof snippets, and SHA-256 deduplication hashes.
- **Provenance Badges**:
  - `DUAL_VERIFIED`: Both iMessage SMS and Email receipt match exact amount (+150 XP).
  - `EMAIL_ONLY`: Email receipt matches payable amount (+100 XP).
  - `IMESSAGE_ONLY`: SMS matches payable amount (+100 XP).
- **Graceful Fault Tolerance**: If Mail.app local store has 0 rows or is not initialized, execution exits cleanly with `Exit 0` and writes `email_sensor_status` to `.citc/life_ops_heartbeat.json`.

---

## 7. Account Tag Quarantine & Headless Slack Operations

### 7.1. Three-Tier Account Tagging & Business Quarantine
To strictly enforce **Zero Cross-Service Bleed** and prevent corporate expenses or quotations from polluting personal life obligations:
- **`PERSONAL`** (`quarantined=False`): Personal banking, credit cards, LIC insurance, and utilities. Eligible to settle personal obligations.
- **`BUSINESS_ME`** (`quarantined=True`): Muscle Engineer transactions (`billing@muscleengineer.com`, `ME`, `KME`). Quarantined from personal ledger (enforced by `EmailReceipt` schema validator and `LifeOpsReconciler` defense-in-depth).
- **`BUSINESS_VQ`** (`quarantined=True`): Vanquish Nutrition consignments/quotations (`vanquishnutrition.com` via sender, subject, or Apple Mail `mailboxes.url`). Quarantined from personal ledger.

### 7.2. Headless Slack App Manifest & Channel Wiring
- **Private Channel `#life-ops`** (`C0CMQFZNE4W`): Dedicated operational hub. MetaScuba (`C0CBC1TMQM7`) is hard-blocked.
- **Auto-Invite Gate**: Automatically discovers `@tuli` (`U0AE2LJRVME`) and calls `conversations.invite` during bootstrap.
- **Live Diagnostics CLI**:
  ```bash
  # 1. 1-Shot direct @tuli DM verification
  python3 -m services.life_ops.life_ops_notifier --verify-dm

  # 2. Dispatch FULL-HP REVIVAL PULSE to #life-ops
  python3 -m services.life_ops.life_ops_notifier --post-revival-pulse

  # 3. Deterministic message deletion via chat.delete
  python3 -m services.life_ops.life_ops_notifier --delete-msg --channel C0CMQFZNE4W --ts <timestamp>
  ```

---

## 8. Autonomous Post-Submit Notebook Sync (5th Pipe) & Healer Quarantine

### 8.1. 5th Autonomous Pipe Architecture (`services/life_ops/notebook_sync.py`)
To guarantee living architecture runbook parity without manual copy-pasting, the 5th Autonomous Pipe automatically stamps and synchronizes this master runbook post-commit:
- **Target Notebook ID**: `cd2edcae-636b-4b1f-84cb-f0f8004499d9` (`SRE - services/life_ops`).
- **Atomic Runbook Stamping**: Stamped directly into this file with:
  - Live trunk commit SHA (`git rev-parse --short HEAD`).
  - UTC/IST timestamp.
  - Complete 8-edge data lineage status (`verify_complete_data_lineage`).
  - Content `SHA-256` digest.
  - POSIX atomic writes via `NamedTemporaryFile` + `os.fsync` + `os.replace`.
- **Telemetry Hook**: Emits runtime telemetry to `.citc/session_usage.jsonl` under `@traced(span_name="life_ops.notebook_sync")`.
- **Exit Code Contract**:
  - `Exit 0`: Stamping completed; remote sync confirmed or local stamped ready with `--allow-offline`.
  - `Exit 1`: File I/O or runtime execution error.
  - `Exit 2`: Missing credentials/offline under `--require-remote` (fails closed).

### 8.2. Zero-Bleed Headless Healer Quarantine
To ensure strict isolation between monorepo services:
- **MetaScuba Hard-Block**: `production/headless_healer.py`, `services/life_ops/life_ops_engine.py`, `services/life_ops/life_ops_notifier.py`, and `services/life_ops/notebook_sync.py` enforce strict service-isolation guards (`assert_not_metascuba`). Alert dispatch to MetaScuba (`C0CBC1TMQM7` / `#metascuba-sre-alerts`) is hard-blocked across FDA breaches, reconciler failures, healer runs, and 5th-pipe syncs.
- **Dedicated Routing**: Healer recovery (`HEAL_CONFIRMED`) and breach escalations (`HEAL_ESCALATED`) are routed exclusively through `services.life_ops.life_ops_notifier` to `#life-ops` (`C0CMQFZNE4W`) with single-deduplicated `@tuli` (`U0AE2LJRVME`) failover DM.

### 8.3. `bin/piper` Autonomous Post-Submit Hook
Immediately following rapid canary promotion (`PROMOTED_TO_PRODUCTION`) in `bin/piper submit`:
```bash
# If any submitted path touches services/life_ops/ or g3doc/life_ops*:
python3 -m services.life_ops.notebook_sync --sync-notebook --allow-offline
```
Ensures every deployed change to `//services/life_ops` is durably recorded and synchronized into NotebookLM.


