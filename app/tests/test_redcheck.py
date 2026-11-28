"""Unit and lifecycle tests for red-check verification and slower-verify notices."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("GIT_CONFIG_COUNT", "1")
os.environ.setdefault("GIT_CONFIG_KEY_0", "safe.directory")
os.environ.setdefault("GIT_CONFIG_VALUE_0", "*")

from helpers import PY, TOOL_HOME, RoomCase, git, read_run

from connect_room import config, redcheck, review, verify
from connect_room.errors import ConfigError
from connect_room.state import Room


def _init_git_repo(root: Path) -> tuple[Path, str]:
    repo = root / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (repo / "src" / "calc.py").write_text("def sub(a, b):\n    return a - b\n", encoding="utf-8", newline="\n")
    (repo / "tests" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (repo / "tests" / "test_existing.py").write_text(
        "import unittest\nfrom src.calc import sub\n\n\n"
        "class ExistingTest(unittest.TestCase):\n"
        "    def test_sub(self):\n"
        "        self.assertEqual(sub(5, 2), 3)\n",
        encoding="utf-8",
        newline="\n",
    )
    git(repo, "init", "-q", "-b", "main")
    for key, val in (("user.name", "Test"), ("user.email", "test@localhost"), ("core.autocrlf", "false")):
        git(repo, "config", key, val)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    base_sha = git(repo, "rev-parse", "HEAD")
    return repo, base_sha


def _worktree_paths(repo: Path) -> list[str]:
    out = git(repo, "worktree", "list", "--porcelain")
    return [line[len("worktree "):] for line in out.splitlines() if line.startswith("worktree ")]


class RedCheckConfigTests(unittest.TestCase):
    BASE = "[project]\nname = 'x'\nrepo = 'D:\\Some Path\\repo'\n[agent]\ncommand = 'C:\\x\\agy.exe'\n"

    def _load(self, extra: str = "") -> dict:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "room.toml"
            path.write_text(self.BASE + extra, encoding="utf-8")
            return config.load_room_config(path)

    def test_r1_config_default_and_validation(self):
        cfg = self._load()
        self.assertIs(cfg["verify"]["red_check"], False)
        cfg_on = self._load("[verify]\nred_check = true\n")
        self.assertIs(cfg_on["verify"]["red_check"], True)
        with self.assertRaisesRegex(ConfigError, "true/false"):
            self._load("[verify]\nred_check = 'yes'\n")

    def test_r1_template_documents_red_check(self):
        text = (TOOL_HOME / "templates" / "room.toml").read_text(encoding="utf-8")
        self.assertIn("red_check", text)
        rendered = (
            text.replace("@@NAME@@", "'demo'")
            .replace("@@REPO@@", "'D:\\demo'")
            .replace("@@BASE@@", "'main'")
            .replace("@@AGENT@@", "'C:\\agy.exe'")
        )
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "room.toml"
            path.write_text(rendered, encoding="utf-8")
            cfg = config.load_room_config(path)
        self.assertIs(cfg["verify"]["red_check"], False)


class RedCheckRunnerTests(unittest.TestCase):
    UNITTEST_CMD = f'"{PY}" -m unittest discover -s tests -q'

    def test_r2_real_test_is_caught(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            repo, base_sha = _init_git_repo(Path(d))
            (repo / "src" / "calc.py").write_text(
                "def sub(a, b):\n    return a - b\n\ndef add(a, b):\n    return a + b\n",
                encoding="utf-8",
                newline="\n",
            )
            (repo / "tests" / "test_add.py").write_text(
                "import unittest\nfrom src.calc import add\n\n\n"
                "class AddTest(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(add(2, 3), 5)\n",
                encoding="utf-8",
                newline="\n",
            )
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "add calc.add and test")
            head_sha = git(repo, "rev-parse", "HEAD")

            res = redcheck.run(repo, base_sha, head_sha, ["src/calc.py", "tests/test_add.py"], [self.UNITTEST_CMD], 60)
            self.assertEqual(res["status"], "caught")
            self.assertEqual(res["passed_commands"], [])
            self.assertIsInstance(res["duration_s"], float)
            self.assertIn("failed on base", res["reason"])
            self.assertEqual(len(_worktree_paths(repo)), 1)

    def test_r2_fake_test_is_not_caught(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            repo, base_sha = _init_git_repo(Path(d))
            (repo / "tests" / "test_fake.py").write_text(
                "import unittest\n\n\n"
                "class FakeTest(unittest.TestCase):\n"
                "    def test_truth(self):\n"
                "        self.assertTrue(True)\n",
                encoding="utf-8",
                newline="\n",
            )
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "fake test")
            head_sha = git(repo, "rev-parse", "HEAD")

            res = redcheck.run(repo, base_sha, head_sha, ["tests/test_fake.py"], [self.UNITTEST_CMD], 60)
            self.assertEqual(res["status"], "not_caught")
            self.assertEqual(res["passed_commands"], [self.UNITTEST_CMD])
            self.assertEqual(len(_worktree_paths(repo)), 1)

    def test_r2_no_test_files_is_skipped(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            repo, base_sha = _init_git_repo(Path(d))
            (repo / "src" / "calc.py").write_text("def sub(a, b):\n    return a - b\n\n", encoding="utf-8")
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "code only")
            head_sha = git(repo, "rev-parse", "HEAD")

            res = redcheck.run(repo, base_sha, head_sha, ["src/calc.py"], [self.UNITTEST_CMD], 60)
            self.assertEqual(res["status"], "skipped")
            self.assertEqual(res["passed_commands"], [])
            self.assertIn("no test files", res["reason"])

            res_empty = redcheck.run(repo, base_sha, head_sha, [], [self.UNITTEST_CMD], 60)
            self.assertEqual(res_empty["status"], "skipped")
            self.assertEqual(len(_worktree_paths(repo)), 1)

    def test_r2_worktree_removed_on_error_and_timeout(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            repo, base_sha = _init_git_repo(Path(d))
            (repo / "tests" / "test_slow.py").write_text(
                "import time, unittest\n\n\n"
                "class SlowTest(unittest.TestCase):\n"
                "    def test_sleep(self):\n"
                "        time.sleep(2)\n",
                encoding="utf-8",
                newline="\n",
            )
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "slow test")
            head_sha = git(repo, "rev-parse", "HEAD")

            res_timeout = redcheck.run(repo, base_sha, head_sha, ["tests/test_slow.py"], [self.UNITTEST_CMD], 0.3)
            self.assertEqual(res_timeout["status"], "error")
            self.assertIn("timed out", res_timeout["reason"])
            self.assertEqual(len(_worktree_paths(repo)), 1)

            with mock.patch("connect_room.redcheck._run_command", side_effect=OSError("boom")):
                res_err = redcheck.run(repo, base_sha, head_sha, ["tests/test_slow.py"], [self.UNITTEST_CMD], 60)
            self.assertEqual(res_err["status"], "error")
            self.assertIn("boom", res_err["reason"])
            self.assertEqual(len(_worktree_paths(repo)), 1)

    def test_r2_test_pattern_matches_js_and_ts_paths(self):
        self.assertTrue(review.is_test_file("src/greet.test.js"))
        self.assertTrue(review.is_test_file("src/greet.spec.ts"))
        self.assertTrue(review.is_test_file("pkg/__tests__/mod.tsx"))
        self.assertTrue(review.is_test_file("tests/test_calc.py"))
        self.assertFalse(review.is_test_file("src/calc.py"))


class RedCheckLifecycleTests(RoomCase):
    UNITTEST_CMD = f'"{PY}" -m unittest discover -s tests -q'
    verify = (UNITTEST_CMD,)
    room_run = "after_review"

    def setUp(self):
        super().setUp()
        (self.repo / "src" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
        (self.repo / "src" / "calc.py").write_text("def sub(a, b):\n    return a - b\n", encoding="utf-8", newline="\n")
        (self.repo / "tests").mkdir(parents=True)
        (self.repo / "tests" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
        (self.repo / "tests" / "test_base.py").write_text(
            "import unittest\nfrom src.calc import sub\n\n\n"
            "class BaseTest(unittest.TestCase):\n"
            "    def test_sub(self):\n"
            "        self.assertEqual(sub(4, 1), 3)\n",
            encoding="utf-8",
            newline="\n",
        )
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "add python calc and base test")

    def _enable_red_check(self, enabled: bool = True):
        toml = self.room / "room.toml"
        text = toml.read_text(encoding="utf-8")
        val = "true" if enabled else "false"
        text = text.replace('room_run = "after_review"', f'room_run = "after_review"\nred_check = {val}')
        toml.write_text(text, encoding="utf-8")

    def test_r3_verify_flags_not_caught_in_record_run_and_review(self):
        self._enable_red_check(True)
        tid = self.new_task(allowed=("src/", "tests/"))
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)

        (self.repo / "tests" / "test_fake.py").write_text(
            "import unittest\n\n\n"
            "class FakeTest(unittest.TestCase):\n"
            "    def test_fake(self):\n"
            "        self.assertTrue(True)\n",
            encoding="utf-8",
            newline="\n",
        )
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "agent added fake test")

        code, out, err = self.cli("verify", tid)
        self.assertEqual(code, 0, err)
        self.assertIn("PASSED", out)
        self.assertIn("TESTS_PASS_WITHOUT_CHANGE", out)

        vrec = json.loads((self.room / "tasks" / tid / "rounds" / "1" / "verify-manual-1.json").read_text(encoding="utf-8"))
        self.assertEqual(vrec["status"], "PASSED")
        self.assertEqual(vrec["red_check"]["status"], "not_caught")
        self.assertIn("TESTS_PASS_WITHOUT_CHANGE", vrec["warnings"])

        run = read_run(self.room, tid)
        self.assertIn("TESTS_PASS_WITHOUT_CHANGE", run["warnings"])
        self.assertEqual(run["verdict_hint"], "NEEDS_ATTENTION")

        brief = (self.room / "tasks" / tid / "rounds" / "1" / "review.md").read_text(encoding="utf-8")
        self.assertIn("TESTS_PASS_WITHOUT_CHANGE", brief)
        self.assertIn("not_caught", brief)
        self.assertEqual(len(_worktree_paths(self.repo)), 1)

    def test_r3_verify_real_test_caught_has_no_warning(self):
        self._enable_red_check(True)
        tid = self.new_task(allowed=("src/", "tests/"))
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)

        (self.repo / "src" / "calc.py").write_text(
            "def sub(a, b):\n    return a - b\n\ndef mul(a, b):\n    return a * b\n",
            encoding="utf-8",
            newline="\n",
        )
        (self.repo / "tests" / "test_mul.py").write_text(
            "import unittest\nfrom src.calc import mul\n\n\n"
            "class MulTest(unittest.TestCase):\n"
            "    def test_mul(self):\n"
            "        self.assertEqual(mul(3, 4), 12)\n",
            encoding="utf-8",
            newline="\n",
        )
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "add mul and real test")

        code, out, err = self.cli("verify", tid)
        self.assertEqual(code, 0, err)
        self.assertIn("red check: caught", out)
        self.assertNotIn("TESTS_PASS_WITHOUT_CHANGE", out)

        vrec = json.loads((self.room / "tasks" / tid / "rounds" / "1" / "verify-manual-1.json").read_text(encoding="utf-8"))
        self.assertEqual(vrec["red_check"]["status"], "caught")
        self.assertNotIn("warnings", vrec)

        run = read_run(self.room, tid)
        self.assertNotIn("TESTS_PASS_WITHOUT_CHANGE", run["warnings"])
        self.assertEqual(run["verdict_hint"], "READY_FOR_REVIEW")

        brief = (self.room / "tasks" / tid / "rounds" / "1" / "review.md").read_text(encoding="utf-8")
        self.assertIn("red check: **caught**", brief)
        self.assertNotIn("TESTS_PASS_WITHOUT_CHANGE", brief)

    def test_r3_disabled_or_failed_verify_skips_red_check(self):
        tid = self.new_task(allowed=("src/", "tests/"))
        self.dispatch(tid, "done_ok")
        code, _, err = self.cli("verify", tid)
        self.assertEqual(code, 0, err)
        vrec = json.loads((self.room / "tasks" / tid / "rounds" / "1" / "verify-manual-1.json").read_text(encoding="utf-8"))
        self.assertNotIn("red_check", vrec)

        self._enable_red_check(True)
        (self.repo / "tests" / "test_bad.py").write_text(
            "import unittest\n\n\nclass BadTest(unittest.TestCase):\n    def test_fail(self):\n        self.fail('boom')\n",
            encoding="utf-8",
            newline="\n",
        )
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "failing test")
        code, _, err = self.cli("verify", tid)
        self.assertEqual(code, 0, err)
        vrec2 = json.loads((self.room / "tasks" / tid / "rounds" / "1" / "verify-manual-2.json").read_text(encoding="utf-8"))
        self.assertEqual(vrec2["status"], "FAILED")
        self.assertNotIn("red_check", vrec2)

    def test_r4_slower_notice_from_accepted_history(self):
        t1 = self.new_task()
        self.assertEqual(self.dispatch(t1, "done_ok")[0], 0)
        with mock.patch("connect_room.proc.run_logged", return_value={"exit_code": 0, "timed_out": False, "duration_s": 1.0}):
            self.assertEqual(self.cli("verify", t1)[0], 0)
        self.assertEqual(self.cli("accept", t1, "-m", "feat: first")[0], 0)

        t2 = self.new_task()
        self.assertEqual(self.dispatch(t2, "done_ok")[0], 0)
        with mock.patch("connect_room.proc.run_logged", return_value={"exit_code": 0, "timed_out": False, "duration_s": 7.0}):
            code, out, err = self.cli("verify", t2)
        self.assertEqual(code, 0, err)
        expected_notice = f"VERIFY_SLOWER ({self.UNITTEST_CMD}, 1s -> 7s)"
        self.assertIn(expected_notice, out)

        vrec = json.loads((self.room / "tasks" / t2 / "rounds" / "1" / "verify-manual-1.json").read_text(encoding="utf-8"))
        self.assertEqual(vrec["notices"], [expected_notice])
        self.assertNotIn("warnings", vrec)

        run = read_run(self.room, t2)
        self.assertIn(expected_notice, run["notices"])
        self.assertEqual(run["warnings"], [])
        self.assertEqual(run["verdict_hint"], "READY_FOR_REVIEW")

        brief = (self.room / "tasks" / t2 / "rounds" / "1" / "review.md").read_text(encoding="utf-8")
        self.assertIn(expected_notice, brief)

    def test_r4_slower_notice_thresholds_and_non_accepted_tasks(self):
        t1 = self.new_task()
        self.assertEqual(self.dispatch(t1, "done_ok")[0], 0)
        with mock.patch("connect_room.proc.run_logged", return_value={"exit_code": 0, "timed_out": False, "duration_s": 1.0}):
            self.assertEqual(self.cli("verify", t1)[0], 0)
        self.assertEqual(self.cli("reject", t1)[0], 0)

        room = Room.open(self.room)
        # Rejected task is not on base branch history, so no baseline yet
        self.assertEqual(verify.slower_notices(room, [{"command": self.UNITTEST_CMD, "duration_s": 10.0}]), [])

        # Accept t2 with 10s baseline (from run.json verify when room_run = after_round style)
        t2 = self.new_task()
        self.assertEqual(self.dispatch(t2, "done_ok")[0], 0)
        with mock.patch("connect_room.proc.run_logged", return_value={"exit_code": 0, "timed_out": False, "duration_s": 10.0}):
            self.assertEqual(self.cli("verify", t2)[0], 0)
        self.assertEqual(self.cli("accept", t2, "-m", "feat: second")[0], 0)

        # Exactly 2x (20s vs 10s) is NOT > 2x
        self.assertEqual(verify.slower_notices(room, [{"command": self.UNITTEST_CMD, "duration_s": 20.0}]), [])
        # > 2x and >= 5s longer (21s vs 10s) triggers notice
        self.assertEqual(
            verify.slower_notices(room, [{"command": self.UNITTEST_CMD, "duration_s": 21.0}]),
            [f"VERIFY_SLOWER ({self.UNITTEST_CMD}, 10s -> 21s)"],
        )

        # Small baseline (1s) with < 5s delta (5.5s -> delta 4.5s) does NOT trigger notice
        t3 = self.new_task()
        self.assertEqual(self.dispatch(t3, "done_ok")[0], 0)
        with mock.patch("connect_room.proc.run_logged", return_value={"exit_code": 0, "timed_out": False, "duration_s": 1.0}):
            self.assertEqual(self.cli("verify", t3)[0], 0)
        self.assertEqual(self.cli("accept", t3, "-m", "feat: third")[0], 0)
        self.assertEqual(verify.slower_notices(room, [{"command": self.UNITTEST_CMD, "duration_s": 5.5}]), [])


if __name__ == "__main__":
    unittest.main()
