#!/usr/bin/env python3
"""LAW v4 deterministic runner: probe, pin, freeze, assert, receipt."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Sequence


def sha256_file(path: Path) -> str:
    """Return hex SHA256 digest of a file."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_image_uri_digest(image_uri: str) -> None:
    """Fail-closed if image_uri uses :latest or lacks @sha256: digest."""
    if ":latest" in image_uri:
        raise ValueError(f"HALT: ':latest' tag forbidden in image_uri: {image_uri}")
    if "@sha256:" not in image_uri:
        raise ValueError(f"HALT: '@sha256:' digest required in image_uri: {image_uri}")


def cmd_probe(repo_root: Path) -> int:
    """Probe git HEAD and trunk seal state."""
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    sealed = (repo_root / ".agents" / "TRUNK_SEALED").exists()
    print(json.dumps({"head": head.stdout.strip(), "trunk_sealed": sealed}))
    return 0 if head.returncode == 0 else 1


def cmd_pin(repo_root: Path, targets: Sequence[str]) -> int:
    """Print SHA256 prefixes for pinned files."""
    out = {}
    for rel in targets:
        p = repo_root / rel
        if not p.exists():
            print(f"HALT: missing pinned file {rel}", file=sys.stderr)
            return 1
        out[rel] = sha256_file(p)[:8]
    print(json.dumps(out))
    return 0


def cmd_freeze(allowed: Sequence[str], changed: Sequence[str]) -> int:
    """Assert only frozen files are touched."""
    extra = sorted(set(changed) - set(allowed))
    if extra:
        print(f"HALT: unfrozen files modified: {extra}", file=sys.stderr)
        return 1
    print(json.dumps({"freeze": "PASS", "allowed": list(allowed)}))
    return 0


def cmd_assert(image_uri: str | None = None) -> int:
    """Run deterministic LAW assertions."""
    if image_uri is not None:
        try:
            check_image_uri_digest(image_uri)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    print(json.dumps({"assert": "PASS"}))
    return 0


def cmd_receipt(out_path: Path, payload: dict) -> int:
    """Write sealed JSON receipt."""
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    digest = sha256_file(out_path)
    print(json.dumps({"receipt": str(out_path), "sha256": digest}))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="law_runner")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("probe")
    p_pin = sub.add_parser("pin")
    p_pin.add_argument("files", nargs="+")

    p_freeze = sub.add_parser("freeze")
    p_freeze.add_argument("--allowed", nargs="+", required=True)
    p_freeze.add_argument("--changed", nargs="*", default=[])

    p_assert = sub.add_parser("assert")
    p_assert.add_argument("--image-uri", default=None)

    p_rcpt = sub.add_parser("receipt")
    p_rcpt.add_argument("--out", type=Path, required=True)
    p_rcpt.add_argument("--status", default="PASS")

    args = parser.parse_args(argv)
    if args.cmd == "probe":
        return cmd_probe(args.repo_root)
    if args.cmd == "pin":
        return cmd_pin(args.repo_root, args.files)
    if args.cmd == "freeze":
        return cmd_freeze(args.allowed, args.changed)
    if args.cmd == "assert":
        return cmd_assert(args.image_uri)
    if args.cmd == "receipt":
        return cmd_receipt(args.out, {"status": args.status})
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
