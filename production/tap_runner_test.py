#!/usr/bin/env python3
"""Unit tests for production/tap_runner.py."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from production.tap_runner import discover_affected_tests, run_tap


class TapRunnerTest(unittest.TestCase):
    def test_run_tap_passes_rootdir_and_pythonpath(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            (root / "base").mkdir()
            with patch("production.tap_runner.find_buildifier", return_value=None), \
                 patch("production.tap_runner.subprocess.run") as mock_run:
                mock_run.return_value = SimpleNamespace(returncode=0, stdout="1 passed", stderr="")
                res = run_tap(repo_root=root)
                self.assertEqual(res.exit_code, 0)
                cmd = mock_run.call_args[0][0]
                kwargs = mock_run.call_args[1]
                self.assertIn(f"--rootdir={root}", cmd)
                self.assertEqual(kwargs["env"]["PYTHONPATH"], str(root))

    def test_discover_affected_tests_maps_direct_and_test_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            (root / "production").mkdir()
            (root / "production" / "foo.py").write_text("x = 1\n", encoding="utf-8")
            (root / "production" / "foo_test.py").write_text("def test_ok(): pass\n", encoding="utf-8")
            (root / "services" / "vqlake").mkdir(parents=True)
            (root / "services" / "vqlake" / "bar_test.py").write_text("def test_ok(): pass\n", encoding="utf-8")

            def fake_git(cmd, **_kwargs):
                if cmd[:3] == ["git", "diff", "--name-only"]:
                    return SimpleNamespace(returncode=0, stdout="production/foo.py\n", stderr="")
                if cmd[:2] == ["git", "status"]:
                    return SimpleNamespace(returncode=0, stdout=" M services/vqlake/bar_test.py\n", stderr="")
                return SimpleNamespace(returncode=1, stdout="", stderr="")

            with patch("production.tap_runner.subprocess.run", side_effect=fake_git):
                affected = discover_affected_tests(root)
            self.assertEqual(
                affected,
                ["production/foo_test.py", "services/vqlake/bar_test.py"],
            )

    def test_discover_affected_tests_falls_back_to_package_tests(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            pkg = root / "services" / "botmart"
            pkg.mkdir(parents=True)
            (pkg / "helper.py").write_text("x = 1\n", encoding="utf-8")
            (pkg / "botmart_test.py").write_text("def test_a(): pass\n", encoding="utf-8")
            (pkg / "other_test.py").write_text("def test_b(): pass\n", encoding="utf-8")

            def fake_git(cmd, **_kwargs):
                if cmd[:3] == ["git", "diff", "--name-only"]:
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                if cmd[:2] == ["git", "status"]:
                    return SimpleNamespace(returncode=0, stdout="?? services/botmart/helper.py\n", stderr="")
                return SimpleNamespace(returncode=1, stdout="", stderr="")

            with patch("production.tap_runner.subprocess.run", side_effect=fake_git):
                affected = discover_affected_tests(root)
            self.assertEqual(
                affected,
                ["services/botmart/botmart_test.py", "services/botmart/other_test.py"],
            )

    def test_discover_affected_tests_empty_when_no_py_tests_affected(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            (root / ".agents" / "commands").mkdir(parents=True)
            (root / ".agents" / "commands" / "tap-fast.md").write_text("# tap-fast\n", encoding="utf-8")

            def fake_git(cmd, **_kwargs):
                if cmd[:3] == ["git", "diff", "--name-only"]:
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                if cmd[:2] == ["git", "status"]:
                    return SimpleNamespace(returncode=0, stdout="?? .agents/commands/tap-fast.md\n", stderr="")
                return SimpleNamespace(returncode=1, stdout="", stderr="")

            with patch("production.tap_runner.subprocess.run", side_effect=fake_git):
                affected = discover_affected_tests(root)
            self.assertEqual(affected, [])

    def test_run_tap_fast_returns_green_with_zero_tests_when_none_affected(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            with patch("production.tap_runner.discover_affected_tests", return_value=[]), \
                 patch("production.tap_runner.subprocess.run") as mock_run:
                res = run_tap(repo_root=root, fast=True)
                self.assertTrue(res.passed)
                self.assertEqual(res.exit_code, 0)
                self.assertEqual(res.tests_run, 0)
                self.assertTrue(res.buildifier_passed)
                self.assertTrue(res.pytest_passed)
                mock_run.assert_not_called()

    def test_run_tap_fast_runs_only_affected_tests_with_disable_socket(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            with patch("production.tap_runner.discover_affected_tests", return_value=["production/foo_test.py"]), \
                 patch("production.tap_runner.subprocess.run") as mock_run:
                mock_run.return_value = SimpleNamespace(returncode=0, stdout="3 passed", stderr="")
                res = run_tap(repo_root=root, fast=True)
                self.assertTrue(res.passed)
                self.assertEqual(res.exit_code, 0)
                self.assertEqual(res.tests_run, 3)
                cmd = mock_run.call_args[0][0]
                self.assertIn("pytest", cmd)
                self.assertIn("production/foo_test.py", cmd)
                self.assertIn("--disable-socket", cmd)
                self.assertNotIn("-n", cmd)

    def test_run_tap_fast_reports_failure_on_nonzero_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            with patch("production.tap_runner.discover_affected_tests", return_value=["production/foo_test.py"]), \
                 patch("production.tap_runner.subprocess.run") as mock_run:
                mock_run.return_value = SimpleNamespace(returncode=1, stdout="1 failed", stderr="")
                res = run_tap(repo_root=root, fast=True)
                self.assertFalse(res.passed)
                self.assertEqual(res.exit_code, 1)
                self.assertFalse(res.pytest_passed)

    def test_discover_affected_tests_includes_kythe_transitive_closure(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            (root / "base").mkdir()
            (root / "services" / "vqlake").mkdir(parents=True)
            (root / "services" / "botmart").mkdir(parents=True)

            (root / "base" / "core.py").write_text(
                "def compute(x):\n    return x + 1\n",
                encoding="utf-8",
            )
            (root / "services" / "vqlake" / "helper.py").write_text(
                "from base.core import compute\n\ndef wrap(v):\n    return compute(v)\n",
                encoding="utf-8",
            )
            (root / "services" / "botmart" / "consumer_test.py").write_text(
                "from services.vqlake.helper import wrap\n\ndef test_wrap():\n    assert wrap(1) == 2\n",
                encoding="utf-8",
            )
            (root / "services" / "botmart" / "unrelated_test.py").write_text(
                "def test_unrelated():\n    assert True\n",
                encoding="utf-8",
            )

            def fake_git(cmd, **_kwargs):
                if cmd[:3] == ["git", "diff", "--name-only"]:
                    return SimpleNamespace(returncode=0, stdout="base/core.py\n", stderr="")
                if cmd[:2] == ["git", "status"]:
                    return SimpleNamespace(returncode=0, stdout=" M base/core.py\n", stderr="")
                return SimpleNamespace(returncode=1, stdout="", stderr="")

            with patch("production.tap_runner.subprocess.run", side_effect=fake_git):
                affected = discover_affected_tests(root)

            self.assertIn("services/botmart/consumer_test.py", affected)
            self.assertNotIn("services/botmart/unrelated_test.py", affected)

    def test_discover_affected_tests_kythe_safe_fallback_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            (root / "production").mkdir()
            (root / "production" / "foo.py").write_text("x = 1\n", encoding="utf-8")
            (root / "production" / "foo_test.py").write_text("def test_ok(): pass\n", encoding="utf-8")

            def fake_git(cmd, **_kwargs):
                if cmd[:3] == ["git", "diff", "--name-only"]:
                    return SimpleNamespace(returncode=0, stdout="production/foo.py\n", stderr="")
                if cmd[:2] == ["git", "status"]:
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                return SimpleNamespace(returncode=1, stdout="", stderr="")

            with patch("production.tap_runner.subprocess.run", side_effect=fake_git), \
                 patch("util.kythe.build_code_graph", side_effect=RuntimeError("kythe unavailable")):
                affected = discover_affected_tests(root)

            self.assertEqual(affected, ["production/foo_test.py"])

    def test_run_tap_sha256_cache_hit_and_miss_on_imported_module_change(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            (root / "production").mkdir()
            mod_file = root / "production" / "calc.py"
            test_file = root / "production" / "calc_test.py"
            mod_file.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            test_file.write_text(
                "from production.calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
                encoding="utf-8",
            )

            # Run 1: cold cache -> miss, runs pytest, populates .citc/tap_cache.json
            with patch("production.tap_runner.discover_affected_tests", return_value=["production/calc_test.py"]), \
                 patch("production.tap_runner.subprocess.run") as mock_run:
                mock_run.return_value = SimpleNamespace(returncode=0, stdout="1 passed", stderr="")
                res1 = run_tap(repo_root=root, fast=True)
                self.assertTrue(res1.passed)
                self.assertEqual(res1.tests_run, 1)
                self.assertEqual(res1.cache_hits, 0)
                self.assertEqual(mock_run.call_count, 1)

            cache_path = root / ".citc" / "tap_cache.json"
            self.assertTrue(cache_path.is_file())
            cache_data = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertIn("production/calc_test.py", cache_data.get("targets", {}))

            # Run 2: unchanged -> 0ms cache hit, subprocess.run NOT called
            with patch("production.tap_runner.discover_affected_tests", return_value=["production/calc_test.py"]), \
                 patch("production.tap_runner.subprocess.run") as mock_run:
                res2 = run_tap(repo_root=root, fast=True)
                self.assertTrue(res2.passed)
                self.assertEqual(res2.exit_code, 0)
                self.assertEqual(res2.tests_run, 1)
                self.assertEqual(res2.cache_hits, 1)
                self.assertEqual(res2.duration_ms, 0.0)
                mock_run.assert_not_called()

            # Run 3: edit imported module (not test file) -> cache miss, re-runs pytest
            mod_file.write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf-8")
            with patch("production.tap_runner.discover_affected_tests", return_value=["production/calc_test.py"]), \
                 patch("production.tap_runner.subprocess.run") as mock_run:
                mock_run.return_value = SimpleNamespace(returncode=0, stdout="1 passed", stderr="")
                res3 = run_tap(repo_root=root, fast=True)
                self.assertTrue(res3.passed)
                self.assertEqual(res3.cache_hits, 0)
                self.assertEqual(mock_run.call_count, 1)

    def test_run_tap_sha256_cache_never_serves_failed_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            (root / "production").mkdir()
            test_file = root / "production" / "broken_test.py"
            test_file.write_text("def test_fail():\n    assert False\n", encoding="utf-8")

            # Run 1: fails -> must not be cached as passing
            with patch("production.tap_runner.find_buildifier", return_value=None), \
                 patch("production.tap_runner.subprocess.run") as mock_run:
                mock_run.return_value = SimpleNamespace(returncode=1, stdout="1 failed", stderr="")
                res1 = run_tap(repo_root=root, fast=False)
                self.assertFalse(res1.passed)
                self.assertEqual(res1.exit_code, 1)
                self.assertEqual(res1.cache_hits, 0)
                self.assertEqual(mock_run.call_count, 1)

            # Run 2: still unchanged, must re-run because previous run failed
            with patch("production.tap_runner.find_buildifier", return_value=None), \
                 patch("production.tap_runner.subprocess.run") as mock_run:
                mock_run.return_value = SimpleNamespace(returncode=0, stdout="1 passed", stderr="")
                res2 = run_tap(repo_root=root, fast=False)
                self.assertTrue(res2.passed)
                self.assertEqual(res2.cache_hits, 0)
                self.assertEqual(mock_run.call_count, 1)

            # Run 3: now passing and unchanged -> served from cache
            with patch("production.tap_runner.find_buildifier", return_value=None), \
                 patch("production.tap_runner.subprocess.run") as mock_run:
                res3 = run_tap(repo_root=root, fast=False)
                self.assertTrue(res3.passed)
                self.assertEqual(res3.cache_hits, 1)
                self.assertEqual(res3.tests_run, 1)
                self.assertEqual(res3.duration_ms, 0.0)
                mock_run.assert_not_called()

    def test_run_tap_sha256_cache_mixed_hit_and_miss(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            (root / "production").mkdir()
            t1 = root / "production" / "alpha_test.py"
            t2 = root / "production" / "beta_test.py"
            t1.write_text("def test_a():\n    assert True\n", encoding="utf-8")
            t2.write_text("def test_b():\n    assert True\n", encoding="utf-8")

            with patch("production.tap_runner.find_buildifier", return_value=None), \
                 patch("production.tap_runner.subprocess.run") as mock_run:
                mock_run.return_value = SimpleNamespace(returncode=0, stdout="2 passed", stderr="")
                res1 = run_tap(repo_root=root, fast=False)
                self.assertEqual(res1.cache_hits, 0)
                self.assertEqual(res1.tests_run, 2)

            # Mutate only beta_test.py -> alpha_test.py hits cache, only beta_test.py re-runs
            t2.write_text("def test_b():\n    assert 1 == 1\n", encoding="utf-8")
            with patch("production.tap_runner.find_buildifier", return_value=None), \
                 patch("production.tap_runner.subprocess.run") as mock_run:
                mock_run.return_value = SimpleNamespace(returncode=0, stdout="1 passed", stderr="")
                res2 = run_tap(repo_root=root, fast=False)
                self.assertTrue(res2.passed)
                self.assertEqual(res2.cache_hits, 1)
                self.assertEqual(res2.tests_run, 2)
                cmd = mock_run.call_args[0][0]
                self.assertIn("production/beta_test.py", cmd)
                self.assertNotIn("production/alpha_test.py", cmd)

    def test_run_tap_invokes_culprit_finder_on_sponge_regression_and_emits_culprit_sha(self) -> None:
        from base.sponge import get_test_history, record_test_result
        from production.culprit_finder import CulpritResult

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            (root / ".git").mkdir()
            (root / "production").mkdir()
            (root / "production" / "broken_test.py").write_text("def test_fail():\n    assert False\n", encoding="utf-8")

            record_test_result(
                test_name="TAP_PARALLEL_HERMETIC_BATTERY (1 tests)",
                status="PASSED",
                duration_ms=10.0,
                exit_code=0,
                git_commit_sha="1111111abcdef",
                repo_root=root,
            )

            def fake_sub(cmd, **_kwargs):
                if cmd[:3] == ["git", "rev-parse", "HEAD"]:
                    return SimpleNamespace(returncode=0, stdout="2222222fedcba\n", stderr="")
                return SimpleNamespace(returncode=1, stdout="1 failed", stderr="")

            with patch("production.tap_runner.find_buildifier", return_value=None), \
                 patch("production.tap_runner.subprocess.run", side_effect=fake_sub), \
                 patch(
                     "production.culprit_finder.find_culprit",
                     return_value=CulpritResult(
                         exit_code=0,
                         culprit_sha="deadbeef1234567",
                         summary="deadbeef1234567 is the first bad commit",
                     ),
                 ) as mock_culprit:
                res = run_tap(repo_root=root, fast=False)

            self.assertFalse(res.passed)
            self.assertEqual(res.exit_code, 1)
            self.assertEqual(res.culprit_sha, "deadbeef1234567")
            self.assertIn("CULPRIT_SHA=deadbeef1234567", res.details)
            mock_culprit.assert_called_once()
            self.assertEqual(mock_culprit.call_args.kwargs["good_ref"], "1111111abcdef")
            self.assertEqual(mock_culprit.call_args.kwargs["bad_ref"], "2222222fedcba")
            self.assertEqual(mock_culprit.call_args.kwargs["repo_root"], root)

            # Verify Sponge persisted error_message containing CULPRIT_SHA
            import duckdb
            con = duckdb.connect(str(root / ".agents" / "telemetry" / "sponge.duckdb"))
            try:
                rows = con.execute(
                    "SELECT status, exit_code, git_commit_sha, error_message FROM test_runs ORDER BY timestamp_iso DESC LIMIT 1"
                ).fetchall()
            finally:
                con.close()
            self.assertEqual(rows[0][0], "FAILED")
            self.assertEqual(rows[0][1], 1)
            self.assertEqual(rows[0][2], "2222222fedcba")
            self.assertIn("CULPRIT_SHA=deadbeef1234567", rows[0][3])
            self.assertTrue(get_test_history(limit=5, repo_root=root))

    def test_run_tap_fast_invokes_culprit_finder_from_cache_last_green_sha(self) -> None:
        import json
        from production.culprit_finder import CulpritResult

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            (root / ".git").mkdir()
            (root / ".citc").mkdir()
            (root / ".citc" / "tap_cache.json").write_text(
                json.dumps({"version": 1, "targets": {}, "last_green_sha": "aaaaaaa1111111"}),
                encoding="utf-8",
            )
            (root / "production").mkdir()
            (root / "production" / "foo_test.py").write_text("def test_fail():\n    assert False\n", encoding="utf-8")

            def fake_sub(cmd, **_kwargs):
                if cmd[:3] == ["git", "rev-parse", "HEAD"]:
                    return SimpleNamespace(returncode=0, stdout="bbbbbbb2222222\n", stderr="")
                return SimpleNamespace(returncode=1, stdout="1 failed", stderr="")

            with patch("production.tap_runner.discover_affected_tests", return_value=["production/foo_test.py"]), \
                 patch("production.tap_runner.subprocess.run", side_effect=fake_sub), \
                 patch(
                     "production.culprit_finder.find_culprit",
                     return_value=CulpritResult(
                         exit_code=0,
                         culprit_sha="cafebabe9999",
                         summary="cafebabe9999 is the first bad commit",
                     ),
                 ) as mock_culprit:
                res = run_tap(repo_root=root, fast=True)

            self.assertFalse(res.passed)
            self.assertEqual(res.exit_code, 1)
            self.assertEqual(res.culprit_sha, "cafebabe9999")
            self.assertIn("CULPRIT_SHA=cafebabe9999", res.details)
            mock_culprit.assert_called_once()
            self.assertEqual(mock_culprit.call_args.kwargs["good_ref"], "aaaaaaa1111111")
            self.assertEqual(mock_culprit.call_args.kwargs["bad_ref"], "bbbbbbb2222222")

    def test_run_tap_skips_culprit_finder_when_head_equals_last_green_or_bisecting(self) -> None:
        from base.sponge import record_test_result

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            (root / ".git").mkdir()
            (root / "production").mkdir()
            (root / "production" / "broken_test.py").write_text("def test_fail():\n    assert False\n", encoding="utf-8")

            record_test_result(
                test_name="TAP_PARALLEL_HERMETIC_BATTERY (1 tests)",
                status="PASSED",
                duration_ms=10.0,
                exit_code=0,
                git_commit_sha="1111111abcdef",
                repo_root=root,
            )

            def fake_sub_same(cmd, **_kwargs):
                if cmd[:3] == ["git", "rev-parse", "HEAD"]:
                    return SimpleNamespace(returncode=0, stdout="1111111abcdef\n", stderr="")
                return SimpleNamespace(returncode=1, stdout="1 failed", stderr="")

            with patch("production.tap_runner.find_buildifier", return_value=None), \
                 patch("production.tap_runner.subprocess.run", side_effect=fake_sub_same), \
                 patch("production.culprit_finder.find_culprit") as mock_culprit:
                res_same = run_tap(repo_root=root, fast=False)
                self.assertEqual(res_same.exit_code, 1)
                self.assertIsNone(res_same.culprit_sha)
                self.assertNotIn("CULPRIT_SHA=", res_same.details)
                mock_culprit.assert_not_called()

            def fake_sub_diff(cmd, **_kwargs):
                if cmd[:3] == ["git", "rev-parse", "HEAD"]:
                    return SimpleNamespace(returncode=0, stdout="2222222fedcba\n", stderr="")
                return SimpleNamespace(returncode=1, stdout="1 failed", stderr="")

            with patch.dict("os.environ", {"TAP_CULPRIT_BISECT": "1"}), \
                 patch("production.tap_runner.find_buildifier", return_value=None), \
                 patch("production.tap_runner.subprocess.run", side_effect=fake_sub_diff), \
                 patch("production.culprit_finder.find_culprit") as mock_culprit:
                res_bisect = run_tap(repo_root=root, fast=False)
                self.assertEqual(res_bisect.exit_code, 1)
                self.assertIsNone(res_bisect.culprit_sha)
                mock_culprit.assert_not_called()

    def test_run_tap_green_persists_last_green_sha_for_subsequent_regression(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            (root / ".git").mkdir()
            (root / "production").mkdir()
            (root / "production" / "ok_test.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")

            def fake_sub(cmd, **_kwargs):
                if cmd[:3] == ["git", "rev-parse", "HEAD"]:
                    return SimpleNamespace(returncode=0, stdout="9999999abcdef\n", stderr="")
                return SimpleNamespace(returncode=0, stdout="1 passed", stderr="")

            with patch("production.tap_runner.find_buildifier", return_value=None), \
                 patch("production.tap_runner.subprocess.run", side_effect=fake_sub):
                res = run_tap(repo_root=root, fast=False)

            self.assertTrue(res.passed)
            cache_data = json.loads((root / ".citc" / "tap_cache.json").read_text(encoding="utf-8"))
            self.assertEqual(cache_data.get("last_green_sha"), "9999999abcdef")

    def test_run_tap_fails_closed_on_pytest_exit_5(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            (root / "production").mkdir()
            (root / "production" / "empty_test.py").write_text("# no tests\n", encoding="utf-8")

            with patch("production.tap_runner.find_buildifier", return_value=None), \
                 patch("production.tap_runner.subprocess.run") as mock_run:
                mock_run.return_value = SimpleNamespace(
                    returncode=5,
                    stdout="collected 0 items\n\nno tests ran in 0.01s\n",
                    stderr="",
                )
                res = run_tap(repo_root=root, fast=False)
                self.assertFalse(res.passed)
                self.assertEqual(res.exit_code, 1)
                self.assertFalse(res.pytest_passed)

            with patch("production.tap_runner.discover_affected_tests", return_value=["production/empty_test.py"]), \
                 patch("production.tap_runner.subprocess.run") as mock_run:
                mock_run.return_value = SimpleNamespace(
                    returncode=5,
                    stdout="collected 0 items\n\nno tests ran in 0.01s\n",
                    stderr="",
                )
                res_fast = run_tap(repo_root=root, fast=True)
                self.assertFalse(res_fast.passed)
                self.assertEqual(res_fast.exit_code, 1)
                self.assertFalse(res_fast.pytest_passed)

    def test_run_tap_fails_closed_on_collected_0_items_even_if_exit_0(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            (root / "production").mkdir()
            (root / "production" / "empty_test.py").write_text("# no tests\n", encoding="utf-8")

            with patch("production.tap_runner.find_buildifier", return_value=None), \
                 patch("production.tap_runner.subprocess.run") as mock_run:
                mock_run.return_value = SimpleNamespace(
                    returncode=0,
                    stdout="collected 0 items\n\nno tests ran in 0.01s\n",
                    stderr="",
                )
                res = run_tap(repo_root=root, fast=False)
                self.assertFalse(res.passed)
                self.assertEqual(res.exit_code, 1)
                self.assertFalse(res.pytest_passed)

            with patch("production.tap_runner.discover_affected_tests", return_value=["production/empty_test.py"]), \
                 patch("production.tap_runner.subprocess.run") as mock_run:
                mock_run.return_value = SimpleNamespace(
                    returncode=0,
                    stdout="collected 0 items\n",
                    stderr="",
                )
                res_fast = run_tap(repo_root=root, fast=True)
                self.assertFalse(res_fast.passed)
                self.assertEqual(res_fast.exit_code, 1)
                self.assertFalse(res_fast.pytest_passed)

    def test_run_tap_real_pytest_empty_test_file_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            (root / "production").mkdir()
            (root / "production" / "empty_test.py").write_text("# intentionally empty\n", encoding="utf-8")

            with patch("production.tap_runner.find_buildifier", return_value=None):
                res = run_tap(repo_root=root, num_cores=1, fast=False, use_cache=False)
            self.assertFalse(res.passed)
            self.assertEqual(res.exit_code, 1)
            self.assertFalse(res.pytest_passed)


if __name__ == "__main__":
    unittest.main()
