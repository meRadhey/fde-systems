# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Google Canonical Triad Micro-Agent Registry and Execution Primitives."""

from dataclasses import dataclass
from pathlib import Path
import subprocess
import sys
from typing import Dict, List, Optional


@dataclass(frozen=True)
class TriadAgentMeta:
    name: str
    service: str
    package_path: str
    role: str
    target_files: List[str]
    bound_tools: List[str]
    invariants: List[str]
    test_target: str
    manifest_rel_path: str


TRIAD_REGISTRY: Dict[str, TriadAgentMeta] = {
    # //services/vqlake Triad
    "vqlake-schema-agent": TriadAgentMeta(
        name="vqlake-schema-agent",
        service="//services/vqlake",
        package_path="services/vqlake",
        role="Pure Function Schema & Tax Math Specialist (services/vqlake/models.py)",
        target_files=["services/vqlake/models.py"],
        bound_tools=["/rg", "/autopsy"],
        invariants=["qty * rate == amount", "Zero DB", "Zero Network"],
        test_target="services/vqlake",
        manifest_rel_path=".agents/subagents/vqlake-schema-agent.md",
    ),
    "vqlake-ledger-agent": TriadAgentMeta(
        name="vqlake-ledger-agent",
        service="//services/vqlake",
        package_path="services/vqlake",
        role="Single-Writer Ledger State Machine (services/vqlake/ledger_engine.py)",
        target_files=["services/vqlake/ledger_engine.py"],
        bound_tools=["/rg", "/autopsy", "/cold-verify"],
        invariants=["double-entry balance: total debits == total credits", "POSIX DB locks (WAL)", "Zero Network"],
        test_target="services/vqlake",
        manifest_rel_path=".agents/subagents/vqlake-ledger-agent.md",
    ),
    "vqlake-zoho-agent": TriadAgentMeta(
        name="vqlake-zoho-agent",
        service="//services/vqlake",
        package_path="services/vqlake",
        role="Zoho Books API Gateway & WhatsApp Ingestion Normalizer (services/vqlake/zoho_reconciler.py, whatsapp_daemon.py)",
        target_files=["services/vqlake/zoho_reconciler.py", "services/vqlake/whatsapp_daemon.py"],
        bound_tools=["/rg", "/autopsy"],
        invariants=["Zero direct SQL mutations", "qty * rate == amount on line items", "Zero Virtual-DOM DOM clicks"],
        test_target="services/vqlake",
        manifest_rel_path=".agents/subagents/vqlake-zoho-agent.md",
    ),

    # //services/botmart Triad
    "botmart-intent-agent": TriadAgentMeta(
        name="botmart-intent-agent",
        service="//services/botmart",
        package_path="services/botmart",
        role="Pure Lead Scoring & Intent Mathematical Modeler (services/botmart/intent_scorer.py, models.py)",
        target_files=["services/botmart/intent_scorer.py", "services/botmart/models.py"],
        bound_tools=["/rg", "/autopsy"],
        invariants=["Mathematical probability 0.0-1.0", "Zero DB", "Zero Network"],
        test_target="services/botmart",
        manifest_rel_path=".agents/subagents/botmart-intent-agent.md",
    ),
    "botmart-sink-agent": TriadAgentMeta(
        name="botmart-sink-agent",
        service="//services/botmart",
        package_path="services/botmart",
        role="Single-Writer Inbound Lead Database & Deduplication (services/botmart/lead_sink.py)",
        target_files=["services/botmart/lead_sink.py"],
        bound_tools=["/rg", "/autopsy"],
        invariants=["Single-writer POSIX file lock", "Idempotent lead deduplication", "Zero Network"],
        test_target="services/botmart",
        manifest_rel_path=".agents/subagents/botmart-sink-agent.md",
    ),
    "botmart-cdp-agent": TriadAgentMeta(
        name="botmart-cdp-agent",
        service="//services/botmart",
        package_path="services/botmart",
        role="Port 9222 Chrome WebSocket Sniper & Catalog Scraper (services/botmart/buylead_filter.py, net/cdp_client.py)",
        target_files=["services/botmart/buylead_filter.py", "net/cdp_client.py"],
        bound_tools=["/rg", "/rg-webcrawl", "/deep-search"],
        invariants=["ThrottleInterval=30", "Geographic blacklist enforcement"],
        test_target="services/botmart",
        manifest_rel_path=".agents/subagents/botmart-cdp-agent.md",
    ),

    # //services/idfc_dispute Triad
    "idfc-dossier-agent": TriadAgentMeta(
        name="idfc-dossier-agent",
        service="//services/idfc_dispute",
        package_path="services/idfc_dispute",
        role="Statutory Dossier Schema & Sovereign Voice Validator (services/idfc_dispute/dossier_schema.py, sovereign_voice_validator.py)",
        target_files=["services/idfc_dispute/dossier_schema.py", "services/idfc_dispute/sovereign_voice_validator.py"],
        bound_tools=["/rg", "/autopsy"],
        invariants=["Zero emotional fluff (banned provocative terms)", "Statutory notice elements (WITHOUT PREJUDICE, CIBIL)"],
        test_target="services/idfc_dispute",
        manifest_rel_path=".agents/subagents/idfc-dossier-agent.md",
    ),
    "idfc-fsm-agent": TriadAgentMeta(
        name="idfc-fsm-agent",
        service="//services/idfc_dispute",
        package_path="services/idfc_dispute",
        role="10 Statutory States Transition Engine (services/idfc_dispute/dispute_fsm.py)",
        target_files=["services/idfc_dispute/dispute_fsm.py"],
        bound_tools=["/rg", "/autopsy", "/strict-agent"],
        invariants=["S6+ requires rbi_parity_filed == True", "Atomic CAS state persistence"],
        test_target="services/idfc_dispute",
        manifest_rel_path=".agents/subagents/idfc-fsm-agent.md",
    ),
    "idfc-dispatch-agent": TriadAgentMeta(
        name="idfc-dispatch-agent",
        service="//services/idfc_dispute",
        package_path="services/idfc_dispute",
        role="Postal Dispatch Tracking & RBI 30-Day TAT Deadline Auditor (services/idfc_dispute/statutory_engine.py, dispatch_parser.py)",
        target_files=["services/idfc_dispute/statutory_engine.py", "services/idfc_dispute/dispatch_parser.py"],
        bound_tools=["/rg", "/deep-archive", "/deep-search"],
        invariants=["RBI 30-Day TAT deadline countdown", "Anti-leak competitor bank cage"],
        test_target="services/idfc_dispute",
        manifest_rel_path=".agents/subagents/idfc-dispatch-agent.md",
    ),

    # //services/portfolio Triad
    "portfolio-schema-agent": TriadAgentMeta(
        name="portfolio-schema-agent",
        service="//services/portfolio",
        package_path="services/portfolio",
        role="Pure Function Schema & Decimal Parity Specialist (services/portfolio/models.py)",
        target_files=["services/portfolio/models.py"],
        bound_tools=["/rg", "/autopsy"],
        invariants=["units * avg_price == invested_value", "units * current_price == current_value", "unrealized_pnl == current_value - invested_value", "Zero DB", "Zero Network"],
        test_target="services/portfolio",
        manifest_rel_path=".agents/subagents/portfolio-schema-agent.md",
    ),
    "portfolio-valuation-agent": TriadAgentMeta(
        name="portfolio-valuation-agent",
        service="//services/portfolio",
        package_path="services/portfolio",
        role="Pure Portfolio Valuation & Allocation Engine (services/portfolio/valuation_engine.py)",
        target_files=["services/portfolio/valuation_engine.py"],
        bound_tools=["/rg", "/autopsy", "/cold-verify"],
        invariants=["allocations sum to 100.0%", "Exact Decimal Currency Precision", "Zero Network"],
        test_target="services/portfolio",
        manifest_rel_path=".agents/subagents/portfolio-valuation-agent.md",
    ),
    "portfolio-sync-agent": TriadAgentMeta(
        name="portfolio-sync-agent",
        service="//services/portfolio",
        package_path="services/portfolio",
        role="IndMoney Wealth Sync & State Manager (services/portfolio/sync_engine.py)",
        target_files=["services/portfolio/sync_engine.py"],
        bound_tools=["/rg", "/autopsy"],
        invariants=["Single-writer POSIX file lock", "Idempotent snapshot deduplication"],
        test_target="services/portfolio",
        manifest_rel_path=".agents/subagents/portfolio-sync-agent.md",
    ),

    # //services/life_ops Triad
    "lifeops-schema-agent": TriadAgentMeta(
        name="lifeops-schema-agent",
        service="//services/life_ops",
        package_path="services/life_ops",
        role="Pure Function Schema & Decimal Parity Specialist (services/life_ops/models.py)",
        target_files=["services/life_ops/models.py"],
        bound_tools=["/rg", "/autopsy"],
        invariants=["amount + late_fee == total_payable", "Zero Float", "Zero Network"],
        test_target="services/life_ops",
        manifest_rel_path=".agents/subagents/lifeops-schema-agent.md",
    ),
    "lifeops-engine-agent": TriadAgentMeta(
        name="lifeops-engine-agent",
        service="//services/life_ops",
        package_path="services/life_ops",
        role="Policy & Bill Escalation State Machine (services/life_ops/life_ops_valves.py)",
        target_files=["services/life_ops/life_ops_valves.py"],
        bound_tools=["/rg", "/autopsy", "/strict-agent"],
        invariants=["T-30/T-15/T-7/T-1 escalation countdown", "Deterministic status transitions", "Zero Network"],
        test_target="services/life_ops",
        manifest_rel_path=".agents/subagents/lifeops-engine-agent.md",
    ),
    "lifeops-dispatch-agent": TriadAgentMeta(
        name="lifeops-dispatch-agent",
        service="//services/life_ops",
        package_path="services/life_ops",
        role="Idempotent Reminder Dispatcher & POSIX Lock Auditor (services/life_ops/life_ops_valves.py)",
        target_files=["services/life_ops/life_ops_valves.py"],
        bound_tools=["/rg", "/autopsy"],
        invariants=["Single-writer POSIX file lock", "Idempotent reminder deduplication"],
        test_target="services/life_ops",
        manifest_rel_path=".agents/subagents/lifeops-dispatch-agent.md",
    ),
}


def list_triad_agents() -> List[TriadAgentMeta]:
    """Returns all registered Triad micro-agents in canonical order."""
    return list(TRIAD_REGISTRY.values())


def get_triad_agent(agent_name: str) -> Optional[TriadAgentMeta]:
    """Looks up a Triad micro-agent by name."""
    return TRIAD_REGISTRY.get(agent_name)


def get_or_synthesize_service_agent(
    service_name: str,
    repo_root: Optional[Path] = None,
) -> Optional[TriadAgentMeta]:
    """Return a registered Triad agent or synthesize one dynamically for any services/<name>."""
    svc = service_name.strip().lower().replace("-", "_")
    for candidate in (f"{svc}-schema-agent", f"{svc}-agent", service_name):
        if candidate in TRIAD_REGISTRY:
            return TRIAD_REGISTRY[candidate]

    root = Path(repo_root).resolve() if repo_root else Path(__file__).resolve().parent.parent
    svc_dir = root / "services" / svc
    if not svc_dir.is_dir():
        return None

    py_files = [
        str(p.relative_to(root))
        for p in sorted(svc_dir.glob("*.py"))
        if not p.name.endswith("_test.py") and p.name != "__init__.py"
    ]
    return TriadAgentMeta(
        name=f"{svc}-agent",
        service=f"//services/{svc}",
        package_path=f"services/{svc}",
        role=f"Autonomous Service Micro-Agent (services/{svc})",
        target_files=py_files[:5] or [f"services/{svc}/BUILD.bazel"],
        bound_tools=["/rg", "/autopsy", "/cold-verify"],
        invariants=["Hermetic --disable-socket", "BUILD.bazel + OWNERS required"],
        test_target=f"services/{svc}",
        manifest_rel_path=f"services/{svc}/OWNERS",
    )


def verify_triad_agent(agent_name: str, repo_root: Optional[Path] = None) -> int:
    """Runs hermetic tests for the specific package owned by the agent with --disable-socket."""
    meta = get_triad_agent(agent_name) or get_or_synthesize_service_agent(agent_name, repo_root=repo_root)
    if not meta:
        print(f"Error: Unknown Triad micro-agent '{agent_name}'. Run 'bin/piper agent list' for valid agents.", file=sys.stderr)
        return 1

    if repo_root is None:
        repo_root = Path(__file__).resolve().parent.parent

    target_path = repo_root / meta.test_target
    if not target_path.exists():
        print(f"Error: Test target path '{target_path}' does not exist.", file=sys.stderr)
        return 1

    cmd = [
        sys.executable,
        "-m",
        "pytest",
        str(target_path),
        "-v",
        "-q",
        "--disable-socket",
    ]
    print(f"[PIPER AGENT VERIFY] Running hermetic unit tests for {meta.name} ({meta.service})...")
    res = subprocess.run(cmd, cwd=str(repo_root))
    if res.returncode == 0:
        print(f"[PIPER AGENT VERIFY] 🟢 Hermetic verification passed for {meta.name} (Exit Code 0).")
    else:
        print(f"[PIPER AGENT VERIFY] ❌ Hermetic verification failed for {meta.name} (Exit Code {res.returncode}).", file=sys.stderr)
    return res.returncode


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Google Canonical Triad Micro-Agent Manager")
    parser.add_argument("--list", action="store_true", help="List all triad agents")
    parser.add_argument("--verify", type=str, help="Verify specific triad agent")
    args = parser.parse_args()

    if args.list:
        for name in list_triad_agents():
            print(name)
        return 0
    if args.verify:
        return verify_triad_agent(args.verify)
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())

