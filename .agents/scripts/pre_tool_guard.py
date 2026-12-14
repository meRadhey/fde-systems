#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Valve 0: Deterministic PreToolUse Guard for FDE-Systems Monorepo.

Intercepts write_file and edit_file tool calls to enforce the Google SRE
CitC / Piper Single-Writer and Monorepo Trunk Protection Invariants:
1. Orchestrator / Root session is FORBIDDEN from mutating trunk code or
   static agent definitions (.agents/subagents/, .agents/skills/,
   .agents/commands/, .agents/scripts/, .agents/hooks.json, services/, base/,
   net/, util/, production/, third_party/, g3doc/, root manifests).
2. All code and static config modifications MUST occur inside isolated CitC
   workspaces (.citc/stream_<cl_id>) via 'bin/piper do "<intent>"' or subagents.
3. Edits to .citc/, .sessions/, .gemini/, and runtime .agents/ state
   (handoff.json, TRUNK_SEALED, sessions/, cl/, telemetry/) are ALLOWED.

Input:  JSON payload on sys.stdin containing toolCall
Output: JSON on sys.stdout: {"decision": "allow" | "deny", "reason": "..."}
Exit:   0 = Allow tool execution
        1 = Deny tool execution (Hard Block)
"""

import json
import os
import re
import shlex
import string
import sys
from pathlib import Path

_p = Path(__file__).resolve()
_REPO_ROOT_STR = str(_p.parents[1])
if _REPO_ROOT_STR not in sys.path:
    sys.path.insert(0, _REPO_ROOT_STR)

_HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)-?\s*(['\"]?)([A-Za-z0-9_.-]+)\1")
_DUMP_CMDS = frozenset({"cat", "nl", "less", "more"})
_BOUNDED_READERS = frozenset({"rg", "head", "tail"})
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_REDIRECT_OPS = frozenset({
    ">", ">>", "<", "<<", "<<-", "<<<",
    "1>", "1>>", "2>", "2>>", "&>", "&>>", ">&", "<&",
})
_ENV_VALUE_FLAGS = frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"})
_GIT_GLOBAL_VALUE_FLAGS = frozenset({
    "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env",
})
_CDP_URL_RE = re.compile(r"^https?://(?:127\.0\.0\.1|localhost):9222(?:/|$)", re.IGNORECASE)
_CDP_HOST_RE = re.compile(r"^(?:127\.0\.0\.1|localhost):9222(?:/|$)", re.IGNORECASE)
_UNLOCK_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])(POSTMORTEM-[A-Za-z0-9][A-Za-z0-9_-]*|ROI:\s*\d+(?:\.\d+)?h/\d+(?:\.\d+)?h)(?![A-Za-z0-9_])"
)
_UNLOCK_TOKEN_FULL_RE = re.compile(
    r"^(?:POSTMORTEM-[A-Za-z0-9][A-Za-z0-9_-]*|ROI:\s*\d+(?:\.\d+)?h/\d+(?:\.\d+)?h)$"
)
_WORDCHARS = string.ascii_letters + string.digits + "_-./:~@+,=%^[]{}!$*?"
_WORKER_ROLES = frozenset({"builder", "surgeon", "healer", "fde-builder", "fde-healer", "code-author", "worker"})
_BOSS_ROLES = frozenset({"boss", "coordinator"})
_BOSS_LEAN_DENY_REASON = (
    "BOSS_LEAN_INVARIANT: Boss cannot write/edit code directly; "
    "dispatch builder via invoke_subagent."
)
_RG_VALUE_FLAGS = frozenset({
    "-e", "--regexp", "-f", "--file", "-g", "--glob", "-t", "--type",
    "-T", "--type-not", "-m", "--max-count", "-A", "--after-context",
    "-B", "--before-context", "-C", "--context", "-j", "--threads",
    "--max-depth", "--sort", "--sortr", "--color", "--colors",
})
_SUBMIT_TOOL_NAMES = frozenset({"submit", "done", "cl_submit", "piper_submit", "mark_done"})
_DONE_STATUSES = frozenset({"DONE", "SUBMITTED", "COMPLETED"})
_SUBMIT_STATUS_RE = re.compile(
    r'"(?:status|overall_status)"\s*:\s*"(?:DONE|SUBMITTED|COMPLETED)"',
    re.IGNORECASE,
)


def _log_guard_error(repo_root: Path | None, err: Exception) -> None:
    """Append guard runtime errors to .citc/pre_tool_guard_errors.jsonl without raising."""
    try:
        err_log = (repo_root or Path.cwd()) / ".citc" / "pre_tool_guard_errors.jsonl"
        err_log.parent.mkdir(parents=True, exist_ok=True)
        with err_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"error": str(err)}) + "\n")
    except OSError:
        return


def _strip_dot_slash(path_str: str) -> str:
    """Strip leading './' segments without corrupting dotfiles like '.agents'."""
    norm = path_str.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _normalize_rel_path(
    raw_path: Path | str,
    repo_root: Path,
    worktree_root: Path | None = None,
) -> str:
    """Normalize a file path relative to worktree_root or repo_root (stripping .citc/stream_*)."""
    raw_str = str(raw_path or "").strip()
    if not raw_str:
        return ""
    p = Path(os.path.expanduser(raw_str))
    if p.is_absolute():
        resolved = p.resolve()
        for base in ([worktree_root, repo_root] if worktree_root is not None else [repo_root]):
            try:
                rel = resolved.relative_to(base.resolve())
                parts = rel.parts
                if len(parts) >= 3 and parts[0] == ".citc" and parts[1].startswith("stream_"):
                    return Path(*parts[2:]).as_posix()
                return rel.as_posix()
            except ValueError:
                continue
        parts = resolved.parts
        for idx in range(len(parts) - 2):
            if parts[idx] == ".citc" and parts[idx + 1].startswith("stream_"):
                return Path(*parts[idx + 2 :]).as_posix()
        return resolved.as_posix()
    norm = _strip_dot_slash(p.as_posix())
    parts = Path(norm).parts
    if len(parts) >= 3 and parts[0] == ".citc" and parts[1].startswith("stream_"):
        return Path(*parts[2:]).as_posix()
    return norm


def _iter_active_session_paths(repo_root: Path, worktree_root: Path | None = None) -> list[Path]:
    """Return candidate .citc/active_session.json paths in priority order."""
    candidates: list[Path] = []
    if worktree_root is not None:
        candidates.append(worktree_root / ".citc" / "active_session.json")
    candidates.append(repo_root / ".citc" / "active_session.json")
    if repo_root.parent.name == ".citc":
        candidates.append(repo_root.parent.parent / ".citc" / "active_session.json")
    return candidates


def _session_flag_enabled(
    repo_root: Path,
    key: str,
    worktree_root: Path | None = None,
) -> bool:
    """Return True if key is truthy in .citc/active_session.json."""
    for sess_path in _iter_active_session_paths(repo_root, worktree_root):
        if not sess_path.is_file():
            continue
        try:
            sess = json.loads(sess_path.read_text(encoding="utf-8"))
            if isinstance(sess, dict) and key in sess:
                return bool(sess.get(key))
        except Exception as err:
            _log_guard_error(repo_root, err)
    return False


def _resolve_active_cl_id(repo_root: Path, worktree_root: Path | None = None) -> str | None:
    """Resolve active CL ID from env, worktree name, or .citc/active_session.json."""
    env_cl = os.environ.get("FDE_CL_ID", "").strip()
    if env_cl:
        return env_cl
    if worktree_root is not None and worktree_root.name.startswith("stream_cl_"):
        return "CL_" + worktree_root.name[len("stream_cl_") :]
    for sess_path in _iter_active_session_paths(repo_root, worktree_root):
        if not sess_path.is_file():
            continue
        try:
            sess = json.loads(sess_path.read_text(encoding="utf-8"))
            if isinstance(sess, dict) and sess.get("cl_id"):
                return str(sess["cl_id"]).strip()
        except Exception as err:
            _log_guard_error(repo_root, err)
    return None


def _has_active_intent_lock(repo_root: Path, worktree_root: Path | None = None) -> tuple[bool, str]:
    """Fail-closed check requiring active intent_id in .citc/intent_lock.json or cl_id in .citc/active_session.json."""
    citc_dir = repo_root / ".citc"
    if not citc_dir.is_dir():
        return True, "No .citc directory in repo_root"

    intent_candidates: list[Path] = []
    if worktree_root is not None:
        intent_candidates.append(worktree_root / ".citc" / "intent_lock.json")
    intent_candidates.append(citc_dir / "intent_lock.json")

    for lock_path in intent_candidates:
        if not lock_path.is_file():
            continue
        try:
            lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
        except Exception as err:
            _log_guard_error(repo_root, err)
            continue
        if isinstance(lock_data, dict):
            intent_id = str(lock_data.get("intent_id") or "").strip()
            status = str(lock_data.get("status") or "").strip().upper()
            active_flag = lock_data.get("active")
            if (
                intent_id
                and active_flag is not False
                and status not in {"EXPIRED", "REVOKED", "CLOSED", "CANCELLED", "SUBMITTED"}
            ):
                return True, f"Intent lock active ({intent_id})"

    for sess_path in _iter_active_session_paths(repo_root, worktree_root):
        if not sess_path.is_file():
            continue
        try:
            sess_data = json.loads(sess_path.read_text(encoding="utf-8"))
        except Exception as err:
            _log_guard_error(repo_root, err)
            continue
        if isinstance(sess_data, dict):
            cl_id = str(sess_data.get("cl_id") or "").strip()
            status = str(sess_data.get("status") or "").strip().upper()
            if cl_id and status != "SUBMITTED":
                return True, f"Session CL lock active ({cl_id})"

    return False, (
        "INTENT_LOCK_MISSING: Active intent_id in .citc/intent_lock.json or "
        "cl_id in .citc/active_session.json required before write_file/edit_file."
    )


def _infer_worktree_from_cwd(repo_root: Path) -> Path | None:
    """Return active .citc/stream_* Path if cwd resides inside repo_root's CitC worktree."""
    try:
        cwd_res = Path.cwd().resolve()
        repo_res = repo_root.resolve()
        rel = cwd_res.relative_to(repo_res)
    except (OSError, ValueError):
        if repo_root.parent.name == ".citc" and repo_root.name.startswith("stream_"):
            return repo_root
        return None
    parts = rel.parts
    if len(parts) >= 2 and parts[0] == ".citc" and parts[1].startswith("stream_"):
        return repo_res / parts[0] / parts[1]
    if repo_root.parent.name == ".citc" and repo_root.name.startswith("stream_"):
        return repo_root
    return None


def _extract_submit_cl_id(cmd_str: str) -> str | None:
    """Extract CL ID argument from a `piper submit <CL_ID>` shell command if present."""
    tokens = _tokenize_shell(cmd_str.replace("\n", " ; "))
    for statement in _split_tokens(tokens, {";", "&&", "||", "&"}):
        for stage in _split_tokens(statement, {"|"}):
            cmd_name, cmd_args = _extract_cmd_and_args(stage)
            if cmd_name == "piper" and "submit" in cmd_args:
                idx = cmd_args.index("submit")
                for arg in cmd_args[idx + 1 :]:
                    if not arg.startswith("-"):
                        return arg
    return None


def _is_worker_role() -> bool:
    """Return True only when FDE_AGENT_ROLE identifies a non-boss execution worker."""
    role = os.environ.get("FDE_AGENT_ROLE", "").strip().lower()
    if not role or role in _BOSS_ROLES:
        return False
    return role in _WORKER_ROLES


def _is_state_path(rel_parts: tuple[str, ...]) -> bool:
    """Return True if rel_parts targets allowed runtime state (.citc/, .sessions/, .gemini/, .agents/ state)."""
    if not rel_parts:
        return False
    if rel_parts[0] in {".sessions", ".gemini"}:
        return True
    if rel_parts[0] == ".citc":
        return not (len(rel_parts) >= 3 and rel_parts[1].startswith("stream_"))
    if len(rel_parts) == 2 and rel_parts[0] == ".agents" and rel_parts[1] in {"handoff.json", "TRUNK_SEALED"}:
        return True
    if len(rel_parts) >= 2 and rel_parts[0] == ".agents" and rel_parts[1] in {"sessions", "cl", "telemetry"}:
        return True
    return False


def _is_large_file(target_path: Path) -> bool:
    """Return True if target_path exists and exceeds 15,000 bytes or 250 lines."""
    if not target_path.is_file():
        return False
    try:
        if target_path.stat().st_size > 15000:
            return True
        with target_path.open("rb") as f:
            return sum(1 for _ in f) > 250
    except OSError:
        return False


def _find_unquoted_heredoc_delim(line: str) -> str | None:
    """Return heredoc delimiter only when << / <<- appears outside quotes and comments."""
    in_single = False
    in_double = False
    idx = 0
    n = len(line)
    while idx < n:
        ch = line[idx]
        if in_single:
            if ch == "'":
                in_single = False
            idx += 1
            continue
        if in_double:
            if ch == "\\" and idx + 1 < n:
                idx += 2
                continue
            if ch == '"':
                in_double = False
            idx += 1
            continue
        if ch == "\\" and idx + 1 < n:
            idx += 2
            continue
        if ch == "#":
            if idx == 0 or line[idx - 1].isspace() or line[idx - 1] in ";|&<>()":
                break
        if ch == "'":
            in_single = True
            idx += 1
            continue
        if ch == '"':
            in_double = True
            idx += 1
            continue
        if ch == "<" and idx + 1 < n and line[idx + 1] == "<":
            m = _HEREDOC_RE.match(line, idx)
            if m:
                return m.group(2)
        idx += 1
    return None


def _strip_heredoc_bodies(cmd_str: str) -> str:
    """Strip heredoc body lines so <<EOF payloads are not parsed as commands."""
    kept: list[str] = []
    delim: str | None = None
    for line in cmd_str.splitlines():
        if delim is not None:
            if line.strip() == delim:
                delim = None
            continue
        kept.append(line)
        found = _find_unquoted_heredoc_delim(line)
        if found:
            delim = found
    return "\n".join(kept)


def _tokenize_shell(cmd_str: str) -> list[str]:
    """Tokenize shell command preserving operators and quoted arguments."""
    cleaned = _strip_heredoc_bodies(cmd_str)
    lexer = shlex.shlex(cleaned, posix=True, punctuation_chars=";|&<>")
    lexer.wordchars = _WORDCHARS
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        return re.findall(r"&&|\|\||<<-|<<|<<<|>>|[;|&<>]|[^\s;|&<>]+", cleaned)


def _split_tokens(tokens: list[str], seps: set[str]) -> list[list[str]]:
    """Split token list on any separator token in seps."""
    groups: list[list[str]] = []
    current: list[str] = []
    for tok in tokens:
        if tok in seps:
            if current:
                groups.append(current)
                current = []
        else:
            current.append(tok)
    if current:
        groups.append(current)
    return groups


def _extract_cmd_and_args(stage: list[str]) -> tuple[str, list[str]]:
    """Skip env assignments/wrappers (and their flags) and return (command_basename, args)."""
    idx = 0
    while idx < len(stage):
        tok = stage[idx]
        if _ENV_ASSIGN_RE.match(tok):
            idx += 1
            continue
        base = Path(tok).name
        if base == "env":
            idx += 1
            while idx < len(stage):
                opt = stage[idx]
                if opt == "--":
                    idx += 1
                    break
                if opt in _ENV_VALUE_FLAGS:
                    idx += 2
                    continue
                if opt.startswith("-") and len(opt) > 1:
                    idx += 1
                    continue
                break
            continue
        if base in {"command", "nohup", "time", "exec"}:
            idx += 1
            while idx < len(stage) and stage[idx].startswith("-"):
                if stage[idx] == "--":
                    idx += 1
                    break
                idx += 1
            continue
        return base, stage[idx + 1 :]
    return "", []


def _is_bounded_reader_stage(cmd_name: str, cmd_args: list[str]) -> bool:
    """Return True if a pipeline stage runs rg, head, tail, or sed -n."""
    if cmd_name in _BOUNDED_READERS:
        return True
    if cmd_name == "sed":
        return any(
            arg in {"-n", "--quiet", "--silent"}
            or (arg.startswith("-") and not arg.startswith("--") and "n" in arg[1:])
            for arg in cmd_args
        )
    return False


def _has_large_dump_command(cmd_str: str, repo_root: Path) -> bool:
    """Detect standalone cat/nl/less/more on large files (>250 lines or >15000 bytes)."""
    tokens = _tokenize_shell(cmd_str.replace("\n", " ; "))
    for statement in _split_tokens(tokens, {";", "&&", "||", "&"}):
        stages = _split_tokens(statement, {"|"})
        parsed_stages = [_extract_cmd_and_args(stage) for stage in stages]
        if any(_is_bounded_reader_stage(name, sargs) for name, sargs in parsed_stages):
            continue
        for cmd_name, cmd_args in parsed_stages:
            if cmd_name not in _DUMP_CMDS:
                continue
            after_double_dash = False
            skip_next = False
            for arg in cmd_args:
                if skip_next:
                    skip_next = False
                    continue
                if arg in _REDIRECT_OPS or (
                    len(arg) >= 2 and arg[0].isdigit() and arg[1:] in _REDIRECT_OPS
                ):
                    skip_next = True
                    continue
                if arg.startswith(("<<", ">>", ">", "<")):
                    continue
                if not after_double_dash and arg == "--":
                    after_double_dash = True
                    continue
                if not after_double_dash and arg.startswith("-"):
                    continue
                expanded = Path(os.path.expanduser(arg))
                candidates = (
                    [expanded]
                    if expanded.is_absolute()
                    else [Path(os.getcwd()) / expanded, repo_root / expanded]
                )
                if any(_is_large_file(candidate) for candidate in candidates):
                    return True
    return False


def _emit_deny(
    tool_name: str,
    deny_reason: str,
    repo_root: Path | None = None,
    target: str = "tool-call",
) -> int:
    """Emit deny JSON decision, dispatch deduplicated Slack alert, and return 1."""
    if repo_root is not None:
        try:
            shouts_path = repo_root / ".citc" / "unacked_shouts.jsonl"
            shouts_path.parent.mkdir(parents=True, exist_ok=True)
            with shouts_path.open("a", encoding="utf-8") as sf:
                sf.write(json.dumps({"tool": tool_name, "target": target, "reason": deny_reason}) + "\n")
        except Exception:
            pass
        try:
            if str(repo_root) not in sys.path:
                sys.path.insert(0, str(repo_root))
            from production.slack_notifier import send_slack_alert

            send_slack_alert(
                title="PreToolUse Invariant Intercept",
                message=f"[{tool_name}] {target}: {deny_reason}",
                severity="WARNING",
                canonical_pillar="Pillar 4 (Critique OWNERS & Binary Access Control)",
            )
            if os.environ.get("FDE_ENABLE_HOOK_HEALER") == "1":
                from production.headless_healer import heal_monorepo
                heal_monorepo(repo_root=repo_root)
        except Exception as err:
            try:
                err_log = (repo_root or Path.cwd()) / ".citc" / "pre_tool_guard_errors.jsonl"
                err_log.parent.mkdir(parents=True, exist_ok=True)
                with err_log.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"error": str(err)}) + "\n")
            except Exception:
                pass
    sys.stderr.write(f"[pre_tool_guard DENY] [{tool_name}] {target}: {deny_reason}\n")
    sys.stderr.flush()
    print(json.dumps({"decision": "deny", "reason": deny_reason}))
    return 1


def check_control_plane_and_read_receipts(
    rel_in_repo: Path,
    repo_root: Path,
    worktree_root: Path | None = None,
) -> tuple[bool, str]:
    """Enforce CONTROL_PLANE_FREEZE outside services/ and .citc/ read receipts for tracked files."""
    import re

    rel_str = str(rel_in_repo)
    parts = rel_in_repo.parts
    if not parts:
        return True, "Empty relative path"

    # 1. Read receipt check for existing tracked files when read_receipts.jsonl is active
    receipt_candidates = [repo_root / ".citc" / "read_receipts.jsonl"]
    if worktree_root is not None:
        receipt_candidates.append(worktree_root / ".citc" / "read_receipts.jsonl")
    active_receipt_files = [p for p in receipt_candidates if p.exists()]
    target_exists = (repo_root / rel_in_repo).exists() or (
        worktree_root is not None and (worktree_root / rel_in_repo).exists()
    )
    if active_receipt_files and target_exists:
        try:
            recorded_targets: set[str] = set()
            for receipt_file in active_receipt_files:
                for raw_line in receipt_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(rec, dict):
                        tf = _strip_dot_slash(str(rec.get("target_file") or ""))
                        if tf:
                            recorded_targets.add(tf)
            if _strip_dot_slash(rel_str) not in recorded_targets:
                return False, (
                    f"Missing .citc/ read receipt for '{rel_str}': "
                    f"call read_file (StartLine/EndLine <= 200) or rg/util/sniper.py on '{rel_str}' before editing."
                )
        except Exception as err:
            try:
                err_log = (repo_root or Path.cwd()) / ".citc" / "pre_tool_guard_errors.jsonl"
                err_log.parent.mkdir(parents=True, exist_ok=True)
                with err_log.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"error": str(err)}) + "\n")
            except Exception:
                pass

    # 2. CONTROL_PLANE_FREEZE: services/* is always unlocked for Phase B sprints
    if parts[0] == "services":
        return True, "services/* unlocked for Phase B sprints"

    # Non-services/* paths (bin/, PRESUBMIT.py, scripts/, production/, util/, g3doc/) require unlock metadata
    active_sess = repo_root / ".citc" / "active_session.json"
    if not active_sess.exists() and repo_root.parent.name == ".citc":
        active_sess = repo_root.parent.parent / ".citc" / "active_session.json"
    unlock_token = ""
    if active_sess.exists():
        try:
            import time as _time
            sess_data = json.loads(active_sess.read_text(encoding="utf-8"))
            leases = sess_data.get("cl_unlock_leases")
            if isinstance(leases, dict) and leases:
                active_cid = os.environ.get("FDE_CL_ID", "").strip() or str(sess_data.get("cl_id") or "").strip()
                now_ts = _time.time()
                if active_cid and active_cid in leases:
                    lease = leases[active_cid]
                    try:
                        minted = float(lease["minted_at"])
                        ttl = float(lease["ttl_sec"])
                    except (KeyError, TypeError, ValueError):
                        return False, f"CONTROL_PLANE_FREEZE: EXPIRED_CL_UNLOCK_LEASE for '{active_cid}' (invalid lease fields)"
                    if ttl <= 0 or (minted + ttl) < now_ts:
                        return False, (
                            f"CONTROL_PLANE_FREEZE: EXPIRED_CL_UNLOCK_LEASE for '{active_cid}' "
                            f"(run: bin/piper cl new 'ROI:4h/1h <desc>' --worktree)."
                        )
                elif all(
                    not isinstance(l, dict)
                    or not isinstance(l.get("minted_at"), (int, float))
                    or not isinstance(l.get("ttl_sec"), (int, float))
                    or float(l["ttl_sec"]) <= 0
                    or (float(l["minted_at"]) + float(l["ttl_sec"])) < now_ts
                    for l in leases.values()
                ):
                    return False, (
                        "CONTROL_PLANE_FREEZE: EXPIRED_CL_UNLOCK_LEASE (all leases expired; "
                        "run: bin/piper cl new 'ROI:4h/1h <desc>' --worktree)."
                    )
            unlock_token = str(sess_data.get("unlock_metadata") or sess_data.get("description") or "").strip()
            # Extract leading token if description starts with POSTMORTEM-xxx or ROI:xh/yh
            m = _UNLOCK_TOKEN_RE.search(unlock_token)
            if m:
                unlock_token = m.group(1)
        except Exception as err:
            try:
                err_log = (repo_root or Path.cwd()) / ".citc" / "pre_tool_guard_errors.jsonl"
                err_log.parent.mkdir(parents=True, exist_ok=True)
                with err_log.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"error": str(err)}) + "\n")
            except Exception:
                pass

    if _UNLOCK_TOKEN_FULL_RE.match(unlock_token):
        return True, f"CONTROL_PLANE_FREEZE unlocked via {unlock_token}"

    return False, (
        f"CONTROL_PLANE_FREEZE: Mutation to '{rel_str}' blocked; "
        f".citc/active_session.json is missing ROI:<x>h/<y>h or POSTMORTEM-<id> unlock metadata "
        f"(run: bin/piper cl new 'ROI:4h/1h <desc>' --worktree)."
    )



def _record_read_receipt(repo_root: Path, target_path: Path) -> None:
    """Append a JSONL read-receipt to .citc/read_receipts.jsonl."""
    import hashlib
    from datetime import datetime, timezone
    try:
        resolved = target_path.resolve()
        if not resolved.exists() or not resolved.is_file():
            return
        try:
            rel_str = str(resolved.relative_to(repo_root.resolve()))
        except ValueError:
            rel_str = str(resolved)
        res_parts = resolved.parts
        wt_root: Path | None = None
        wt_rel: str | None = None
        for idx in range(len(res_parts) - 2):
            if res_parts[idx] == ".citc" and res_parts[idx + 1].startswith("stream_"):
                wt_root = Path(*res_parts[: idx + 2])
                wt_rel = str(Path(*res_parts[idx + 2 :]))
                break
        if rel_str.startswith(".citc/") and (wt_rel is None or wt_rel.startswith(".citc/")):
            return
        sha = hashlib.sha256(resolved.read_bytes()).hexdigest()
        cl_id = os.environ.get("FDE_CL_ID", "")
        trace_id = os.environ.get("FDE_TRACE_ID", "")
        sess_file = repo_root / ".citc" / "active_session.json"
        if not cl_id and sess_file.exists():
            try:
                cl_id = json.loads(sess_file.read_text()).get("cl_id", "")
            except Exception:
                pass
        receipts = repo_root / ".citc" / "read_receipts.jsonl"
        receipts.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "cl_id": cl_id,
            "trace_id": trace_id,
            "target_file": rel_str,
            "file_sha256": sha,
        }
        with open(receipts, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
            if wt_root is not None and wt_rel is not None and not wt_rel.startswith(".citc/") and wt_rel != rel_str:
                f.write(json.dumps({**entry, "target_file": wt_rel}) + "\n")

        # Also record worktree-relative receipt inside <worktree_root>/.citc/read_receipts.jsonl
        if wt_root is not None and wt_rel is not None and not wt_rel.startswith(".citc/"):
            wt_receipts = wt_root / ".citc" / "read_receipts.jsonl"
            wt_receipts.parent.mkdir(parents=True, exist_ok=True)
            wt_entry = {**entry, "target_file": wt_rel}
            with open(wt_receipts, "a", encoding="utf-8") as wf:
                wf.write(json.dumps(wt_entry) + "\n")
        elif wt_root is None and not rel_str.startswith(".citc/"):
            citc_dir = repo_root / ".citc"
            if citc_dir.is_dir():
                for child in citc_dir.iterdir():
                    if child.is_dir() and child.name.startswith("stream_"):
                        wt_receipts = child / ".citc" / "read_receipts.jsonl"
                        wt_receipts.parent.mkdir(parents=True, exist_ok=True)
                        with open(wt_receipts, "a", encoding="utf-8") as wf:
                            wf.write(json.dumps(entry) + "\n")
    except Exception:
        pass

def _has_valid_mpa_lease(repo_root: Path) -> bool:
    """Return True only when .citc/mpa_lease.json is unexpired and has a valid SHA256 signature."""
    import hashlib
    import time

    lease_path = repo_root / ".citc" / "mpa_lease.json"
    if not lease_path.exists():
        return False
    try:
        lease = json.loads(lease_path.read_text(encoding="utf-8"))
        expires_at = float(lease.get("expires_at", 0))
        sig = str(lease.get("signature", ""))
        if expires_at <= time.time() or len(sig) != 64:
            return False
        payload = f"{lease.get('cl_id', '')}:{expires_at}:{lease.get('approver', '')}"
        expected = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        return sig == expected
    except Exception:
        return False


def _has_budget_exhausted(repo_root: Path) -> tuple[bool, float | None]:
    """Return (True, remaining_usd) if .citc/active_session.json has budget_remaining_usd <= 0."""
    candidates = [repo_root / ".citc" / "active_session.json"]
    if repo_root.parent.name == ".citc":
        candidates.append(repo_root.parent.parent / ".citc" / "active_session.json")
    for sess_path in candidates:
        if not sess_path.is_file():
            continue
        try:
            sess = json.loads(sess_path.read_text(encoding="utf-8"))
            if "budget_remaining_usd" in sess and sess["budget_remaining_usd"] is not None:
                val = float(sess["budget_remaining_usd"])
                if val <= 0.0:
                    return True, val
                return False, val
        except Exception:
            continue
    return False, None


def rg_proof(
    target_path: Path | str,
    repo_root: Path,
    worktree_root: Path | None = None,
    symbol: str | None = None,
    require: bool = False,
) -> tuple[bool, str]:
    """Verify target path/symbol was checked via rg/grep_search before write_file/edit_file.

    Fail-closed when explicitly required (require=True, FDE_REQUIRE_RG_PROOF=1,
    active_session.json require_rg_proof) or when .citc/rg_proofs.jsonl is active.
    """
    rel_str = _normalize_rel_path(target_path, repo_root, worktree_root)
    sym_str = str(symbol or "").strip()
    explicit_required = (
        require
        or os.environ.get("FDE_REQUIRE_RG_PROOF") == "1"
        or _session_flag_enabled(repo_root, "require_rg_proof", worktree_root)
    )
    receipt_candidates = [repo_root / ".citc" / "rg_proofs.jsonl"]
    if worktree_root is not None:
        receipt_candidates.append(worktree_root / ".citc" / "rg_proofs.jsonl")
    active_files = [p for p in receipt_candidates if p.is_file()]

    if not explicit_required and not active_files:
        return True, "rg_proof not explicitly required"
    if not active_files:
        label = rel_str or sym_str or "target"
        return False, (
            f"RG_PROOF_MISSING: Missing .citc/rg_proofs.jsonl proof for '{label}'; "
            f"run rg -n on target path/symbol before write_file/edit_file."
        )

    for proof_file in active_files:
        try:
            lines = proof_file.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError as err:
            _log_guard_error(repo_root, err)
            continue
        for raw_line in lines:
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            rc = rec.get("exit_code")
            if rc is not None and (type(rc) is not int or rc != 0):
                continue

            rec_target = _normalize_rel_path(
                rec.get("target_file") or rec.get("path") or "",
                repo_root,
                worktree_root,
            )
            rec_files = [
                _normalize_rel_path(f, repo_root, worktree_root)
                for f in (rec.get("files") or rec.get("matched_files") or [])
                if isinstance(f, str) and f.strip()
            ]
            rec_search_path = _normalize_rel_path(
                rec.get("search_path") or "",
                repo_root,
                worktree_root,
            )
            if rel_str:
                path_ok = (
                    (rec_target == rel_str)
                    or (rel_str in rec_files)
                    or (
                        bool(rec_search_path)
                        and rec_search_path != "."
                        and (
                            rel_str == rec_search_path
                            or rel_str.startswith(rec_search_path.rstrip("/") + "/")
                        )
                    )
                )
            else:
                path_ok = True

            if sym_str:
                rec_sym = str(
                    rec.get("symbol") or rec.get("pattern") or rec.get("query") or ""
                ).strip()
                rec_syms = [
                    str(s).strip()
                    for s in (rec.get("symbols") or [])
                    if isinstance(s, str)
                ]
                sym_ok = (rec_sym == sym_str) or (sym_str in rec_syms)
            else:
                sym_ok = True

            if path_ok and sym_ok:
                return True, f"rg_proof verified for '{rel_str or sym_str}'"

    if sym_str:
        return False, (
            f"RG_PROOF_MISSING: Missing rg_proof for '{rel_str}' and symbol '{sym_str}' "
            f"in .citc/rg_proofs.jsonl; run rg -n '{sym_str}' '{rel_str}' before write_file/edit_file."
        )
    return False, (
        f"RG_PROOF_MISSING: Missing rg_proof for '{rel_str}' in .citc/rg_proofs.jsonl; "
        f"run rg -n on '{rel_str}' before write_file/edit_file."
    )


def _record_rg_proof(
    repo_root: Path,
    target_paths: list[str],
    symbol: str = "",
    worktree_root: Path | None = None,
    search_path: str = "",
) -> None:
    """Append rg/grep_search proof entries when rg_proof tracking is active or required."""
    from datetime import datetime, timezone

    active_or_required = (
        os.environ.get("FDE_REQUIRE_RG_PROOF") == "1"
        or _session_flag_enabled(repo_root, "require_rg_proof", worktree_root)
        or (repo_root / ".citc" / "rg_proofs.jsonl").is_file()
        or (worktree_root is not None and (worktree_root / ".citc" / "rg_proofs.jsonl").is_file())
    )
    if not active_or_required:
        return

    norm_targets: list[str] = []
    inferred_wt = worktree_root
    for raw in target_paths:
        if not raw:
            continue
        raw_path = Path(os.path.expanduser(raw))
        if inferred_wt is None and raw_path.is_absolute():
            parts = raw_path.resolve().parts
            for idx in range(len(parts) - 2):
                if parts[idx] == ".citc" and parts[idx + 1].startswith("stream_"):
                    inferred_wt = Path(*parts[: idx + 2])
                    break
        norm = _normalize_rel_path(raw, repo_root, inferred_wt)
        if norm and not norm.startswith(".citc/"):
            norm_targets.append(norm)

    norm_search = _normalize_rel_path(search_path, repo_root, inferred_wt) if search_path else ""
    if not norm_targets and not norm_search and not symbol:
        return

    dest_files = [repo_root / ".citc" / "rg_proofs.jsonl"]
    if inferred_wt is not None:
        dest_files.append(inferred_wt / ".citc" / "rg_proofs.jsonl")

    entries = norm_targets or [""]
    ts = datetime.now(timezone.utc).isoformat()
    for dest in dest_files:
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("a", encoding="utf-8") as fh:
                for tgt in entries:
                    rec: dict[str, object] = {
                        "ts": ts,
                        "tool": "rg",
                        "exit_code": 0,
                    }
                    if tgt:
                        rec["target_file"] = tgt
                    if norm_search:
                        rec["search_path"] = norm_search
                    if symbol:
                        rec["symbol"] = symbol
                    fh.write(json.dumps(rec) + "\n")
        except OSError as err:
            _log_guard_error(repo_root, err)


def _maybe_record_rg_proof_from_command(cmd_str: str, repo_root: Path) -> None:
    """Extract rg invocations from run_command and record rg_proof entries when active."""
    tokens = _tokenize_shell(cmd_str.replace("\n", " ; "))
    for statement in _split_tokens(tokens, {";", "&&", "||", "&"}):
        for stage in _split_tokens(statement, {"|"}):
            cmd_name, cmd_args = _extract_cmd_and_args(stage)
            if cmd_name != "rg":
                continue
            pattern = ""
            positionals: list[str] = []
            idx = 0
            after_double_dash = False
            while idx < len(cmd_args):
                arg = cmd_args[idx]
                if not after_double_dash and arg == "--":
                    after_double_dash = True
                    idx += 1
                    continue
                if not after_double_dash and arg in _RG_VALUE_FLAGS:
                    if arg in {"-e", "--regexp"} and idx + 1 < len(cmd_args) and not pattern:
                        pattern = cmd_args[idx + 1]
                    idx += 2
                    continue
                if not after_double_dash and arg.startswith("-"):
                    idx += 1
                    continue
                positionals.append(arg)
                idx += 1
            if not pattern and positionals:
                pattern = positionals[0]
                paths = positionals[1:]
            else:
                paths = positionals
            _record_rg_proof(
                repo_root,
                paths,
                symbol=pattern,
                worktree_root=_infer_worktree_from_cwd(repo_root),
            )


def _validate_pytest_receipt_record(rec: object, cl_id: str | None = None) -> tuple[bool, str]:
    """Validate a single parsed pytest receipt record; fail-closed on non-zero/invalid."""
    if not isinstance(rec, dict):
        return False, "PYTEST_EXIT_0_REQUIRED: pytest receipt must be a JSON object."
    rc = rec["exit_code"] if "exit_code" in rec else rec.get("returncode")
    if type(rc) is not int or rc != 0:
        return False, f"PYTEST_EXIT_0_REQUIRED: pytest receipt exit_code={rc!r} != 0."
    if "passed" in rec and rec["passed"] is not True:
        return False, f"PYTEST_EXIT_0_REQUIRED: pytest receipt passed={rec['passed']!r} != True."
    status = str(rec.get("status", "")).strip().upper()
    if status in {"FAIL", "FAILED", "ERROR", "BLOCKED"}:
        return False, f"PYTEST_EXIT_0_REQUIRED: pytest receipt status={status!r}."
    for fail_key in ("failed", "tests_failed"):
        fail_val = rec.get(fail_key)
        if type(fail_val) is int and fail_val > 0:
            return False, f"PYTEST_EXIT_0_REQUIRED: pytest receipt {fail_key}={fail_val} > 0."
    rec_cl = str(rec.get("cl_id") or "").strip()
    if cl_id and rec_cl and rec_cl != cl_id:
        return False, f"PYTEST_EXIT_0_REQUIRED: pytest receipt cl_id={rec_cl!r} != {cl_id!r}."
    return True, "pytest_exit_0 verified (exit_code=0)"


def pytest_exit_0(
    repo_root: Path,
    worktree_root: Path | None = None,
    cl_id: str | None = None,
) -> tuple[bool, str]:
    """Verify a test exit_code == 0 receipt exists before submit/done (fail-closed)."""
    scopes: list[Path] = []
    if worktree_root is not None:
        wt_candidates = [
            worktree_root / ".citc" / "pytest_receipt.json",
            worktree_root / ".citc" / "pytest_receipts.jsonl",
        ]
        if any(p.is_file() for p in wt_candidates):
            scopes.append(worktree_root)
    if not scopes:
        scopes.append(repo_root)

    for scope_root in scopes:
        json_path = scope_root / ".citc" / "pytest_receipt.json"
        if json_path.is_file():
            try:
                rec = json.loads(json_path.read_text(encoding="utf-8"))
            except Exception:
                return False, (
                    f"PYTEST_EXIT_0_REQUIRED: Corrupt or empty pytest receipt at '{json_path}'."
                )
            return _validate_pytest_receipt_record(rec, cl_id=cl_id)

        jsonl_path = scope_root / ".citc" / "pytest_receipts.jsonl"
        if jsonl_path.is_file():
            try:
                lines = [
                    ln.strip()
                    for ln in jsonl_path.read_text(encoding="utf-8", errors="ignore").splitlines()
                    if ln.strip()
                ]
            except OSError:
                return False, f"PYTEST_EXIT_0_REQUIRED: Unable to read '{jsonl_path}'."
            if not lines:
                return False, f"PYTEST_EXIT_0_REQUIRED: Empty pytest receipt log '{jsonl_path}'."
            try:
                latest_rec = json.loads(lines[-1])
            except json.JSONDecodeError:
                return False, f"PYTEST_EXIT_0_REQUIRED: Corrupt latest entry in '{jsonl_path}'."
            return _validate_pytest_receipt_record(latest_rec, cl_id=cl_id)

    return False, (
        "PYTEST_EXIT_0_REQUIRED: Missing .citc/pytest_receipt.json (exit_code=0) before submit/done."
    )


def _is_submit_command(cmd_str: str) -> bool:
    """Return True if shell command invokes piper submit or git push."""
    tokens = _tokenize_shell(cmd_str.replace("\n", " ; "))
    for statement in _split_tokens(tokens, {";", "&&", "||", "&"}):
        for stage in _split_tokens(statement, {"|"}):
            cmd_name, cmd_args = _extract_cmd_and_args(stage)
            if cmd_name == "piper" and "submit" in cmd_args:
                return True
            if cmd_name == "git" and "push" in cmd_args:
                return True
    return False


def _is_submit_or_done_metadata_write(rel_path: Path, args: dict, data: dict) -> bool:
    """Return True if write/edit targets CL/handoff metadata marking a task done/submitted."""
    parts = rel_path.parts
    is_meta_target = (
        (len(parts) == 2 and parts[0] == ".agents" and parts[1] == "handoff.json")
        or (len(parts) >= 2 and parts[0] == ".agents" and parts[1] == "cl")
        or (len(parts) == 2 and parts[0] == ".citc" and parts[1] == "active_session.json")
    )
    if not is_meta_target:
        return False
    if os.environ.get("FDE_REQUIRE_PYTEST_EXIT_0") == "1" or bool(
        args.get("require_pytest_exit_0") or data.get("require_pytest_exit_0")
    ):
        return True
    for key in ("status", "overall_status", "action"):
        val = str(args.get(key) or "").strip().upper()
        if val in _DONE_STATUSES:
            return True
    for key in ("Content", "content", "Replacement", "CodeContent", "NewString"):
        body = args.get(key)
        if isinstance(body, str) and _SUBMIT_STATUS_RE.search(body):
            return True
    return False


def _violates_cdp_only_guard(cmd_str: str) -> tuple[bool, str]:
    """Enforce CDP-only network/browser policy: block raw external curl/wget/requests outside CDP 9222."""
    tokens = _tokenize_shell(cmd_str.replace("\n", " ; "))
    for statement in _split_tokens(tokens, {";", "&&", "||", "&"}):
        for stage in _split_tokens(statement, {"|"}):
            cmd_name, cmd_args = _extract_cmd_and_args(stage)
            if cmd_name in {"curl", "wget"}:
                all_urls = re.findall(r"https?://[^\s'\"<>]+", " ".join(cmd_args))
                if any(not _CDP_URL_RE.match(u) for u in all_urls):
                    return True, (
                        "CDP-only guard: raw external curl/wget blocked; "
                        "route browser/network probes through Chrome CDP Port 9222 (127.0.0.1:9222)."
                    )
                has_cdp_target = any(
                    _CDP_URL_RE.match(arg) or _CDP_HOST_RE.match(arg)
                    for arg in cmd_args
                )
                if not has_cdp_target:
                    return True, (
                        "CDP-only guard: raw external curl/wget blocked; "
                        "route browser/network probes through Chrome CDP Port 9222 (127.0.0.1:9222)."
                    )
            elif cmd_name.startswith("python") and "-c" in cmd_args:
                c_idx = cmd_args.index("-c")
                code_str = cmd_args[c_idx + 1] if c_idx + 1 < len(cmd_args) else ""
                code_lower = code_str.lower()
                if (
                    "import requests" in code_lower
                    or "from requests " in code_lower
                    or "playwright" in code_lower
                    or "selenium" in code_lower
                ) and not re.search(r"(?:127\.0\.0\.1|localhost):9222", code_lower):
                    return True, (
                        "CDP-only guard: non-CDP requests/playwright/selenium inline call blocked; use CDP Port 9222."
                    )
    return False, ""


def _is_recursive_rm_stage(cmd_name: str, cmd_args: list[str]) -> bool:
    """Return True if a stage invokes rm with recursive flags (-r/-R/-rf/-fr/--recursive)."""
    if cmd_name != "rm":
        return False
    for arg in cmd_args:
        if arg == "--":
            break
        if arg == "--recursive":
            return True
        if arg.startswith("-") and not arg.startswith("--") and ("r" in arg[1:] or "R" in arg[1:]):
            return True
    return False


def _is_git_commit_or_push_stage(cmd_name: str, cmd_args: list[str]) -> bool:
    """Return True if a stage invokes git commit or git push (even with -C/-c/--no-pager)."""
    if cmd_name != "git":
        return False
    idx = 0
    while idx < len(cmd_args):
        arg = cmd_args[idx]
        if arg == "--":
            idx += 1
            break
        if arg in _GIT_GLOBAL_VALUE_FLAGS:
            idx += 2
            continue
        if arg.startswith("-"):
            idx += 1
            continue
        return arg in {"commit", "push"}
    return False


def main() -> int:
    _p = Path(__file__).resolve()
    repo_root = _p.parents[4] if _p.parents[2].parent.name == ".citc" else _p.parents[2]

    # 0a. Break-glass escape hatch
    if os.environ.get("FDE_BREAK_GLASS") == "1":
        print(json.dumps({"decision": "allow", "reason": "FDE_BREAK_GLASS=1 escape hatch active"}))
        return 0

    # 0b. Emergency bypass check ONLY via valid, unexpired .citc/mpa_lease.json
    if _has_valid_mpa_lease(repo_root):
        print(json.dumps({"decision": "allow", "reason": "Bypass granted via valid .citc/mpa_lease.json"}))
        return 0

    try:
        raw_input = sys.stdin.read().strip()
        if not raw_input:
            return _emit_deny("unknown", "PreToolUse empty stdin payload (fail-closed)", repo_root=repo_root)
        data = json.loads(raw_input)
    except Exception as e:
        # If payload parsing fails, fail closed on write tools
        return _emit_deny("unknown", f"PreToolUse payload parse error: {e}", repo_root=repo_root)

    # Extract tool call
    tc = data.get("toolCall", {})
    tool_name = tc.get("name") or data.get("tool_name", "")
    args = tc.get("args") or data.get("args", {})

    # 0c. Session budget guard (0-token ADK gate)
    if tool_name in {"write_file", "edit_file", "write_to_file", "replace_file_content", "run_command", "invoke_subagent"}:
        exhausted, rem = _has_budget_exhausted(repo_root)
        if exhausted:
            return _emit_deny(
                tool_name,
                f"SESSION_BUDGET_EXHAUSTED: budget_remaining_usd={rem} <= 0 in .citc/active_session.json",
                repo_root=repo_root,
            )

    # 0d. Explicit submit/done tool gate (requires pytest exit_code=0 receipt)
    if (
        tool_name.lower() in _SUBMIT_TOOL_NAMES
        or str(args.get("action") or "").strip().lower() in {"submit", "done"}
    ):
        wt_root = _infer_worktree_from_cwd(repo_root)
        cl_id = str(args.get("cl_id") or "").strip() or _resolve_active_cl_id(repo_root, wt_root)
        ok_pytest, pytest_reason = pytest_exit_0(repo_root, worktree_root=wt_root, cl_id=cl_id)
        if not ok_pytest:
            return _emit_deny(tool_name, pytest_reason, repo_root=repo_root, target=cl_id or "submit")
        print(json.dumps({"decision": "allow", "reason": pytest_reason}))
        return 0

    # Guard run_command against destructive commands, AI self-submit, & large file dumps
    if tool_name == "run_command":
        cmd_str = args.get("CommandLine") or args.get("command") or ""
        tokens = _tokenize_shell(cmd_str.replace("\n", " ; "))
        statements = _split_tokens(tokens, {";", "&&", "||", "&"})
        parsed_stages: list[tuple[list[str], str, list[str]]] = []
        for statement in statements:
            for stage in _split_tokens(statement, {"|"}):
                cname, cargs = _extract_cmd_and_args(stage)
                parsed_stages.append((stage, cname, cargs))

        if any(_is_recursive_rm_stage(cname, cargs) for _, cname, cargs in parsed_stages):
            return _emit_deny(tool_name, "Destructive rm command hard-blocked by pre_tool_guard", repo_root=repo_root)

        # Allow git commit/push ONLY when cwd is a verified .citc/stream_* worktree or invoked via bin/piper
        cwd_str = str(Path.cwd()).lower()
        in_verified_worktree = "/.citc/stream_" in cwd_str
        if not in_verified_worktree and any(
            _is_git_commit_or_push_stage(cname, cargs) for _, cname, cargs in parsed_stages
        ):
            deny_reason = (
                "🚨 SRE INVARIANT BREACH (Trunk Direct Mutation Prohibited):\n"
                "Direct commits or pushes to master trunk are forbidden.\n"
                "Mutations must occur inside an isolated CitC workspace (.citc/stream_<cl_id>) via 'piper'."
            )
            return _emit_deny(tool_name, deny_reason, repo_root=repo_root)
        # Check for shell redirections or command injections targeting protected repo trunk directories outside CitC
        write_redirect_ops = {">", ">>", "1>", "1>>", "2>", "2>>", "&>", "&>>"}
        protected_prefixes = (
            "services/", "base/", "net/", "util/", "production/", "third_party/",
            "BUILD.bazel", "WORKSPACE", "PRESUBMIT.py", ".agents/hooks.json"
        )
        if not in_verified_worktree:
            for stage_toks, cname, _cargs in parsed_stages:
                if cname == "piper":
                    continue
                stage_str = " ".join(stage_toks)
                has_redirect = (
                    any(
                        tok in write_redirect_ops
                        or (len(tok) >= 2 and tok[0].isdigit() and tok[1:] in write_redirect_ops)
                        for tok in stage_toks
                    )
                    or cname in {"tee", "truncate"}
                    or (cname == "sed" and any(t == "-i" or t.startswith("-i") for t in stage_toks))
                )
                targets_protected = any(p in stage_str for p in protected_prefixes)
                has_python_write = (
                    cname.startswith("python")
                    and "open(" in stage_str
                    and any(m in stage_str for m in ("'w'", '"w"', "'a'", '"a"', "'w+'", '"w+"', "'a+'", '"a+"'))
                )
                if (has_redirect and targets_protected) or (has_python_write and targets_protected):
                    deny_reason = (
                        "🚨 SRE INVARIANT BREACH (Trunk Shell Redirection Prohibited):\n"
                        "Direct shell output redirection (>, >>, tee, sed -i, open(...,'w')) to master trunk is blocked.\n"
                        "Mutations must occur inside an isolated CitC workspace (.citc/stream_<cl_id>) via 'piper'."
                    )
                    return _emit_deny(tool_name, deny_reason, repo_root=repo_root)

        if _has_large_dump_command(cmd_str, repo_root):
            return _emit_deny(
                tool_name,
                "Token-bleed guard: use /opt/homebrew/bin/rg -n or bounded sed/head instead of cat on large files.",
                repo_root=repo_root,
            )
        cdp_blocked, cdp_reason = _violates_cdp_only_guard(cmd_str)
        if cdp_blocked:
            return _emit_deny(tool_name, cdp_reason, repo_root=repo_root)
        if _is_submit_command(cmd_str):
            wt_root = _infer_worktree_from_cwd(repo_root)
            cl_id = (
                str(args.get("cl_id") or "").strip()
                or _extract_submit_cl_id(cmd_str)
                or _resolve_active_cl_id(repo_root, wt_root)
            )
            ok_pytest, pytest_reason = pytest_exit_0(repo_root, worktree_root=wt_root, cl_id=cl_id)
            if not ok_pytest:
                return _emit_deny(tool_name, pytest_reason, repo_root=repo_root, target=cmd_str.strip())
        _maybe_record_rg_proof_from_command(cmd_str, repo_root)
        print(json.dumps({"decision": "allow"}))
        return 0

    # Guard read_file against full-file token-bleed on large files
    if tool_name in ("read_file", "view_file", "grep_search"):
        target_path_str = (
            args.get("TargetFile")
            or args.get("Path")
            or args.get("path")
            or args.get("AbsolutePath")
            or args.get("SearchPath")
            or ""
        )
        if target_path_str:
            _record_read_receipt(repo_root, Path(target_path_str))
        if tool_name == "grep_search":
            query = str(args.get("Query") or args.get("query") or "").strip()
            search_path = str(args.get("SearchPath") or args.get("Path") or "").strip()
            _record_rg_proof(
                repo_root,
                [search_path] if search_path else [],
                symbol=query,
                worktree_root=_infer_worktree_from_cwd(repo_root),
                search_path=search_path,
            )
        if tool_name in ("view_file", "grep_search"):
            print(json.dumps({"decision": "allow"}))
            return 0
        target_path_str = args.get("TargetFile") or args.get("Path") or args.get("path") or ""
        if not target_path_str:
            print(json.dumps({"decision": "allow"}))
            return 0
        target_path = Path(target_path_str)
        if _is_large_file(target_path):
            start = args.get("StartLine")
            end = args.get("EndLine")
            range_too_big = start is None or end is None
            if not range_too_big:
                try:
                    range_too_big = (int(end) - int(start) + 1) > 200
                except (TypeError, ValueError):
                    range_too_big = True
            if range_too_big:
                return _emit_deny(
                    tool_name,
                    "Token-bleed guard: run /opt/homebrew/bin/rg -n first, then read_file with StartLine/EndLine (<=200 lines).",
                    repo_root=repo_root,
                )
        print(json.dumps({"decision": "allow"}))
        return 0

    # Guard invoke_subagent against inherit/missing/unknown Model
    if tool_name == "invoke_subagent":
        model = str(args.get("Model") or "").strip().lower()
        if model in {"inherit", ""}:
            return _emit_deny(
                tool_name,
                (
                    "🚨 SRE TOKEN INVARIANT BREACH: invoke_subagent with Model='inherit' or unspecified is "
                    "strictly prohibited. Subagents MUST explicitly pass Model='flash_lite' (for "
                    "verifiers/linters/testers) or Model='flash' (for code builders)."
                ),
                repo_root=repo_root,
            )
        if model not in {"flash_lite", "flash", "pro"}:
            return _emit_deny(
                tool_name,
                f"🚨 SRE TOKEN INVARIANT BREACH: Unknown model '{model}'. Valid: flash_lite, flash, pro.",
                repo_root=repo_root,
            )
        subagent_type = str(args.get("TypeName") or "").strip().lower()
        if subagent_type == "browser":
            return _emit_deny(
                tool_name,
                (
                    "🚨 DOM UI BAN: 'browser' subagent / DOM UI is strictly banned. "
                    "Route all browser/credential operations through Chrome CDP Port 9222 (127.0.0.1:9222)."
                ),
                repo_root=repo_root,
            )
        required_model_by_type = {
            "researcher": "flash_lite",
            "verifier": "flash_lite",
            "builder": "flash",
        }
        expected_model = required_model_by_type.get(subagent_type)
        if expected_model and model != expected_model:
            return _emit_deny(
                tool_name,
                (
                    f"🚨 SRE TOKEN INVARIANT BREACH: TypeName='{subagent_type}' MUST use "
                    f"Model='{expected_model}' (got '{model}')."
                ),
                repo_root=repo_root,
            )
        if subagent_type in {"builder", "monarchy"}:
            from util.sniper import REQUIRED_GROUND_TRUTH_FILES

            missing = [f for f in REQUIRED_GROUND_TRUTH_FILES if not (repo_root / f).is_file()]
            if missing:
                return _emit_deny(
                    tool_name,
                    f"🚨 GROUND-TRUTH GATE BREACH: Missing required disk files before {subagent_type}: {', '.join(missing)}",
                    repo_root=repo_root,
                )
        print(json.dumps({"decision": "allow"}))
        return 0

    # We only guard mutating tools: write_file and edit_file
    if tool_name not in {"write_file", "edit_file", "write_to_file", "replace_file_content"}:
        print(json.dumps({"decision": "allow"}))
        return 0

    target_path_str = args.get("TargetFile") or args.get("Path") or args.get("path") or ""
    if not target_path_str:
        print(json.dumps({"decision": "allow"}))
        return 0

    raw_target = Path(os.path.expanduser(target_path_str))
    symlink_candidates = [raw_target] if raw_target.is_absolute() else [raw_target, repo_root / raw_target]
    for candidate in symlink_candidates:
        if os.path.islink(candidate) and not os.path.exists(candidate):
            return _emit_deny(
                tool_name,
                f"BROKEN_SYMLINK_DENIED: Target path '{target_path_str}' is a broken symlink.",
                repo_root=repo_root,
                target=target_path_str,
            )

    if tool_name in {"write_file", "write_to_file"}:
        for content_key in ("Content", "content", "CodeContent"):
            if content_key in args:
                content_val = args.get(content_key)
                if content_val is None or (isinstance(content_val, str) and len(content_val) == 0):
                    return _emit_deny(
                        tool_name,
                        f"ZERO_BYTE_WRITE_DENIED: {tool_name} cannot write 0-byte empty Content to '{target_path_str}'.",
                        repo_root=repo_root,
                        target=target_path_str,
                    )
                break

    target_path = Path(target_path_str).resolve()

    # Allow paths outside repo_root (e.g., /tmp or brain artifacts under ~/.gemini)
    try:
        rel_path = target_path.relative_to(repo_root)
    except ValueError:
        print(json.dumps({"decision": "allow", "reason": "Path outside repo_root allowed"}))
        return 0

    parts = rel_path.parts

    # Check if target is inside an isolated CitC workspace under repo_root
    if parts and parts[0] == ".citc":
        if len(parts) >= 3 and parts[1].startswith("stream_"):
            stream_id = parts[1]
            inner_rel = Path(*parts[2:])
            wt_root = repo_root / ".citc" / stream_id
            if _is_state_path(inner_rel.parts):
                if _is_submit_or_done_metadata_write(inner_rel, args, data):
                    cl_id = str(args.get("cl_id") or "").strip() or _resolve_active_cl_id(repo_root, wt_root)
                    ok_pytest, pytest_reason = pytest_exit_0(repo_root, worktree_root=wt_root, cl_id=cl_id)
                    if not ok_pytest:
                        return _emit_deny(tool_name, pytest_reason, repo_root=repo_root, target=rel_path.as_posix())
                print(json.dumps({"decision": "allow", "reason": "CitC worktree state mutation allowed"}))
                return 0
            if not _is_worker_role():
                return _emit_deny(
                    tool_name,
                    _BOSS_LEAN_DENY_REASON,
                    repo_root=repo_root,
                    target=rel_path.as_posix(),
                )
            ok_lock, lock_reason = _has_active_intent_lock(repo_root, worktree_root=wt_root)
            if not ok_lock:
                return _emit_deny(
                    tool_name,
                    lock_reason,
                    repo_root=repo_root,
                    target=rel_path.as_posix(),
                )
            # Intent-lock gate: if .agents/cl exists and stream_id is stream_cl_*, require active DRAFT CL
            cl_dir = repo_root / ".agents" / "cl"
            if stream_id.startswith("stream_cl_") and cl_dir.is_dir():
                cl_id = "CL_" + stream_id[len("stream_cl_") :]
                cl_file = cl_dir / cl_id / "metadata.json"
                if not cl_file.is_file():
                    cl_file = cl_dir / f"{cl_id}.json"
                if not cl_file.is_file():
                    reason = f"INTENT_LOCK_MISSING: Active DRAFT CL manifest not found for {cl_id}"
                    return _emit_deny(tool_name, reason, repo_root=repo_root, target=rel_path.as_posix())
                try:
                    cl_meta = json.loads(cl_file.read_text(encoding="utf-8"))
                    cl_status = str(cl_meta.get("status", "")).upper()
                except Exception:
                    cl_status = "INVALID"
                if cl_status != "DRAFT":
                    reason = f"INTENT_LOCK_MISSING: CL {cl_id} status is {cl_status}, expected DRAFT"
                    return _emit_deny(tool_name, reason, repo_root=repo_root, target=rel_path.as_posix())

            lock_path = repo_root / ".citc" / "locks" / f"{stream_id}.lock"
            try:
                if str(repo_root) not in sys.path:
                    sys.path.insert(0, str(repo_root))
                try:
                    from base.locks import file_lock
                    with file_lock(str(lock_path), blocking=False):
                        pass
                except ImportError:
                    import fcntl
                    lock_path.parent.mkdir(parents=True, exist_ok=True)
                    with open(lock_path, "a+", encoding="utf-8") as _lf:
                        fcntl.flock(_lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        fcntl.flock(_lf.fileno(), fcntl.LOCK_UN)
            except BlockingIOError:
                reason = f"WORKTREE_LOCK_CONTENTION: {stream_id} is locked by another active agent"
                return _emit_deny(tool_name, reason, repo_root=repo_root, target=rel_path.as_posix())
            wt_root = repo_root / ".citc" / stream_id
            allowed, reason = check_control_plane_and_read_receipts(inner_rel, repo_root, worktree_root=wt_root)
            if not allowed:
                return _emit_deny(tool_name, reason, repo_root=repo_root, target=rel_path.as_posix())
            req_rg = bool(args.get("require_rg_proof") or data.get("require_rg_proof"))
            rg_symbol = str(args.get("rg_symbol") or args.get("symbol") or "").strip() or None
            rg_ok, rg_reason = rg_proof(
                inner_rel,
                repo_root,
                worktree_root=wt_root,
                symbol=rg_symbol,
                require=req_rg,
            )
            if not rg_ok:
                return _emit_deny(tool_name, rg_reason, repo_root=repo_root, target=rel_path.as_posix())
        if _is_submit_or_done_metadata_write(rel_path, args, data):
            cl_id = str(args.get("cl_id") or "").strip() or _resolve_active_cl_id(repo_root)
            ok_pytest, pytest_reason = pytest_exit_0(repo_root, cl_id=cl_id)
            if not ok_pytest:
                return _emit_deny(tool_name, pytest_reason, repo_root=repo_root, target=rel_path.as_posix())
        print(json.dumps({"decision": "allow", "reason": "CitC isolated workspace mutation allowed"}))
        return 0

    if _is_submit_or_done_metadata_write(rel_path, args, data):
        cl_id = str(args.get("cl_id") or "").strip() or _resolve_active_cl_id(repo_root)
        ok_pytest, pytest_reason = pytest_exit_0(repo_root, cl_id=cl_id)
        if not ok_pytest:
            return _emit_deny(tool_name, pytest_reason, repo_root=repo_root, target=rel_path.as_posix())

    # Allow runtime state paths on trunk:
    # - .sessions/
    # - .gemini/
    # - .agents/handoff.json, .agents/TRUNK_SEALED, .agents/sessions/, .agents/cl/, .agents/telemetry/
    if parts and parts[0] == ".sessions":
        print(json.dumps({"decision": "allow", "reason": ".sessions state mutation allowed"}))
        return 0

    if parts and parts[0] == ".gemini":
        print(json.dumps({"decision": "allow", "reason": "Brain / config mutation allowed"}))
        return 0

    if len(parts) == 2 and parts[0] == ".agents" and parts[1] in {"handoff.json", "TRUNK_SEALED"}:
        print(json.dumps({"decision": "allow", "reason": ".agents metadata mutation allowed"}))
        return 0

    if len(parts) >= 2 and parts[0] == ".agents" and parts[1] in {"sessions", "cl", "telemetry"}:
        print(json.dumps({"decision": "allow", "reason": ".agents runtime state mutation allowed"}))
        return 0

    # Deny ANY OTHER path inside repo_root directly on monorepo trunk
    if os.environ.get("FDE_AGENT_ROLE", "").strip().lower() in _BOSS_ROLES:
        return _emit_deny(tool_name, _BOSS_LEAN_DENY_REASON, repo_root=repo_root, target=rel_path.as_posix())
    deny_reason = (
        f"🚨 SRE INVARIANT BREACH (Valve 0: Monorepo Trunk Protection):\n"
        f"Direct mutation of '{rel_path.as_posix()}' on trunk is strictly prohibited.\n"
        f"Trunk path '{target_path}' rejected; edit inside CitC worktree path "
        f"'{repo_root / '.citc' / 'stream_<cl_id>' / rel_path}' instead.\n"
        f"Google Piper protocol mandates:\n"
        f"1. Create an isolated CitC workspace via: bin/piper cl new '<desc>' --worktree\n"
        f"2. Or dispatch the autonomous 1-line loop via: bin/piper do '<service>: <intent>'\n"
        f"3. Run changes in .citc/stream_<cl_id> and pass TAP hermetic presubmit."
    )
    return _emit_deny(tool_name, deny_reason, repo_root=repo_root, target=rel_path.as_posix())


if __name__ == "__main__":
    sys.exit(main())
