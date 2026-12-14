#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Kythe & Grok Semantic AST Code Graph (Google Canonical Invariant).

Performs deterministic AST analysis across the monorepo to construct a semantic call-graph
and cross-reference index without probabilistic guessing. Provides instantaneous queries for:
- 'who-calls <symbol>': Exact coordinates (file, line, caller) of all callers.
- 'blast-radius <file>': Downstream services, consumers, and tests affected by a file mutation.
"""

import ast
from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Set

from base.cl import find_repo_root


@dataclass
class CodeSymbol:
    name: str
    kind: str  # "function" | "class" | "async_function"
    file_path: str
    line_number: int
    docstring: Optional[str] = None


@dataclass
class SymbolCall:
    callee: str
    caller: str
    file_path: str
    line_number: int


@dataclass
class ModuleDependency:
    source_file: str
    target_module: str
    line_number: int


@dataclass
class CodeGraph:
    symbols: Dict[str, List[CodeSymbol]] = field(default_factory=dict)
    calls: List[SymbolCall] = field(default_factory=list)
    file_symbols: Dict[str, List[str]] = field(default_factory=dict)
    imports: List[ModuleDependency] = field(default_factory=list)


class _KytheAstVisitor(ast.NodeVisitor):
    def __init__(self, rel_path: str):
        self.rel_path = rel_path
        self.symbols: List[CodeSymbol] = []
        self.calls: List[SymbolCall] = []
        self.imports: List[ModuleDependency] = []
        self.scope_stack: List[str] = ["<module>"]

    def visit_Import(self, node: ast.Import):
        for alias in node.names:
            self.imports.append(
                ModuleDependency(
                    source_file=self.rel_path,
                    target_module=alias.name,
                    line_number=node.lineno,
                )
            )
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom):
        if node.module and node.level == 0:
            self.imports.append(
                ModuleDependency(
                    source_file=self.rel_path,
                    target_module=node.module,
                    line_number=node.lineno,
                )
            )
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef):
        name = node.name
        doc = ast.get_docstring(node)
        sym = CodeSymbol(name=name, kind="function", file_path=self.rel_path, line_number=node.lineno, docstring=doc)
        self.symbols.append(sym)

        self.scope_stack.append(name)
        self.generic_visit(node)
        self.scope_stack.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
        name = node.name
        doc = ast.get_docstring(node)
        sym = CodeSymbol(name=name, kind="async_function", file_path=self.rel_path, line_number=node.lineno, docstring=doc)
        self.symbols.append(sym)

        self.scope_stack.append(name)
        self.generic_visit(node)
        self.scope_stack.pop()

    def visit_ClassDef(self, node: ast.ClassDef):
        name = node.name
        doc = ast.get_docstring(node)
        sym = CodeSymbol(name=name, kind="class", file_path=self.rel_path, line_number=node.lineno, docstring=doc)
        self.symbols.append(sym)

        self.scope_stack.append(name)
        self.generic_visit(node)
        self.scope_stack.pop()

    def visit_Call(self, node: ast.Call):
        callee_name = None
        if isinstance(node.func, ast.Name):
            callee_name = node.func.id
        elif isinstance(node.func, ast.Attribute):
            callee_name = node.func.attr

        if callee_name:
            current_caller = self.scope_stack[-1]
            self.calls.append(
                SymbolCall(
                    callee=callee_name,
                    caller=current_caller,
                    file_path=self.rel_path,
                    line_number=node.lineno,
                )
            )
        self.generic_visit(node)


def build_code_graph(
    repo_root: Optional[str | Path] = None,
    exclude_dirs: Optional[List[str]] = None,
) -> CodeGraph:
    """Scans and indexes all Python files in the monorepo into an in-memory CodeGraph."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    excludes = set(exclude_dirs or [".git", ".citc", ".venv", "bazel-", "__pycache__"])

    graph = CodeGraph()

    for dirpath, dirnames, filenames in os.walk(root):
        # Exclude directories
        dirnames[:] = [d for d in dirnames if not any(exc in d for exc in excludes)]

        for f in filenames:
            if not f.endswith(".py"):
                continue
            full_path = Path(dirpath) / f
            rel_path = str(full_path.relative_to(root))

            try:
                with open(full_path, "r", encoding="utf-8") as fh:
                    tree = ast.parse(fh.read(), filename=str(full_path))
                visitor = _KytheAstVisitor(rel_path)
                visitor.visit(tree)

                # Merge symbols
                for sym in visitor.symbols:
                    if sym.name not in graph.symbols:
                        graph.symbols[sym.name] = []
                    graph.symbols[sym.name].append(sym)

                    if rel_path not in graph.file_symbols:
                        graph.file_symbols[rel_path] = []
                    graph.file_symbols[rel_path].append(sym.name)

                # Merge calls & imports
                graph.calls.extend(visitor.calls)
                graph.imports.extend(visitor.imports)
            except Exception:
                continue

    return graph


def who_calls(
    symbol_name: str,
    graph: Optional[CodeGraph] = None,
    repo_root: Optional[str | Path] = None,
) -> List[Dict[str, Any]]:
    """Finds all call sites invoking the specified symbol."""
    cg = graph or build_code_graph(repo_root)
    matching_calls = [c for c in cg.calls if c.callee == symbol_name]

    return [asdict(c) for c in matching_calls]


def blast_radius(
    file_path: str,
    graph: Optional[CodeGraph] = None,
    repo_root: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Calculates blast-radius impact of modifying file_path across all consumers and tests."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    cg = graph or build_code_graph(root)

    # Normalize rel path
    p = Path(file_path)
    rel_path = str(p.relative_to(root)) if p.is_absolute() and str(root) in str(p) else str(p)

    defined_symbols = cg.file_symbols.get(rel_path, [])
    callers: List[SymbolCall] = []
    impacted_files: Set[str] = set()
    impacted_services: Set[str] = set()
    impacted_tests: Set[str] = set()

    for sym in defined_symbols:
        for c in cg.calls:
            if c.callee == sym and c.file_path != rel_path:
                callers.append(c)
                impacted_files.add(c.file_path)
                if c.file_path.startswith("services/"):
                    parts = c.file_path.split("/")
                    if len(parts) > 1:
                        impacted_services.add(parts[1])
                if "_test.py" in c.file_path:
                    impacted_tests.add(c.file_path)

    return {
        "target_file": rel_path,
        "defined_symbols_count": len(defined_symbols),
        "defined_symbols": defined_symbols,
        "total_external_calls": len(callers),
        "impacted_files_count": len(impacted_files),
        "impacted_files": sorted(list(impacted_files)),
        "impacted_services": sorted(list(impacted_services)),
        "impacted_tests": sorted(list(impacted_tests)),
    }


def transitive_blast_radius(
    file_path: str,
    graph: Optional[CodeGraph] = None,
    repo_root: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Calculates import + symbol-call blast radius including downstream test files."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    cg = graph or build_code_graph(root)
    base_res = blast_radius(file_path, graph=cg, repo_root=root)
    rel_path = base_res["target_file"]

    mod_name = rel_path[:-3].replace("/", ".") if rel_path.endswith(".py") else rel_path.replace("/", ".")
    if mod_name.endswith(".__init__"):
        mod_name = mod_name[: -len(".__init__")]

    impacted_files: Set[str] = set(base_res["impacted_files"])
    impacted_tests: Set[str] = set(base_res["impacted_tests"])
    impacted_services: Set[str] = set(base_res["impacted_services"])
    import_dependents: Set[str] = set()

    for dep in cg.imports:
        if dep.source_file == rel_path:
            continue
        if dep.target_module == mod_name or dep.target_module.startswith(f"{mod_name}."):
            import_dependents.add(dep.source_file)
            impacted_files.add(dep.source_file)
            if dep.source_file.startswith("services/"):
                parts = dep.source_file.split("/")
                if len(parts) > 1:
                    impacted_services.add(parts[1])
            if "_test.py" in dep.source_file or Path(dep.source_file).name.startswith("test_"):
                impacted_tests.add(dep.source_file)

    stem_test = str(Path(rel_path).with_name(f"{Path(rel_path).stem}_test.py"))
    if (root / stem_test).is_file():
        impacted_tests.add(stem_test)

    return {
        **base_res,
        "import_dependents": sorted(import_dependents),
        "impacted_files_count": len(impacted_files),
        "impacted_files": sorted(impacted_files),
        "impacted_services": sorted(impacted_services),
        "impacted_tests": sorted(impacted_tests),
    }


def audit_graph_connectivity(
    repo_root: Optional[str | Path] = None,
    packages: Optional[List[str]] = None,
    edited_files: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Audits internal import edges, BUILD.bazel declarations, and OWNERS completeness."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    cg = build_code_graph(root)
    core_pkgs = packages or ["base", "net", "util", "production", "scripts", "tools", "bin", "g3doc", ".agents"]
    internal_roots = {"base", "net", "util", "production", "tools", "services"}

    broken_imports: List[str] = []
    for dep in cg.imports:
        top = dep.target_module.split(".")[0]
        if top not in internal_roots:
            continue
        parts = dep.target_module.split(".")
        cand_dir = root / Path(*parts)
        cand_file = root / Path(*parts).with_suffix(".py")
        if not cand_dir.is_dir() and not cand_file.is_file():
            broken_imports.append(
                f"{dep.source_file}:{dep.line_number} -> missing module '{dep.target_module}'"
            )

    missing_owners: List[str] = []
    missing_build: List[str] = []
    unlisted_build_files: List[str] = []

    edited_dirs = {
        str(Path(ef.strip().lstrip("./")).parent)
        for ef in (edited_files or [])
        if ef.strip()
    }

    pkg_dirs: List[Path] = []
    for pkg in core_pkgs:
        d = root / pkg
        if d.is_dir():
            pkg_dirs.append(d)
    services_dir = root / "services"
    if services_dir.is_dir():
        for entry in sorted(services_dir.iterdir()):
            if entry.is_dir() and not entry.name.startswith(".") and entry.name != "__pycache__":
                pkg_dirs.append(entry)

    core_set = set(core_pkgs)
    for d in pkg_dirs:
        rel_dir = d.relative_to(root).as_posix()
        if not (d / "OWNERS").is_file():
            missing_owners.append(f"{rel_dir}/OWNERS")
        build_f = d / "BUILD.bazel"
        if not build_f.is_file():
            missing_build.append(f"{rel_dir}/BUILD.bazel")
        elif rel_dir in core_set or rel_dir in edited_dirs:
            btxt = build_f.read_text(encoding="utf-8", errors="ignore")
            for py_f in sorted(d.glob("*.py")):
                if py_f.name == "__init__.py":
                    continue
                if py_f.name not in btxt:
                    unlisted_build_files.append(f"{rel_dir}/{py_f.name}")

    passed = not (broken_imports or missing_owners or missing_build or unlisted_build_files)
    return {
        "passed": passed,
        "exit_code": 0 if passed else 1,
        "broken_imports": broken_imports,
        "missing_owners": missing_owners,
        "missing_build": missing_build,
        "unlisted_build_files": unlisted_build_files,
        "total_symbols": sum(len(v) for v in cg.symbols.values()),
        "total_calls": len(cg.calls),
        "total_imports": len(cg.imports),
        "sha256": compute_graph_sha256(cg),
    }


_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def compute_graph_sha256(cg: CodeGraph) -> str:
    """Computes deterministic SHA-256 digest over sorted symbols, calls, and imports."""
    payload = {
        "symbols": sorted(
            (s.file_path, s.line_number, s.kind, s.name)
            for syms in cg.symbols.values()
            for s in syms
        ),
        "calls": sorted(
            (c.file_path, c.line_number, c.caller, c.callee)
            for c in cg.calls
        ),
        "imports": sorted(
            (imp.source_file, imp.line_number, imp.target_module)
            for imp in cg.imports
        ),
    }
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def validate_kythe_report_hash(report: Dict[str, Any]) -> List[str]:
    """Ensures any Kythe report containing total_imports/total_symbols includes a valid sha256 hash."""
    if not isinstance(report, dict):
        return ["KYTHE_HASH_MISSING: Kythe report is not a dict"]
    has_counts = any(
        k in report for k in ("total_imports", "total_symbols", "kythe_imports", "kythe_symbols")
    )
    if not has_counts:
        return []
    digest = str(report.get("sha256") or "").strip().lower()
    if not _SHA256_HEX_RE.fullmatch(digest):
        return [
            "KYTHE_HASH_MISSING: Kythe total_imports/total_symbols report missing valid 64-hex sha256 hash"
        ]
    return []


def select_incremental_targets(
    changed_files: List[str],
    repo_root: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Kythe incremental test target selection + OWNERS auto-routing (fail-closed on empty)."""
    if not changed_files:
        return {"exit_code": 1, "test_targets": [], "owners": [], "error": "no changed_files provided"}
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    cg = build_code_graph(root)
    test_targets: set[str] = set()
    impacted_dirs: set[Path] = set()

    for cf in changed_files:
        rel = cf.strip().lstrip("./")
        if not rel:
            continue
        tr = transitive_blast_radius(rel, graph=cg, repo_root=root)
        for t in tr.get("impacted_tests", []):
            test_targets.add(t)
            impacted_dirs.add((root / t).parent)
        for f in tr.get("impacted_files", []):
            impacted_dirs.add((root / f).parent)
            tr2 = transitive_blast_radius(f, graph=cg, repo_root=root)
            for t2 in tr2.get("impacted_tests", []):
                test_targets.add(t2)
                impacted_dirs.add((root / t2).parent)
        impacted_dirs.add((root / rel).parent)

    owners: set[str] = set()
    for d in impacted_dirs:
        cur = d
        while cur != root.parent and str(cur).startswith(str(root)):
            owners_file = cur / "OWNERS"
            if owners_file.is_file():
                for ln in owners_file.read_text(encoding="utf-8").splitlines():
                    s = ln.strip()
                    if s and not s.startswith("#") and s != "*":
                        owners.add(s)
                break
            cur = cur.parent

    return {
        "exit_code": 0,
        "test_targets": sorted(test_targets),
        "owners": sorted(owners),
    }
