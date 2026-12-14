"""Deterministic artifact, symlink, lock, quarantine, and PII scrubbing gates."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Dict, Iterator, List, Union

EXEMPT_ZERO_BYTE_NAMES = frozenset({"__init__.py", ".gitkeep"})

_PII_PATTERNS = (
    re.compile(r"\bxox[bp]-[A-Za-z0-9-]+\b"),
    re.compile(r"\bAKIA[0-9A-Z]{8,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{12,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{12,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    re.compile(r"(?<!\d)(?:\+\d{1,3}[-.\s]?)?(?:\d{10}|\d{3}[-.\s]\d{3}[-.\s]\d{4})(?!\d)"),
)


def check_zero_byte_artifacts(paths: List[Union[str, Path]]) -> List[str]:
    """Fail-closed check returning issues for missing or 0-byte non-exempt artifacts."""
    issues: List[str] = []
    for raw_path in paths:
        p = Path(raw_path)
        if p.name in EXEMPT_ZERO_BYTE_NAMES:
            continue
        if p.is_dir() and not p.is_symlink():
            continue
        try:
            st = os.stat(p)
        except OSError as exc:
            issues.append(f"ZERO_BYTE_GATE_UNREADABLE: {p} ({exc})")
            continue
        if st.st_size == 0:
            issues.append(f"ZERO_BYTE_ARTIFACT: {p} (st_size=0)")
    return issues


def check_broken_symlinks(root: Union[str, Path]) -> List[str]:
    """Fail-closed check returning issues for any broken/dead symlinks under root."""
    root_path = Path(root)
    if os.path.islink(root_path) and not os.path.exists(root_path):
        return [f"BROKEN_SYMLINK: {root_path}"]
    if not os.path.exists(root_path):
        return [f"SYMLINK_GATE_MISSING_ROOT: {root_path}"]

    issues: List[str] = []
    for dirpath, dirnames, filenames in os.walk(root_path, followlinks=False):
        for name in sorted(dirnames) + sorted(filenames):
            candidate = os.path.join(dirpath, name)
            if os.path.islink(candidate) and not os.path.exists(candidate):
                issues.append(f"BROKEN_SYMLINK: {candidate}")
    return issues


def _sha256_or_missing(path: Path) -> str:
    if not path.is_file():
        return "MISSING"
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def emit_gate_receipt(
    file_path: Union[str, Path],
    exit_code: int,
    out_path: Union[str, Path],
) -> Dict[str, Union[str, int]]:
    """Computes SHA-256 + UTC ISO-8601 timestamp and writes JSON receipt atomically."""
    target = Path(file_path)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    receipt: Dict[str, Union[str, int]] = {
        "file": str(target),
        "hash": _sha256_or_missing(target),
        "exit_code": int(exit_code),
        "timestamp_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    tmp_name: str = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=out.parent, prefix=f".{out.name}.", delete=False
        ) as tmp:
            tmp_name = tmp.name
            json.dump(receipt, tmp, indent=2, sort_keys=True)
            tmp.write("\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_name, out)
    except Exception:
        if tmp_name and os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return receipt


@contextmanager
def single_writer_lock(lock_path: Union[str, Path]) -> Iterator[None]:
    """Non-blocking exclusive POSIX advisory lock raising BlockingIOError on contention."""
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        os.close(fd)
        raise
    try:
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def quarantine_artifact(
    file_path: Union[str, Path],
    quarantine_dir: Union[str, Path] = ".quarantine",
) -> Path:
    """Atomically moves failed/corrupt artifact via os.replace into quarantine_dir."""
    src = Path(file_path)
    if not src.exists() and not os.path.islink(src):
        raise FileNotFoundError(f"Artifact not found for quarantine: {src}")
    q_dir = Path(quarantine_dir)
    q_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    dest = q_dir / f"{ts}_{src.name}"
    os.replace(src, dest)
    return dest


def scrub_pii(text: str) -> str:
    """Redacts Slack/AWS/GCP/GitHub/OpenAI keys, emails, and 10-digit phones."""
    redacted = text
    for pattern in _PII_PATTERNS:
        redacted = pattern.sub("[REDACTED]", redacted)
    return redacted
