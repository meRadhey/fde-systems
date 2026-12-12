# 🏛️ Piper Architecture: Google Internal vs FDE-Systems (22/22 Core Blocks)

> **Reference Standard:** Google `//google3/g3doc` Living Documentation  
> **Status:** ACTIVE (22/22 Core Blocks Sealed)  
> **Scope:** Architectural mapping from Google Internal Piper/CitC to FDE-Systems monorepo gates.

![Piper Pipeline Comparison](piper_architecture.png)

> 💡 **ELI10 Summary:**  
> Jaise airport par har passenger ko boarding se pehle ID check (`PreToolUse`), luggage X-ray (`PRESUBMIT.py`), flight radar (`util/dapper.py`), aur gradual boarding (`1% -> 5% -> 25% -> 100%`) se guzarna padta hai—waise hi Google Internal Piper ke saare 22 safety blocks FDE-Systems me deterministic gates ke roop me wired hain.

---

## 1. Architectural Comparison Matrix (22/22 Core Blocks)

| # | Core Block | Google Internal Piper | FDE-Systems Ground-Truth Implementation |
| :---: | :--- | :--- | :--- |
| 1 | **CitC Isolated Worktree** | CitC (Clients in the Cloud) | `base/citc.py`, `base/cl.py` (`.citc/stream_cl_*`) |
| 2 | **FUSE Trunk Seal** | CitC Read-Only Trunk | `base/fuse_guard.py` (`is_trunk_sealed`, `with_temporary_unseal`) |
| 3 | **PreToolUse & Sniper Lock** | OWNERS & write-access checks | `scripts/pre_tool_guard.py`, `scripts/sniper_pre_tool_hook.py`, `util/sniper.py` |
| 4 | **PostToolUse Format & Lineage** | Tricorder / Buildifier | `scripts/post_tool_format.py`, `scripts/post_tool_lineage_sync.py`, `util/lineage_compiler.py` |
| 5 | **PostInvocation Anti-Drift** | Living Architecture Guard | `scripts/post_invocation_guard.py`, `production/runtime_guards.py` (Pillar 18) |
| 6 | **Kythe AST & Blast Radius** | Kythe Semantic Graph | `util/kythe.py` (`audit_graph_connectivity`, `transitive_blast_radius`), `util/ast_visitor.py` |
| 7 | **Rosie LSC Engine** | Rosie Large-Scale Change | `util/rosie.py` (`execute_lsc`) |
| 8 | **Critique & OWNERS Gate** | Critique MPA Review | `util/critique.py` (`run_critique`, `verify_cl_owners`) |
| 9 | **Monarchy Base Loop** | Coordinator + Sub-Agents | `util/monarchy.py` (`KingOrchestrator`, `SurgeonAgent`, `GuardAgent`) |
| 10 | **Hermetic TAP & Presubmit** | `g4 presubmit` / TAP | `PRESUBMIT.py`, `production/tap_runner.py`, `production/sre_gates.py` |
| 11 | **Sponge & Flake Quarantine** | Sponge / ResultStore | `base/sponge.py`, `production/flake_quarantine.py` |
| 12 | **FinOps Cost & Model Router** | Token & Latency Governor | `production/session_cost.py`, `production/model_router.py` |
| 13 | **Kayenta & Rollback Gate** | Kayenta + N-1 Expand/Contract | `production/canary_metrics.py`, `production/rollback_controller.py` |
| 14 | **Headless Healer & Rapid** | Build Doctor + RAPID + Slack | `production/headless_healer.py`, `production/rapid.py`, `production/slack_notifier.py` |
| 15 | **Dapper Distributed Tracing** | Dapper Cross-Service Tracer | `util/dapper.py` (`TraceContext`, `SpanRecorder`, `DapperTraceReport`) |
| 16 | **Monarchy CL Scout** | Culprit Commit Radar | `util/monarchy.py` (`CLScout` git log culprit scanner) |
| 17 | **Monarchy Forensic Scout** | Wire / Proto / JSON Decoder | `util/monarchy.py` (`ForensicScout`, `decode_protobuf_wire_hex`) |
| 18 | **Monarchy Config Scout** | Retry-Storm & Flag Scanner | `util/monarchy.py` (`ConfigScout` retry/timeout/flag analyzer) |
| 19 | **Schema & Wire Breaking Gate** | Protobuf / SQL Wire Guard | `production/runtime_guards.py` (Pillar 19 `SchemaWireSpec`) + `PRESUBMIT.py` (`CheckSchemaWireBreaking`) |
| 20 | **Progressive Rollout Controller** | 1% -> 5% -> 25% -> 100% Shift | `production/progressive_rollout.py` (`ProgressiveRolloutController`) |
| 21 | **Live Outage E2E + Slack Receipt** | Chaos & Alert Verification | `production/outage_e2e_test.py` (Dapper -> 3 Scouts -> Rollout -> Slack Block Kit) |
| 22 | **Unified Piper 22-Block CLI** | Unified Piper Control Plane | `bin/piper` (`monarchy`, `dapper`, `rollout`, `autopsy`, `submit`) |

---

## 2. End-to-End Piper Execution Flowchart

```mermaid
flowchart LR
    A["CL in .citc/ Worktree"] --> B["PreToolUse (pre_tool_guard.py + sniper_pre_tool_hook.py)"]
    B --> C["Dapper Trace (util/dapper.py) -> Monarchy: King -> 3 Scouts (CL + Forensic + Config) -> Surgeon (rosie) -> Guard"]
    C --> D["PostToolUse (post_tool_format.py + post_tool_lineage_sync.py)"]
    D --> E["PostInvocation (post_invocation_guard.py + runtime_guards.py Pillars 14-19)"]
    E --> F["Stop Hook: PRESUBMIT.py (CheckSchemaWireBreaking + buildifier + AST + pytest --disable-socket)"]
    F -->|Pass| G["TAP / sre_gates.py / critique.py -> Progressive Rollout 1%->5%->25%->100% (progressive_rollout.py)"]
    G -->|Spike| H["rollback_controller.py + headless_healer.py + slack_notifier.py"]
    G -->|Green| I["Promoted 100% + Verified Slack Receipt (slack_notifier.py)"]
```

---

## 3. Gate Breakdown

1. **PreToolUse (`scripts/pre_tool_guard.py`, `scripts/sniper_pre_tool_hook.py`)**: Matches `write_file|edit_file|run_command|read_file|invoke_subagent` in [.agents/hooks.json](file://$HOME/Projects/FDE-Systems/.agents/hooks.json) to enforce trunk seal protection (`base/fuse_guard.py`) and Phase 0 Sniper target lock (`util/sniper.py`).
2. **Dapper Tracing (`util/dapper.py`, `bin/piper dapper`, `production/sre_gates.py`)**: Propagates cross-service `TraceContext` (`trace_id`, `span_id`, `parent_span_id`, `latency_ms`) and records spans via `SpanRecorder` consumed by `ScoutAgent` and `sre_gates.py`.
3. **Monarchy 3-Scout Orchestration (`util/monarchy.py`, `bin/piper monarchy`)**: `KingOrchestrator` plans without reading raw files directly and dispatches `ScoutAgent` (`util.kythe` + `util.sniper` + `CLScout` + `ForensicScout` + `ConfigScout` + Dapper), `SurgeonAgent` (minimal diff + `util.rosie` LSC isolation), and `GuardAgent` (`PRESUBMIT.py` + `util.critique` + `production.sre_gates`).
4. **PostToolUse & PostInvocation Anti-Drift (`scripts/post_tool_lineage_sync.py`, `scripts/post_invocation_guard.py`, `production/runtime_guards.py`)**: Enforces Pillars 14-19 (`evaluate_anti_drift_guard`, `evaluate_schema_wire_guard`) after edits/invocations, failing hard with Exit Code 1 on drift or backward-incompatible `.proto`/`.sql`/dataclass mutations.
5. **Stop / `PRESUBMIT.py`**: Runs sequential deterministic gates on commit/stop:
   - `CheckBuildifier`: `/opt/homebrew/bin/buildifier -mode=check -r <root>`
   - `CheckPortfolioCIOAndHooks`: verifies hook symlinks and bans `float` / hardcoded `84.0` FX in `services/portfolio`
   - `CheckPackageVisibilityBoundaries`: enforces single-writer service isolation via `util.ast_visitor.scan_services_visibility`
   - `CheckG3docIntegrity`: verifies `g3doc/index.md`, `g3doc/BUILD.bazel` `exports_files`, and `g3doc/OWNERS`
   - `check_service_canonical_parity`: asserts every service under `services/` contains `AGENTS.md`, `GEMINI.md`, `OWNERS`, `BUILD.bazel`, `slo.json`, `CONTEXT.md` (plus `bin/`, `scripts/`, `.agents/` parity)
   - `CheckDeterministicServiceContract` & `scripts/validate_cross_service_parity.py`: enforces `rollout_spec.json` (`stages=[1, 5, 25, 100]`, `max_retries <= 2`), `slo.json`, `AGENTS.md`, `GEMINI.md`, and `g3doc/*_master_runbook_sre_architecture.md` cross-reference parity (verified by `tests/cross_service_g3doc_parity_test.py`)
   - `check_doc_canonical_drift`: asserts `.agents/skills/piper/SKILL.md` references every service under `services/` without stale test counts
   - `CheckLivingArchitectureInvariants`: validates compiled SVG XML & canonical conduit wires via `util/lineage_compiler.py`
   - `CheckUnguardedLLMCalls`: blocks raw LLM client imports outside `base/agent_dispatcher.py`
   - `CheckSchemaWireBreaking`: blocks backward-incompatible `.proto`, `.sql`, and dataclass/Pydantic schema deletions or type changes
   - `CheckHermeticTests`: executes `pytest -v -q --disable-socket` and validates `HealReceipt.success`
6. **Progressive Rollout & Verified Slack Receipts (`production/progressive_rollout.py`, `production/canary_metrics.py`, `production/rollback_controller.py`, `production/slack_notifier.py`, `production/outage_e2e_test.py`)**: Shifts traffic `1% -> 5% -> 25% -> 100%`, auto-triggers `rollback_controller.py` on error spikes, and dispatches verified Block Kit receipts via `slack_notifier.py`.

---

## 4. Slack Layered Closed-Loop Healer & SRE Workflows (`/fix`, `/design`, `/build`)

### 4.1 Slack Layered Routing & `thread_ts` Closed-Loop Healer
- **Zero-Bleed Alert Routing (`production/headless_healer.py`):** `_dispatch_healer_alert` isolates domain alerts from monorepo infrastructure alerts. `life_ops` routes exclusively through `services/life_ops/life_ops_notifier.py` (`LifeOpsNotifier`, blocking `BANNED_METASCUBA_CHANNEL` `C0CBC1TMQM7`) with `build_pattern_4_revival_pulse` + single-dedup `send_tuli_self_dm_failover`. Non-`life_ops` services route to `production/metascuba_alert.py` (`dispatch_metascuba_alert`, `compute_dedup_key`, `check_and_record_cooldown`, `FALLBACK_METASCUBA_CHANNEL_ID`) and `production/slack_notifier.py` (`send_slack_alert`, `DEFAULT_SLACK_CHANNEL`).
- **Threaded `thread_ts` Closed-Loop Confirmations:** Service pipelines (`services/life_ops/life_ops_notifier.py` `dispatch_blocks(..., thread_ts=...)`, `services/life_ops/notebook_sync.py`, `services/vqlake/duckdb_reconciler.py`, `services/vqlake/whatsapp_daemon.py`, `services/vqlake/zoho_invoice_engine.py`) attach replies to the originating Slack `thread_ts` for closed-loop status tracking.
- **Interactive Slack Trigger & Bounded Self-Heal:** `production/remote_trigger_service.py` authenticates Slack callbacks via `verify_slack_hmac` + `parse_slack_payload` and enforces Maker != Checker MPA custody in `route_slack_action`. `production/headless_healer.py` (`heal_monorepo`, `heal_service_parity`, `HealReceipt`) runs bounded `buildifier` + `PRESUBMIT.py` remediation while `is_protected_file` blocks mutations to `OWNERS`, `bin/piper`, `.bazelrc`, and `production/*_gate.py`.

### 4.2 Canonical Agent Skills (`.agents/skills/*/SKILL.md`)
| Skill | Path | Lifecycle & Deterministic Gate |
| :--- | :--- | :--- |
| **`/repo-map`** | `.agents/skills/repo-map/SKILL.md` | `find . -maxdepth 3 -not -path '*/.*' -not -path './node_modules*' -not -path './__pycache__*' | pbcopy` |
| **`/fix`** | `.agents/skills/fix/SKILL.md` | `bin/piper session status` -> load `g3doc/*_master_runbook_sre_architecture.md` -> `bin/piper cl new ... --worktree` -> `bin/piper monarchy ... --full-presubmit` loop until `pytest -q && python3 PRESUBMIT.py` Exit 0 -> `bin/piper submit` |
| **`/design`** | `.agents/skills/design/SKILL.md` | Brutal Grug Truth Mode -> mandatory 7-section contract (failure modes, ASCII flow, schema, `FileLock`/idempotency, `production/session_cost.py` `Decimal` budget, `production/progressive_rollout.py` `1%->5%->25%->100%` kill-switch, `--disable-socket` chaos matrix) -> runbook update on explicit approval |
| **`/build`** | `.agents/skills/build/SKILL.md` | Verify 7-section runbook contract -> `bin/piper cl new ... --worktree` -> `bin/piper monarchy` (`util/monarchy.py`: `ScoutAgent` -> `SurgeonAgent` -> `GuardAgent`) until `pytest -q && python3 PRESUBMIT.py` Exit 0 -> 5-Valve Autopsy Receipt -> `bin/piper submit` |
