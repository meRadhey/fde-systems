#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Canonical SRE Session & Workspace Naming Engine.

Enforces deterministic session titles conforming to the canonical regex:
    ^\[(base|production|infra|services/[a-z0-9_]+)\] CL_\d{8}_[a-f0-9]{8} :: (FEAT|FIX|HARDEN|HOTFIX|PERF|AUDIT): [a-z0-9][a-z0-9-]{2,58}[a-z0-9]$

Exit Code Contract:
    0: Valid canonical session title synced across disk ledger and terminal OSC title.
    1: Non-conforming, generic (e.g. "Session Resume...", "Untitled"), or missing CL binding.
    2: Corrupt workspace state or I/O failure.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional, TextIO, Tuple

CANONICAL_SESSION_REGEX = re.compile(
    r"^\[(base|production|infra|services/[a-z0-9_]+)\] CL_\d{8}_[a-f0-9]{8} :: (FEAT|FIX|HARDEN|HOTFIX|PERF|AUDIT): [a-z0-9][a-z0-9-]{2,58}[a-z0-9]$"
)

GENERIC_TITLES_PATTERN = re.compile(
    r"^(session\s*resume|untitled|new\s*session|fix\s*bug|wip|temp|test)",
    re.IGNORECASE,
)

VALID_CHANGE_TYPES = frozenset({"FEAT", "FIX", "HARDEN", "HOTFIX", "PERF", "AUDIT"})
VALID_PACKAGES = frozenset({"base", "production", "infra"})



def _resolve_session_file(repo_root: Path) -> Path:
    """Resolves per-conversation or per-worktree session file, falling back to active_session.json."""
    conv_id = os.environ.get("AGY_CONVERSATION_ID", "").strip()
    if conv_id:
        safe_id = re.sub(r"[^a-zA-Z0-9._-]", "_", conv_id)
        return repo_root / ".citc" / "sessions" / f"{safe_id}.json"
    if repo_root.name.startswith("stream_"):
        return repo_root / ".citc" / "sessions" / f"{repo_root.name}.json"
    return repo_root / ".citc" / "active_session.json"


def validate_session_title(title: str) -> bool:
    """Returns True if title conforms to canonical SRE taxonomy and is not generic."""
    if not isinstance(title, str) or not title.strip():
        return False
    clean = title.strip()
    if GENERIC_TITLES_PATTERN.search(clean):
        return False
    return bool(CANONICAL_SESSION_REGEX.match(clean))


def normalize_slug(raw_slug: str) -> str:
    """Normalizes raw description or slug into canonical kebab-case slug (4-60 chars)."""
    if not raw_slug:
        return "unspecified-task"

    # Strip conventional commit prefixes (e.g. feat(tools): or fix: )
    text = re.sub(r"^(feat|fix|harden|hotfix|perf|audit)(\([^)]+\))?:\s*", "", raw_slug, flags=re.IGNORECASE)
    # Convert non-alphanumeric to hyphens
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    # Collapse multiple hyphens
    text = re.sub(r"-+", "-", text)

    if not text:
        text = "task-session"
    # Ensure length between 4 and 60
    if len(text) < 4:
        text = f"{text}-cl"
        while len(text) < 4:
            text = f"{text}0"
    if len(text) > 60:
        text = text[:60].rstrip("-")
        if len(text) < 4:
            text = "canonical-sre-task"

    # Must start and end with [a-z0-9]
    text = re.sub(r"^[^a-z0-9]+", "", text)
    text = re.sub(r"[^a-z0-9]+$", "", text)
    if len(text) < 4:
        text = "sre-session"
    return text


def emit_osc_sequences(session_title: str, stream: Optional[TextIO] = None) -> None:
    """Emits macOS/POSIX ANSI OSC window and tab title escape sequences.

    Sequence: \033]0;<title>\007 (window) and \033]1;<title>\007 (tab/icon).
    Targets stream if given; otherwise attempts /dev/tty, falling back to sys.stderr.
    """
    seq = f"\033]0;{session_title}\007\033]1;{session_title}\007"
    if stream is not None:
        try:
            stream.write(seq)
            stream.flush()
        except (OSError, IOError):
            pass
        return

    try:
        with open("/dev/tty", "w", encoding="utf-8") as tty:
            tty.write(seq)
            tty.flush()
    except (OSError, IOError):
        try:
            sys.stderr.write(seq)
            sys.stderr.flush()
        except (OSError, IOError):
            pass


def get_canonical_repo_root(start_path: Optional[Path] = None) -> Path:
    """Resolves monorepo root even when invoked inside a .citc/ worktree."""
    current = (start_path or Path.cwd()).resolve()
    if ".citc" in current.parts:
        idx = current.parts.index(".citc")
        return Path(*current.parts[:idx])
    return current


def discover_cl_id(repo_root: Path, explicit_cl_id: Optional[str] = None) -> Optional[str]:
    """Auto-discovers active CL ID (CL_YYYYMMDD_<8hex>)."""
    if explicit_cl_id:
        clean = explicit_cl_id.strip()
        if re.match(r"^CL_\d{8}_[a-f0-9]{8}$", clean):
            return clean
        return None

    # Check .agents/cl directories in repo_root first
    cl_dir = repo_root / ".agents" / "cl"
    if cl_dir.is_dir():
        cls = [
            d for d in cl_dir.iterdir()
            if d.is_dir() and re.match(r"^CL_\d{8}_[a-f0-9]{8}$", d.name)
        ]
        if cls:
            cls.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            return cls[0].name

    # Check active_session.json in .citc
    active_json = _resolve_session_file(repo_root)
    if active_json.is_file():
        try:
            with open(active_json, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("status") != "SUBMITTED":
                cl = data.get("cl_id", "")
                if re.match(r"^CL_\d{8}_[a-f0-9]{8}$", cl):
                    return cl
        except (OSError, json.JSONDecodeError):
            pass

    # Check repo_root directory parts
    for part in reversed(repo_root.parts):
        match = re.search(r"cl_(\d{8}_[a-f0-9]{8})", part, re.IGNORECASE)
        if match:
            return f"CL_{match.group(1).lower()}"

    # Check git branch or symbolic-ref inside repo_root
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=2,
        )
        if res.returncode == 0:
            branch = res.stdout.strip()
            match = re.search(r"CL_(\d{8}_[a-f0-9]{8})", branch, re.IGNORECASE)
            if match:
                return f"CL_{match.group(1).lower()}"
    except (OSError, subprocess.SubprocessError):
        pass

    return None


def discover_service(
    repo_root: Path,
    explicit_service: Optional[str] = None,
    cl_id: Optional[str] = None,
) -> str:
    """Auto-discovers target package/service (base, production, infra, services/<name>)."""
    if explicit_service:
        clean = explicit_service.strip().rstrip("/")
        if clean in VALID_PACKAGES or (clean.startswith("services/") and len(clean) > 9):
            return clean
        if clean in {"tools", "tool", "rules", "agent"}:
            return "infra"
        if (repo_root / "services" / clean).is_dir():
            return f"services/{clean}"

    # Check touched files in git status
    try:
        res = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=2,
        )
        if res.returncode == 0 and res.stdout.strip():
            for line in res.stdout.splitlines():
                parts = line.strip().split()
                if len(parts) >= 2:
                    filepath = parts[-1]
                    if filepath.startswith("services/"):
                        svc_parts = filepath.split("/")
                        if len(svc_parts) >= 2:
                            return f"services/{svc_parts[1]}"
                    elif filepath.startswith("production/"):
                        return "production"
                    elif filepath.startswith("base/"):
                        return "base"
                    elif filepath.startswith("tools/") or filepath.startswith("infra/"):
                        return "infra"
    except (OSError, subprocess.SubprocessError):
        pass

    # Check CL metadata description
    if cl_id:
        meta_file = repo_root / ".agents" / "cl" / cl_id / "metadata.json"
        if meta_file.is_file():
            try:
                with open(meta_file, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                desc = meta.get("description", "").lower()
                if "base" in desc:
                    return "base"
                elif "production" in desc or "resilience" in desc:
                    return "production"
                elif "tools" in desc or "infra" in desc or "session" in desc:
                    return "infra"
                # Check known services
                services_dir = repo_root / "services"
                if services_dir.is_dir():
                    for svc in services_dir.iterdir():
                        if svc.is_dir() and svc.name in desc:
                            return f"services/{svc.name}"
            except (OSError, json.JSONDecodeError):
                pass

    return "infra"


def discover_change_type(
    repo_root: Path,
    explicit_type: Optional[str] = None,
    cl_id: Optional[str] = None,
) -> str:
    """Auto-discovers change type (FEAT, FIX, HARDEN, HOTFIX, PERF, AUDIT)."""
    if explicit_type:
        clean = explicit_type.strip().upper()
        if clean in VALID_CHANGE_TYPES:
            return clean

    if cl_id:
        meta_file = repo_root / ".agents" / "cl" / cl_id / "metadata.json"
        if meta_file.is_file():
            try:
                with open(meta_file, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                desc = meta.get("description", "").lower()
                for ctype in ("feat", "fix", "harden", "hotfix", "perf", "audit"):
                    if desc.startswith(f"{ctype}(") or desc.startswith(f"{ctype}:"):
                        return ctype.upper()
            except (OSError, json.JSONDecodeError):
                pass

    return "FEAT"


def derive_slug(
    repo_root: Path,
    explicit_slug: Optional[str] = None,
    cl_id: Optional[str] = None,
) -> str:
    """Derives sanitized canonical slug."""
    if explicit_slug:
        return normalize_slug(explicit_slug)

    if cl_id:
        meta_file = repo_root / ".agents" / "cl" / cl_id / "metadata.json"
        if meta_file.is_file():
            try:
                with open(meta_file, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                desc = meta.get("description", "")
                if desc:
                    return normalize_slug(desc)
            except (OSError, json.JSONDecodeError):
                pass

    return "canonical-sre-task"


def bind_session(
    repo_root: Path,
    cl_id: Optional[str] = None,
    service: Optional[str] = None,
    change_type: Optional[str] = None,
    slug: Optional[str] = None,
    stream: Optional[TextIO] = None,
    now_utc: Optional[datetime] = None,
) -> Tuple[int, str]:
    """Binds active session, writes .citc/active_session.json, and emits OSC sequences.

    Returns:
        Tuple[int, str]: (exit_code, session_title_or_error)
        - 0: Successfully bound.
        - 1: Invalid title, missing CL, or regex failure.
        - 2: Corrupt workspace state or I/O failure.
    """
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)

    # Fast-path: if no explicit overrides, check cached git_sha in .citc/active_session.json
    head_sha = ""
    try:
        sha_res = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if sha_res.returncode == 0:
            head_sha = sha_res.stdout.strip()
    except Exception:
        head_sha = ""

    active_json = _resolve_session_file(repo_root)
    if (
        cl_id is None
        and service is None
        and change_type is None
        and slug is None
        and head_sha
        and active_json.is_file()
    ):
        try:
            cached = json.loads(active_json.read_text(encoding="utf-8"))
            cached_title = cached.get("session_title", "")
            if (
                isinstance(cached, dict)
                and cached.get("git_sha") == head_sha
                and cached.get("status") != "SUBMITTED"
                and validate_session_title(cached_title)
            ):
                emit_osc_sequences(cached_title, stream=stream)
                return 0, cached_title
        except Exception:
            pass

    active_cl = discover_cl_id(repo_root, explicit_cl_id=cl_id)
    if not active_cl:
        return 1, "ERROR: No active CL found to bind session (cl_id is required)"

    pkg = discover_service(repo_root, explicit_service=service, cl_id=active_cl)
    ctype = discover_change_type(repo_root, explicit_type=change_type, cl_id=active_cl)
    clean_slug = derive_slug(repo_root, explicit_slug=slug, cl_id=active_cl)

    session_title = f"[{pkg}] {active_cl} :: {ctype}: {clean_slug}"
    if not validate_session_title(session_title):
        return 1, f"ERROR: Session title '{session_title}' does not conform to canonical SRE taxonomy regex"

    citc_dir = repo_root / ".citc"
    try:
        citc_dir.mkdir(parents=True, exist_ok=True)
        active_json = _resolve_session_file(repo_root)
        active_json.parent.mkdir(parents=True, exist_ok=True)
        tmp_json = active_json.parent / f"{active_json.name}.tmp.{os.getpid()}"

        # Compute live FinOps cost & token telemetry from .citc/session_usage.jsonl
        cum_tokens = 0
        cost_usd = 0.0
        cost_inr = 0.0
        comp_mol = 0.0
        budget_rem = 2.0
        usage_ledger = citc_dir / "session_usage.jsonl"
        if usage_ledger.is_file():
            try:
                from production.session_cost import compute_session_cost
                rep = compute_session_cost(usage_ledger)
                cum_tokens = rep.cumulative_tokens
                cost_usd = float(rep.cost_usd)
                cost_inr = float(rep.cost_inr)
                comp_mol = float(rep.compute_mol)
                budget_rem = float(rep.budget_remaining_usd)
            except Exception:
                pass

        existing_data: Dict[str, Any] = {}
        if active_json.is_file():
            try:
                loaded = json.loads(active_json.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing_data = loaded
            except Exception:
                pass

        payload: Dict[str, Any] = {
            "session_title": session_title,
            "cl_id": active_cl,
            "service": pkg,
            "change_type": ctype,
            "host": "darwin",
            "cumulative_tokens": cum_tokens,
            "cost_usd": cost_usd,
            "cost_inr": cost_inr,
            "compute_mol": comp_mol,
            "budget_remaining_usd": budget_rem,
            "git_sha": head_sha,
            "updated_at_utc": now_utc.isoformat(),
        }
        if isinstance(existing_data.get("cl_unlock_leases"), dict):
            payload["cl_unlock_leases"] = existing_data["cl_unlock_leases"]
        if isinstance(existing_data.get("unlock_metadata"), str) and existing_data["unlock_metadata"]:
            payload["unlock_metadata"] = existing_data["unlock_metadata"]

        with open(tmp_json, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())

        os.replace(tmp_json, active_json)
    except (OSError, IOError) as exc:
        return 2, f"ERROR: Failed to atomically persist active session ledger: {exc}"

    # Emit terminal OSC title escape sequence
    emit_osc_sequences(session_title, stream=stream)
    return 0, session_title


def expire_session(
    repo_root: Path,
    cl_id: Optional[str] = None,
    stream: Optional[TextIO] = None,
    now_utc: Optional[datetime] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Marks .citc/active_session.json as SUBMITTED with atomic fsync replacement.

    Returns:
        Tuple[int, Dict[str, Any]]: (exit_code, data_or_error)
        - 0: Successfully marked as SUBMITTED or no active session.
        - 2: Corrupt active_session.json or I/O failure.
    """
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)

    citc_dir = repo_root / ".citc"
    active_json = _resolve_session_file(repo_root)
    active_json.parent.mkdir(parents=True, exist_ok=True)
    if not active_json.is_file():
        return 0, {"status": "NO_ACTIVE_SESSION"}

    try:
        with open(active_json, "r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as exc:
        return 2, {"error": f"Corrupt .citc/active_session.json: {exc}"}
    except (OSError, IOError) as exc:
        return 2, {"error": f"I/O failure reading .citc/active_session.json: {exc}"}

    if not isinstance(data, dict):
        return 2, {"error": "Invalid schema in .citc/active_session.json: expected dict"}

    cur_cl = data.get("cl_id")
    if cl_id and cur_cl and cur_cl != cl_id:
        return 0, {"status": "CL_MISMATCH", "active_cl": cur_cl, "requested_cl": cl_id}

    data["status"] = "SUBMITTED"
    data["updated_at_utc"] = now_utc.isoformat()

    try:
        tmp_json = active_json.parent / f"{active_json.name}.tmp.{os.getpid()}"
        with open(tmp_json, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_json, active_json)
    except (OSError, IOError) as exc:
        return 2, {"error": f"Failed to atomically persist active session ledger: {exc}"}

    emit_osc_sequences("[TRUNK] CLEAN", stream=stream)
    return 0, data


def status_session(
    repo_root: Path,
    stream: Optional[TextIO] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Inspects active session state in .citc/active_session.json and re-emits OSC title.

    Returns:
        Tuple[int, Dict[str, Any]]: (exit_code, data_or_error)
        - 0: Active conforming session found (or SUBMITTED session).
        - 1: Missing or non-conforming session title.
        - 2: Corrupt JSON or I/O failure.
    """
    active_json = _resolve_session_file(repo_root)
    if not active_json.is_file():
        return 1, {"error": "No active session bound (missing .citc/active_session.json)"}

    try:
        with open(active_json, "r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as exc:
        return 2, {"error": f"Corrupt .citc/active_session.json: {exc}"}
    except (OSError, IOError) as exc:
        return 2, {"error": f"I/O failure reading .citc/active_session.json: {exc}"}

    if not isinstance(data, dict):
        return 2, {"error": "Invalid schema in .citc/active_session.json: expected dict"}

    if data.get("status") == "SUBMITTED":
        emit_osc_sequences("[TRUNK] CLEAN", stream=stream)
        return 0, data

    title = data.get("session_title", "")
    if not validate_session_title(title):
        return 1, {"error": f"Non-conforming session title: '{title}'", "data": data}

    emit_osc_sequences(title, stream=stream)
    return 0, data


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="session_bind",
        description="Canonical SRE Session & Workspace Naming Engine",
    )
    subparsers = parser.add_subparsers(dest="action", required=True)

    bind_p = subparsers.add_parser("bind", help="Bind and sync canonical session title")
    bind_p.add_argument("--cl-id", type=str, default=None, help="Explicit CL ID (CL_YYYYMMDD_<8hex>)")
    bind_p.add_argument("--service", type=str, default=None, help="Explicit package/service")
    bind_p.add_argument("--type", type=str, default=None, help="Explicit change type (FEAT|FIX|HARDEN|HOTFIX|PERF|AUDIT)")
    bind_p.add_argument("--slug", type=str, default=None, help="Explicit task slug")

    subparsers.add_parser("status", help="Inspect active session state and verify title")

    expire_p = subparsers.add_parser("expire", help="Mark active session as SUBMITTED / expired")
    expire_p.add_argument("--cl-id", type=str, default=None, help="Explicit CL ID to expire")

    args = parser.parse_args()
    repo_root = get_canonical_repo_root()

    if args.action == "bind":
        code, out = bind_session(
            repo_root=repo_root,
            cl_id=args.cl_id,
            service=args.service,
            change_type=args.type,
            slug=args.slug,
        )
        if code == 0:
            print(f"ACTIVE_SESSION: {out}")
        else:
            print(out, file=sys.stderr)
        return code
    elif args.action == "status":
        code, data = status_session(repo_root=repo_root)
        if code == 0:
            print(f"ACTIVE_SESSION: {data.get('session_title', '[TRUNK] CLEAN')}")
            print(json.dumps(data, indent=2))
        else:
            print(f"SESSION_ERROR: {data.get('error', 'Unknown failure')}", file=sys.stderr)
        return code
    elif args.action == "expire":
        code, data = expire_session(repo_root=repo_root, cl_id=args.cl_id)
        if code == 0:
            print(f"EXPIRED_SESSION: {data.get('status', 'SUBMITTED')}")
            print(json.dumps(data, indent=2))
        else:
            print(f"SESSION_ERROR: {data.get('error', 'Unknown failure')}", file=sys.stderr)
        return code

    return 2


if __name__ == "__main__":
    sys.exit(main())
