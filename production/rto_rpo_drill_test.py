"""Unit test battery for production.rto_rpo_drill (Pillar 19)."""

from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import time
import unittest

from production.rto_rpo_drill import (
    RtoRpoSpec,
    atomic_write,
    compute_sha256,
    main,
    run_rto_rpo_drill,
)


class TestRtoRpoDrill(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.test_dir = Path(self.temp_dir.name)
        self.state_file = self.test_dir / "ledger.state"
        self.state_file.write_bytes(b"DATA_POINT_INITIAL_LEDGER_STATE_1234567890")
        self.now_utc = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
        self.checkpoint_utc = datetime(2026, 11, 28, 11, 58, 0, tzinfo=timezone.utc)  # 120s ago

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_atomic_write_and_sha256(self):
        target = self.test_dir / "atomic.dat"
        payload = b"ATOMIC_TEST_PAYLOAD"
        atomic_write(target, payload)
        self.assertTrue(target.is_file())
        self.assertEqual(target.read_bytes(), payload)
        h = compute_sha256(target)
        self.assertEqual(len(h), 64)

    def test_rto_rpo_drill_exit_0(self):
        spec = RtoRpoSpec(
            source_state_file=str(self.state_file),
            max_rto_ms=1000.0,
            max_rpo_seconds=300.0,
            last_checkpoint_utc=self.checkpoint_utc,
        )
        receipt = run_rto_rpo_drill(spec, now_utc=self.now_utc)
        self.assertTrue(receipt.passed)
        self.assertEqual(receipt.exit_code, 0)
        self.assertEqual(receipt.decision, "RTO_RPO_COMPLIANT")
        self.assertEqual(receipt.data_loss_seconds, 120.0)
        self.assertEqual(receipt.source_sha256, receipt.restored_sha256)

    def test_rto_rpo_drill_with_replay_log_exit_0(self):
        log_file = self.test_dir / "events.log"
        log_file.write_text("EVENT_1\nEVENT_2\nEVENT_3\n", encoding="utf-8")
        spec = RtoRpoSpec(
            source_state_file=str(self.state_file),
            max_rto_ms=1000.0,
            max_rpo_seconds=300.0,
            last_checkpoint_utc=self.checkpoint_utc,
            replay_event_log_file=str(log_file),
        )
        receipt = run_rto_rpo_drill(spec, now_utc=self.now_utc)
        self.assertTrue(receipt.passed)
        self.assertEqual(receipt.exit_code, 0)
        self.assertEqual(receipt.replayed_events_count, 3)

    def test_rto_rpo_drill_rpo_breach_exit_1(self):
        # 120s data loss > 60s max allowed RPO
        spec = RtoRpoSpec(
            source_state_file=str(self.state_file),
            max_rto_ms=1000.0,
            max_rpo_seconds=60.0,
            last_checkpoint_utc=self.checkpoint_utc,
        )
        receipt = run_rto_rpo_drill(spec, now_utc=self.now_utc)
        self.assertFalse(receipt.passed)
        self.assertEqual(receipt.exit_code, 1)
        self.assertEqual(receipt.decision, "RTO_RPO_BREACH")
        self.assertTrue(any("RPO breach" in v for v in receipt.violations))

    def test_rto_rpo_drill_rto_breach_exit_1(self):
        # 0.000001 ms threshold triggers RTO breach
        spec = RtoRpoSpec(
            source_state_file=str(self.state_file),
            max_rto_ms=0.000001,
            max_rpo_seconds=300.0,
            last_checkpoint_utc=self.checkpoint_utc,
        )
        receipt = run_rto_rpo_drill(spec, now_utc=self.now_utc)
        self.assertFalse(receipt.passed)
        self.assertEqual(receipt.exit_code, 1)
        self.assertEqual(receipt.decision, "RTO_RPO_BREACH")
        self.assertTrue(any("RTO breach" in v for v in receipt.violations))

    def test_rto_rpo_drill_missing_source_exit_2(self):
        spec = RtoRpoSpec(
            source_state_file=str(self.test_dir / "nonexistent.dat"),
            max_rto_ms=500.0,
            max_rpo_seconds=300.0,
            last_checkpoint_utc=self.checkpoint_utc,
        )
        receipt = run_rto_rpo_drill(spec, now_utc=self.now_utc)
        self.assertFalse(receipt.passed)
        self.assertEqual(receipt.exit_code, 2)
        self.assertEqual(receipt.decision, "FILE_NOT_FOUND")

    def test_rto_rpo_drill_clock_skew_exit_2(self):
        # now_utc is before checkpoint
        future_cp = datetime(2026, 11, 28, 12, 10, 0, tzinfo=timezone.utc)
        spec = RtoRpoSpec(
            source_state_file=str(self.state_file),
            max_rto_ms=500.0,
            max_rpo_seconds=300.0,
            last_checkpoint_utc=future_cp,
        )
        receipt = run_rto_rpo_drill(spec, now_utc=self.now_utc)
        self.assertFalse(receipt.passed)
        self.assertEqual(receipt.exit_code, 2)
        self.assertEqual(receipt.decision, "INVALID_TIMESTAMP")

    def test_cli_exit_0_exit_1_exit_2(self):
        # Exit 0
        code_0 = main([
            "--source-file", str(self.state_file),
            "--max-rto-ms", "1000.0",
            "--max-rpo-seconds", "300.0",
            "--last-checkpoint", "2026-11-28T11:58:00+00:00",
            "--now", "2026-11-28T12:00:00+00:00",
        ])
        self.assertEqual(code_0, 0)

        # Exit 1 (RPO breach)
        code_1 = main([
            "--source-file", str(self.state_file),
            "--max-rto-ms", "1000.0",
            "--max-rpo-seconds", "10.0",
            "--last-checkpoint", "2026-11-28T11:58:00+00:00",
            "--now", "2026-11-28T12:00:00+00:00",
        ])
        self.assertEqual(code_1, 1)

        # Exit 2 (Missing file)
        code_2 = main([
            "--source-file", "/nonexistent/source.dat",
            "--last-checkpoint", "2026-11-28T11:58:00+00:00",
        ])
        self.assertEqual(code_2, 2)


if __name__ == "__main__":
    unittest.main()
