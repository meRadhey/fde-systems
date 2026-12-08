#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Phase 0 Sniper PreToolUse Hook for FDE-Systems Monorepo.

Anchors file mutation tool calls inside the repository (and .citc/stream_*/
worktrees) to valid canonical packages or grounded Sniper target locks via
util/sniper.py before allowing writes.

Input:  JSON payload on sys.stdin containing toolCall
Output: JSON on sys.stdout: {"decision": "allow" | "deny", "reason": "..."}
Exit:   0 = Allow tool execution
        1 = Deny tool execution (Hard Block)
"""

import json
import os
import sys
from pathlib import Path

CANONICAL_PACKAGES = frozenset({"services", "base", "net", "util", "production", "bin", "tools"})
ALLOWED_TOP_LEVEL = frozenset({".agents", "g3doc"})
ALLOWED_FILENAMES = frozenset({"BUILD.bazel", "OWNERS", "README.md"})
EXTERNAL_TOP_LEVEL = frozenset({".gemini", ".sessions", "brain"})
BANNED_TOP_LEVEL = frozenset({"core", "tmp"})


def _emit(decision: str, reason: str, code: int) -> int:
    """Emit JSON hook decision on stdout and return exit code."""
    print(json.dumps({"decision": decision, "reason": reason}))
    return code


def _resolve_roots() -> tuple[Path, Path]:
    """Return (script_repo_root, main_repo_root)."""
    script_repo_root = Path(__file__).resolve().parent.parent.parent
    if script_repo_root.parent.name == ".citc":
        return script_repo_root, script_repo_root.parent.parent
    return script_repo_root, script_repo_root


def _extract_target_path(data: dict) -> str:
    """Extract target path from toolCall or top-level arguments."""
    tc = data.get("toolCall") if isinstance(data.get("toolCall"), dict) else {}
    args = (
        tc.get("args")
        or tc.get("arguments")
        or data.get("args")
        or data.get("arguments")
        or {}
    )
    if not isinstance(args, dict):
        return ""
    return str(
        args.get("Path")
        or args.get("path")
        or args.get("TargetFile")
        or args.get("file_path")
        or ""
    )


def _strip_citc_prefix(parts: tuple[str, ...], root: Path) -> tuple[Path, tuple[str, ...]] | None:
    """Strip .citc/stream_*/ prefix when targeting a CitC worktree.

    Returns (effective_root, inner_parts), or None if targeting CitC metadata.
    """
    if parts and parts[0] == ".citc":
        if len(parts) >= 3 and parts[1].startswith("stream_"):
            worktree_root = root / ".citc" / parts[1]
            return worktree_root, parts[2:]
        return None
    return root, parts


def main() -> int:
    """Validate target path grounding against canonical packages and Sniper lock."""
    raw_input = sys.stdin.read().strip()
    if not raw_input:
        return _emit("allow", "SNIPER_SKIP_EXTERNAL", 0)

    try:
        data = json.loads(raw_input)
    except Exception as exc:
        return _emit("deny", f"SNIPER_LOCK_FAILED: invalid stdin JSON ({exc})", 1)

    if not isinstance(data, dict):
        return _emit("allow", "SNIPER_SKIP_EXTERNAL", 0)

    target_path_str = _extract_target_path(data)
    if not target_path_str:
        return _emit("allow", "SNIPER_SKIP_EXTERNAL", 0)

    expanded = Path(os.path.expanduser(target_path_str))
    target_path = expanded.resolve() if expanded.is_absolute() else (Path.cwd() / expanded).resolve()

    script_root, main_root = _resolve_roots()

    # Check whether target_path resides under script_root or main_root
    rel_path: Path | None = None
    matched_root: Path | None = None
    for candidate_root in (script_root, main_root):
        try:
            rel_path = target_path.relative_to(candidate_root)
            matched_root = candidate_root
            break
        except ValueError:
            continue

    if rel_path is None or matched_root is None:
        # Support isolated CitC worktree paths even inside temporary directories
        t_parts = target_path.parts
        stripped = None
        for idx in range(len(t_parts) - 2):
            if t_parts[idx] == ".citc" and t_parts[idx + 1].startswith("stream_"):
                stripped = (Path(*t_parts[: idx + 2]), t_parts[idx + 2 :])
                break
        if stripped is None:
            return _emit("allow", "SNIPER_SKIP_EXTERNAL", 0)
    else:
        stripped = _strip_citc_prefix(rel_path.parts, matched_root)
        if stripped is None:
            return _emit("allow", "SNIPER_SKIP_EXTERNAL", 0)

    effective_root, inner_parts = stripped
    if not inner_parts:
        return _emit("allow", "SNIPER_SKIP_EXTERNAL", 0)

    if inner_parts[0] in EXTERNAL_TOP_LEVEL:
        return _emit("allow", "SNIPER_SKIP_EXTERNAL", 0)

    # Allow governance, docs, and Starlark/package manifests (zero *_test.py bypass)
    if (
        inner_parts[0] in ALLOWED_TOP_LEVEL
        or target_path.name in ALLOWED_FILENAMES
    ):
        return _emit("allow", f"SNIPER_LOCK_OK: allowed path '{Path(*inner_parts).as_posix()}'", 0)

    grounding_root = effective_root if effective_root.exists() else main_root

    # Ensure util.sniper is importable using PYTHONPATH = grounding_root (with main_root fallback)
    if str(main_root) not in sys.path:
        sys.path.insert(0, str(main_root))
    if str(grounding_root) not in sys.path:
        sys.path.insert(0, str(grounding_root))

    top_dir = inner_parts[0]
    inner_rel_str = Path(*inner_parts).as_posix()

    if top_dir in BANNED_TOP_LEVEL:
        return _emit("deny", f"SNIPER_LOCK_FAILED: banned non-canonical dir '{top_dir}/' ({inner_rel_str})", 1)

    # Strict pre-write grounding & audit logging
    import hashlib
    from datetime import datetime, timezone

    def _audit_and_deny(reason: str) -> int:
        try:
            audit_path = grounding_root / ".citc" / "pre_write_audit.jsonl"
            audit_path.parent.mkdir(parents=True, exist_ok=True)
            entry = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "cl_id": os.environ.get("FDE_CL_ID", ""),
                "trace_id": os.environ.get("FDE_TRACE_ID", ""),
                "target_file": inner_rel_str,
                "decision": "DENY",
                "reason": reason,
            }
            with open(audit_path, "a", encoding="utf-8") as af:
                af.write(json.dumps(entry) + "\n")
        except Exception:
            pass
        try:
            from production.metascuba_alert import dispatch_pre_tool_guard_alert
            dispatch_pre_tool_guard_alert("sniper_pre_tool_hook", reason, str(target_path))
        except Exception:
            pass
        return _emit("deny", reason, 1)

    # a. Worktree check
    if "/.citc/stream_" not in str(target_path) and not (
        matched_root == script_root and script_root.parent.name == ".citc"
    ):
        return _audit_and_deny(f"SNIPER_LOCK_FAILED: target '{inner_rel_str}' not inside active .citc/stream_<cl_id> worktree")

    # b. Read-receipt + sniper_lock check
    from util.sniper import sniper_lock
    receipt = sniper_lock(inner_rel_str, repo_root=grounding_root)

    receipts_file = grounding_root / ".citc" / "read_receipts.jsonl"
    if not receipts_file.exists() and grounding_root.parent.name == ".citc":
        trunk_receipts = grounding_root.parent.parent / ".citc" / "read_receipts.jsonl"
        if trunk_receipts.exists():
            receipts_file = trunk_receipts
    has_receipt = not (effective_root.exists() and (grounding_root / ".citc").is_dir())
    if receipts_file.exists():
        lines = [ln for ln in receipts_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if target_path.exists() and target_path.is_file():
            cur_sha = hashlib.sha256(target_path.read_bytes()).hexdigest()
            for ln in reversed(lines):
                try:
                    rec = json.loads(ln)
                    if rec.get("target_file") == inner_rel_str and rec.get("file_sha256") == cur_sha:
                        has_receipt = True
                        break
                except Exception:
                    continue
        else:
            parent_rel = str(Path(*inner_parts[:-1])) if len(inner_parts) > 1 else ""
            build_rel = f"{parent_rel}/BUILD.bazel" if parent_rel else "BUILD.bazel"
            for ln in reversed(lines):
                try:
                    rec = json.loads(ln)
                    if rec.get("target_file") in (build_rel, parent_rel):
                        has_receipt = True
                        break
                except Exception:
                    continue
    if not has_receipt:
        return _audit_and_deny(f"SNIPER_LOCK_FAILED: missing read_receipts.jsonl proof for '{inner_rel_str}'")
    if receipt.exit_code != 0 and not (target_path.exists() and target_path.is_file() and has_receipt):
        return _audit_and_deny(f"SNIPER_LOCK_FAILED: sniper_lock failed for '{inner_rel_str}'")

    try:
        audit_path = grounding_root / ".citc" / "pre_write_audit.jsonl"
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        with open(audit_path, "a", encoding="utf-8") as af:
            af.write(json.dumps({
                "ts": datetime.now(timezone.utc).isoformat(),
                "cl_id": os.environ.get("FDE_CL_ID", ""),
                "trace_id": os.environ.get("FDE_TRACE_ID", ""),
                "target_file": inner_rel_str,
                "decision": "ALLOW",
                "reason": "SNIPER_LOCK_OK",
            }) + "\n")
    except Exception:
        pass
    return _emit("allow", f"SNIPER_LOCK_OK: grounded '{inner_rel_str}'", 0)

    # Non-canonical directory or root file: require disk existence + Sniper lock
    if len(inner_parts) >= 2 and not (grounding_root / top_dir).is_dir():
        return _emit("deny", f"SNIPER_LOCK_FAILED: ungrounded directory '{top_dir}/' ({inner_rel_str})", 1)

    if len(inner_parts) == 1 and target_path.is_file():
        return _emit("allow", f"SNIPER_LOCK_OK: grounded root file '{target_path.name}'", 0)

    from util.sniper import sniper_lock

    receipt = sniper_lock(inner_rel_str, repo_root=grounding_root)
    if receipt.exit_code == 0 and (grounding_root / top_dir).is_dir():
        return _emit("allow", f"SNIPER_LOCK_OK: grounded '{receipt.target_file}'", 0)

    return _emit(
        "deny",
        f"SNIPER_LOCK_FAILED: '{inner_rel_str}' is ungrounded ({receipt.error_message or 'no canonical package'})",
        1,
    )


if __name__ == "__main__":
    sys.exit(main())
