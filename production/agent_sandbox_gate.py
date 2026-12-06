#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""2026 Pillar: SRE in the Age of AI & Agentic Systems Gate.

Deterministic guardrails for AI coding agents and non-deterministic LLM services:
1. Protected Governance Path Lock (HMAC human sign-off for OWNERS, piper, gates, .bazelrc)
2. Test Coverage Non-Regression Gate (post >= pre - 0.1%)
3. Semantic Eval & Hallucination Benchmark Gate (pass rate, hallucination rate, p95 TTFT)
4. Token Ceiling & Cost Budget Cap (cost/1k requests, max output tokens)
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import fnmatch
import hashlib
import hmac
import json
import os
from pathlib import Path
import stat
import sys
from typing import Any, Dict, List, Optional, Tuple

PROTECTED_GOVERNANCE_PATTERNS = [
    "OWNERS",
    "*/OWNERS",
    "*/*/OWNERS",
    "bin/piper",
    "production/*_gate.py",
    "production/*_gates.py",
    "production/*_gate_test.py",
    "production/*_gates_test.py",
    "services/idfc_dispute/case_facts.json",
    "services/idfc_dispute/gotchas.json",
    "services/idfc_dispute/research_dossier.json",
    "services/idfc_dispute/*_gate.py",
    ".bazelrc",
]

DEFAULT_MIN_PASS_RATE = 0.95
DEFAULT_MAX_HALLUCINATION_RATE = 0.02
DEFAULT_MAX_TTFT_MS = 500.0
DEFAULT_MAX_COST_BUDGET_USD = 2.0
DEFAULT_HARD_TOKEN_CEILING = 8192
MAX_ALLOWED_COVERAGE_DROP = 0.1  # post >= pre - 0.1


@dataclass(frozen=True)
class GovernanceLockResult:
    """Result of protected governance path lock audit."""

    passed: bool
    protected_files_detected: List[str]
    human_approver: Optional[str]
    token_verified: bool
    reason: str


@dataclass(frozen=True)
class CoverageResult:
    """Result of test coverage non-regression audit."""

    passed: bool
    pre_coverage_pct: float
    post_coverage_pct: float
    delta_pct: float
    reason: str


@dataclass(frozen=True)
class EvalSuiteResult:
    """Result of semantic evaluation & hallucination benchmark audit."""

    passed: bool
    failed_suites: List[str]
    suite_details: Dict[str, Dict[str, Any]]
    reason: str


@dataclass(frozen=True)
class CostAndTokenResult:
    """Result of token ceiling and cost budget cap audit."""

    passed: bool
    projected_cost_usd: float
    max_cost_budget_usd: float
    max_output_tokens: int
    hard_token_ceiling: int
    reason: str


@dataclass(frozen=True)
class AgentSandboxReport:
    """Overall consolidated verdict report across all 4 AI/Agentic SRE gates."""

    cl_id: str
    service: str
    author: str
    author_type: str
    decision: str  # "AI_AGENTIC_RELEASE_PERMITTED" or "AI_AGENTIC_RELEASE_BLOCKED"
    passed: bool
    exit_code: int
    governance_lock: GovernanceLockResult
    coverage: CoverageResult
    eval_benchmarks: EvalSuiteResult
    cost_and_tokens: CostAndTokenResult
    violations: List[str] = field(default_factory=list)


def check_fuse_posix_ro(
    touched_files: List[str],
    repo_root: Optional[Path] = None,
) -> Tuple[bool, List[str]]:
    """Checks if any touched files violate FUSE_POSIX_RO (0o444 mode) or trunk seal."""
    ro_files: List[str] = []
    root = repo_root or Path(__file__).resolve().parent.parent
    for f in touched_files:
        fp = root / f
        if fp.is_file():
            try:
                st = fp.stat()
                # If file lacks user-write bit (e.g. 0o444 / FUSE_POSIX_RO)
                if not (st.st_mode & stat.S_IWUSR):
                    ro_files.append(f)
            except OSError:
                pass
    return len(ro_files) > 0, ro_files


def is_protected_file(path_str: str) -> bool:
    """Checks if a given relative file path matches protected governance patterns."""
    normalized = path_str.strip().lstrip("/")
    for pat in PROTECTED_GOVERNANCE_PATTERNS:
        if fnmatch.fnmatch(normalized, pat):
            return True
        if pat.startswith("*/") and fnmatch.fnmatch(normalized, f"*/{pat[2:]}"):
            return True
    return False


def generate_approver_token(
    identifier: str, approver: str, secret_key: str
) -> str:
    """Generates an HMAC-SHA256 human approval token for protected file mutations."""
    if not secret_key:
        raise ValueError("secret_key cannot be empty")
    msg = f"APPROVE:{identifier}:{approver}".encode("utf-8")
    return hmac.new(secret_key.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def verify_approver_token(
    identifier: str, approver: str, token: str, secret_key: str
) -> bool:
    """Verifies HMAC-SHA256 human approval token against expected signature."""
    if not token or not secret_key or not approver:
        return False
    expected = generate_approver_token(identifier, approver, secret_key)
    return hmac.compare_digest(token, expected)


def check_governance_lock(
    author_type: str,
    touched_files: List[str],
    cl_id: str,
    service: str,
    human_approver: Optional[str],
    approver_token: Optional[str],
    secret_key: str,
) -> GovernanceLockResult:
    """Gate 1: Verifies protected governance paths are not modified by AI agents without human token."""
    protected_touched = [f for f in touched_files if is_protected_file(f)]

    if author_type.upper() != "AI_AGENT" or not protected_touched:
        return GovernanceLockResult(
            passed=True,
            protected_files_detected=protected_touched,
            human_approver=human_approver,
            token_verified=True if protected_touched else False,
            reason="Zero protected governance files touched or human author.",
        )

    # AI Agent touched protected files -> mandatory human HMAC token
    if not human_approver or not approver_token:
        return GovernanceLockResult(
            passed=False,
            protected_files_detected=protected_touched,
            human_approver=human_approver,
            token_verified=False,
            reason=(
                f"AI_AGENT touched protected files ({', '.join(protected_touched)}) "
                "without human_approver and approver_token."
            ),
        )

    # Try verifying with cl_id or service as identifier
    valid_cl = verify_approver_token(cl_id, human_approver, approver_token, secret_key)
    valid_svc = verify_approver_token(service, human_approver, approver_token, secret_key)

    if valid_cl or valid_svc:
        return GovernanceLockResult(
            passed=True,
            protected_files_detected=protected_touched,
            human_approver=human_approver,
            token_verified=True,
            reason=f"Human approval token verified for {human_approver}.",
        )

    return GovernanceLockResult(
        passed=False,
        protected_files_detected=protected_touched,
        human_approver=human_approver,
        token_verified=False,
        reason=(
            f"Invalid HMAC approver_token for human '{human_approver}' "
            f"on protected files ({', '.join(protected_touched)})."
        ),
    )


def check_test_coverage(
    coverage_spec: Dict[str, Any]
) -> CoverageResult:
    """Gate 2: Verifies post-change test coverage does not regress by more than 0.1%."""
    pre_cov = float(coverage_spec.get("pre_change_coverage_pct", 0.0))
    post_cov = float(coverage_spec.get("post_change_coverage_pct", 0.0))
    delta = post_cov - pre_cov

    if post_cov < (pre_cov - MAX_ALLOWED_COVERAGE_DROP):
        return CoverageResult(
            passed=False,
            pre_coverage_pct=pre_cov,
            post_coverage_pct=post_cov,
            delta_pct=round(delta, 2),
            reason=(
                f"Coverage regressed by {abs(delta):.2f}% (Pre: {pre_cov:.1f}%, Post: {post_cov:.1f}%). "
                f"Maximum allowed regression is {MAX_ALLOWED_COVERAGE_DROP}%."
            ),
        )

    return CoverageResult(
        passed=True,
        pre_coverage_pct=pre_cov,
        post_coverage_pct=post_cov,
        delta_pct=round(delta, 2),
        reason=f"Coverage non-regression satisfied (Pre: {pre_cov:.1f}%, Post: {post_cov:.1f}%).",
    )


def check_eval_benchmarks(
    eval_suites: Dict[str, Any]
) -> EvalSuiteResult:
    """Gate 3: Verifies semantic eval pass rate, hallucination rate, and p95 TTFT latency."""
    failed_suites: List[str] = []
    details: Dict[str, Dict[str, Any]] = {}

    for suite_name, metrics in eval_suites.items():
        if not isinstance(metrics, dict):
            continue
        p_rate = float(metrics.get("pass_rate", 1.0))
        min_p_rate = float(metrics.get("min_pass_rate", DEFAULT_MIN_PASS_RATE))

        h_rate = float(metrics.get("hallucination_rate", 0.0))
        max_h_rate = float(metrics.get("max_hallucination_rate", DEFAULT_MAX_HALLUCINATION_RATE))

        ttft = float(metrics.get("p95_ttft_ms", 0.0))
        max_ttft = float(metrics.get("max_ttft_ms", DEFAULT_MAX_TTFT_MS))

        failures: List[str] = []
        if p_rate < min_p_rate:
            failures.append(f"pass_rate {p_rate:.3f} < min {min_p_rate:.3f}")
        if h_rate > max_h_rate:
            failures.append(f"hallucination_rate {h_rate:.4f} > max {max_h_rate:.4f}")
        if ttft > max_ttft:
            failures.append(f"p95_ttft_ms {ttft:.1f} > max {max_ttft:.1f}")

        suite_passed = len(failures) == 0
        if not suite_passed:
            failed_suites.append(suite_name)

        details[suite_name] = {
            "pass_rate": p_rate,
            "min_pass_rate": min_p_rate,
            "hallucination_rate": h_rate,
            "max_hallucination_rate": max_h_rate,
            "p95_ttft_ms": ttft,
            "max_ttft_ms": max_ttft,
            "passed": suite_passed,
            "issues": failures,
        }

    if failed_suites:
        return EvalSuiteResult(
            passed=False,
            failed_suites=failed_suites,
            suite_details=details,
            reason=f"Benchmark failures on suites: {', '.join(failed_suites)}.",
        )

    return EvalSuiteResult(
        passed=True,
        failed_suites=[],
        suite_details=details,
        reason="All semantic eval and hallucination benchmarks passed.",
    )


def check_cost_and_tokens(
    cost_spec: Dict[str, Any],
    ledger_path: Optional[Path] = None,
) -> CostAndTokenResult:
    """Gate 4: Verifies projected inference cost and token ceiling caps against live ledger."""
    proj_cost = float(cost_spec.get("projected_cost_per_1k_requests_usd", 0.0))
    max_cost = float(cost_spec.get("max_cost_budget_usd", DEFAULT_MAX_COST_BUDGET_USD))
    max_tokens = int(cost_spec.get("max_output_tokens", 0))
    token_ceiling = int(cost_spec.get("hard_token_ceiling", DEFAULT_HARD_TOKEN_CEILING))

    issues: List[str] = []
    if proj_cost > max_cost:
        issues.append(f"Cost ${proj_cost:.2f}/1k requests exceeds budget ${max_cost:.2f}")
    if max_tokens > token_ceiling:
        issues.append(f"Output tokens {max_tokens} exceeds hard ceiling {token_ceiling}")

    # Live session usage ledger audit
    if ledger_path is None:
        cand = Path(".citc/session_usage.jsonl")
        if cand.is_file():
            ledger_path = cand

    if ledger_path and ledger_path.is_file():
        try:
            from production.session_cost import compute_session_cost
            from decimal import Decimal
            rep = compute_session_cost(ledger_path, max_budget_usd=Decimal(str(max_cost)))
            if not rep.integrity_verified:
                issues.append("Session cost ledger hash chain integrity compromised")
            elif rep.budget_breached:
                issues.append(f"Live session cost ${rep.cost_usd} exceeds budget ${max_cost:.2f}")
        except Exception as exc:
            issues.append(f"Session cost audit failure: {exc}")

    if issues:
        return CostAndTokenResult(
            passed=False,
            projected_cost_usd=proj_cost,
            max_cost_budget_usd=max_cost,
            max_output_tokens=max_tokens,
            hard_token_ceiling=token_ceiling,
            reason="; ".join(issues),
        )

    return CostAndTokenResult(
        passed=True,
        projected_cost_usd=proj_cost,
        max_cost_budget_usd=max_cost,
        max_output_tokens=max_tokens,
        hard_token_ceiling=token_ceiling,
        reason="Token ceilings and cost budget caps satisfied.",
    )


def evaluate_agent_sandbox_gate(
    manifest_dict: Dict[str, Any],
    secret_key: str,
    now_utc: Optional[datetime] = None,
    repo_root: Optional[Path] = None,
) -> AgentSandboxReport:
    """Evaluates all 4 AI SRE deterministic guardrails against the release manifest."""
    cl_id = manifest_dict.get("cl_id", "CL_UNKNOWN")
    service = manifest_dict.get("service", "unknown_service")
    author = manifest_dict.get("author", "unknown_author")
    author_type = manifest_dict.get("author_type", "AI_AGENT")
    touched_files = manifest_dict.get("touched_files", [])
    human_approver = manifest_dict.get("human_approver")
    approver_token = manifest_dict.get("approver_token")

    effective_now = now_utc or datetime.now(timezone.utc)
    effective_root = repo_root or Path(__file__).resolve().parent.parent

    # 0. FUSE_POSIX_RO (0o444) Violation Check
    fuse_breached, fuse_files = check_fuse_posix_ro(touched_files, repo_root=effective_root)

    # 1. Protected Governance Lock
    gov_res = check_governance_lock(
        author_type=author_type,
        touched_files=touched_files,
        cl_id=cl_id,
        service=service,
        human_approver=human_approver,
        approver_token=approver_token,
        secret_key=secret_key,
    )

    # 2. Test Coverage Non-Regression
    cov_spec = manifest_dict.get("coverage", {})
    cov_res = check_test_coverage(cov_spec)

    # 3. Semantic Eval & Hallucination Benchmarks
    eval_spec = manifest_dict.get("eval_suites", {})
    eval_res = check_eval_benchmarks(eval_spec)

    # 4. Token & Cost Budget
    cost_spec = manifest_dict.get("cost_and_tokens", {})
    cost_res = check_cost_and_tokens(cost_spec)

    violations: List[str] = []
    if fuse_breached:
        violations.append(f"[FUSE_POSIX_RO] Mutating read-only sealed files (0o444) strictly blocked: {', '.join(fuse_files)}")
    if not gov_res.passed:
        violations.append(f"[GOVERNANCE_LOCK] {gov_res.reason}")
    if not cov_res.passed:
        violations.append(f"[COVERAGE_REGRESSION] {cov_res.reason}")
    if not eval_res.passed:
        violations.append(f"[EVAL_BENCHMARKS] {eval_res.reason}")
    if not cost_res.passed:
        violations.append(f"[COST_AND_TOKENS] {cost_res.reason}")

    all_passed = len(violations) == 0
    decision = "AI_AGENTIC_RELEASE_PERMITTED" if all_passed else "AI_AGENTIC_RELEASE_BLOCKED"
    exit_code = 0 if all_passed else 1

    return AgentSandboxReport(
        cl_id=cl_id,
        service=service,
        author=author,
        author_type=author_type,
        decision=decision,
        passed=all_passed,
        exit_code=exit_code,
        governance_lock=gov_res,
        coverage=cov_res,
        eval_benchmarks=eval_res,
        cost_and_tokens=cost_res,
        violations=violations,
    )


def load_manifest_json(raw: str) -> Dict[str, Any]:
    """Loads and validates agent manifest payload."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Corrupt JSON manifest: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(f"Manifest payload must be a JSON object, got {type(data).__name__}")
    return data


def main(argv: Optional[List[str]] = None) -> int:
    """CLI contract runner for 2026 AI Agent Sandbox SRE Gate:

    Exit 0: All 4 AI/Agentic SRE invariants satisfied.
    Exit 1: Governance lock, coverage, eval benchmark, or token/cost budget breached.
    Exit 2: Missing secret env var or invalid manifest schema / missing arguments.
    """
    parser = argparse.ArgumentParser(
        description="2026 Pillar: SRE in the Age of AI & Agentic Systems Gate."
    )
    parser.add_argument(
        "--manifest",
        required=True,
        help="Path to agent release manifest JSON file or inline JSON string",
    )
    parser.add_argument(
        "--secret-env",
        required=True,
        help="Environment variable name holding the HMAC-SHA256 human approval secret key",
    )
    parser.add_argument(
        "--now",
        type=str,
        default=None,
        help="ISO-8601 UTC timestamp override (+00:00 UTC)",
    )
    parser.add_argument(
        "--repo-root",
        type=str,
        default=None,
        help="Repository root directory",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output structured JSON verdict",
    )

    if argv is None:
        argv = sys.argv[1:]

    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2

    # Check secret-env
    secret_key = os.environ.get(args.secret_env)
    if not secret_key:
        sys.stderr.write(
            f"Error: Environment variable '{args.secret_env}' is not set or empty.\n"
        )
        return 2

    # Load manifest
    try:
        m_str = args.manifest.strip()
        if m_str.startswith("{"):
            raw_manifest = m_str
        else:
            raw_manifest = Path(args.manifest).read_text(encoding="utf-8")
        manifest = load_manifest_json(raw_manifest)
    except Exception as exc:
        sys.stderr.write(f"Error loading --manifest: {exc}\n")
        return 2

    now_utc = None
    if args.now:
        try:
            now_clean = args.now.strip()
            if now_clean.endswith("Z"):
                now_clean = now_clean[:-1] + "+00:00"
            now_utc = datetime.fromisoformat(now_clean)
            if now_utc.tzinfo is None:
                now_utc = now_utc.replace(tzinfo=timezone.utc)
        except Exception as exc:
            sys.stderr.write(f"Error: Invalid --now timestamp: {exc}\n")
            return 2

    root_path = Path(args.repo_root).resolve() if args.repo_root else None

    try:
        report = evaluate_agent_sandbox_gate(
            manifest,
            secret_key,
            now_utc=now_utc,
            repo_root=root_path,
        )
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2

    out_dict = {
        "cl_id": report.cl_id,
        "service": report.service,
        "author": report.author,
        "author_type": report.author_type,
        "decision": report.decision,
        "passed": report.passed,
        "exit_code": report.exit_code,
        "violations": report.violations,
        "governance_lock": asdict(report.governance_lock),
        "coverage": asdict(report.coverage),
        "eval_benchmarks": asdict(report.eval_benchmarks),
        "cost_and_tokens": asdict(report.cost_and_tokens),
    }

    if args.json:
        print(json.dumps(out_dict, indent=2))
    else:
        symbol = "🟢 AGENTIC RELEASE PERMITTED" if report.passed else "❌ AGENTIC RELEASE BLOCKED"
        print(f"[AGENT-SANDBOX-GATE] {symbol} · Exit Code: {report.exit_code}")
        print(
            f"  • CL: {report.cl_id} | Service: {report.service} | "
            f"Author: {report.author} ({report.author_type}) | Decision: {report.decision}"
        )
        print(
            f"  • Gate Results: Governance Lock={'PASS' if report.governance_lock.passed else 'FAIL'} | "
            f"Coverage={'PASS' if report.coverage.passed else 'FAIL'} | "
            f"Evals={'PASS' if report.eval_benchmarks.passed else 'FAIL'} | "
            f"Cost/Tokens={'PASS' if report.cost_and_tokens.passed else 'FAIL'}"
        )
        if report.violations:
            print("  • Blocking Invariants:")
            for v in report.violations:
                print(f"     - {v}")

    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
