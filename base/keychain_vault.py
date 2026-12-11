# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""base.keychain_vault: Hermetic macOS Keychain Secret Vault & Migration Engine.

Wraps /usr/bin/security for storing and retrieving service credentials,
API keys, and HMAC secrets securely without plaintext disk exposure.
Provides injectable command runners for hermetic offline testing.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Callable, Optional

KEYCHAIN_SERVICE_PREFIX = "com.fde.piper."
SECURITY_CLI = "/usr/bin/security"
ROTATION_SECRET_RULES = (
    "SLACK_TOKEN",
    "GOOGLE_API_KEY",
    "OPENAI_KEY",
    "GITHUB_PAT",
    "AWS_ACCESS_KEY",
)

RunnerType = Callable[[list[str]], subprocess.CompletedProcess[str]]


def _default_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
    )


_ORIGINAL_DEFAULT_RUNNER = _default_runner


def normalize_secret_key(key_name: str) -> str:
    """Normalizes key name into a canonical Keychain service name."""
    clean = key_name.strip()
    if clean.startswith(KEYCHAIN_SERVICE_PREFIX):
        return clean
    return f"{KEYCHAIN_SERVICE_PREFIX}{clean}"


def set_secret(
    key_name: str,
    secret_value: str,
    account: str = "piper-control-plane",
    runner: Optional[RunnerType] = None,
) -> bool:
    """Stores secret in macOS Keychain. Returns True on success."""
    if not secret_value:
        return False
    service = normalize_secret_key(key_name)
    run_cmd = runner or _default_runner
    cmd = [
        SECURITY_CLI,
        "add-generic-password",
        "-U",
        "-a",
        account,
        "-s",
        service,
        "-w",
        secret_value,
    ]
    res = run_cmd(cmd)
    return res.returncode == 0


def get_secret(
    key_name: str,
    account: Optional[str] = None,
    runner: Optional[RunnerType] = None,
) -> str:
    """Retrieves secret from macOS Keychain, falling back to os.environ if Keychain is absent."""
    service = normalize_secret_key(key_name)
    run_cmd = runner or _default_runner
    cmd = [
        SECURITY_CLI,
        "find-generic-password",
        "-s",
        service,
        "-w",
    ]
    if account:
        cmd.extend(["-a", account])

    try:
        res = run_cmd(cmd)
        if res.returncode == 0 and res.stdout:
            val = res.stdout.strip()
            if val:
                return val
    except Exception:
        pass

    # Bare fallback (for un-prefixed keys or mock envs in tests)
    bare_key = key_name.replace(KEYCHAIN_SERVICE_PREFIX, "").strip()
    if bare_key in os.environ:
        return os.environ[bare_key].strip()
    if key_name in os.environ:
        return os.environ[key_name].strip()

    return ""


def migrate_env_file(
    env_file: Path,
    runner: Optional[RunnerType] = None,
    account: str = "piper-control-plane",
) -> int:
    """Migrates secrets from a .env file into Keychain, then redacts the file."""
    if not env_file.is_file():
        return 2

    lines = env_file.read_text(encoding="utf-8").splitlines()
    migrated_lines = []
    count = 0

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            migrated_lines.append(line)
            continue
        if "=" in stripped:
            k, v = stripped.split("=", 1)
            k = k.strip()
            v = v.strip().strip("'\"")
            if v and not v.startswith("[KEYCHAIN_VAULT]"):
                success = set_secret(k, v, account=account, runner=runner)
                if success:
                    migrated_lines.append(f"{k}=[KEYCHAIN_VAULT]")
                    count += 1
                    continue
        migrated_lines.append(line)

    # Atomic write
    tmp_path = env_file.with_suffix(".tmp")
    tmp_path.write_text("\n".join(migrated_lines) + "\n", encoding="utf-8")
    tmp_path.replace(env_file)
    return 0


def _extract_secret_rules(findings: list[str]) -> list[str]:
    """Extracts unique secret rule names from PII/Secret gate finding lines."""
    rules: list[str] = []
    for item in findings:
        match = re.search(r"\[([A-Z0-9_]+)\]", str(item))
        if not match:
            continue
        rule = match.group(1)
        if rule in ROTATION_SECRET_RULES and rule not in rules:
            rules.append(rule)
    return rules


def invoke_secret_rotation_hook(
    findings: list[str],
    repo_root: Optional[Path] = None,
    account: str = "piper-control-plane",
    runner: Optional[RunnerType] = None,
    rotation_hook: Optional[Callable[[list[str], Optional[Path]], list[dict[str, str]]]] = None,
) -> list[dict[str, str]]:
    """Triggers Keychain quarantine/rotation hook when secret leaks are detected."""
    rules = _extract_secret_rules(findings)
    if not rules:
        return []
    if rotation_hook is not None:
        return rotation_hook(rules, repo_root)

    receipts: list[dict[str, str]] = []
    in_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST"))
    effective_runner = runner
    for rule in rules:
        keychain_key = f"ROTATION_REQUIRED_{rule}"
        if (
            in_pytest
            and effective_runner is None
            and _default_runner is _ORIGINAL_DEFAULT_RUNNER
        ):
            # Never mutate host macOS Keychain during pytest unless a mock runner is supplied.
            receipts.append({
                "rule": rule,
                "keychain_key": normalize_secret_key(keychain_key),
                "status": "DRY_RUN_PYTEST",
            })
            continue
        ok = set_secret(
            keychain_key,
            f"ROTATE_IMMEDIATELY:{int(time.time())}",
            account=account,
            runner=effective_runner,
        )
        receipts.append({
            "rule": rule,
            "keychain_key": normalize_secret_key(keychain_key),
            "status": "ROTATION_QUEUED" if ok else "ROTATION_FAILED",
        })
    return receipts


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="keychain_vault",
        description="macOS Keychain Secret Vault CLI for Piper Control Plane",
    )
    sub = parser.add_subparsers(dest="command")

    get_p = sub.add_parser("get", help="Get a secret")
    get_p.add_argument("key", help="Key name (e.g. SRE_HMAC_SECRET_KEY)")
    get_p.add_argument("--account", help="Keychain account")

    set_p = sub.add_parser("set", help="Set a secret")
    set_p.add_argument("key", help="Key name")
    set_p.add_argument("value", help="Secret value")
    set_p.add_argument("--account", default="piper-control-plane", help="Keychain account")

    mig_p = sub.add_parser("migrate-env", help="Migrate .env file into Keychain")
    mig_p.add_argument("env_file", help="Path to .env file")
    mig_p.add_argument("--account", default="piper-control-plane", help="Keychain account")

    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    if not args.command:
        parser.print_help()
        return 2

    if args.command == "get":
        sec = get_secret(args.key, account=args.account)
        if not sec:
            return 1
        print(sec)
        return 0
    elif args.command == "set":
        ok = set_secret(args.key, args.value, account=args.account)
        return 0 if ok else 1
    elif args.command == "migrate-env":
        return migrate_env_file(Path(args.env_file), account=args.account)

    return 2


if __name__ == "__main__":
    sys.exit(main())
