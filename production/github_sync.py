"""Idempotent zero-history public GitHub snapshot sync & SHA verify gate."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from util.dapper import SpanRecorder, TraceContext


def _append_crash_audit(repo_root: Path, cl_id: str, error: str) -> None:
    audit_path = repo_root / ".citc" / "healer_crash_audit.jsonl"
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "event": "CRITICAL: GITHUB_SYNC_FAILED",
        "cl_id": cl_id,
        "error": error,
    }
    with open(audit_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def _shout_watchdog(
    repo_root: Path,
    cl_id: str,
    message: str,
    thread_ts: Optional[str] = None,
) -> None:
    token = os.getenv("METASCUBA_SLACK_BOT_TOKEN") or os.getenv("SLACK_BOT_TOKEN")
    channel = os.getenv("METASCUBA_WATCHDOG_CHANNEL", "#meta-scuba-ui-watchdog")
    if not token:
        return
    payload: dict = {
        "channel": channel,
        "text": message,
        "blocks": [
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": message},
            },
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Re-Verify Ground Truth"},
                        "action_id": "verify_alert_ground_truth",
                        "value": cl_id,
                    }
                ],
            },
        ],
    }
    if thread_ts:
        payload["thread_ts"] = thread_ts
    try:
        req = urllib.request.Request(
            "https://slack.com/api/chat.postMessage",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Authorization": f"Bearer {token}",
            },
            method="POST",
        )
        urllib.request.urlopen(req, timeout=5)
    except Exception:
        pass


def _trigger_headless_healer(repo_root: Path) -> None:
    if os.getenv("FDE_HEALER_ACTIVE") == "1" or os.getenv("PYTEST_CURRENT_TEST"):
        return
    healer_script = repo_root / "production" / "headless_healer.py"
    if not healer_script.is_file():
        return
    try:
        env = dict(os.environ)
        for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
            env.pop(k, None)
        env["FDE_HEALER_ACTIVE"] = "1"
        subprocess.Popen(
            [sys.executable, str(healer_script), "--service", "control_plane"],
            cwd=repo_root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except Exception:
        pass


def sync_public_github_snapshot(
    repo_root: Path,
    cl_id: str = "TRUNK",
    remote_name: str = "public",
    timeout: int = 30,
    allow_in_pytest: bool = False,
    pii_checker: Optional[Callable[[str], list[str]]] = None,
    thread_ts: Optional[str] = None,
) -> str:
    """Creates a zero-history commit-tree snapshot of master^{tree}, pushes to public/main, and verifies SHA.

    Returns the verified remote SHA on success; raises RuntimeError on failure.
    """
    if os.getenv("PYTEST_CURRENT_TEST") and not allow_in_pytest:
        return "SKIPPED_IN_PYTEST"

    env = dict(os.environ)
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
        env.pop(k, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    recorder = SpanRecorder()
    ctx = TraceContext.root("piper", "github_sync.snapshot")

    with recorder.start_span("piper.github_sync.snapshot", ctx) as span:
        try:
            # 1. Re-verify CheckPIIAndSecretGate (0/0/0)
            if pii_checker is None:
                import PRESUBMIT

                pii_errors = PRESUBMIT.CheckPIIAndSecretGate(str(repo_root))
            else:
                pii_errors = pii_checker(str(repo_root))
            if pii_errors:
                try:
                    from base.keychain_vault import invoke_secret_rotation_hook

                    invoke_secret_rotation_hook(pii_errors, repo_root=repo_root)
                except Exception as rot_exc:
                    err_msg = f"PII rotation hook failed: {rot_exc}"
                    _append_crash_audit(repo_root, cl_id, err_msg)
                raise RuntimeError(f"PII/Secret gate blocked push ({len(pii_errors)} findings): {pii_errors[0]}")

            # 2. Ensure remote is configured
            remotes_res = subprocess.run(
                ["git", "remote"],
                cwd=repo_root,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=True,
            )
            if remote_name not in remotes_res.stdout.splitlines():
                view_res = subprocess.run(
                    ["gh", "repo", "view", "fde-systems", "--json", "url", "-q", ".url"],
                    cwd=repo_root,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
                repo_url = view_res.stdout.strip()
                if view_res.returncode != 0 or not repo_url:
                    create_res = subprocess.run(
                        [
                            "gh",
                            "repo",
                            "create",
                            "fde-systems",
                            "--public",
                            "--description",
                            "FDE-Systems: Deterministic Monorepo Control Plane & SRE Enforcement",
                        ],
                        cwd=repo_root,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=timeout,
                        check=True,
                    )
                    repo_url = create_res.stdout.strip().splitlines()[-1]
                subprocess.run(
                    ["git", "remote", "add", remote_name, repo_url],
                    cwd=repo_root,
                    env=env,
                    timeout=timeout,
                    check=True,
                )

            # 3. Fetch parent_sha from public refs/heads/main
            ls_res = subprocess.run(
                ["git", "ls-remote", remote_name, "refs/heads/main"],
                cwd=repo_root,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=True,
            )
            parent_sha = ls_res.stdout.strip().split()[0] if ls_res.stdout.strip() else ""

            # 4. Create clean zero-history snapshot from master^{tree}
            commit_cmd = ["git", "commit-tree", "master^{tree}"]
            if parent_sha:
                commit_cmd.extend(["-p", parent_sha, "-m", f"chore: sync sanitized master snapshot ({cl_id})"])
            else:
                commit_cmd.extend(["-m", "feat: FDE-Systems canonical control-plane (sanitized public release)"])

            tree_res = subprocess.run(
                commit_cmd,
                cwd=repo_root,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=True,
            )
            new_sha = tree_res.stdout.strip()

            # 5. Push and verify SHA == new_sha
            subprocess.run(
                ["git", "push", remote_name, f"{new_sha}:refs/heads/main"],
                cwd=repo_root,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=True,
            )
            verify_res = subprocess.run(
                ["git", "ls-remote", remote_name, "refs/heads/main"],
                cwd=repo_root,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=True,
            )
            remote_sha = verify_res.stdout.strip().split()[0] if verify_res.stdout.strip() else ""
            if remote_sha != new_sha:
                raise RuntimeError(f"SHA mismatch after push: expected {new_sha}, got {remote_sha}")

            return new_sha

        except Exception as exc:
            err_msg = f"CRITICAL: GITHUB_SYNC_FAILED ({cl_id}): {exc}"
            _append_crash_audit(repo_root, cl_id, err_msg)
            _shout_watchdog(
                repo_root,
                cl_id,
                f"🚨 *{err_msg}*",
                thread_ts=thread_ts or os.getenv("ORIGINATING_THREAD_TS"),
            )
            _trigger_headless_healer(repo_root)
            raise RuntimeError(err_msg) from exc
