#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""TAP Parallel Hermetic Test Runner for Google Canonical Piper Engine."""

import ast
from collections import deque
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any, Optional

from pydantic import BaseModel, Field

from base.cl import find_repo_root


class TapReceipt(BaseModel):
    passed: bool
    exit_code: int
    tests_run: int
    duration_ms: float
    buildifier_passed: bool
    pytest_passed: bool
    cache_hits: int = 0
    culprit_sha: Optional[str] = None
    details: str = ""
    timestamp: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


_TAP_CACHE_REL = Path(".citc") / "tap_cache.json"
_EXCLUDED_WALK_DIRS = {".git", ".citc", ".venv", "__pycache__", "node_modules"}
_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def find_buildifier() -> Optional[str]:
    """Finds buildifier binary in standard paths or system PATH."""
    standard_paths = [
        "/opt/homebrew/bin/buildifier",
        "/usr/local/bin/buildifier",
    ]
    for p in standard_paths:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return shutil.which("buildifier")


def _parse_porcelain_path(raw_line: str) -> str:
    """Extracts normalized repo-relative path from a `git status --porcelain` line."""
    if len(raw_line) <= 3:
        return ""
    entry = raw_line[3:].strip()
    if " -> " in entry:
        entry = entry.split(" -> ")[-1].strip()
    return entry.strip('"').lstrip("./").replace("\\", "/")


def _discover_kythe_transitive_tests(changed_py_files: list[str], root: Path) -> set[str]:
    """Queries util.kythe transitive blast radius to discover downstream *_test.py callers."""
    if not changed_py_files:
        return set()
    try:
        from util.kythe import build_code_graph, transitive_blast_radius
    except Exception as exc:
        print(f"[tap_runner] Kythe import skipped: {exc}", file=sys.stderr)
        return set()

    try:
        graph = build_code_graph(root)
        discovered: set[str] = set()
        visited: set[str] = set()
        queue: deque[str] = deque(changed_py_files)

        while queue:
            current = queue.popleft()
            if current in visited:
                continue
            visited.add(current)

            radius = transitive_blast_radius(current, graph=graph, repo_root=root)
            for test_rel in radius.get("impacted_tests", []):
                norm_test = str(test_rel).strip().lstrip("./").replace("\\", "/")
                if norm_test.endswith("_test.py") and (root / norm_test).is_file():
                    discovered.add(norm_test)

            for impacted in radius.get("impacted_files", []):
                norm_imp = str(impacted).strip().lstrip("./").replace("\\", "/")
                if not norm_imp or norm_imp in visited:
                    continue
                if not (root / norm_imp).is_file():
                    continue
                if norm_imp.endswith("_test.py"):
                    discovered.add(norm_imp)
                elif norm_imp.endswith(".py"):
                    queue.append(norm_imp)
        return discovered
    except Exception as exc:
        print(f"[tap_runner] Kythe transitive blast-radius skipped: {exc}", file=sys.stderr)
        return set()


def discover_affected_tests(repo_root: Optional[str | Path] = None) -> list[str]:
    """Discovers affected *_test.py targets via direct mapping, package fallback, and Kythe closure."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    changed_paths: set[str] = set()

    diff_res = subprocess.run(
        ["git", "diff", "--name-only", "HEAD"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if diff_res.returncode == 0:
        for line in diff_res.stdout.splitlines():
            rel = line.strip().strip('"').lstrip("./").replace("\\", "/")
            if rel and not rel.startswith(".citc/"):
                changed_paths.add(rel)

    status_res = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if status_res.returncode == 0:
        for raw_line in status_res.stdout.splitlines():
            rel = _parse_porcelain_path(raw_line)
            if not rel or rel.startswith(".citc/"):
                continue
            candidate_dir = root / rel
            if candidate_dir.is_dir():
                for py_file in sorted(candidate_dir.rglob("*.py")):
                    changed_paths.add(py_file.relative_to(root).as_posix())
            else:
                changed_paths.add(rel)

    affected_tests: set[str] = set()
    changed_py_files: list[str] = []
    for rel in sorted(changed_paths):
        if rel.endswith("_test.py"):
            if (root / rel).is_file():
                affected_tests.add(rel)
                changed_py_files.append(rel)
            continue
        if not rel.endswith(".py"):
            continue
        if (root / rel).is_file():
            changed_py_files.append(rel)
        rel_path = Path(rel)
        direct_test = rel_path.with_name(f"{rel_path.stem}_test.py")
        if (root / direct_test).is_file():
            affected_tests.add(direct_test.as_posix())
        elif rel_path.parent != Path("."):
            pkg_dir = root / rel_path.parent
            if pkg_dir.is_dir():
                for candidate in sorted(pkg_dir.glob("*_test.py")):
                    if candidate.is_file():
                        affected_tests.add(candidate.relative_to(root).as_posix())

    affected_tests.update(_discover_kythe_transitive_tests(changed_py_files, root))
    return sorted(affected_tests)


def _resolve_module_file(mod_name: str, root: Path) -> Optional[Path]:
    """Resolves a dotted Python module name to a repo-internal file if present."""
    parts = [p for p in mod_name.split(".") if p]
    if not parts:
        return None
    py_candidate = root / Path(*parts).with_suffix(".py")
    if py_candidate.is_file():
        return py_candidate.resolve()
    init_candidate = root / Path(*parts) / "__init__.py"
    if init_candidate.is_file():
        return init_candidate.resolve()
    return None


def _extract_imported_files(file_path: Path, root: Path) -> list[Path]:
    """Extracts repo-internal Python modules directly imported by file_path."""
    deps: list[Path] = []
    if file_path.name.endswith("_test.py"):
        sibling_stem = file_path.name[: -len("_test.py")]
        sibling = file_path.with_name(f"{sibling_stem}.py")
        if sibling.is_file():
            deps.append(sibling.resolve())

    try:
        source = file_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(file_path))
    except (OSError, SyntaxError, UnicodeDecodeError) as exc:
        print(f"[tap_runner] Import AST parse skipped for {file_path}: {exc}", file=sys.stderr)
        return deps

    candidate_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                candidate_modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                candidate_modules.add(node.module)
                for alias in node.names:
                    if alias.name != "*":
                        candidate_modules.add(f"{node.module}.{alias.name}")
            elif node.level > 0:
                base_dir = file_path.parent
                for _ in range(node.level - 1):
                    base_dir = base_dir.parent
                if node.module:
                    rel_mod = base_dir / Path(*node.module.split("."))
                    for cand in (rel_mod.with_suffix(".py"), rel_mod / "__init__.py"):
                        if cand.is_file():
                            deps.append(cand.resolve())
                else:
                    for alias in node.names:
                        if alias.name == "*":
                            continue
                        rel_mod = base_dir / alias.name
                        for cand in (rel_mod.with_suffix(".py"), rel_mod / "__init__.py"):
                            if cand.is_file():
                                deps.append(cand.resolve())

    for mod_name in sorted(candidate_modules):
        resolved = _resolve_module_file(mod_name, root)
        if resolved is not None:
            deps.append(resolved)
    return deps


def _compute_test_target_hash(test_rel: str, root: Path) -> Optional[str]:
    """Computes composite SHA-256 over a test file and its transitive local imports."""
    test_path = (root / test_rel).resolve()
    if not test_path.is_file():
        return None

    visited: set[Path] = set()
    queue: deque[Path] = deque([test_path])
    while queue:
        current = queue.popleft()
        if current in visited or not current.is_file():
            continue
        try:
            current.relative_to(root)
        except ValueError:
            continue
        visited.add(current)
        for dep in _extract_imported_files(current, root):
            if dep not in visited:
                queue.append(dep)

    hasher = hashlib.sha256()
    for path in sorted(visited, key=lambda p: p.relative_to(root).as_posix()):
        rel_posix = path.relative_to(root).as_posix()
        try:
            file_digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            return None
        hasher.update(f"{rel_posix}:{file_digest}\n".encode("utf-8"))
    return hasher.hexdigest()


def _load_tap_cache(root: Path) -> dict[str, Any]:
    """Loads .citc/tap_cache.json safely, returning an empty cache schema on miss/corruption."""
    cache_path = root / _TAP_CACHE_REL
    if not cache_path.is_file():
        return {"version": 1, "targets": {}}
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[tap_runner] Failed reading {cache_path}, resetting cache: {exc}", file=sys.stderr)
        return {"version": 1, "targets": {}}
    if not isinstance(payload, dict) or not isinstance(payload.get("targets"), dict):
        return {"version": 1, "targets": {}}
    loaded: dict[str, Any] = {
        "version": int(payload.get("version", 1)),
        "targets": dict(payload["targets"]),
    }
    if isinstance(payload.get("last_green_sha"), str):
        loaded["last_green_sha"] = payload["last_green_sha"]
    return loaded


def _save_tap_cache(root: Path, cache: dict[str, Any]) -> None:
    """Atomically persists .citc/tap_cache.json."""
    cache_path = root / _TAP_CACHE_REL
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = cache_path.with_name(f".tap_cache.{os.getpid()}.tmp")
        tmp_path.write_text(json.dumps(cache, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp_path, cache_path)
    except OSError as exc:
        print(f"[tap_runner] Failed writing {cache_path}: {exc}", file=sys.stderr)


def _partition_cached_targets(
    target_rels: list[str],
    root: Path,
    cache: dict[str, Any],
    use_cache: bool,
) -> tuple[list[tuple[str, dict[str, Any]]], list[tuple[str, Optional[str]]]]:
    """Splits test targets into valid passing cache hits and uncached targets to execute."""
    targets_map = cache.get("targets", {})
    cached_hits: list[tuple[str, dict[str, Any]]] = []
    uncached_targets: list[tuple[str, Optional[str]]] = []

    for rel in target_rels:
        digest = _compute_test_target_hash(rel, root) if use_cache else None
        entry = targets_map.get(rel) if use_cache else None
        if (
            use_cache
            and digest is not None
            and isinstance(entry, dict)
            and entry.get("sha256") == digest
            and entry.get("passed") is True
        ):
            cached_hits.append((rel, entry))
        else:
            uncached_targets.append((rel, digest))
    return cached_hits, uncached_targets


def _discover_package_tests(canonical_packages: list[str], root: Path) -> list[str]:
    """Collects repo-relative *_test.py files under canonical package directories."""
    discovered: set[str] = set()
    for pkg in canonical_packages:
        pkg_path = Path(pkg)
        if not pkg_path.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(pkg_path):
            dirnames[:] = [d for d in sorted(dirnames) if d not in _EXCLUDED_WALK_DIRS]
            for filename in sorted(filenames):
                if filename.endswith("_test.py"):
                    full = Path(dirpath) / filename
                    discovered.add(full.relative_to(root).as_posix())
    return sorted(discovered)


def _parse_pytest_passed_count(output: str) -> int:
    """Parses total passed test count from pytest stdout/stderr."""
    match = re.search(r"(\d+)\s+passed", output)
    return int(match.group(1)) if match else output.count(".")


def _update_cache_from_run(
    root: Path,
    cache: dict[str, Any],
    uncached_targets: list[tuple[str, Optional[str]]],
    passed: bool,
    uncached_tests_run: int,
    use_cache: bool,
) -> None:
    """Updates .citc/tap_cache.json with passing hashes or invalidates failed entries."""
    if not use_cache or not any(digest is not None for _, digest in uncached_targets):
        return
    targets_map = cache.setdefault("targets", {})
    now_iso = datetime.now(timezone.utc).isoformat()
    if passed:
        count = len(uncached_targets)
        base_tests = uncached_tests_run // count if count else 0
        remainder = uncached_tests_run % count if count else 0
        for idx, (rel, digest) in enumerate(uncached_targets):
            if digest is None:
                continue
            per_target = base_tests + (1 if idx < remainder else 0)
            targets_map[rel] = {
                "sha256": digest,
                "passed": True,
                "tests_run": per_target if uncached_tests_run > 0 else 0,
                "updated_at": now_iso,
            }
    else:
        for rel, _ in uncached_targets:
            targets_map.pop(rel, None)
    _save_tap_cache(root, cache)


def _record_sponge_safe(
    test_name: str,
    passed: bool,
    duration_ms: float,
    exit_code: int,
    details: str,
    root: Path,
    git_commit_sha: Optional[str] = None,
) -> None:
    """Best-effort Sponge test recording without failing the TAP runner."""
    try:
        from base.sponge import record_test_result
        record_test_result(
            test_name=test_name,
            status="PASSED" if passed else "FAILED",
            duration_ms=round(duration_ms, 2),
            exit_code=exit_code,
            git_commit_sha=git_commit_sha,
            cl_id=os.environ.get("PIPER_CL_ID", "TRUNK"),
            error_message="" if passed else details,
            repo_root=root,
        )
    except Exception as exc:
        print(f"[tap_runner] Sponge recording skipped: {exc}", file=sys.stderr)


def _get_head_sha(root: Path) -> Optional[str]:
    """Returns current git HEAD commit SHA when root is a git repository."""
    if not (root / ".git").exists():
        return None
    try:
        res = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        print(f"[tap_runner] Failed resolving git HEAD SHA: {exc}", file=sys.stderr)
        return None
    if res.returncode != 0:
        return None
    sha = res.stdout.strip()
    return sha if _GIT_SHA_RE.match(sha) else None


def _get_last_green_sha(root: Path, cache: dict[str, Any]) -> Optional[str]:
    """Returns the most recent passing git commit SHA from Sponge or tap_cache."""
    try:
        from base.sponge import get_test_history

        for row in get_test_history(limit=50, repo_root=root):
            if str(row.get("status", "")).upper() != "PASSED":
                continue
            sha = str(row.get("git_commit_sha", "")).strip()
            if _GIT_SHA_RE.match(sha):
                return sha
    except Exception as exc:
        print(f"[tap_runner] Sponge last-green lookup skipped: {exc}", file=sys.stderr)

    cached_sha = str(cache.get("last_green_sha", "") or "").strip()
    if _GIT_SHA_RE.match(cached_sha):
        return cached_sha
    return None


def _record_last_green_sha(
    root: Path,
    cache: dict[str, Any],
    head_sha: Optional[str],
    use_cache: bool,
) -> None:
    """Persists last_green_sha in .citc/tap_cache.json when a TAP run passes."""
    if not use_cache or not head_sha:
        return
    if cache.get("last_green_sha") == head_sha:
        return
    cache["last_green_sha"] = head_sha
    _save_tap_cache(root, cache)


def _maybe_find_culprit_on_failure(
    root: Path,
    cache: dict[str, Any],
    failed_targets: list[str],
    head_sha: Optional[str],
) -> tuple[Optional[str], Optional[str]]:
    """Runs git-bisect culprit finder on Exit-1 regression from last green SHA."""
    if os.environ.get("TAP_CULPRIT_BISECT") == "1" or (root / ".git" / "BISECT_LOG").exists():
        return None, None
    if not head_sha:
        return None, None
    last_green_sha = _get_last_green_sha(root, cache)
    if not last_green_sha or last_green_sha == head_sha:
        return None, None

    try:
        from production.culprit_finder import find_culprit

        if failed_targets:
            quoted_targets = " ".join(shlex.quote(t) for t in failed_targets)
            test_cmd = f"{shlex.quote(sys.executable)} -m pytest --disable-socket {quoted_targets}"
        else:
            test_cmd = "./bin/piper tap --fast"

        os.environ["TAP_CULPRIT_BISECT"] = "1"
        try:
            culprit_res = find_culprit(
                good_ref=last_green_sha,
                bad_ref=head_sha,
                test_cmd=test_cmd,
                repo_root=root,
            )
        finally:
            os.environ.pop("TAP_CULPRIT_BISECT", None)

        culprit_sha = culprit_res.culprit_sha
        detail_line = (
            f"CULPRIT_SHA={culprit_sha or 'NONE'} "
            f"(regressed from {last_green_sha[:12]} to {head_sha[:12]}: {culprit_res.summary})"
        )
        print(detail_line)
        return culprit_sha, detail_line
    except Exception as exc:
        print(f"[tap_runner] Culprit finder skipped: {exc}", file=sys.stderr)
        return None, None


def _is_zero_tests_output(output: str) -> bool:
    """Return True if pytest output indicates 0 tests were collected or executed."""
    lowered = (output or "").lower()
    return (
        "collected 0 items" in lowered
        or "0 tests collected" in lowered
        or "no tests ran" in lowered
    )


def _run_pytest_targets(
    targets: list[str],
    root: Path,
    cores: Optional[int] = None,
) -> tuple[int, str, int]:
    """Executes pytest hermetically with --disable-socket and returns (rc, output, passed_count)."""
    cmd_pytest = [
        sys.executable,
        "-m",
        "pytest",
        f"--rootdir={root}",
        *targets,
    ]
    if cores is not None:
        cmd_pytest.extend(["-n", str(cores)])
    cmd_pytest.append("--disable-socket")

    res_p = subprocess.run(
        cmd_pytest,
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root)},
        capture_output=True,
        text=True,
        check=False,
    )
    output_p = (res_p.stdout or "") + (res_p.stderr or "")
    rc_p = res_p.returncode
    if rc_p == 5 or _is_zero_tests_output(output_p):
        rc_p = 1
    return rc_p, output_p, _parse_pytest_passed_count(output_p)


def run_tap(
    repo_root: Optional[str | Path] = None,
    num_cores: Optional[int] = None,
    touched_files: Optional[list[str]] = None,
    fast: bool = False,
    use_cache: bool = True,
) -> TapReceipt:
    """Executes parallel hermetic tests across CPU cores with --disable-socket and runs buildifier."""
    start_time = time.perf_counter()
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    cores = num_cores or os.cpu_count() or 4

    details_parts: list[str] = []
    buildifier_passed = True
    pytest_passed = True
    tests_run = 0
    cache_hits = 0
    culprit_sha: Optional[str] = None
    cache = _load_tap_cache(root) if use_cache else {"version": 1, "targets": {}}
    head_sha = _get_head_sha(root)

    if fast:
        affected_tests = discover_affected_tests(root)
        if not affected_tests:
            duration_ms = (time.perf_counter() - start_time) * 1000.0
            details = "TAP Fast Tier: 0 affected test targets found."
            _record_last_green_sha(root, cache, head_sha, use_cache)
            _record_sponge_safe(
                "TAP_FAST_AFFECTED_BATTERY (0 tests)",
                True,
                duration_ms,
                0,
                details,
                root,
                git_commit_sha=head_sha,
            )
            return TapReceipt(
                passed=True,
                exit_code=0,
                tests_run=0,
                duration_ms=round(duration_ms, 2),
                buildifier_passed=True,
                pytest_passed=True,
                cache_hits=0,
                details=details,
            )

        cached_hits, uncached_targets = _partition_cached_targets(affected_tests, root, cache, use_cache)
        cache_hits = len(cached_hits)
        cached_tests_run = sum(int(entry.get("tests_run", 0)) for _, entry in cached_hits)

        if not uncached_targets:
            tests_run = cached_tests_run
            details = (
                f"TAP Fast Tier cached: {tests_run} tests across {cache_hits} target(s) served in 0ms "
                f"(cache_hits={cache_hits})."
            )
            _record_last_green_sha(root, cache, head_sha, use_cache)
            _record_sponge_safe(
                f"TAP_FAST_AFFECTED_BATTERY ({tests_run} tests)",
                True,
                0.0,
                0,
                details,
                root,
                git_commit_sha=head_sha,
            )
            return TapReceipt(
                passed=True,
                exit_code=0,
                tests_run=tests_run,
                duration_ms=0.0,
                buildifier_passed=True,
                pytest_passed=True,
                cache_hits=cache_hits,
                details=details,
            )

        uncached_rels = [rel for rel, _ in uncached_targets]
        rc_p, output_p, uncached_passed = _run_pytest_targets(uncached_rels, root, cores=None)
        if rc_p != 0:
            pytest_passed = False
            tests_run = cached_tests_run + uncached_passed
            _update_cache_from_run(root, cache, uncached_targets, False, uncached_passed, use_cache)
            details_parts.append(f"TAP FAST PYTEST FAILED (Exit {rc_p}):\n{output_p}")
            culprit_sha, culprit_line = _maybe_find_culprit_on_failure(
                root, cache, uncached_rels, head_sha
            )
            if culprit_line:
                details_parts.append(culprit_line)
        else:
            tests_run = cached_tests_run + uncached_passed
            _update_cache_from_run(root, cache, uncached_targets, True, uncached_passed, use_cache)
            _record_last_green_sha(root, cache, head_sha, use_cache)
            details_parts.append(
                f"TAP Fast Tier passed: {tests_run} tests across {len(affected_tests)} affected target(s) "
                f"(cache_hits={cache_hits})."
            )
        duration_ms = (time.perf_counter() - start_time) * 1000.0
        passed = pytest_passed
        exit_code = 0 if passed else 1
        details = "\n".join(details_parts)
        _record_sponge_safe(
            f"TAP_FAST_AFFECTED_BATTERY ({tests_run} tests)",
            passed,
            duration_ms,
            exit_code,
            details,
            root,
            git_commit_sha=head_sha,
        )
        return TapReceipt(
            passed=passed,
            exit_code=exit_code,
            tests_run=tests_run,
            duration_ms=round(duration_ms, 2),
            buildifier_passed=True,
            pytest_passed=pytest_passed,
            cache_hits=cache_hits,
            culprit_sha=culprit_sha,
            details=details,
        )

    # 1. Buildifier Check
    buildifier_bin = find_buildifier()
    if buildifier_bin:
        cmd_buildifier = [buildifier_bin, "-mode=check", "-r", str(root)]
        res_b = subprocess.run(cmd_buildifier, cwd=root, capture_output=True, text=True, check=False)
        if res_b.returncode != 0:
            buildifier_passed = False
            details_parts.append(f"BUILDIFIER FAILED:\n{res_b.stderr or res_b.stdout}")
        else:
            details_parts.append("Buildifier Starlark check passed.")
    else:
        details_parts.append("Buildifier binary not found, skipping Starlark check.")

    # 2. Pytest Hermetic Check with xdist parallel execution
    # Scoped execution: if touched_files only touch a specific service, run scoped tests
    canonical_packages = []
    if touched_files:
        is_service_only = True
        touched_services = set()
        for tf in touched_files:
            tf_clean = tf.strip().lstrip("/")
            if tf_clean.startswith("services/"):
                parts = tf_clean.split("/")
                if len(parts) > 1:
                    touched_services.add(parts[1])
            else:
                is_service_only = False
                break
        if is_service_only and touched_services:
            for svc in sorted(touched_services):
                svc_dir = root / "services" / svc
                if svc_dir.is_dir():
                    canonical_packages.append(str(svc_dir))

    if not canonical_packages:
        canonical_packages = [
            str(root / pkg)
            for pkg in ["base", "net", "util", "production", "services", "tools"]
            if (root / pkg).is_dir()
        ]

    discovered_tests = _discover_package_tests(canonical_packages, root)
    if discovered_tests:
        cached_hits, uncached_targets = _partition_cached_targets(discovered_tests, root, cache, use_cache)
        cache_hits = len(cached_hits)
        cached_tests_run = sum(int(entry.get("tests_run", 0)) for _, entry in cached_hits)
        if not uncached_targets:
            tests_run = cached_tests_run
            details_parts.append(
                f"Pytest cached: {tests_run} tests across {cache_hits} target(s) served in 0ms "
                f"(cache_hits={cache_hits})."
            )
            duration_ms = 0.0 if not buildifier_bin else round((time.perf_counter() - start_time) * 1000.0, 2)
            passed = buildifier_passed
            exit_code = 0 if passed else 1
            if passed:
                _record_last_green_sha(root, cache, head_sha, use_cache)
            details = "\n".join(details_parts)
            _record_sponge_safe(
                f"TAP_PARALLEL_HERMETIC_BATTERY ({tests_run} tests)",
                passed,
                duration_ms,
                exit_code,
                details,
                root,
                git_commit_sha=head_sha,
            )
            return TapReceipt(
                passed=passed,
                exit_code=exit_code,
                tests_run=tests_run,
                duration_ms=duration_ms,
                buildifier_passed=buildifier_passed,
                pytest_passed=True,
                cache_hits=cache_hits,
                details=details,
            )
        pytest_targets = [rel for rel, _ in uncached_targets]
        rc_p, output_p, uncached_passed = _run_pytest_targets(pytest_targets, root, cores=cores)
        tests_run = cached_tests_run + uncached_passed
        if rc_p != 0:
            pytest_passed = False
            _update_cache_from_run(root, cache, uncached_targets, False, uncached_passed, use_cache)
            details_parts.append(f"PYTEST FAILED (Exit {rc_p}):\n{output_p}")
            culprit_sha, culprit_line = _maybe_find_culprit_on_failure(
                root, cache, pytest_targets, head_sha
            )
            if culprit_line:
                details_parts.append(culprit_line)
        else:
            _update_cache_from_run(root, cache, uncached_targets, True, uncached_passed, use_cache)
            details_parts.append(
                f"Pytest passed: {tests_run} tests verified hermetically (cache_hits={cache_hits})."
            )
    else:
        rc_p, output_p, tests_run = _run_pytest_targets(canonical_packages, root, cores=cores)
        if rc_p != 0:
            pytest_passed = False
            details_parts.append(f"PYTEST FAILED (Exit {rc_p}):\n{output_p}")
            culprit_sha, culprit_line = _maybe_find_culprit_on_failure(
                root, cache, [], head_sha
            )
            if culprit_line:
                details_parts.append(culprit_line)
        else:
            details_parts.append(f"Pytest passed: {tests_run} tests verified hermetically.")

    duration_ms = (time.perf_counter() - start_time) * 1000.0
    passed = buildifier_passed and pytest_passed
    exit_code = 0 if passed else 1
    if passed:
        _record_last_green_sha(root, cache, head_sha, use_cache)

    _record_sponge_safe(
        f"TAP_PARALLEL_HERMETIC_BATTERY ({tests_run} tests)",
        passed,
        duration_ms,
        exit_code,
        "\n".join(details_parts),
        root,
        git_commit_sha=head_sha,
    )

    return TapReceipt(
        passed=passed,
        exit_code=exit_code,
        tests_run=tests_run,
        duration_ms=round(duration_ms, 2),
        buildifier_passed=buildifier_passed,
        pytest_passed=pytest_passed,
        cache_hits=cache_hits,
        culprit_sha=culprit_sha,
        details="\n".join(details_parts),
    )


if __name__ == "__main__":
    receipt = run_tap()
    print(receipt.model_dump_json(indent=2))
    sys.exit(receipt.exit_code)
