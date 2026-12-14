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

_p = Path(__file__).resolve()
WORKTREE_ROOT = _p.parents[2]
REPO_ROOT = _p.parents[4] if _p.parents[2].name.startswith("stream_") else _p.parents[2]
GUARD_SCRIPT = WORKTREE_ROOT / ".agents" / "scripts" / "pre_tool_guard.py"
if str(WORKTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKTREE_ROOT))
if str(WORKTREE_ROOT / ".agents" / "scripts") not in sys.path:
    sys.path.insert(0, str(WORKTREE_ROOT / ".agents" / "scripts"))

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
        import os
        import shutil
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            (tmp_root / ".agents" / "scripts").mkdir(parents=True)
            (tmp_root / ".citc").mkdir(parents=True)
            guard_copy = tmp_root / ".agents" / "scripts" / "pre_tool_guard.py"
            shutil.copy2(GUARD_SCRIPT, guard_copy)
            (tmp_root / ".citc" / "active_session.json").write_text(
                json.dumps({"cl_id": "CL_123", "unlock_metadata": "POSTMORTEM-20261206"})
            )
            (tmp_root / ".citc" / "read_receipts.jsonl").write_text(
                json.dumps({"target_file": "services/vqlake/whatsapp_daemon.py"}) + "\n"
            )
            payload = {
                "toolCall": {
                    "name": "edit_file",
                    "args": {
                        "Path": str(tmp_root / ".citc" / "stream_cl_123" / "services" / "vqlake" / "whatsapp_daemon.py"),
                    },
                }
            }
            res = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env={**os.environ, "FDE_AGENT_ROLE": "builder"},
            )
            out = json.loads(res.stdout.strip()) if res.stdout.strip() else {}
            self.assertEqual(res.returncode, 0, f"stderr={res.stderr} stdout={res.stdout}")
            self.assertEqual(out.get("decision"), "allow")

    def test_target_file_read_receipt_and_stream_deny_audit(self):
        """read_file with TargetFile records .citc/read_receipts.jsonl and stream_* deny emits audit."""
        import os
        import shutil
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            (tmp_root / ".agents" / "scripts").mkdir(parents=True)
            (tmp_root / ".citc").mkdir(parents=True)
            target_file = tmp_root / "services" / "vqlake" / "whatsapp_daemon.py"
            target_file.parent.mkdir(parents=True)
            target_file.write_text("print('ok')\n")
            guard_copy = tmp_root / ".agents" / "scripts" / "pre_tool_guard.py"
            shutil.copy2(GUARD_SCRIPT, guard_copy)

            # 1. read_file with TargetFile must record .citc/read_receipts.jsonl
            read_payload = {
                "toolCall": {
                    "name": "read_file",
                    "args": {
                        "TargetFile": str(target_file),
                        "StartLine": 1,
                        "EndLine": 1,
                    },
                }
            }
            res_read = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps(read_payload),
                capture_output=True,
                text=True,
                env={**os.environ, "PYTHONPATH": str(WORKTREE_ROOT)},
            )
            self.assertEqual(res_read.returncode, 0, f"stderr={res_read.stderr}")
            receipts = (tmp_root / ".citc" / "read_receipts.jsonl").read_text()
            self.assertIn("services/vqlake/whatsapp_daemon.py", receipts)

            # 1b. read_file on .citc/stream_*/ path must record worktree-relative receipt in <worktree>/.citc/read_receipts.jsonl
            wt_root = tmp_root / ".citc" / "stream_cl_123"
            wt_target = wt_root / "services" / "vqlake" / "whatsapp_daemon.py"
            wt_target.parent.mkdir(parents=True)
            wt_target.write_text("print('wt ok')\n", encoding="utf-8")
            wt_read_payload = {
                "toolCall": {
                    "name": "read_file",
                    "args": {
                        "Path": str(wt_target),
                        "StartLine": 1,
                        "EndLine": 1,
                    },
                }
            }
            res_wt_read = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps(wt_read_payload),
                capture_output=True,
                text=True,
                env={**os.environ, "PYTHONPATH": str(WORKTREE_ROOT)},
            )
            self.assertEqual(res_wt_read.returncode, 0, f"stderr={res_wt_read.stderr}")
            wt_receipts_path = wt_root / ".citc" / "read_receipts.jsonl"
            self.assertTrue(wt_receipts_path.exists(), "Expected <worktree>/.citc/read_receipts.jsonl to be created")
            wt_records = [json.loads(ln) for ln in wt_receipts_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertTrue(
                any(r.get("target_file") == "services/vqlake/whatsapp_daemon.py" for r in wt_records),
                f"Expected worktree-relative receipt in {wt_records}",
            )

            # 2. stream_* denial must emit to .citc/pre_tool_guard_audit.jsonl via _emit_deny
            (tmp_root / ".citc" / "intent_lock.json").write_text(
                json.dumps({"intent_id": "intent_123"}),
                encoding="utf-8",
            )
            deny_payload = {
                "toolCall": {
                    "name": "edit_file",
                    "args": {
                        "Path": str(tmp_root / ".citc" / "stream_cl_123" / "production" / "gate_runner.py"),
                    },
                }
            }
            res_deny = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps(deny_payload),
                capture_output=True,
                text=True,
                env={**os.environ, "PYTHONPATH": str(WORKTREE_ROOT), "FDE_AGENT_ROLE": "builder"},
            )
            self.assertEqual(res_deny.returncode, 1)
            deny_out = json.loads(res_deny.stdout.strip())
            self.assertEqual(deny_out.get("decision"), "deny")
            self.assertIn("CONTROL_PLANE_FREEZE", deny_out.get("reason", ""))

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
        """PIPER_PERMIT_TRUNK_WRITE=1 is strictly blocked (no unauthenticated bypass)."""
        payload = {
            "toolCall": {
                "name": "edit_file",
                "args": {
                    "Path": str(REPO_ROOT / "services" / "vqlake" / "whatsapp_daemon.py"),
                },
            }
        }
        ret, out = self._run_guard(payload, env_override={"PIPER_PERMIT_TRUNK_WRITE": "1"})
        self.assertEqual(ret, 1)
        self.assertEqual(out.get("decision"), "deny")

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
        import os
        import shutil
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            (tmp_root / ".agents" / "scripts").mkdir(parents=True)
            (tmp_root / ".citc").mkdir(parents=True)
            guard_copy = tmp_root / ".agents" / "scripts" / "pre_tool_guard.py"
            shutil.copy2(GUARD_SCRIPT, guard_copy)
            (tmp_root / ".citc" / "active_session.json").write_text(
                json.dumps({"cl_id": "CL_123", "unlock_metadata": "POSTMORTEM-20261206"})
            )
            (tmp_root / ".citc" / "read_receipts.jsonl").write_text(
                json.dumps({"target_file": ".agents/subagents/fde-verifier.md"}) + "\n"
            )
            payload = {
                "toolCall": {
                    "name": "write_file",
                    "args": {
                        "Path": str(tmp_root / ".citc" / "stream_cl_123" / ".agents" / "subagents" / "fde-verifier.md"),
                    },
                }
            }
            res = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env={**os.environ, "FDE_AGENT_ROLE": "builder"},
            )
            out = json.loads(res.stdout.strip()) if res.stdout.strip() else {}
            self.assertEqual(res.returncode, 0, f"stderr={res.stderr} stdout={res.stdout}")
            self.assertEqual(out.get("decision"), "allow")

    def test_target_file_read_receipt_and_stream_deny_audit(self):
        """read_file with TargetFile records .citc/read_receipts.jsonl and stream_* deny emits audit."""
        import os
        import shutil
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            (tmp_root / ".agents" / "scripts").mkdir(parents=True)
            (tmp_root / ".citc").mkdir(parents=True)
            target_file = tmp_root / "services" / "vqlake" / "whatsapp_daemon.py"
            target_file.parent.mkdir(parents=True)
            target_file.write_text("print('ok')\n")
            guard_copy = tmp_root / ".agents" / "scripts" / "pre_tool_guard.py"
            shutil.copy2(GUARD_SCRIPT, guard_copy)

            # 1. read_file with TargetFile must record .citc/read_receipts.jsonl
            read_payload = {
                "toolCall": {
                    "name": "read_file",
                    "args": {
                        "TargetFile": str(target_file),
                        "StartLine": 1,
                        "EndLine": 1,
                    },
                }
            }
            res_read = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps(read_payload),
                capture_output=True,
                text=True,
                env={**os.environ, "PYTHONPATH": str(WORKTREE_ROOT)},
            )
            self.assertEqual(res_read.returncode, 0, f"stderr={res_read.stderr}")
            receipts = (tmp_root / ".citc" / "read_receipts.jsonl").read_text()
            self.assertIn("services/vqlake/whatsapp_daemon.py", receipts)

            # 1b. read_file on .citc/stream_*/ path must record worktree-relative receipt in <worktree>/.citc/read_receipts.jsonl
            wt_root = tmp_root / ".citc" / "stream_cl_123"
            wt_target = wt_root / "services" / "vqlake" / "whatsapp_daemon.py"
            wt_target.parent.mkdir(parents=True)
            wt_target.write_text("print('wt ok')\n", encoding="utf-8")
            wt_read_payload = {
                "toolCall": {
                    "name": "read_file",
                    "args": {
                        "Path": str(wt_target),
                        "StartLine": 1,
                        "EndLine": 1,
                    },
                }
            }
            res_wt_read = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps(wt_read_payload),
                capture_output=True,
                text=True,
                env={**os.environ, "PYTHONPATH": str(WORKTREE_ROOT)},
            )
            self.assertEqual(res_wt_read.returncode, 0, f"stderr={res_wt_read.stderr}")
            wt_receipts_path = wt_root / ".citc" / "read_receipts.jsonl"
            self.assertTrue(wt_receipts_path.exists(), "Expected <worktree>/.citc/read_receipts.jsonl to be created")
            wt_records = [json.loads(ln) for ln in wt_receipts_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertTrue(
                any(r.get("target_file") == "services/vqlake/whatsapp_daemon.py" for r in wt_records),
                f"Expected worktree-relative receipt in {wt_records}",
            )

            # 2. stream_* denial must emit to .citc/pre_tool_guard_audit.jsonl via _emit_deny
            (tmp_root / ".citc" / "intent_lock.json").write_text(
                json.dumps({"intent_id": "intent_123"}),
                encoding="utf-8",
            )
            deny_payload = {
                "toolCall": {
                    "name": "edit_file",
                    "args": {
                        "Path": str(tmp_root / ".citc" / "stream_cl_123" / "production" / "gate_runner.py"),
                    },
                }
            }
            res_deny = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps(deny_payload),
                capture_output=True,
                text=True,
                env={**os.environ, "PYTHONPATH": str(WORKTREE_ROOT), "FDE_AGENT_ROLE": "builder"},
            )
            self.assertEqual(res_deny.returncode, 1)
            deny_out = json.loads(res_deny.stdout.strip())
            self.assertEqual(deny_out.get("decision"), "deny")
            self.assertIn("CONTROL_PLANE_FREEZE", deny_out.get("reason", ""))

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

    def test_invoke_subagent_researcher_and_verifier_require_flash_lite(self):
        """TypeName in {'researcher', 'verifier'} must allow Model='flash_lite' and deny any other model."""
        for subagent_type in ("researcher", "verifier"):
            allow_payload = {
                "toolCall": {
                    "name": "invoke_subagent",
                    "args": {
                        "TypeName": subagent_type,
                        "Role": subagent_type.title(),
                        "Model": "flash_lite",
                        "Prompt": "Inspect repo",
                    },
                }
            }
            ret, out = self._run_guard(allow_payload)
            self.assertEqual(ret, 0, f"{subagent_type} with flash_lite should be allowed: {out}")
            self.assertEqual(out.get("decision"), "allow")

            for bad_model in ("flash", "pro", "inherit", ""):
                args = {
                    "TypeName": subagent_type,
                    "Role": subagent_type.title(),
                    "Prompt": "Inspect repo",
                }
                if bad_model:
                    args["Model"] = bad_model
                deny_payload = {
                    "toolCall": {
                        "name": "invoke_subagent",
                        "args": args,
                    }
                }
                ret, out = self._run_guard(deny_payload)
                self.assertEqual(ret, 1, f"{subagent_type} with {bad_model!r} must be denied")
                self.assertEqual(out.get("decision"), "deny")
                self.assertIn("SRE TOKEN INVARIANT BREACH", out.get("reason", ""))

    def test_invoke_subagent_builder_requires_flash(self):
        """TypeName=='builder' must allow Model='flash' (when ground truth exists) and deny any other model."""
        import os
        import shutil
        from util.sniper import REQUIRED_GROUND_TRUTH_FILES

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            (tmp_root / ".agents" / "scripts").mkdir(parents=True)
            guard_copy = tmp_root / ".agents" / "scripts" / "pre_tool_guard.py"
            shutil.copy2(GUARD_SCRIPT, guard_copy)
            for rel_file in REQUIRED_GROUND_TRUTH_FILES:
                target = tmp_root / rel_file
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("{}\n" if rel_file.endswith(".json") else "", encoding="utf-8")

            env = {**os.environ, "PYTHONPATH": str(WORKTREE_ROOT)}
            allow_payload = {
                "toolCall": {
                    "name": "invoke_subagent",
                    "args": {
                        "TypeName": "builder",
                        "Role": "Builder",
                        "Model": "flash",
                        "Prompt": "Implement change",
                    },
                }
            }
            res = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps(allow_payload),
                capture_output=True,
                text=True,
                env=env,
            )
            out = json.loads(res.stdout.strip()) if res.stdout.strip() else {}
            self.assertEqual(res.returncode, 0, f"builder with flash must be allowed: {res.stderr}")
            self.assertEqual(out.get("decision"), "allow")

            for bad_model in ("flash_lite", "pro", "inherit", ""):
                args = {
                    "TypeName": "builder",
                    "Role": "Builder",
                    "Prompt": "Implement change",
                }
                if bad_model:
                    args["Model"] = bad_model
                deny_payload = {
                    "toolCall": {
                        "name": "invoke_subagent",
                        "args": args,
                    }
                }
                res = subprocess.run(
                    [sys.executable, str(guard_copy)],
                    input=json.dumps(deny_payload),
                    capture_output=True,
                    text=True,
                    env=env,
                )
                out = json.loads(res.stdout.strip()) if res.stdout.strip() else {}
                self.assertEqual(res.returncode, 1, f"builder with {bad_model!r} must be denied")
                self.assertEqual(out.get("decision"), "deny")
                self.assertIn("SRE TOKEN INVARIANT BREACH", out.get("reason", ""))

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

    def test_deny_emits_actionable_stderr_for_trunk_vs_worktree(self):
        """Direct trunk edit DENY must emit actionable worktree vs trunk path on stderr."""
        payload = {
            "toolCall": {
                "name": "edit_file",
                "args": {"Path": str(REPO_ROOT / "services" / "vqlake" / "whatsapp_daemon.py")},
            }
        }
        res = subprocess.run(
            [sys.executable, str(GUARD_SCRIPT)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn("services/vqlake/whatsapp_daemon.py", res.stderr)
        self.assertIn(".citc/stream_", res.stderr)

    def test_deny_emits_actionable_stderr_for_missing_read_receipt(self):
        """Missing read receipt DENY must emit actionable read_file guidance on stderr."""
        import os
        import shutil
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            (tmp_root / ".agents" / "scripts").mkdir(parents=True)
            (tmp_root / ".citc").mkdir(parents=True)
            guard_copy = tmp_root / ".agents" / "scripts" / "pre_tool_guard.py"
            shutil.copy2(GUARD_SCRIPT, guard_copy)
            target = tmp_root / "services" / "vqlake" / "whatsapp_daemon.py"
            target.parent.mkdir(parents=True)
            target.write_text("print('trunk')\n", encoding="utf-8")
            (tmp_root / ".citc" / "read_receipts.jsonl").write_text("", encoding="utf-8")
            (tmp_root / ".citc" / "active_session.json").write_text(
                json.dumps({"cl_id": "CL_123", "unlock_metadata": "ROI:4h/1h"}), encoding="utf-8"
            )
            payload = {
                "toolCall": {
                    "name": "edit_file",
                    "args": {"Path": str(tmp_root / ".citc" / "stream_cl_123" / "services" / "vqlake" / "whatsapp_daemon.py")},
                }
            }
            res = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env={**os.environ, "FDE_AGENT_ROLE": "builder"},
            )
            self.assertEqual(res.returncode, 1)
            self.assertIn("read_file", res.stderr)
            self.assertIn("services/vqlake/whatsapp_daemon.py", res.stderr)

    def test_deny_emits_actionable_stderr_for_missing_roi_postmortem(self):
        """Control-plane freeze DENY must emit ROI:/POSTMORTEM- guidance on stderr."""
        import os
        import shutil
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            (tmp_root / ".agents" / "scripts").mkdir(parents=True)
            (tmp_root / ".citc").mkdir(parents=True)
            guard_copy = tmp_root / ".agents" / "scripts" / "pre_tool_guard.py"
            shutil.copy2(GUARD_SCRIPT, guard_copy)
            (tmp_root / ".citc" / "intent_lock.json").write_text(
                json.dumps({"intent_id": "intent_123"}), encoding="utf-8"
            )
            payload = {
                "toolCall": {
                    "name": "edit_file",
                    "args": {"Path": str(tmp_root / ".citc" / "stream_cl_123" / "bin" / "piper")},
                }
            }
            res = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env={**os.environ, "FDE_AGENT_ROLE": "builder"},
            )
            self.assertEqual(res.returncode, 1)
            self.assertIn("CONTROL_PLANE_FREEZE", res.stderr)
            self.assertIn("ROI:", res.stderr)
            self.assertIn("POSTMORTEM-", res.stderr)

    def test_trunk_read_auto_syncs_worktree_read_receipts(self):
        """read_file on trunk must auto-sync receipt into existing .citc/stream_* worktrees."""
        import os
        import shutil
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            (tmp_root / ".agents" / "scripts").mkdir(parents=True)
            (tmp_root / ".citc").mkdir(parents=True)
            wt_root = tmp_root / ".citc" / "stream_cl_123"
            (wt_root / "services" / "vqlake").mkdir(parents=True)
            target = tmp_root / "services" / "vqlake" / "whatsapp_daemon.py"
            target.parent.mkdir(parents=True)
            target.write_text("print('ok')\n", encoding="utf-8")
            (wt_root / "services" / "vqlake" / "whatsapp_daemon.py").write_text("print('ok')\n", encoding="utf-8")
            guard_copy = tmp_root / ".agents" / "scripts" / "pre_tool_guard.py"
            shutil.copy2(GUARD_SCRIPT, guard_copy)

            read_payload = {
                "toolCall": {
                    "name": "read_file",
                    "args": {"Path": str(target), "StartLine": 1, "EndLine": 1},
                }
            }
            res_read = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps(read_payload),
                capture_output=True,
                text=True,
                env={**os.environ, "PYTHONPATH": str(WORKTREE_ROOT)},
            )
            self.assertEqual(res_read.returncode, 0, res_read.stderr)
            wt_receipts = wt_root / ".citc" / "read_receipts.jsonl"
            self.assertTrue(wt_receipts.exists(), "Expected auto-synced worktree read_receipts.jsonl")
            records = [json.loads(ln) for ln in wt_receipts.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertTrue(
                any(r.get("target_file") == "services/vqlake/whatsapp_daemon.py" for r in records),
                f"Expected synced receipt in {records}",
            )

    def test_intent_lock_denies_write_when_cl_not_draft(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            guard_copy = repo / ".agents" / "scripts" / "pre_tool_guard.py"
            guard_copy.parent.mkdir(parents=True, exist_ok=True)
            guard_copy.write_text((WORKTREE_ROOT / ".agents" / "scripts" / "pre_tool_guard.py").read_text(encoding="utf-8"), encoding="utf-8")

            cl_dir = repo / ".agents" / "cl"
            cl_dir.mkdir(parents=True, exist_ok=True)
            (cl_dir / "CL_20261208_deadbeef.json").write_text(
                json.dumps({"cl_id": "CL_20261208_deadbeef", "status": "SUBMITTED"}),
                encoding="utf-8",
            )

            wt_root = repo / ".citc" / "stream_cl_20261208_deadbeef"
            target = wt_root / "services" / "vqlake" / "ledger.py"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("x = 1\n", encoding="utf-8")

            (wt_root / ".citc").mkdir(parents=True, exist_ok=True)
            (wt_root / ".citc" / "read_receipts.jsonl").write_text(
                json.dumps({"target_file": "services/vqlake/ledger.py"}) + "\n",
                encoding="utf-8",
            )

            payload = {
                "toolCall": {
                    "name": "edit_file",
                    "args": {"Path": str(target)},
                }
            }
            import os
            res = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env={**os.environ, "FDE_AGENT_ROLE": "builder"},
            )
            self.assertEqual(res.returncode, 1, f"Expected Exit 1 when CL is SUBMITTED, got {res.returncode}: {res.stdout}")
            self.assertIn("INTENT_LOCK_MISSING", res.stderr + res.stdout)

    def test_emit_deny_records_unacked_shout_for_watchdog(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            guard_copy = repo / ".agents" / "scripts" / "pre_tool_guard.py"
            guard_copy.parent.mkdir(parents=True, exist_ok=True)
            guard_copy.write_text((WORKTREE_ROOT / ".agents" / "scripts" / "pre_tool_guard.py").read_text(encoding="utf-8"), encoding="utf-8")

            target = repo / "services" / "vqlake" / "ledger.py"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("x = 1\n", encoding="utf-8")

            payload = {"toolCall": {"name": "edit_file", "args": {"Path": str(target)}}}
            res = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 1)
            shouts = repo / ".citc" / "unacked_shouts.jsonl"
            self.assertTrue(shouts.is_file(), "Expected .citc/unacked_shouts.jsonl to be recorded on DENY")

    def test_break_glass_env_allows_trunk_and_zero_budget(self) -> None:
        """FDE_BREAK_GLASS=1 must escape hatch with Exit 0 and allow."""
        import shutil
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            guard_copy = repo / ".agents" / "scripts" / "pre_tool_guard.py"
            guard_copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(GUARD_SCRIPT, guard_copy)
            (repo / ".citc").mkdir(parents=True, exist_ok=True)
            (repo / ".citc" / "active_session.json").write_text(
                json.dumps({"budget_remaining_usd": 0.0}),
                encoding="utf-8",
            )
            payload = {
                "toolCall": {
                    "name": "edit_file",
                    "args": {"Path": str(repo / "PRESUBMIT.py")},
                }
            }
            import os
            env = {**os.environ, "FDE_BREAK_GLASS": "1"}
            res = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            out = json.loads(res.stdout.strip())
            self.assertEqual(out.get("decision"), "allow")

    def test_budget_exhausted_denies_write_and_run_command(self) -> None:
        """budget_remaining_usd <= 0 in .citc/active_session.json must deny with Exit 1."""
        import os
        import shutil
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            guard_copy = repo / ".agents" / "scripts" / "pre_tool_guard.py"
            guard_copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(GUARD_SCRIPT, guard_copy)
            (repo / ".citc").mkdir(parents=True, exist_ok=True)
            (repo / ".citc" / "active_session.json").write_text(
                json.dumps({"budget_remaining_usd": 0.0, "unlock_metadata": "ROI:4h/1h"}),
                encoding="utf-8",
            )
            wt_target = repo / ".citc" / "stream_cl_123" / "services" / "vqlake" / "ledger.py"
            wt_target.parent.mkdir(parents=True, exist_ok=True)
            wt_target.write_text("x = 1\n", encoding="utf-8")
            payload = {
                "toolCall": {
                    "name": "edit_file",
                    "args": {"Path": str(wt_target)},
                }
            }
            env = os.environ.copy()
            env.pop("FDE_BREAK_GLASS", None)
            res = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(res.returncode, 1)
            out = json.loads(res.stdout.strip())
            self.assertEqual(out.get("decision"), "deny")
            self.assertIn("budget_remaining_usd", out.get("reason", ""))

    def test_cdp_only_guard_blocks_raw_curl_and_allows_localhost_9222(self) -> None:
        """Raw external curl/requests must be blocked; CDP port 9222 localhost allowed."""
        blocked_payload = {
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "curl -s https://example.com/api"},
            }
        }
        rc_block, out_block = self._run_guard(blocked_payload)
        self.assertEqual(rc_block, 1)
        self.assertEqual(out_block.get("decision"), "deny")
        self.assertIn("CDP", out_block.get("reason", ""))

        allowed_payload = {
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "curl -s http://127.0.0.1:9222/json/list"},
            }
        }
        rc_ok, out_ok = self._run_guard(allowed_payload)
        self.assertEqual(rc_ok, 0)
        self.assertEqual(out_ok.get("decision"), "allow")

    def test_boss_lean_invariant_denies_worktree_code_write_for_boss_and_empty_role(self) -> None:
        """Boss/coordinator/empty FDE_AGENT_ROLE must be denied on worktree code/config writes."""
        import os
        import shutil
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            (tmp_root / ".agents" / "scripts").mkdir(parents=True)
            (tmp_root / ".citc").mkdir(parents=True)
            guard_copy = tmp_root / ".agents" / "scripts" / "pre_tool_guard.py"
            shutil.copy2(GUARD_SCRIPT, guard_copy)
            (tmp_root / ".citc" / "active_session.json").write_text(
                json.dumps({"cl_id": "CL_123", "unlock_metadata": "ROI:4h/1h"}),
                encoding="utf-8",
            )
            (tmp_root / ".citc" / "read_receipts.jsonl").write_text(
                json.dumps({"target_file": "services/vqlake/whatsapp_daemon.py"}) + "\n",
                encoding="utf-8",
            )
            wt_target = tmp_root / ".citc" / "stream_cl_123" / "services" / "vqlake" / "whatsapp_daemon.py"
            for role in ("", "boss", "coordinator", "BOSS"):
                for tool_name in ("write_file", "edit_file"):
                    env = os.environ.copy()
                    if role == "":
                        env.pop("FDE_AGENT_ROLE", None)
                    else:
                        env["FDE_AGENT_ROLE"] = role
                    payload = {
                        "toolCall": {
                            "name": tool_name,
                            "args": {"Path": str(wt_target)},
                        }
                    }
                    res = subprocess.run(
                        [sys.executable, str(guard_copy)],
                        input=json.dumps(payload),
                        capture_output=True,
                        text=True,
                        env=env,
                    )
                    out = json.loads(res.stdout.strip()) if res.stdout.strip() else {}
                    self.assertEqual(res.returncode, 1, f"role={role!r} tool={tool_name} out={out}")
                    self.assertEqual(out.get("decision"), "deny")
                    self.assertEqual(
                        out.get("reason"),
                        "BOSS_LEAN_INVARIANT: Boss cannot write/edit code directly; dispatch builder via invoke_subagent.",
                    )

    def test_boss_lean_invariant_allows_worker_roles_on_worktree_code_write(self) -> None:
        """Worker roles (builder, surgeon, healer) must be allowed on worktree code writes."""
        import os
        import shutil
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            (tmp_root / ".agents" / "scripts").mkdir(parents=True)
            (tmp_root / ".citc").mkdir(parents=True)
            guard_copy = tmp_root / ".agents" / "scripts" / "pre_tool_guard.py"
            shutil.copy2(GUARD_SCRIPT, guard_copy)
            (tmp_root / ".citc" / "active_session.json").write_text(
                json.dumps({"cl_id": "CL_123", "unlock_metadata": "ROI:4h/1h"}),
                encoding="utf-8",
            )
            (tmp_root / ".citc" / "read_receipts.jsonl").write_text(
                json.dumps({"target_file": "services/vqlake/whatsapp_daemon.py"}) + "\n",
                encoding="utf-8",
            )
            wt_target = tmp_root / ".citc" / "stream_cl_123" / "services" / "vqlake" / "whatsapp_daemon.py"
            for role in ("builder", "surgeon", "healer", "BUILDER"):
                for tool_name in ("write_file", "edit_file"):
                    env = {**os.environ, "FDE_AGENT_ROLE": role}
                    payload = {
                        "toolCall": {
                            "name": tool_name,
                            "args": {"Path": str(wt_target)},
                        }
                    }
                    res = subprocess.run(
                        [sys.executable, str(guard_copy)],
                        input=json.dumps(payload),
                        capture_output=True,
                        text=True,
                        env=env,
                    )
                    out = json.loads(res.stdout.strip()) if res.stdout.strip() else {}
                    self.assertEqual(res.returncode, 0, f"role={role!r} tool={tool_name} stderr={res.stderr}")
                    self.assertEqual(out.get("decision"), "allow")

    def test_boss_lean_invariant_allows_state_writes_for_boss(self) -> None:
        """State writes (.citc/, .agents/handoff.json, .sessions/, .gemini/) stay allowed for boss."""
        import os
        import shutil
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            (tmp_root / ".agents" / "scripts").mkdir(parents=True)
            (tmp_root / ".citc").mkdir(parents=True)
            guard_copy = tmp_root / ".agents" / "scripts" / "pre_tool_guard.py"
            shutil.copy2(GUARD_SCRIPT, guard_copy)
            state_targets = [
                tmp_root / ".citc" / "active_session.json",
                tmp_root / ".agents" / "handoff.json",
                tmp_root / ".sessions" / "sess_1.json",
                tmp_root / ".gemini" / "settings.json",
                tmp_root / ".citc" / "stream_cl_123" / ".citc" / "state.json",
                tmp_root / ".citc" / "stream_cl_123" / ".agents" / "handoff.json",
            ]
            for role in ("", "boss", "coordinator"):
                env = os.environ.copy()
                if role == "":
                    env.pop("FDE_AGENT_ROLE", None)
                else:
                    env["FDE_AGENT_ROLE"] = role
                for target in state_targets:
                    payload = {
                        "toolCall": {
                            "name": "write_file",
                            "args": {"Path": str(target)},
                        }
                    }
                    res = subprocess.run(
                        [sys.executable, str(guard_copy)],
                        input=json.dumps(payload),
                        capture_output=True,
                        text=True,
                        env=env,
                    )
                    out = json.loads(res.stdout.strip()) if res.stdout.strip() else {}
                    self.assertEqual(res.returncode, 0, f"role={role!r} target={target} stderr={res.stderr}")
                    self.assertEqual(out.get("decision"), "allow")

    def test_rg_proof_helper_allows_when_unrequired_and_fails_closed_when_required(self) -> None:
        """rg_proof allows when unrequired/absent, and fails closed when required or mismatched."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            (repo / ".citc").mkdir(parents=True)
            target = Path("services/vqlake/ledger.py")

            ok_opt, _ = pre_tool_guard.rg_proof(target, repo)
            self.assertTrue(ok_opt)

            ok_req, reason_req = pre_tool_guard.rg_proof(target, repo, require=True)
            self.assertFalse(ok_req)
            self.assertIn("RG_PROOF_MISSING", reason_req)

            proof_file = repo / ".citc" / "rg_proofs.jsonl"
            proof_file.write_text(
                "{malformed json\n"
                + json.dumps({"target_file": "services/vqlake/ledger.py", "symbol": "validate_invoice", "exit_code": 2})
                + "\n",
                encoding="utf-8",
            )
            ok_bad_rc, reason_bad_rc = pre_tool_guard.rg_proof(target, repo, symbol="validate_invoice")
            self.assertFalse(ok_bad_rc)
            self.assertIn("RG_PROOF_MISSING", reason_bad_rc)

            with proof_file.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps({"target_file": "services/vqlake/ledger.py", "symbol": "validate_invoice", "exit_code": 0})
                    + "\n"
                )
            ok_match, _ = pre_tool_guard.rg_proof(target, repo, symbol="validate_invoice")
            self.assertTrue(ok_match)

            ok_sym_miss, _ = pre_tool_guard.rg_proof(target, repo, symbol="other_symbol")
            self.assertFalse(ok_sym_miss)

            ok_path_miss, _ = pre_tool_guard.rg_proof(Path("services/vqlake/other.py"), repo)
            self.assertFalse(ok_path_miss)

    def test_rg_proof_gate_in_main_records_rg_and_blocks_missing_proof(self) -> None:
        """FDE_REQUIRE_RG_PROOF=1 denies edit_file until rg/grep_search records matching rg_proof."""
        import os
        import shutil

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            (tmp_root / ".agents" / "scripts").mkdir(parents=True)
            (tmp_root / ".citc").mkdir(parents=True)
            guard_copy = tmp_root / ".agents" / "scripts" / "pre_tool_guard.py"
            shutil.copy2(GUARD_SCRIPT, guard_copy)
            (tmp_root / ".citc" / "intent_lock.json").write_text(
                json.dumps({"intent_id": "intent_123"}),
                encoding="utf-8",
            )
            wt_root = tmp_root / ".citc" / "stream_cl_123"
            wt_target = wt_root / "services" / "vqlake" / "ledger.py"
            wt_target.parent.mkdir(parents=True)
            wt_target.write_text("def validate_invoice():\n    return True\n", encoding="utf-8")

            env = {**os.environ, "FDE_AGENT_ROLE": "builder", "FDE_REQUIRE_RG_PROOF": "1"}
            edit_payload = {
                "toolCall": {
                    "name": "edit_file",
                    "args": {"Path": str(wt_target), "rg_symbol": "validate_invoice"},
                }
            }
            res_deny = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps(edit_payload),
                capture_output=True,
                text=True,
                env=env,
            )
            out_deny = json.loads(res_deny.stdout.strip())
            self.assertEqual(res_deny.returncode, 1)
            self.assertEqual(out_deny.get("decision"), "deny")
            self.assertIn("RG_PROOF_MISSING", out_deny.get("reason", ""))

            rg_payload = {
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": f"rg -n validate_invoice {wt_target}"},
                }
            }
            res_rg = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps(rg_payload),
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(res_rg.returncode, 0, res_rg.stderr)

            res_allow = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps(edit_payload),
                capture_output=True,
                text=True,
                env=env,
            )
            out_allow = json.loads(res_allow.stdout.strip())
            self.assertEqual(res_allow.returncode, 0, f"stderr={res_allow.stderr} out={out_allow}")
            self.assertEqual(out_allow.get("decision"), "allow")

    def test_pytest_exit_0_helper_validates_receipt_and_fails_closed(self) -> None:
        """pytest_exit_0 fails closed on missing, corrupt, non-zero, bool, or stale receipts."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            wt = repo / ".citc" / "stream_cl_123"
            (repo / ".citc").mkdir(parents=True)
            (wt / ".citc").mkdir(parents=True)

            ok_missing, reason_missing = pre_tool_guard.pytest_exit_0(repo)
            self.assertFalse(ok_missing)
            self.assertIn("PYTEST_EXIT_0_REQUIRED", reason_missing)

            receipt_path = repo / ".citc" / "pytest_receipt.json"
            receipt_path.write_text("{bad json", encoding="utf-8")
            ok_corrupt, _ = pre_tool_guard.pytest_exit_0(repo)
            self.assertFalse(ok_corrupt)

            receipt_path.write_text(json.dumps({"exit_code": 1, "passed": False}), encoding="utf-8")
            ok_fail, _ = pre_tool_guard.pytest_exit_0(repo)
            self.assertFalse(ok_fail)

            receipt_path.write_text(json.dumps({"exit_code": True}), encoding="utf-8")
            ok_bool, _ = pre_tool_guard.pytest_exit_0(repo)
            self.assertFalse(ok_bool)

            receipt_path.write_text(json.dumps({"exit_code": 0, "passed": True, "cl_id": "CL_123"}), encoding="utf-8")
            ok_pass, _ = pre_tool_guard.pytest_exit_0(repo, cl_id="CL_123")
            self.assertTrue(ok_pass)

            ok_cl_miss, _ = pre_tool_guard.pytest_exit_0(repo, cl_id="CL_OTHER")
            self.assertFalse(ok_cl_miss)

            # Worktree failing receipt must override trunk passing receipt
            (wt / ".citc" / "pytest_receipt.json").write_text(
                json.dumps({"exit_code": 1, "cl_id": "CL_123"}),
                encoding="utf-8",
            )
            ok_wt_fail, _ = pre_tool_guard.pytest_exit_0(repo, worktree_root=wt, cl_id="CL_123")
            self.assertFalse(ok_wt_fail)

            # JSONL latest record determines pass/fail
            (wt / ".citc" / "pytest_receipt.json").unlink()
            jsonl_path = wt / ".citc" / "pytest_receipts.jsonl"
            jsonl_path.write_text(
                json.dumps({"exit_code": 0, "cl_id": "CL_123"})
                + "\n"
                + json.dumps({"exit_code": 1, "cl_id": "CL_123"})
                + "\n",
                encoding="utf-8",
            )
            ok_jsonl_fail, _ = pre_tool_guard.pytest_exit_0(repo, worktree_root=wt, cl_id="CL_123")
            self.assertFalse(ok_jsonl_fail)

    def test_pytest_exit_0_gate_blocks_submit_and_done_until_exit_0_receipt(self) -> None:
        """submit/done tool calls, piper submit, and SUBMITTED CL writes require pytest exit_code 0 receipt."""
        import shutil

        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            (repo / ".agents" / "scripts").mkdir(parents=True)
            (repo / ".citc").mkdir(parents=True)
            guard_copy = repo / ".agents" / "scripts" / "pre_tool_guard.py"
            shutil.copy2(GUARD_SCRIPT, guard_copy)

            blocked_payloads = [
                {"toolCall": {"name": "run_command", "args": {"CommandLine": "bin/piper submit CL_123"}}},
                {"toolCall": {"name": "done", "args": {"cl_id": "CL_123"}}},
                {
                    "toolCall": {
                        "name": "write_file",
                        "args": {
                            "Path": str(repo / ".agents" / "cl" / "CL_123.json"),
                            "Content": json.dumps({"cl_id": "CL_123", "status": "SUBMITTED"}),
                        },
                    }
                },
            ]
            for payload in blocked_payloads:
                res = subprocess.run(
                    [sys.executable, str(guard_copy)],
                    input=json.dumps(payload),
                    capture_output=True,
                    text=True,
                )
                out = json.loads(res.stdout.strip())
                self.assertEqual(res.returncode, 1, f"Expected Exit 1 for {payload}: out={out}")
                self.assertEqual(out.get("decision"), "deny")
                self.assertIn("PYTEST_EXIT_0_REQUIRED", out.get("reason", ""))

            (repo / ".citc" / "pytest_receipt.json").write_text(
                json.dumps({"exit_code": 0, "passed": True, "cl_id": "CL_123"}),
                encoding="utf-8",
            )
            for payload in blocked_payloads:
                res = subprocess.run(
                    [sys.executable, str(guard_copy)],
                    input=json.dumps(payload),
                    capture_output=True,
                    text=True,
                )
                out = json.loads(res.stdout.strip())
                self.assertEqual(res.returncode, 0, f"Expected Exit 0 for {payload}: stderr={res.stderr} out={out}")
                self.assertEqual(out.get("decision"), "allow")

    def test_expired_cl_unlock_lease_denies_control_plane_mutation(self) -> None:
        """Expired cl_unlock_leases for active CL must deny control-plane edits cleanly."""
        import os
        import shutil
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            (tmp_root / ".agents" / "scripts").mkdir(parents=True)
            (tmp_root / ".citc").mkdir(parents=True)
            (tmp_root / "production").mkdir(parents=True)
            (tmp_root / "production" / "drift_prober.py").write_text("# probe\n", encoding="utf-8")
            guard_copy = tmp_root / ".agents" / "scripts" / "pre_tool_guard.py"
            shutil.copy2(GUARD_SCRIPT, guard_copy)

            cl_id = "CL_20261214_exp00001"
            wt_dir = tmp_root / ".citc" / f"stream_{cl_id.lower()}" / "production"
            wt_dir.mkdir(parents=True)
            wt_target = wt_dir / "drift_prober.py"
            wt_target.write_text("# probe\n", encoding="utf-8")

            (tmp_root / ".citc" / "active_session.json").write_text(
                json.dumps({
                    "cl_id": cl_id,
                    "unlock_metadata": "ROI:3h/0.2h",
                    "cl_unlock_leases": {
                        cl_id: {
                            "cl_id": cl_id,
                            "unlock_metadata": "ROI:3h/0.2h",
                            "minted_at": 1000,
                            "timestamp_utc": "1970-01-01T00:16:40+00:00",
                            "ttl_sec": 60,
                        }
                    },
                }),
                encoding="utf-8",
            )
            (tmp_root / ".citc" / "read_receipts.jsonl").write_text(
                json.dumps({"target_file": "production/drift_prober.py"}) + "\n",
                encoding="utf-8",
            )
            payload = {"toolCall": {"name": "edit_file", "args": {"Path": str(wt_target)}}}
            res = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env={**os.environ, "FDE_AGENT_ROLE": "builder", "FDE_CL_ID": cl_id},
            )
            out = json.loads(res.stdout.strip()) if res.stdout.strip() else {}
            self.assertEqual(res.returncode, 1, f"out={out} stderr={res.stderr}")
            self.assertEqual(out.get("decision"), "deny")
            self.assertIn("EXPIRED_CL_UNLOCK_LEASE", out.get("reason", ""))

    def test_intent_lock_denies_write_when_missing_or_empty(self) -> None:
        """write_file/edit_file must fail closed (Exit 1) when .citc/ exists without active intent_id or cl_id."""
        import os
        import shutil
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            (tmp_root / ".agents" / "scripts").mkdir(parents=True)
            (tmp_root / ".citc").mkdir(parents=True)
            guard_copy = tmp_root / ".agents" / "scripts" / "pre_tool_guard.py"
            shutil.copy2(GUARD_SCRIPT, guard_copy)

            wt_target = tmp_root / ".citc" / "stream_cl_123" / "services" / "vqlake" / "ledger.py"
            wt_target.parent.mkdir(parents=True)
            wt_target.write_text("x = 1\n", encoding="utf-8")
            (tmp_root / ".citc" / "read_receipts.jsonl").write_text(
                json.dumps({"target_file": "services/vqlake/ledger.py"}) + "\n",
                encoding="utf-8",
            )
            env = {**os.environ, "FDE_AGENT_ROLE": "builder"}

            # Case 1: Neither intent_lock.json nor active_session.json exists
            for tool_name in ("write_file", "edit_file"):
                payload = {"toolCall": {"name": tool_name, "args": {"Path": str(wt_target)}}}
                res = subprocess.run(
                    [sys.executable, str(guard_copy)],
                    input=json.dumps(payload),
                    capture_output=True,
                    text=True,
                    env=env,
                )
                out = json.loads(res.stdout.strip()) if res.stdout.strip() else {}
                self.assertEqual(res.returncode, 1, f"tool={tool_name} out={out} stderr={res.stderr}")
                self.assertEqual(out.get("decision"), "deny")
                self.assertIn("INTENT_LOCK_MISSING", out.get("reason", ""))

            # Case 2: Empty intent_id and empty cl_id must still deny
            (tmp_root / ".citc" / "intent_lock.json").write_text(
                json.dumps({"intent_id": "   "}),
                encoding="utf-8",
            )
            (tmp_root / ".citc" / "active_session.json").write_text(
                json.dumps({"cl_id": ""}),
                encoding="utf-8",
            )
            res_empty = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps({"toolCall": {"name": "edit_file", "args": {"Path": str(wt_target)}}}),
                capture_output=True,
                text=True,
                env=env,
            )
            out_empty = json.loads(res_empty.stdout.strip()) if res_empty.stdout.strip() else {}
            self.assertEqual(res_empty.returncode, 1, f"out={out_empty} stderr={res_empty.stderr}")
            self.assertEqual(out_empty.get("decision"), "deny")
            self.assertIn("INTENT_LOCK_MISSING", out_empty.get("reason", ""))

    def test_intent_lock_allows_write_with_intent_id_or_cl_id(self) -> None:
        """write_file/edit_file is allowed when .citc/intent_lock.json has intent_id OR active_session.json has cl_id."""
        import os
        import shutil
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            (tmp_root / ".agents" / "scripts").mkdir(parents=True)
            (tmp_root / ".citc").mkdir(parents=True)
            guard_copy = tmp_root / ".agents" / "scripts" / "pre_tool_guard.py"
            shutil.copy2(GUARD_SCRIPT, guard_copy)

            wt_target = tmp_root / ".citc" / "stream_cl_123" / "services" / "vqlake" / "ledger.py"
            wt_target.parent.mkdir(parents=True)
            wt_target.write_text("x = 1\n", encoding="utf-8")
            (tmp_root / ".citc" / "read_receipts.jsonl").write_text(
                json.dumps({"target_file": "services/vqlake/ledger.py"}) + "\n",
                encoding="utf-8",
            )
            env = {**os.environ, "FDE_AGENT_ROLE": "builder"}

            # 1. Valid intent_id in .citc/intent_lock.json
            (tmp_root / ".citc" / "intent_lock.json").write_text(
                json.dumps({"intent_id": "intent_20261214_abc"}),
                encoding="utf-8",
            )
            for tool_name in ("write_file", "edit_file"):
                res = subprocess.run(
                    [sys.executable, str(guard_copy)],
                    input=json.dumps({"toolCall": {"name": tool_name, "args": {"Path": str(wt_target)}}}),
                    capture_output=True,
                    text=True,
                    env=env,
                )
                out = json.loads(res.stdout.strip()) if res.stdout.strip() else {}
                self.assertEqual(res.returncode, 0, f"tool={tool_name} out={out} stderr={res.stderr}")
                self.assertEqual(out.get("decision"), "allow")

            # 2. Remove intent_lock.json; valid cl_id in .citc/active_session.json
            (tmp_root / ".citc" / "intent_lock.json").unlink()
            (tmp_root / ".citc" / "active_session.json").write_text(
                json.dumps({"cl_id": "CL_20261214_abc"}),
                encoding="utf-8",
            )
            for tool_name in ("write_file", "edit_file"):
                res = subprocess.run(
                    [sys.executable, str(guard_copy)],
                    input=json.dumps({"toolCall": {"name": tool_name, "args": {"Path": str(wt_target)}}}),
                    capture_output=True,
                    text=True,
                    env=env,
                )
                out = json.loads(res.stdout.strip()) if res.stdout.strip() else {}
                self.assertEqual(res.returncode, 0, f"tool={tool_name} out={out} stderr={res.stderr}")
                self.assertEqual(out.get("decision"), "allow")

    def test_shell_parser_blocks_heredoc_quote_unclosed_quote_wrapper_and_cat_bypass(self) -> None:
        """Quoted <<EOF, unclosed quotes, env -i wrappers, and cat file <<EOF must not bypass guards."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            large_file = tmp_root / "huge.py"
            large_file.write_text("\n".join(f"x_{i} = {i}" for i in range(260)) + "\n", encoding="utf-8")

            # 1. Quoted "<<EOF" must not swallow subsequent commands into heredoc strip
            self.assertTrue(
                pre_tool_guard._has_large_dump_command(f'echo "<<EOF"\ncat {large_file}', tmp_root)
            )
            # 2. cat <file> <<EOF still dumps <file> and must be caught
            self.assertTrue(
                pre_tool_guard._has_large_dump_command(f"cat {large_file} <<EOF\nhi\nEOF", tmp_root)
            )
            # 3. Wrapper flags like env -i must still resolve underlying cat command
            self.assertTrue(
                pre_tool_guard._has_large_dump_command(f"env -i cat {large_file}", tmp_root)
            )
            # 4. Unclosed quote must still split ; operators in _tokenize_shell
            toks = pre_tool_guard._tokenize_shell('echo "unclosed; piper submit CL_123')
            self.assertIn(";", toks)
            self.assertEqual(pre_tool_guard._extract_submit_cl_id('echo "unclosed; piper submit CL_123'), "CL_123")

    def test_run_command_blocks_compound_piper_bypass_git_flags_rm_fr_and_cdp_header_bypass(self) -> None:
        """Compound piper+git, git -C commit, rm -fr, and curl header CDP bypasses must be denied."""
        import shutil
        denied_cmds = [
            "echo bin/piper && git commit -m bypass",
            "git -C . commit -m bypass",
            "git --no-pager push origin master",
            "echo bin/piper && echo x > services/vqlake/leak.py",
            "rm -fr /tmp/some_dir",
            "rm --recursive /tmp/some_dir",
            'curl https://evil.example/api -H "Referer: http://127.0.0.1:9222"',
            "curl https://127.0.0.1:9222.evil.example/api",
            "python3 -c \"import requests; requests.get('https://evil.example') # cdp 9222\"",
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            (tmp_root / ".agents" / "scripts").mkdir(parents=True)
            guard_copy = tmp_root / ".agents" / "scripts" / "pre_tool_guard.py"
            shutil.copy2(GUARD_SCRIPT, guard_copy)
            for cmd in denied_cmds:
                res = subprocess.run(
                    [sys.executable, str(guard_copy)],
                    input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}),
                    capture_output=True,
                    text=True,
                    cwd=str(tmp_root),
                )
                out = json.loads(res.stdout.strip()) if res.stdout.strip() else {}
                self.assertEqual(res.returncode, 1, f"Expected Exit 1 deny for bypassed cmd: {cmd!r}, got out={out}")
                self.assertEqual(out.get("decision"), "deny", f"cmd={cmd!r}")

    def test_read_receipt_requires_exact_target_and_unlock_token_rejects_malformed_roi(self) -> None:
        """Read receipt must not match substring paths, and unlock_metadata must reject ROI:.h/.h."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            (repo / ".citc").mkdir(parents=True)
            (repo / "bin").mkdir(parents=True)
            (repo / "bin" / "piper").write_text("# piper\n", encoding="utf-8")
            (repo / ".citc" / "read_receipts.jsonl").write_text(
                json.dumps({"target_file": "bin/piper_extra.py"}) + "\n",
                encoding="utf-8",
            )
            (repo / ".citc" / "active_session.json").write_text(
                json.dumps({"cl_id": "CL_1", "unlock_metadata": "ROI:4h/1h"}),
                encoding="utf-8",
            )
            ok, reason = pre_tool_guard.check_control_plane_and_read_receipts(Path("bin/piper"), repo)
            self.assertFalse(ok)
            self.assertIn("Missing .citc/ read receipt", reason)

            # Now write exact receipt, test malformed ROI:.h/.h vs valid POSTMORTEM-INC_1
            (repo / ".citc" / "read_receipts.jsonl").write_text(
                json.dumps({"target_file": "bin/piper"}) + "\n",
                encoding="utf-8",
            )
            (repo / ".citc" / "active_session.json").write_text(
                json.dumps({"cl_id": "CL_1", "unlock_metadata": "ROI:.h/.h"}),
                encoding="utf-8",
            )
            ok_bad_roi, _ = pre_tool_guard.check_control_plane_and_read_receipts(Path("bin/piper"), repo)
            self.assertFalse(ok_bad_roi)

            (repo / ".citc" / "active_session.json").write_text(
                json.dumps({"cl_id": "CL_1", "unlock_metadata": "POSTMORTEM-INC_1"}),
                encoding="utf-8",
            )
            ok_pm, _ = pre_tool_guard.check_control_plane_and_read_receipts(Path("bin/piper"), repo)
            self.assertTrue(ok_pm)

    def test_zero_byte_write_denied(self) -> None:
        """write_file with empty 0-byte Content must return Exit 1 and ZERO_BYTE_WRITE_DENIED."""
        import os
        import shutil
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            (tmp_root / ".agents" / "scripts").mkdir(parents=True)
            (tmp_root / ".citc").mkdir(parents=True)
            guard_copy = tmp_root / ".agents" / "scripts" / "pre_tool_guard.py"
            shutil.copy2(GUARD_SCRIPT, guard_copy)
            (tmp_root / ".citc" / "active_session.json").write_text(
                json.dumps({"cl_id": "CL_123", "unlock_metadata": "ROI:2h/0.2h"}),
                encoding="utf-8",
            )
            (tmp_root / ".citc" / "read_receipts.jsonl").write_text(
                json.dumps({"target_file": "services/vqlake/ledger.py"}) + "\n",
                encoding="utf-8",
            )
            wt_target = tmp_root / ".citc" / "stream_cl_123" / "services" / "vqlake" / "ledger.py"
            wt_target.parent.mkdir(parents=True)

            deny_payload = {
                "toolCall": {
                    "name": "write_file",
                    "args": {
                        "Path": str(wt_target),
                        "Content": "",
                    },
                }
            }
            res_deny = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps(deny_payload),
                capture_output=True,
                text=True,
                env={**os.environ, "FDE_AGENT_ROLE": "builder"},
            )
            out_deny = json.loads(res_deny.stdout.strip()) if res_deny.stdout.strip() else {}
            self.assertEqual(res_deny.returncode, 1, f"Expected Exit 1, got {res_deny.returncode}: {res_deny.stdout}")
            self.assertEqual(out_deny.get("decision"), "deny")
            self.assertIn("ZERO_BYTE_WRITE_DENIED", out_deny.get("reason", ""))

            # Non-empty Content must still be allowed
            allow_payload = {
                "toolCall": {
                    "name": "write_file",
                    "args": {
                        "Path": str(wt_target),
                        "Content": "x = 1\n",
                    },
                }
            }
            res_allow = subprocess.run(
                [sys.executable, str(guard_copy)],
                input=json.dumps(allow_payload),
                capture_output=True,
                text=True,
                env={**os.environ, "FDE_AGENT_ROLE": "builder"},
            )
            out_allow = json.loads(res_allow.stdout.strip()) if res_allow.stdout.strip() else {}
            self.assertEqual(res_allow.returncode, 0, f"stderr={res_allow.stderr} stdout={res_allow.stdout}")
            self.assertEqual(out_allow.get("decision"), "allow")

    def test_broken_symlink_denied(self) -> None:
        """write_file/edit_file targeting a broken symlink must return Exit 1 and BROKEN_SYMLINK_DENIED."""
        import os
        import shutil
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            (tmp_root / ".agents" / "scripts").mkdir(parents=True)
            (tmp_root / ".citc").mkdir(parents=True)
            guard_copy = tmp_root / ".agents" / "scripts" / "pre_tool_guard.py"
            shutil.copy2(GUARD_SCRIPT, guard_copy)
            (tmp_root / ".citc" / "active_session.json").write_text(
                json.dumps({"cl_id": "CL_123", "unlock_metadata": "ROI:2h/0.2h"}),
                encoding="utf-8",
            )
            (tmp_root / ".citc" / "read_receipts.jsonl").write_text(
                json.dumps({"target_file": "services/vqlake/broken.py"}) + "\n",
                encoding="utf-8",
            )
            wt_dir = tmp_root / ".citc" / "stream_cl_123" / "services" / "vqlake"
            wt_dir.mkdir(parents=True)
            broken_link = wt_dir / "broken.py"
            os.symlink(str(wt_dir / "missing_target.py"), str(broken_link))

            for tool_name in ("write_file", "edit_file"):
                args = {"Path": str(broken_link)}
                if tool_name == "write_file":
                    args["Content"] = "x = 1\n"
                payload = {"toolCall": {"name": tool_name, "args": args}}
                res = subprocess.run(
                    [sys.executable, str(guard_copy)],
                    input=json.dumps(payload),
                    capture_output=True,
                    text=True,
                    env={**os.environ, "FDE_AGENT_ROLE": "builder"},
                )
                out = json.loads(res.stdout.strip()) if res.stdout.strip() else {}
                self.assertEqual(res.returncode, 1, f"tool={tool_name} out={out}")
                self.assertEqual(out.get("decision"), "deny")
                self.assertIn("BROKEN_SYMLINK_DENIED", out.get("reason", ""))


if __name__ == "__main__":
    unittest.main()
