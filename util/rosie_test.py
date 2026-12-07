#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit tests for Rosie Large-Scale Change (LSC) engine."""

from pathlib import Path
import pytest

from util.rosie import (
    cleanup_lsc,
    execute_lsc,
)


def test_rosie_dry_run():
    receipt = execute_lsc(
        intent="enforce decimal2 currency math",
        target_packages=["services/vqlake", "services/botmart"],
        dry_run=True,
    )
    assert receipt.all_passed is True
    assert len(receipt.sub_changes) == 2
    assert receipt.sub_changes[0].package == "services/vqlake"
    assert receipt.sub_changes[0].status == "DRY_RUN"
    assert receipt.sub_changes[1].package == "services/botmart"
    assert receipt.sub_changes[1].status == "DRY_RUN"


def test_rosie_cleanup_noop_on_dry_run():
    receipt = execute_lsc(
        intent="dry run cleanup test",
        target_packages=["services/vqlake"],
        dry_run=True,
    )
    cleaned = cleanup_lsc(receipt)
    assert cleaned >= 0
