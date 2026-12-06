# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit tests for base.keychain_vault."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from base.keychain_vault import (
    KEYCHAIN_SERVICE_PREFIX,
    get_secret,
    migrate_env_file,
    normalize_secret_key,
    set_secret,
)


class TestKeychainVault(unittest.TestCase):
    def test_normalize_secret_key(self):
        self.assertEqual(
            normalize_secret_key("FOO_TOKEN"),
            f"{KEYCHAIN_SERVICE_PREFIX}FOO_TOKEN",
        )
        self.assertEqual(
            normalize_secret_key(f"{KEYCHAIN_SERVICE_PREFIX}FOO_TOKEN"),
            f"{KEYCHAIN_SERVICE_PREFIX}FOO_TOKEN",
        )

    def test_set_and_get_secret_with_mock_runner(self):
        vault: dict[str, str] = {}

        def mock_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if "add-generic-password" in cmd:
                s_idx = cmd.index("-s")
                service = cmd[s_idx + 1]
                w_idx = cmd.index("-w")
                val = cmd[w_idx + 1]
                vault[service] = val
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            elif "find-generic-password" in cmd:
                s_idx = cmd.index("-s")
                service = cmd[s_idx + 1]
                if service in vault:
                    return subprocess.CompletedProcess(cmd, 0, stdout=f"{vault[service]}\n", stderr="")
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Item not found")
            return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="Unknown command")

        ok = set_secret("TEST_SECRET_KEY", "super-secret-12345", runner=mock_runner)
        self.assertTrue(ok)
        val = get_secret("TEST_SECRET_KEY", runner=mock_runner)
        self.assertEqual(val, "super-secret-12345")

    def test_get_secret_fallback_to_env(self):
        def failing_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Not found")

        os.environ["MOCK_FALLBACK_VAR"] = "env-secret-value"
        try:
            val = get_secret("MOCK_FALLBACK_VAR", runner=failing_runner)
            self.assertEqual(val, "env-secret-value")
        finally:
            os.environ.pop("MOCK_FALLBACK_VAR", None)

    def test_migrate_env_file(self):
        vault: dict[str, str] = {}

        def mock_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if "add-generic-password" in cmd:
                s_idx = cmd.index("-s")
                service = cmd[s_idx + 1]
                w_idx = cmd.index("-w")
                vault[service] = cmd[w_idx + 1]
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

        with tempfile.NamedTemporaryFile("w+", delete=False) as tf:
            tf.write("# Config\nAPI_KEY=secret_abc123\nOTHER_VAR=plain_val\n")
            tf_path = Path(tf.name)

        try:
            rc = migrate_env_file(tf_path, runner=mock_runner)
            self.assertEqual(rc, 0)
            content = tf_path.read_text(encoding="utf-8")
            self.assertIn("API_KEY=[KEYCHAIN_VAULT]", content)
            self.assertIn("OTHER_VAR=[KEYCHAIN_VAULT]", content)
            self.assertIn(f"{KEYCHAIN_SERVICE_PREFIX}API_KEY", vault)
            self.assertEqual(vault[f"{KEYCHAIN_SERVICE_PREFIX}API_KEY"], "secret_abc123")
        finally:
            if tf_path.is_file():
                tf_path.unlink()


if __name__ == "__main__":
    unittest.main()
