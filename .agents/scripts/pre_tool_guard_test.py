#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for Valve 0 PreToolUse Guard."""

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
GUARD_SCRIPT = REPO_ROOT / ".agents" / "scripts" / "pre_tool_guard.py"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / ".agents" / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / ".agents" / "scripts"))

import pre_tool_guard  # noqa: E402


class PreToolGuardTest(unittest.TestCase):
    """Hermetic unit tests verifying Valve 0 Trunk Protection Guard."""

    def _run_guard(self, payload: dict, env_override: dict = None) -> tuple[int, dict]:
        cmd = [sys.executable, str(GUARD_SCRIPT)]
        env = None
        if env_override:
            import os
            env = os.environ.copy()
            env.update(env_override)
        res = subprocess.run(
            cmd,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
        )
        out_json = json.loads(res.stdout.strip()) if res.stdout.strip() else {}
        return res.returncode, out_json

    def test_direct_trunk_write_to_services_is_denied(self):
        """Writing to services/ on trunk must return Exit 1 and deny."""
        payload = {
            "toolCall": {
                "name": "edit_file",
                "args": {
                    "Path": str(REPO_ROOT / "services" / "vqlake" / "whatsapp_daemon.py"),
                },
            }
        }
        ret, out = self._run_guard(payload)
        self.assertEqual(ret, 1)
        self.assertEqual(out.get("decision"), "deny")
        self.assertIn("Direct mutation of 'services/vqlake/whatsapp_daemon.py' on trunk is strictly prohibited", out.get("reason", ""))

    def test_direct_trunk_write_to_presubmit_is_denied(self):
        """Writing to PRESUBMIT.py on trunk must return Exit 1 and deny."""
        payload = {
            "toolCall": {
                "name": "write_file",
                "args": {
                    "Path": str(REPO_ROOT / "PRESUBMIT.py"),
                },
            }
        }
        ret, out = self._run_guard(payload)
        self.assertEqual(ret, 1)
        self.assertEqual(out.get("decision"), "deny")

    def test_citc_isolated_worktree_write_is_allowed(self):
        """Writing inside .citc/stream_<cl_id>/ must return Exit 0 and allow."""
        payload = {
            "toolCall": {
                "name": "edit_file",
                "args": {
                    "Path": str(REPO_ROOT / ".citc" / "stream_cl_123" / "services" / "vqlake" / "whatsapp_daemon.py"),
                },
            }
        }
        ret, out = self._run_guard(payload)
        self.assertEqual(ret, 0)
        self.assertEqual(out.get("decision"), "allow")

    def test_agents_metadata_write_is_allowed(self):
        """Writing inside .agents/ (handoff, sessions, CL metadata) must be allowed."""
        payload = {
            "toolCall": {
                "name": "write_file",
                "args": {
                    "Path": str(REPO_ROOT / ".agents" / "handoff.json"),
                },
            }
        }
        ret, out = self._run_guard(payload)
        self.assertEqual(ret, 0)
        self.assertEqual(out.get("decision"), "allow")

    def test_read_tool_is_unaffected(self):
        """Read-only tools (read_file with bounded range, run_command) are allowed through Valve 0."""
        payload = {
            "toolCall": {
                "name": "read_file",
                "args": {
                    "Path": str(REPO_ROOT / "services" / "vqlake" / "whatsapp_daemon.py"),
                    "StartLine": 1,
                    "EndLine": 50,
                },
            }
        }
        ret, out = self._run_guard(payload)
        self.assertEqual(ret, 0)
        self.assertEqual(out.get("decision"), "allow")

    def test_read_file_large_without_range_is_denied(self):
        """read_file on a >250 line file without StartLine/EndLine must return Exit 1 and deny."""
        with tempfile.TemporaryDirectory() as tmpdir:
            large_file = Path(tmpdir) / "large.py"
            large_file.write_text("\n".join(f"line {i}" for i in range(260)) + "\n")
            payload = {
                "toolCall": {
                    "name": "read_file",
                    "args": {
                        "Path": str(large_file),
                    },
                }
            }
            ret, out = self._run_guard(payload)
            self.assertEqual(ret, 1)
            self.assertEqual(out.get("decision"), "deny")
            self.assertIn("Token-bleed guard", out.get("reason", ""))

    def test_read_file_large_with_valid_range_is_allowed(self):
        """read_file on a >250 line file with StartLine=1, EndLine=100 must return Exit 0 and allow."""
        with tempfile.TemporaryDirectory() as tmpdir:
            large_file = Path(tmpdir) / "large.py"
            large_file.write_text("\n".join(f"line {i}" for i in range(260)) + "\n")
            payload = {
                "toolCall": {
                    "name": "read_file",
                    "args": {
                        "Path": str(large_file),
                        "StartLine": 1,
                        "EndLine": 100,
                    },
                }
            }
            ret, out = self._run_guard(payload)
            self.assertEqual(ret, 0)
            self.assertEqual(out.get("decision"), "allow")

    def test_read_file_small_without_range_is_allowed(self):
        """read_file on a <=250 line file without StartLine/EndLine must return Exit 0 and allow."""
        with tempfile.TemporaryDirectory() as tmpdir:
            small_file = Path(tmpdir) / "small.py"
            small_file.write_text("\n".join(f"line {i}" for i in range(50)) + "\n")
            payload = {
                "toolCall": {
                    "name": "read_file",
                    "args": {
                        "Path": str(small_file),
                    },
                }
            }
            ret, out = self._run_guard(payload)
            self.assertEqual(ret, 0)
            self.assertEqual(out.get("decision"), "allow")

    def test_bypass_with_env_flag(self):
        """PIPER_PERMIT_TRUNK_WRITE=1 permits emergency migrations."""
        payload = {
            "toolCall": {
                "name": "edit_file",
                "args": {
                    "Path": str(REPO_ROOT / "services" / "vqlake" / "whatsapp_daemon.py"),
                },
            }
        }
        ret, out = self._run_guard(payload, env_override={"PIPER_PERMIT_TRUNK_WRITE": "1"})
        self.assertEqual(ret, 0)
        self.assertEqual(out.get("decision"), "allow")

    def test_direct_trunk_write_to_subagents_is_denied(self):
        """Writing to .agents/subagents/ on trunk must return Exit 1 and deny."""
        payload = {
            "toolCall": {
                "name": "write_file",
                "args": {
                    "Path": str(REPO_ROOT / ".agents" / "subagents" / "fde-verifier.md"),
                },
            }
        }
        ret, out = self._run_guard(payload)
        self.assertEqual(ret, 1)
        self.assertEqual(out.get("decision"), "deny")
        self.assertIn(
            "Direct mutation of '.agents/subagents/fde-verifier.md' on trunk is strictly prohibited",
            out.get("reason", ""),
        )

    def test_direct_trunk_write_to_scripts_is_denied(self):
        """Writing to .agents/scripts/ on trunk must return Exit 1 and deny."""
        payload = {
            "toolCall": {
                "name": "edit_file",
                "args": {
                    "Path": str(REPO_ROOT / ".agents" / "scripts" / "pre_tool_guard.py"),
                },
            }
        }
        ret, out = self._run_guard(payload)
        self.assertEqual(ret, 1)
        self.assertEqual(out.get("decision"), "deny")
        self.assertIn(
            "Direct mutation of '.agents/scripts/pre_tool_guard.py' on trunk is strictly prohibited",
            out.get("reason", ""),
        )

    def test_citc_worktree_subagents_write_is_allowed(self):
        """Writing inside .citc/stream_cl_123/.agents/subagents/ must return Exit 0 and allow."""
        payload = {
            "toolCall": {
                "name": "write_file",
                "args": {
                    "Path": str(REPO_ROOT / ".citc" / "stream_cl_123" / ".agents" / "subagents" / "fde-verifier.md"),
                },
            }
        }
        ret, out = self._run_guard(payload)
        self.assertEqual(ret, 0)
        self.assertEqual(out.get("decision"), "allow")

    def test_run_command_cat_large_file_is_denied(self):
        """run_command with cat <large_file> (>250 lines) must return Exit 1 and deny."""
        with tempfile.TemporaryDirectory() as tmpdir:
            large_file = Path(tmpdir) / "large.py"
            large_file.write_text("\n".join(f"line {i}" for i in range(260)) + "\n")
            payload = {
                "toolCall": {
                    "name": "run_command",
                    "args": {
                        "CommandLine": f"cat {large_file}",
                    },
                }
            }
            ret, out = self._run_guard(payload)
            self.assertEqual(ret, 1)
            self.assertEqual(out.get("decision"), "deny")
            self.assertIn("Token-bleed guard", out.get("reason", ""))

    def test_run_command_cat_small_file_is_allowed(self):
        """run_command with cat <small_file> (<=250 lines) must return Exit 0 and allow."""
        with tempfile.TemporaryDirectory() as tmpdir:
            small_file = Path(tmpdir) / "small.py"
            small_file.write_text("\n".join(f"line {i}" for i in range(50)) + "\n")
            payload = {
                "toolCall": {
                    "name": "run_command",
                    "args": {
                        "CommandLine": f"cat {small_file}",
                    },
                }
            }
            ret, out = self._run_guard(payload)
            self.assertEqual(ret, 0)
            self.assertEqual(out.get("decision"), "allow")

    def test_run_command_cat_heredoc_is_allowed(self):
        """run_command with cat <<EOF heredoc must return Exit 0 and allow."""
        payload = {
            "toolCall": {
                "name": "run_command",
                "args": {
                    "CommandLine": "cat <<EOF > /tmp/heredoc_test.txt\nline 1\nline 2\nEOF",
                },
            }
        }
        ret, out = self._run_guard(payload)
        self.assertEqual(ret, 0)
        self.assertEqual(out.get("decision"), "allow")

    def test_run_command_cat_piped_to_head_is_allowed(self):
        """run_command with cat <large_file> | head must return Exit 0 and allow."""
        with tempfile.TemporaryDirectory() as tmpdir:
            large_file = Path(tmpdir) / "large.py"
            large_file.write_text("\n".join(f"line {i}" for i in range(260)) + "\n")
            payload = {
                "toolCall": {
                    "name": "run_command",
                    "args": {
                        "CommandLine": f"cat {large_file} | head -n 20",
                    },
                }
            }
            ret, out = self._run_guard(payload)
            self.assertEqual(ret, 0)
            self.assertEqual(out.get("decision"), "allow")

    def test_invoke_subagent_inherit_model_is_denied(self):
        """invoke_subagent with Model='inherit' must return Exit 1 and deny."""
        payload = {
            "toolCall": {
                "name": "invoke_subagent",
                "args": {
                    "TypeName": "self",
                    "Role": "Test Runner",
                    "Model": "inherit",
                    "Prompt": "Run tests",
                },
            }
        }
        ret, out = self._run_guard(payload)
        self.assertEqual(ret, 1)
        self.assertEqual(out.get("decision"), "deny")
        self.assertIn("SRE TOKEN INVARIANT BREACH", out.get("reason", ""))

    def test_invoke_subagent_missing_model_is_denied(self):
        """invoke_subagent without Model must return Exit 1 and deny."""
        payload = {
            "toolCall": {
                "name": "invoke_subagent",
                "args": {
                    "TypeName": "self",
                    "Role": "Test Runner",
                    "Prompt": "Run tests",
                },
            }
        }
        ret, out = self._run_guard(payload)
        self.assertEqual(ret, 1)
        self.assertEqual(out.get("decision"), "deny")
        self.assertIn("SRE TOKEN INVARIANT BREACH", out.get("reason", ""))

    def test_invoke_subagent_unknown_model_is_denied(self):
        """invoke_subagent with unknown Model must return Exit 1 and deny."""
        payload = {
            "toolCall": {
                "name": "invoke_subagent",
                "args": {
                    "TypeName": "self",
                    "Role": "Test Runner",
                    "Model": "unknown_model",
                    "Prompt": "Run tests",
                },
            }
        }
        ret, out = self._run_guard(payload)
        self.assertEqual(ret, 1)
        self.assertEqual(out.get("decision"), "deny")
        self.assertIn("Unknown model 'unknown_model'", out.get("reason", ""))

    def test_invoke_subagent_explicit_flash_models_are_allowed(self):
        """invoke_subagent with Model='flash_lite', 'flash', or 'pro' must return Exit 0 and allow."""
        for model in ("flash_lite", "flash", "pro"):
            payload = {
                "toolCall": {
                    "name": "invoke_subagent",
                    "args": {
                        "TypeName": "self",
                        "Role": "Worker",
                        "Model": model,
                        "Prompt": "Execute task",
                    },
                }
            }
            ret, out = self._run_guard(payload)
            self.assertEqual(ret, 0)
            self.assertEqual(out.get("decision"), "allow")

    def test_deny_dispatches_slack_alert(self):
        """Denied invariants must invoke production.slack_notifier.send_slack_alert."""
        payload = {
            "toolCall": {
                "name": "edit_file",
                "args": {
                    "Path": str(REPO_ROOT / "services" / "vqlake" / "whatsapp_daemon.py"),
                },
            }
        }
        stdout_buf = io.StringIO()
        with (
            mock.patch("production.slack_notifier.send_slack_alert", return_value=True) as mock_alert,
            mock.patch("sys.stdin", io.StringIO(json.dumps(payload))),
            contextlib.redirect_stdout(stdout_buf),
        ):
            ret = pre_tool_guard.main()

        self.assertEqual(ret, 1)
        out = json.loads(stdout_buf.getvalue().strip())
        self.assertEqual(out.get("decision"), "deny")
        mock_alert.assert_called_once()
        kwargs = mock_alert.call_args.kwargs
        self.assertEqual(kwargs["title"], "PreToolUse Invariant Intercept")
        self.assertEqual(kwargs["severity"], "WARNING")
        self.assertEqual(kwargs["canonical_pillar"], "Pillar 4 (Critique OWNERS & Binary Access Control)")
        self.assertIn("edit_file", kwargs["message"])
        self.assertIn("services/vqlake/whatsapp_daemon.py", kwargs["message"])

    def test_deny_survives_slack_alert_failure(self):
        """Network or Slack exceptions must never fail or crash the PreToolUse guard."""
        payload = {
            "toolCall": {
                "name": "invoke_subagent",
                "args": {
                    "TypeName": "self",
                    "Role": "Worker",
                    "Model": "inherit",
                    "Prompt": "Run",
                },
            }
        }
        stdout_buf = io.StringIO()
        with (
            mock.patch("production.slack_notifier.send_slack_alert", side_effect=RuntimeError("network down")) as mock_alert,
            mock.patch("sys.stdin", io.StringIO(json.dumps(payload))),
            contextlib.redirect_stdout(stdout_buf),
        ):
            ret = pre_tool_guard.main()

        self.assertEqual(ret, 1)
        out = json.loads(stdout_buf.getvalue().strip())
        self.assertEqual(out.get("decision"), "deny")
        mock_alert.assert_called_once()
        self.assertIn("tool-call", mock_alert.call_args.kwargs["message"])


if __name__ == "__main__":
    unittest.main()
