"""Requirement map accuracy tests (R1): Class.name, pytest nodeids, existing tests/files at head, and real gaps."""
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("GIT_CONFIG_COUNT", "1")
os.environ.setdefault("GIT_CONFIG_KEY_0", "safe.directory")
os.environ.setdefault("GIT_CONFIG_VALUE_0", "*")

from helpers import RoomCase, git, make_repo, read_run

from connect_room import gitops, reqmap


class ReqMapUnitTests(unittest.TestCase):
    def test_requirement_ids_reads_requirements_section_only_when_present(self):
        body = (
            "## Goal\nFix R99 issue.\n\n"
            "## Requirements\nR1. One\nR2. Two\nR1. Repeat\n\n"
            "## Acceptance criteria\nR50 not a req.\n"
        )
        self.assertEqual(reqmap.requirement_ids(body), ["R1", "R2"])
        self.assertEqual(reqmap.requirement_ids("No section R3 and R1"), ["R3", "R1"])

    def test_class_dot_name_plain_name_and_pytest_nodeid_in_diff(self):
        added = (
            "class AuthTests(unittest.TestCase):\n"
            "    def test_login(self):\n"
            "        assert True\n"
            "def test_standalone():\n"
            "    pass\n"
            "def test_param():\n"
            "    pass\n"
            "# test_called_only()\n"
        )
        claimed = [
            {
                "id": "R1",
                "files": ["./src/auth.py"],
                "tests": [
                    "test_login",
                    "AuthTests.test_login",
                    "tests/test_auth.py::AuthTests::test_login",
                    "tests/test_auth.py::test_standalone",
                    "tests/test_auth.py::test_param[case1]",
                ],
            },
            {
                "id": "R2",
                "files": ["src/auth.py"],
                "tests": ["test_called_only", "AuthTests.test_missing"],
            },
        ]
        res = reqmap.check(["R1", "R2"], claimed, ["src/auth.py"], added)
        self.assertEqual(res["rows"][0]["check"], "ok")
        self.assertEqual(res["rows"][1]["tests"], ["test_called_only", "AuthTests.test_missing"])
        self.assertEqual(len(res["gaps"]), 1)
        self.assertIn("test_called_only", res["gaps"][0])
        self.assertIn("AuthTests.test_missing", res["gaps"][0])

    def test_unmapped_and_extra_requirement_ids(self):
        res = reqmap.check(
            ["R1", "R2"],
            [{"id": "r1", "files": ["a.py"], "tests": ["test_a"]}, {"id": "R9", "files": [], "tests": []}],
            ["a.py"],
            "def test_a():\n    pass\n",
        )
        self.assertEqual(res["rows"][0]["check"], "ok")
        self.assertEqual(res["rows"][1]["check"], "not mapped")
        self.assertEqual(res["gaps"], ["R2: not mapped", "R9: mapped, but the task has no such requirement"])


class ReqMapRepoTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.repo = make_repo(Path(self._tmp.name))
        (self.repo / "src" / "existing.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_existing.py").write_text(
            "import unittest\n\n\n"
            "class LegacyTests(unittest.TestCase):\n"
            "    def test_legacy(self):\n"
            "        self.assertTrue(True)\n\n"
            "    async def test_async_legacy(self):\n"
            "        pass\n",
            encoding="utf-8",
            newline="\n",
        )
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "add existing code and tests")
        self.base_sha = gitops.rev(self.repo)

    def tearDown(self):
        self._tmp.cleanup()

    def test_existing_tests_and_files_at_head_count_as_found(self):
        (self.repo / "src" / "new_mod.py").write_text("def f():\n    return 1\n", encoding="utf-8", newline="\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "task change")
        head_sha = gitops.rev(self.repo)

        added = reqmap.added_lines(self.repo, self.base_sha, head_sha)
        changed = [f["path"] for f in gitops.changed_files(self.repo, self.base_sha) if f.get("status") != "D"]
        claimed = [
            {
                "id": "R1",
                "files": ["src/existing.py", "src/new_mod.py"],
                "tests": [
                    "test_legacy",
                    "LegacyTests.test_legacy",
                    "tests/test_existing.py::LegacyTests::test_legacy",
                    "tests/test_existing.py::LegacyTests::test_async_legacy",
                ],
            }
        ]
        res = reqmap.check(["R1"], claimed, changed, added, repo=self.repo, head=head_sha)
        self.assertEqual(res["gaps"], [])
        self.assertEqual(res["rows"][0]["check"], "ok")

    def test_truly_missing_files_and_tests_stay_in_gaps(self):
        (self.repo / "src" / "new_mod.py").write_text("def f():\n    return 1\n", encoding="utf-8", newline="\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "task change")
        head_sha = gitops.rev(self.repo)

        added = reqmap.added_lines(self.repo, self.base_sha, head_sha)
        changed = [f["path"] for f in gitops.changed_files(self.repo, self.base_sha) if f.get("status") != "D"]
        claimed = [
            {
                "id": "R1",
                "files": ["src/existing.py", "src/does_not_exist.py"],
                "tests": [
                    "LegacyTests.test_legacy",
                    "LegacyTests.test_ghost",
                    "tests/test_existing.py::LegacyTests::test_missing_node",
                ],
            }
        ]
        res = reqmap.check(["R1"], claimed, changed, added, repo=self.repo, head=head_sha)
        self.assertEqual(len(res["gaps"]), 2)
        self.assertIn("src/does_not_exist.py", res["gaps"][0])
        self.assertNotIn("src/existing.py", res["gaps"][0])
        self.assertIn("LegacyTests.test_ghost", res["gaps"][1])
        self.assertIn("tests/test_existing.py::LegacyTests::test_missing_node", res["gaps"][1])
        self.assertNotIn("LegacyTests.test_legacy", res["gaps"][1])


class ReqMapDispatchTests(RoomCase):
    def _write_reqs_task(self, body_reqs: str, allowed=("src/", "tests/")) -> str:
        tid = self.new_task(allowed=allowed)
        task_path = self.room / "tasks" / tid / "task.md"
        task_path.write_text(
            "+++\n"
            'title = "Reqmap task"\n'
            f'allowed_paths = [{", ".join(repr(a) for a in allowed)}]\n'
            "+++\n\n"
            "## Goal\nCheck reqmap.\n\n"
            f"## Requirements\n{body_reqs}\n",
            encoding="utf-8",
        )
        return tid

    def _seed_existing(self):
        (self.repo / "src" / "existing.py").write_text("OK = True\n", encoding="utf-8", newline="\n")
        (self.repo / "tests").mkdir(exist_ok=True)
        (self.repo / "tests" / "test_existing.py").write_text(
            "class LegacyTests:\n    def test_legacy(self):\n        assert True\n",
            encoding="utf-8",
            newline="\n",
        )
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "seed existing")

    def test_dispatch_clears_warning_when_existing_and_qualified_tests_match(self):
        self._seed_existing()
        tid = self._write_reqs_task("R1. Use existing tests and files.")
        code, _, err = self.dispatch(tid, "reqmap_python_ok")
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid)
        self.assertNotIn("REQUIREMENT_MAP_GAPS", run["warnings"])
        self.assertEqual(run["requirement_map"]["gaps"], [])
        self.assertEqual(run["verdict_hint"], "READY_FOR_REVIEW")

    def test_dispatch_keeps_warning_only_for_truly_missing_entries(self):
        self._seed_existing()
        tid = self._write_reqs_task("R1. New\nR2. Existing\nR3. Missing")
        code, _, err = self.dispatch(tid, "reqmap_python")
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid)
        self.assertIn("REQUIREMENT_MAP_GAPS", run["warnings"])
        rows = {r["id"]: r for r in run["requirement_map"]["rows"]}
        self.assertEqual(rows["R1"]["check"], "ok")
        self.assertEqual(rows["R2"]["check"], "ok")
        self.assertIn("src/missing.py", rows["R3"]["check"])
        self.assertIn("MissingClass.test_nowhere", rows["R3"]["check"])

    def test_dispatch_js_reqmap_scenario_still_passes_r1_and_flags_real_gaps(self):
        tid = self._write_reqs_task("R1. Greet\nR2. Missing", allowed=("src/",))
        code, _, err = self.dispatch(tid, "reqmap")
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid)
        self.assertIn("REQUIREMENT_MAP_GAPS", run["warnings"])
        rows = {r["id"]: r for r in run["requirement_map"]["rows"]}
        self.assertEqual(rows["R1"]["check"], "ok")
        self.assertIn("src/other.js", rows["R2"]["check"])
        self.assertIn("a test nobody wrote", rows["R2"]["check"])


if __name__ == "__main__":
    unittest.main()
