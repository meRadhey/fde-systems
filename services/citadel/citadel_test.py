"""Hermetic scaffold tests for //services/citadel."""

from pathlib import Path


def test_citadel_parity_files_exist() -> None:
    root = Path(__file__).resolve().parent
    required = [
        "BUILD.bazel",
        "OWNERS",
        "AGENTS.md",
        "GEMINI.md",
        "CONTEXT.md",
        "slo.json",
        "citadel_test.py",
    ]
    for name in required:
        assert (root / name).is_file(), f"Missing parity file: {name}"
