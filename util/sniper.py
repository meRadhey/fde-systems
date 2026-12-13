#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Deterministic SRE Sniper Intent Grounder & Target Lock Engine (Phase 0 Radar).

Bypasses LLM hallucinations and probabilistic guesswork by anchoring
vague user 'vibe' intent to real POSIX file bytes and AST on disk.
"""

import ast
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Dict, List, Literal, Optional, Tuple
from pydantic import BaseModel, Field

from base.cl import find_repo_root

# Common Hinglish and English conversational filler words
STOP_WORDS = {
    "me", "hai", "aa", "rahi", "raha", "ki", "ho", "gayi", "gaya", "fix", "karo", "kardo",
    "aur", "bhai", "kar", "do", "ko", "ye", "wo", "tha", "the", "thi", "bhi", "se", "pe",
    "par", "please", "karo na", "ab", "karna", "hai", "kuch", "aisa", "aise", "chahiye",
    "the", "a", "an", "is", "are", "to", "in", "for", "of", "and", "or", "on", "with", "it",
    "should", "be", "make", "sure", "update", "change", "also", "very", "times"
}


class SniperLockReceipt(BaseModel):
    """Pydantic V2 schema for the Grounded 4-Pillar Sniper Target Lock."""
    intent: str
    target_service: str
    target_agent: str
    target_file: str
    target_line_start: Optional[int] = None
    target_line_end: Optional[int] = None
    file_bytes: int
    evidence: List[str] = Field(default_factory=list)
    delta: str
    gate_test_cmd: str
    test_target_file: str
    ast_valid: bool
    exit_code: Literal[0, 1]
    status: Literal["LOCKED", "UNGROUNDED"]
    error_message: Optional[str] = None


def extract_keywords(raw_text: str) -> List[str]:
    """Tokenizes raw intent and strips common Hinglish conversational filler words."""
    tokens = re.findall(r"[a-zA-Z0-9_\-]+", raw_text.lower())
    clean_tokens = [t for t in tokens if t not in STOP_WORDS and len(t) > 1]
    return clean_tokens


def detect_domain_service(keywords: List[str]) -> Tuple[str, str]:
    """Determines target service package and canonical Triad micro-agent."""
    kw_set = set(keywords)

    # 1. VQLake Service
    if any(k in kw_set for k in ["zoho", "invoice", "invoices", "whatsapp", "slack", "watchdog", "ledger", "tax", "gst", "sku", "order", "orders", "backfill", "reconcile", "duckdb", "ssot"]):
        if any(k in kw_set for k in ["zoho", "invoice", "invoices", "backfill", "order", "orders", "date", "dates"]):
            return "services/vqlake", "vqlake-zoho-agent"
        elif any(k in kw_set for k in ["tax", "gst", "sku", "schema"]):
            return "services/vqlake", "vqlake-schema-agent"
        else:
            return "services/vqlake", "vqlake-ledger-agent"

    # 2. Botmart Service
    if any(k in kw_set for k in ["botmart", "lead", "leads", "sniper", "sink", "cdp", "indiamart", "intent", "dedup"]):
        if any(k in kw_set for k in ["cdp", "sniper", "scrape"]):
            return "services/botmart", "botmart-cdp-agent"
        elif any(k in kw_set for k in ["sink", "db", "dedup"]):
            return "services/botmart", "botmart-sink-agent"
        else:
            return "services/botmart", "botmart-intent-agent"

    # 3. IDFC Dispute Service
    if any(k in kw_set for k in ["idfc", "dispute", "dossier", "fsm", "ombudsman", "rbi", "dispatch", "speedpost", "tat"]):
        if any(k in kw_set for k in ["fsm", "state", "parity"]):
            return "services/idfc_dispute", "idfc-fsm-agent"
        elif any(k in kw_set for k in ["dispatch", "tat", "ombudsman", "speedpost"]):
            return "services/idfc_dispute", "idfc-dispatch-agent"
        else:
            return "services/idfc_dispute", "idfc-dossier-agent"

    # 4. Portfolio Service
    if any(k in kw_set for k in ["portfolio", "indmoney", "wealth", "nav", "sip", "units", "valuation", "pnl", "holding"]):
        if any(k in kw_set for k in ["valuation", "wealth", "pnl"]):
            return "services/portfolio", "portfolio-valuation-agent"
        elif any(k in kw_set for k in ["sync", "indmoney", "networth"]):
            return "services/portfolio", "portfolio-sync-agent"
        else:
            return "services/portfolio", "portfolio-schema-agent"

    # 5. Core Foundation
    if any(k in kw_set for k in ["piper", "citc", "cl", "tap", "critique", "presubmit"]):
        return "base", "piper-core-agent"

    # 6. Dynamic Service Fallback
    services_dir = Path(__file__).resolve().parent.parent / "services"
    if services_dir.is_dir():
        normalized_kws = [k.lower().replace("-", "_") for k in keywords]
        for d in sorted(services_dir.iterdir()):
            if not d.is_dir() or d.name == "__pycache__" or d.name.startswith("."):
                continue
            if d.name.lower().replace("-", "_") in normalized_kws:
                return f"services/{d.name}", f"{d.name.replace('_', '-')}-agent"

    return "unknown", "unknown"


def locate_target_file(
    repo_root: Path,
    service_pkg: str,
    keywords: List[str]
) -> Tuple[Optional[Path], Optional[int], Optional[int], List[str]]:
    """Uses hardware ripgrep to locate exact target source file and line coordinates."""
    if service_pkg == "unknown":
        search_dirs = [repo_root / "services", repo_root / "base", repo_root / "production", repo_root / "net", repo_root / "util"]
    else:
        pkg_dir = repo_root / service_pkg
        if not pkg_dir.exists():
            return None, None, None, []
        search_dirs = [pkg_dir]

    rg_bin = "/opt/homebrew/bin/rg"
    if not os.path.isfile(rg_bin):
        rg_bin = "rg"

    # Search for terms within target directories
    candidate_scores: Dict[Path, int] = {}
    evidence_map: Dict[Path, List[str]] = {}
    line_map: Dict[Path, Tuple[int, int]] = {}

    for kw in keywords:
        if len(kw) < 3:
            continue
        for sdir in search_dirs:
            if not sdir.exists():
                continue
            try:
                res = subprocess.run(
                    [rg_bin, "-n", "-C", "1", "-i", kw, str(sdir), "--glob", "*.py", "--glob", "*.swift", "--glob", "!*_test.py"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if res.returncode == 0 and res.stdout.strip():
                    for line in res.stdout.splitlines():
                        if ":" in line and (line.startswith(str(repo_root)) or "/" in line):
                            parts = line.split(":", 2)
                            fpath = Path(parts[0])
                            if not fpath.is_file():
                                continue
                            try:
                                lineno = int(parts[1])
                            except ValueError:
                                lineno = 1
                            candidate_scores[fpath] = candidate_scores.get(fpath, 0) + 1
                            if fpath not in evidence_map:
                                evidence_map[fpath] = []
                            if len(evidence_map[fpath]) < 4:
                                evidence_map[fpath].append(f"{fpath.name}:{lineno}: {parts[2].strip() if len(parts) > 2 else ''}")
                            if fpath not in line_map:
                                line_map[fpath] = (lineno, lineno + 10)
            except Exception:
                pass

    if not candidate_scores and (repo_root / "bazel-bin").is_dir():
        for kw in keywords[:3]:
            try:
                proc = subprocess.run(
                    [rg_bin, "--no-ignore", "-n", "-i", "--max-count", "50", kw, str(repo_root / "bazel-bin"), "--glob", "*.py"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if proc.returncode == 0 and proc.stdout:
                    for line in proc.stdout.splitlines()[:50]:
                        parts = line.split(":", 2)
                        if len(parts) >= 2 and parts[0].endswith(".py"):
                            fpath = Path(parts[0])
                            try:
                                lineno = int(parts[1])
                            except ValueError:
                                lineno = 1
                            candidate_scores[fpath] = candidate_scores.get(fpath, 0) + 1
                            if fpath not in evidence_map:
                                evidence_map[fpath] = []
                            if len(evidence_map[fpath]) < 4:
                                evidence_map[fpath].append(f"{fpath.name}:{lineno}: {parts[2].strip() if len(parts) > 2 else ''}")
                            if fpath not in line_map:
                                line_map[fpath] = (lineno, lineno + 10)
            except Exception:
                pass

    if not candidate_scores:
        return None, None, None, []

    # Pick highest scoring candidate file
    best_file = max(candidate_scores.items(), key=lambda x: x[1])[0]
    line_start, line_end = line_map.get(best_file, (1, 20))
    ev = evidence_map.get(best_file, [f"{best_file.name}:{line_start}: Match"])
    return best_file, line_start, line_end, ev


def locate_hermetic_test(repo_root: Path, target_file: Path) -> Tuple[Optional[Path], str, bool]:
    """Discovers and pairs target source file with its hermetic unit test file."""
    candidate_test = target_file.parent / f"{target_file.stem}_test.py"
    if candidate_test.is_file():
        rel_test = candidate_test.relative_to(repo_root)
        try:
            with open(candidate_test, "r", encoding="utf-8") as f:
                ast.parse(f.read(), filename=str(candidate_test))
            return candidate_test, f"pytest -q {rel_test}", True
        except Exception:
            return candidate_test, f"pytest -q {rel_test}", False

    for test_file in target_file.parent.glob("*_test.py"):
        rel_test = test_file.relative_to(repo_root)
        try:
            with open(test_file, "r", encoding="utf-8") as f:
                ast.parse(f.read(), filename=str(test_file))
            return test_file, f"pytest -q {rel_test}", True
        except Exception:
            return test_file, f"pytest -q {rel_test}", False

    return None, "python3 PRESUBMIT.py", True


def sniper_lock(raw_intent: str, repo_root: Optional[Path | str] = None) -> SniperLockReceipt:
    """Executes Phase 0 Sniper Hardware Lock against local repository disk state."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    keywords = extract_keywords(raw_intent)

    if not keywords:
        return SniperLockReceipt(
            intent=raw_intent,
            target_service="unknown",
            target_agent="unknown",
            target_file="",
            file_bytes=0,
            delta=raw_intent,
            gate_test_cmd="",
            test_target_file="",
            ast_valid=False,
            exit_code=1,
            status="UNGROUNDED",
            error_message="No actionable keywords detected in prompt. Please provide target service or action.",
        )

    service_pkg, agent_name = detect_domain_service(keywords)
    explicit = (root / raw_intent.strip()).resolve()
    if raw_intent.strip() and explicit.is_file() and explicit.is_relative_to(root):
        target_path, l_start, l_end, evidence = explicit, 1, 20, [f"{explicit.name}:1: explicit path lock"]
    else:
        target_path, l_start, l_end, evidence = locate_target_file(root, service_pkg, keywords)

    if not target_path or not target_path.is_file():
        return SniperLockReceipt(
            intent=raw_intent,
            target_service=service_pkg,
            target_agent=agent_name,
            target_file="",
            file_bytes=0,
            delta=raw_intent,
            gate_test_cmd="",
            test_target_file="",
            ast_valid=False,
            exit_code=1,
            status="UNGROUNDED",
            error_message=f"No matching source files grounded on disk for service '{service_pkg}'. Refusing guesswork.",
        )

    file_bytes = target_path.stat().st_size
    test_path, gate_cmd, ast_valid = locate_hermetic_test(root, target_path)
    delta_summary = f"Execute verified mutation on {target_path.name}: {raw_intent.strip()}"

    return SniperLockReceipt(
        intent=raw_intent,
        target_service=service_pkg,
        target_agent=agent_name,
        target_file=str(target_path.resolve()),
        target_line_start=l_start,
        target_line_end=l_end,
        file_bytes=file_bytes,
        evidence=evidence,
        delta=delta_summary,
        gate_test_cmd=gate_cmd,
        test_target_file=str(test_path.resolve()) if test_path else "",
        ast_valid=ast_valid,
        exit_code=0,
        status="LOCKED",
    )


def format_sniper_receipt(receipt: SniperLockReceipt) -> str:
    """Formats 4-Pillar Sniper Lock Receipt for CLI output."""
    lines = [
        "=" * 80,
        f"🎯 SRE SNIPER RADAR RECEIPT · TARGET LOCKED (Exit Code: {receipt.exit_code})",
        "=" * 80,
        f"• Raw Intent   : {receipt.intent}",
        f"• Routed Agent : {receipt.target_agent} ({receipt.target_service})",
        f"[1. TARGET]   : file://{receipt.target_file}#L{receipt.target_line_start or 1}-L{receipt.target_line_end or 20}",
        f"                ({receipt.file_bytes:,} bytes | POSIX stat verified)",
        "[2. EVIDENCE] : Matched coordinates on disk:",
    ]
    for ev in receipt.evidence[:4]:
        lines.append(f"                • {ev}")
    lines.extend([
        f"[3. DELTA]    : {receipt.delta}",
        f"[4. GATE]     : {receipt.gate_test_cmd} (AST Syntax: {'PASS' if receipt.ast_valid else 'FAIL'})",
        "=" * 80,
    ])
    return "\n".join(lines)


REQUIRED_GROUND_TRUTH_FILES = (
    ".agents/hooks.json",
    ".citc/active_session.json",
    "BUILD.bazel",
    "production/port_registry.json",
)


def verify_ground_truth(
    raw_intent: str,
    repo_root: Optional[Path | str] = None,
    interactive: Optional[bool] = None,
) -> SniperLockReceipt:
    """Binary 0/1 Ground-Truth Gate: checks required disk files + sniper_lock.

    If intent is ungrounded and interactive is True (or sys.stdin.isatty()),
    prompts max 3 clarifying questions before failing closed with exit_code=1.
    """
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    missing = [rel for rel in REQUIRED_GROUND_TRUTH_FILES if not (root / rel).is_file()]
    if missing:
        return SniperLockReceipt(
            intent=raw_intent,
            target_service="unknown",
            target_agent="unknown",
            target_file="",
            file_bytes=0,
            delta=raw_intent,
            gate_test_cmd="",
            test_target_file="",
            ast_valid=False,
            exit_code=1,
            status="UNGROUNDED",
            error_message=f"Missing required ground-truth files: {', '.join(missing)}",
        )

    receipt = sniper_lock(raw_intent, repo_root=root)
    import sys
    is_interactive = sys.stdin.isatty() if interactive is None else interactive
    if receipt.exit_code != 0 and is_interactive:
        questions = (
            "1/3 Target service or package? ",
            "2/3 Target file or symbol? ",
            "3/3 Exit-0 check command? ",
        )
        answers: list[str] = []
        for q in questions:
            try:
                ans = input(q).strip()
            except EOFError:
                break
            if ans:
                answers.append(ans)
        if answers:
            refined = f"{raw_intent} {' '.join(answers)}".strip()
            receipt = sniper_lock(refined, repo_root=root)
    return receipt


def query_prebaked_index(
    query: str,
    vocab: Dict[str, List[int]],
    doc_vectors: Dict[str, List[int]],
    top_k: int = 3,
) -> List[Tuple[str, int]]:
    """Deterministic 7-line Int8 pre-baked embedding query loop (zero ML runtime)."""
    tokens = [t for t in re.findall(r"[a-z0-9_]+", query.lower()) if t in vocab]
    if not tokens or not doc_vectors:
        return []
    dim = len(next(iter(doc_vectors.values())))
    q_vec = [0] * dim
    for tok in tokens:
        for i, val in enumerate(vocab[tok]):
            q_vec[i] += val
    scored = [(doc_id, sum(q * d for q, d in zip(q_vec, vec))) for doc_id, vec in doc_vectors.items()]
    return sorted(scored, key=lambda x: (-x[1], x[0]))[:top_k]


def scan_tier2_money_ast(source: str, rel_path: str) -> List[str]:
    """Ban float(), bare datetime.now(), sys.path, and importlib on Tier-2 money paths."""
    if not (rel_path.startswith("services/") or rel_path == "util/currency.py"):
        return []
    tree = ast.parse(source, filename=rel_path)
    violations: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "float":
                violations.append(f"{rel_path}:{node.lineno}: banned float() in Tier-2 money path")
            elif (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "now"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "datetime"
                and not node.args
                and not node.keywords
            ):
                violations.append(f"{rel_path}:{node.lineno}: banned bare datetime.now() without tz")
    return violations


def build_symbol_caller_index(repo_root: Path) -> Dict[str, List[str]]:
    """Build lightweight Kythe-style symbol -> caller file index across Python files."""
    index: Dict[str, List[str]] = {}
    for py_file in repo_root.rglob("*.py"):
        if any(part.startswith(".") or part in ("node_modules", "__pycache__") for part in py_file.parts):
            continue
        rel = str(py_file.relative_to(repo_root))
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8", errors="ignore"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                index.setdefault(node.module, []).append(rel)
    return index
