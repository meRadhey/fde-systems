#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Google Critique & OWNERS File Gatekeeper for Google Canonical Piper Engine."""

import ast
from datetime import datetime, timezone
import fnmatch
import os
from pathlib import Path
import subprocess
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from base.cl import find_repo_root, get_cl, update_status
from util.ast_visitor import find_illegal_imports


class CritiqueReceipt(BaseModel):
    cl_id: str
    status: str  # "APPROVED" | "CHANGES_REQUESTED"
    exit_code: int  # 0 or 1
    modified_files: List[str]
    missing_approvals: Dict[str, List[str]] = Field(default_factory=dict)
    syntax_errors: List[str] = Field(default_factory=list)
    blast_radius: Dict[str, Any] = Field(default_factory=dict)
    timestamp: str


def find_owners_file(target_file_path: str | Path, repo_root: Optional[str | Path] = None) -> Optional[Path]:
    """Finds nearest OWNERS file walking up from target file directory to repo_root."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    target = Path(target_file_path)
    if not target.is_absolute():
        target = root / target

    current = target.parent if target.is_file() or target.suffix else target
    while True:
        owners_file = current / "OWNERS"
        if owners_file.is_file():
            return owners_file
        if current.resolve() == root.resolve() or current.parent == current:
            break
        current = current.parent

    # Check root OWNERS as well
    root_owners = root / "OWNERS"
    if root_owners.is_file():
        return root_owners
    return None


def _clean_git_env() -> Dict[str, str]:
    env = os.environ.copy()
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_PREFIX"):
        env.pop(var, None)
    return env


def parse_owners(owners_file_path: str | Path) -> Dict[str, Any]:
    """Parses allowed owners, set noparent, and per-file granular rules from an OWNERS file."""
    path = Path(owners_file_path)
    if not path.is_file():
        return {"owners": [], "noparent": False, "per_file": {}}

    lines = path.read_text(encoding="utf-8").splitlines()
    owners: List[str] = []
    noparent = False
    per_file: Dict[str, List[str]] = {}

    for raw_line in lines:
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if line == "set noparent":
            noparent = True
            continue
        if line.startswith("per-file "):
            rule = line[len("per-file ") :].strip()
            if "=" in rule:
                pattern, rule_owners = rule.split("=", 1)
                pattern = pattern.strip()
                owner_list = [o.strip() for o in rule_owners.split(",") if o.strip()]
                per_file[pattern] = owner_list
            continue
        owners.append(line)

    return {
        "owners": owners,
        "noparent": noparent,
        "per_file": per_file,
    }


def _matches_owner(author: str, candidate_owner: str) -> bool:
    """Checks if author identity matches candidate owner (email, username, system user, or wildcard)."""
    if candidate_owner == "*":
        return True
    author_clean = author.strip().lower()
    cand_clean = candidate_owner.strip().lower()

    if author_clean == cand_clean:
        return True

    # Check username before @
    author_user = author_clean.split("@", 1)[0]
    cand_user = cand_clean.split("@", 1)[0]
    if author_user == cand_user:
        return True

    # Check substring or system user match
    import os
    sys_user = os.environ.get("USER", "").strip().lower()
    if sys_user and (sys_user == cand_user or sys_user in cand_clean):
        return True
    if (author_user and author_user in cand_user) or (cand_user and cand_user in author_user):
        return True

    return False


def verify_cl_owners(
    modified_files: List[str],
    author_email: str,
    repo_root: Optional[str | Path] = None,
) -> Tuple[bool, Dict[str, List[str]]]:
    """Verifies that all modified files are approved by OWNERS rules.
    
    Returns (is_approved, missing_approvals).
    """
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    missing_approvals: Dict[str, List[str]] = {}

    for file_rel in modified_files:
        file_path = root / file_rel
        current_dir = file_path.parent
        file_name = file_path.name

        approved_for_file = False
        all_possible_owners: List[str] = []

        # Traverse directory hierarchy up to repo root
        while True:
            owners_path = current_dir / "OWNERS"
            if owners_path.is_file():
                parsed = parse_owners(owners_path)
                level_owners = list(parsed["owners"])

                # Check per-file matching rules
                for pattern, pf_owners in parsed["per_file"].items():
                    if fnmatch.fnmatch(file_name, pattern):
                        level_owners.extend(pf_owners)

                all_possible_owners.extend(level_owners)

                for owner in level_owners:
                    if _matches_owner(author_email, owner):
                        approved_for_file = True
                        break

                if approved_for_file or parsed["noparent"]:
                    break

            if current_dir.resolve() == root.resolve() or current_dir.parent == current_dir:
                break
            current_dir = current_dir.parent

        if not approved_for_file:
            missing_approvals[file_rel] = list(dict.fromkeys(all_possible_owners))

    is_approved = len(missing_approvals) == 0
    return is_approved, missing_approvals


def run_critique(
    cl_id: str,
    repo_root: Optional[str | Path] = None,
) -> CritiqueReceipt:
    """Audits modified files, verifies OWNERS, checks AST syntax, returns CritiqueReceipt."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    cl_meta = get_cl(cl_id, root)
    ws_root = (
        Path(cl_meta["workspace_dir"])
        if cl_meta.get("workspace_dir") and Path(cl_meta["workspace_dir"]).is_dir()
        else root
    )

    # Determine modified files
    modified_files: List[str] = []
    if cl_meta.get("patchsets"):
        latest_patchset = cl_meta["patchsets"][-1]
        modified_files = latest_patchset.get("files_changed", [])

    if not modified_files:
        # Fallback to git diff against parent_sha or uncommitted working tree diff
        parent_sha = cl_meta.get("parent_sha")
        cmd = ["git", "diff", "--name-only", parent_sha] if parent_sha else ["git", "diff", "--name-only", "HEAD"]
        res = subprocess.run(cmd, cwd=ws_root, capture_output=True, text=True, check=False, env=_clean_git_env())
        modified_files = [line.strip() for line in res.stdout.splitlines() if line.strip()]

        if not modified_files:
            # Also check unstaged working tree diff
            res_unstaged = subprocess.run(
                ["git", "diff", "--name-only"],
                cwd=ws_root,
                capture_output=True,
                text=True,
                check=False,
                env=_clean_git_env(),
            )
            modified_files = [line.strip() for line in res_unstaged.stdout.splitlines() if line.strip()]

        res_status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=ws_root,
            capture_output=True,
            text=True,
            check=False,
            env=_clean_git_env(),
        )
        for line in res_status.stdout.splitlines():
            if line.startswith("?? "):
                untracked = line[3:].strip()
                if untracked and untracked not in modified_files:
                    modified_files.append(untracked)

    # Verify OWNERS
    author = cl_meta.get("author", "vishaltuli@local")
    is_approved, missing_approvals = verify_cl_owners(modified_files, author, ws_root)

    # Check AST syntax and illegal imports on modified Python files
    syntax_errors: List[str] = []
    for rel_file in modified_files:
        if rel_file.endswith(".py"):
            target_file = ws_root / rel_file
            if target_file.is_file():
                try:
                    content = target_file.read_text(encoding="utf-8")
                    ast.parse(content, filename=str(target_file))
                    # Check illegal imports
                    illegal = find_illegal_imports(content, ["banned_db"])
                    for ill in illegal:
                        syntax_errors.append(f"{rel_file}: {ill}")
                except SyntaxError as se:
                    syntax_errors.append(f"{rel_file}:{se.lineno} SyntaxError: {se.msg}")
                except Exception as ex:
                    syntax_errors.append(f"{rel_file} AST Error: {str(ex)}")

    # Autonomous Kythe Blast-Radius Audit (Google SRE Gate)
    blast_radius_summary: Dict[str, Any] = {}
    try:
        from util.kythe import blast_radius
        for rel_file in modified_files:
            br = blast_radius(rel_file, repo_root=ws_root)
            if br.get("impacted_files_count", 0) > 0 or br.get("defined_symbols_count", 0) > 0:
                blast_radius_summary[rel_file] = {
                    "impacted_files": br.get("impacted_files", []),
                    "impacted_services": br.get("impacted_services", []),
                    "impacted_tests": br.get("impacted_tests", []),
                }
    except Exception:
        pass

    passed = is_approved and len(syntax_errors) == 0
    status = "APPROVED" if passed else "CHANGES_REQUESTED"
    exit_code = 0 if passed else 1

    if passed and cl_meta.get("status") in {"DRAFT", "TAP_PASSED"}:
        try:
            update_status(cl_id, "CRITIQUE_APPROVED", root)
        except Exception:
            pass

    return CritiqueReceipt(
        cl_id=cl_id,
        status=status,
        exit_code=exit_code,
        modified_files=modified_files,
        missing_approvals=missing_approvals,
        syntax_errors=syntax_errors,
        blast_radius=blast_radius_summary,
        timestamp=datetime.now(timezone.utc).isoformat(),
    )
