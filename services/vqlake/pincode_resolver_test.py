#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Offline hermetic tests for services/vqlake/pincode_resolver.py."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.vqlake.pincode_resolver import PincodeResolver


class TestPincodeResolverDirectory(unittest.TestCase):
    """Hermetic (--disable-socket) TDD suite for SQLite-backed PincodeResolver."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "pincode_directory.db"

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_resolve_500088_from_sqlite_cache_under_5ms_zero_network(self) -> None:
        """Positive (Exit 0): PincodeResolver.resolve('500088') returns {area, city, district, state} in <5ms offline."""
        # Pre-warm seed into SQLite cache, then time cold/warm resolution with urlopen blocked
        PincodeResolver.ensure_directory_seeded(db_path=self.db_path)

        with patch("urllib.request.urlopen", side_effect=AssertionError("Network call forbidden")):
            t0 = time.perf_counter()
            res = PincodeResolver.resolve("500088", db_path=self.db_path)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

        self.assertEqual(res["exit_code"], 0)
        self.assertFalse(res["hold"])
        self.assertEqual(res["pincode"], "500088")
        self.assertEqual(res["state"], "Telangana")
        self.assertEqual(res["state_code"], "36")
        self.assertEqual(res["tax_type"], "IGST")
        self.assertTrue(res["area"])
        self.assertEqual(res["city"], "Hyderabad")
        self.assertTrue(res["district"])
        self.assertEqual(res["source"], "sqlite_cache")
        self.assertLess(elapsed_ms, 5.0)

        # Verify SQLite table pincode_directory exists and holds 500088
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT pincode, area, city, district, state FROM pincode_directory WHERE pincode = ?",
                ("500088",),
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "500088")
        self.assertEqual(row[4], "Telangana")

    def test_reverse_lookup_okhla_phase_ii_returns_up_to_3_deterministic_candidates(self) -> None:
        """Positive (Exit 0): reverse_lookup(area='Okhla Phase II', city='New Delhi') returns <=3 candidates."""
        r1 = PincodeResolver.reverse_lookup(
            area="Okhla Phase II",
            city="New Delhi",
            db_path=self.db_path,
        )
        r2 = PincodeResolver.reverse_lookup(
            area="Okhla Phase II",
            city="New Delhi",
            db_path=self.db_path,
        )
        self.assertEqual(r1, r2)
        self.assertGreaterEqual(len(r1), 1)
        self.assertLessEqual(len(r1), 3)
        self.assertEqual(r1[0]["pincode"], "110020")
        self.assertEqual(r1[0]["state"], "Delhi")
        self.assertEqual(r1[0]["state_code"], "07")
        pincodes = [c["pincode"] for c in r1]
        self.assertEqual(len(pincodes), len(set(pincodes)))

    def test_unknown_pincode_returns_deterministic_exit_1_hold_signal(self) -> None:
        """Negative (Exit 1): Unknown pincode returns deterministic Exit 1 hold signal."""
        res = PincodeResolver.resolve("999999", db_path=self.db_path)
        self.assertEqual(res["exit_code"], 1)
        self.assertTrue(res["hold"])
        self.assertEqual(res["status"], "HELD")
        self.assertEqual(res["state"], "Unknown")
        self.assertEqual(res["state_code"], "00")
        self.assertEqual(res["confidence"], 0.0)

    def test_cli_exit_codes_for_known_and_unknown_pincode(self) -> None:
        """CLI returns Exit 0 for 500088 and Exit 1 for unknown 999999."""
        script = str(REPO_ROOT / "services" / "vqlake" / "pincode_resolver.py")
        ok_proc = subprocess.run(
            [sys.executable, script, "--pincode", "500088", "--db-path", str(self.db_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(ok_proc.returncode, 0, msg=ok_proc.stderr)
        ok_payload = json.loads(ok_proc.stdout)
        self.assertEqual(ok_payload["state"], "Telangana")
        self.assertEqual(ok_payload["exit_code"], 0)

        bad_proc = subprocess.run(
            [sys.executable, script, "--pincode", "999999", "--db-path", str(self.db_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(bad_proc.returncode, 1)
        bad_payload = json.loads(bad_proc.stdout)
        self.assertEqual(bad_payload["exit_code"], 1)
        self.assertTrue(bad_payload["hold"])


if __name__ == "__main__":
    unittest.main()
