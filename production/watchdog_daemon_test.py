import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from production import watchdog_daemon


class WatchdogDaemonTest(unittest.TestCase):
    def test_quarantined_halts_without_spawning_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".citc").mkdir()
            (root / ".citc" / "healer_quarantine.json").write_text('{"quarantined": true}')
            with mock.patch.object(watchdog_daemon, "_shout_slack_and_osascript") as shout, \
                 mock.patch("subprocess.run") as sub_run:
                rc = watchdog_daemon.run_watchdog_cycle(root)
                self.assertEqual(rc, 1)
                shout.assert_called_once()
                sub_run.assert_not_called()

    def test_healthy_cycle_returns_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ok_proc = mock.Mock(returncode=0, stdout="abc123\trefs/heads/main\n", stderr="")
            with mock.patch("subprocess.run", return_value=ok_proc) as sub_run:
                rc = watchdog_daemon.run_watchdog_cycle(root)
                self.assertEqual(rc, 0)
                # Ensure PYTHONPATH includes repo root for forensic_gate.py & PRESUBMIT.py
                py_calls = [c for c in sub_run.call_args_list if "forensic_gate.py" in str(c.args[0])]
                self.assertEqual(len(py_calls), 1)
                self.assertIn(str(root), py_calls[0].kwargs.get("env", {}).get("PYTHONPATH", ""))

    def test_autonomous_pipeline_wires_error_budget_kythe_canary_rollout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = watchdog_daemon.run_autonomous_pipeline(root, target_file="production/watchdog_daemon.py")
            self.assertIn("error_budget", result)
            self.assertIn("kythe_blast_radius", result)
            self.assertIn("canary_metrics", result)
            self.assertIn("progressive_rollout", result)


if __name__ == "__main__":
    unittest.main()
