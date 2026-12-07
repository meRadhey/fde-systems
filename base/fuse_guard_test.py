#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for FUSE-Grade Trunk Guard and POSIX Read-Only Seal."""

import os
from pathlib import Path
import shutil
import stat
import tempfile
import unittest

from base.fuse_guard import (
    assert_write_permitted,
    is_trunk_sealed,
    seal_trunk,
    unseal_trunk,
    with_temporary_unseal,
)


class FuseGuardTest(unittest.TestCase):
    """Hermetic unit tests for base.fuse_guard."""

    def setUp(self):
        self.test_dir = Path(tempfile.mkdtemp(prefix="fuse_guard_test_"))
        # Create mock monorepo structure
        (self.test_dir / "services" / "vqlake").mkdir(parents=True)
        (self.test_dir / "base").mkdir(parents=True)
        (self.test_dir / ".agents").mkdir(parents=True)
        (self.test_dir / ".citc" / "stream_cl_test").mkdir(parents=True)

        self.service_file = self.test_dir / "services" / "vqlake" / "models.py"
        self.service_file.write_text("# service code\n")

        self.root_file = self.test_dir / "BUILD.bazel"
        self.root_file.write_text("# root build\n")

    def tearDown(self):
        # Restore write permissions before cleanup
        try:
            unseal_trunk(self.test_dir)
        except Exception:
            pass
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_seal_removes_posix_write_bits_and_blocks_os_open(self):
        """Sealing trunk must remove user write permission and block raw file write."""
        receipt = seal_trunk(self.test_dir)
        self.assertEqual(receipt["status"], "SEALED")
        self.assertTrue(is_trunk_sealed(self.test_dir))

        # Direct os write must fail with PermissionError (Errno 13)
        with self.assertRaises(PermissionError):
            with open(self.service_file, "w") as f:
                f.write("unauthorized mutation")

        # Root file must also be read-only
        st = self.root_file.stat()
        self.assertEqual(st.st_mode & stat.S_IWUSR, 0)

    def test_unseal_restores_posix_write_permissions(self):
        """Unsealing trunk restores write permissions for authorized merges."""
        seal_trunk(self.test_dir)
        self.assertTrue(is_trunk_sealed(self.test_dir))

        unseal_receipt = unseal_trunk(self.test_dir)
        self.assertEqual(unseal_receipt["status"], "UNSEALED")
        self.assertFalse(is_trunk_sealed(self.test_dir))

        # Writing is now permitted
        with open(self.service_file, "w") as f:
            f.write("# updated cleanly\n")
        self.assertIn("updated cleanly", self.service_file.read_text())

    def test_context_manager_re_seals_after_block(self):
        """with_temporary_unseal must guarantee re-seal even on error."""
        seal_trunk(self.test_dir)
        self.assertTrue(is_trunk_sealed(self.test_dir))

        try:
            with with_temporary_unseal(self.test_dir):
                self.assertFalse(is_trunk_sealed(self.test_dir))
                with open(self.service_file, "a") as f:
                    f.write("# atomic edit\n")
                raise RuntimeError("simulated pipeline error")
        except RuntimeError:
            pass

        # Must be re-sealed despite error
        self.assertTrue(is_trunk_sealed(self.test_dir))

    def test_assert_write_permitted_citc_vs_trunk(self):
        """CitC worktree writes are always permitted; sealed trunk writes are blocked."""
        seal_trunk(self.test_dir)

        # CitC worktree write: permitted
        citc_file = self.test_dir / ".citc" / "stream_cl_test" / "foo.py"
        assert_write_permitted(citc_file, self.test_dir)

        # Trunk write: blocked
        with self.assertRaises(PermissionError) as ctx:
            assert_write_permitted(self.service_file, self.test_dir)
        self.assertIn("FUSE/POSIX TRUNK SEAL ACTIVE", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
