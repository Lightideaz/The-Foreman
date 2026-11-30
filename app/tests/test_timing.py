"""Timing helper and unit tests for listing the slowest unittest cases (never runs the full suite in a test)."""
import io
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import (
    TimedTestResult,
    TimedTextTestRunner,
    format_slowest,
    git,
    main as helpers_timing_main,
    make_repo,
    run_timed,
    slowest_tests,
)

from connect_room import proc


def measure_suite(suite: unittest.TestSuite, top: int = 20,
                  verbosity: int = 0) -> tuple[TimedTestResult, list[tuple[float, str]]]:
    """Run an explicit TestSuite with timing and return (result, slowest_tests)."""
    buf = io.StringIO()
    runner = TimedTextTestRunner(stream=buf, verbosity=verbosity)
    result = runner.run(suite)
    return result, slowest_tests(result.timings, limit=top)


class TimingHelperTests(unittest.TestCase):
    def test_measure_suite_orders_slowest_first_and_respects_top_limit(self):
        class SampleCase(unittest.TestCase):
            def test_fast(self):
                self.assertTrue(True)

            def test_slower(self):
                time.sleep(0.03)
                self.assertTrue(True)

        suite = unittest.TestSuite([SampleCase("test_fast"), SampleCase("test_slower")])
        result, top_one = measure_suite(suite, top=1)
        self.assertTrue(result.wasSuccessful())
        self.assertEqual(len(result.timings), 2)
        self.assertEqual(len(top_one), 1)
        self.assertTrue(top_one[0][1].endswith("test_slower"))
        self.assertGreaterEqual(top_one[0][0], 0.02)

    def test_slowest_tests_and_format_slowest_handle_empty_and_limits(self):
        self.assertEqual(slowest_tests(None), [])
        self.assertEqual(slowest_tests([]), [])
        self.assertEqual(slowest_tests([(1.0, "a")], limit=0), [])
        self.assertEqual(slowest_tests([(1.0, "a")], limit=-5), [])
        self.assertEqual(format_slowest([]), "No timed tests.")

        timings = [(0.1, "z_test"), (0.5, "b_test"), (0.5, "a_test"), (1.25, "c_test")]
        self.assertEqual(
            slowest_tests(timings, limit=3),
            [(1.25, "c_test"), (0.5, "a_test"), (0.5, "b_test")],
        )
        formatted = format_slowest(timings, limit=2)
        self.assertIn("Slowest 2 tests:", formatted)
        self.assertIn("1.250s  c_test", formatted)
        self.assertIn("0.500s  a_test", formatted)
        self.assertNotIn("z_test", formatted)

    def test_run_timed_and_cli_on_isolated_temp_directory(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            tdir = Path(tmp)
            (tdir / "test_sample.py").write_text(
                "import unittest\n"
                "class Sample(unittest.TestCase):\n"
                "    def test_one(self):\n"
                "        self.assertEqual(1 + 1, 2)\n"
                "    def test_two(self):\n"
                "        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            buf = io.StringIO()
            result, top = run_timed(start_dir=tdir, top_level_dir=tdir, top=20, verbosity=2, stream=buf)
            self.assertTrue(result.wasSuccessful())
            self.assertEqual(len(top), 2)

            cli_buf = io.StringIO()
            rc = helpers_timing_main(["-s", str(tdir), "-t", str(tdir), "--top", "1", "-v"], stream=cli_buf)
            self.assertEqual(rc, 0)
            out = cli_buf.getvalue()
            self.assertIn("Slowest 1 tests:", out)
            self.assertIn("test_sample.Sample.", out)


class SpeedupRegressionTests(unittest.TestCase):
    def test_make_repo_copies_clean_isolated_repos(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d1, \
                tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d2:
            r1 = make_repo(Path(d1))
            r2 = make_repo(Path(d2))
            self.assertEqual(git(r1, "status", "--porcelain"), "")
            self.assertEqual(git(r2, "status", "--porcelain"), "")
            (r1 / "src" / "greet.js").write_text("// dirty\n", encoding="utf-8")
            self.assertNotEqual(git(r1, "status", "--porcelain"), "")
            self.assertEqual(git(r2, "status", "--porcelain"), "")

    def test_proc_passes_stdin_devnull_and_skips_dead_pid(self):
        with mock.patch.object(proc, "IS_WINDOWS", True), \
                mock.patch.object(proc, "is_alive", return_value=False), \
                mock.patch("subprocess.run") as run_mock:
            self.assertFalse(proc.kill_tree(12345))
            run_mock.assert_not_called()

        with mock.patch.object(proc, "IS_WINDOWS", True), \
                mock.patch.object(proc, "is_alive", return_value=True), \
                mock.patch("subprocess.run", return_value=mock.Mock(returncode=0)) as run_mock:
            self.assertTrue(proc.kill_tree(12345))
            self.assertEqual(run_mock.call_args.kwargs.get("stdin"), subprocess.DEVNULL)

        with mock.patch.object(proc, "IS_WINDOWS", True), \
                mock.patch.object(proc, "is_alive", return_value=True), \
                mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("taskkill", 10)):
            self.assertFalse(proc.kill_tree(12345))

        with mock.patch.object(proc, "IS_WINDOWS", True), \
                mock.patch("subprocess.run", return_value=mock.Mock(stdout=b'"language_server.exe","123"\n')) as run_mock:
            found = proc.running_image_names(("language_server.exe",))
            self.assertEqual(found, ["language_server.exe"])
            self.assertEqual(run_mock.call_args.kwargs.get("stdin"), subprocess.DEVNULL)


if __name__ == "__main__":
    sys.exit(helpers_timing_main())
