"""Locked manager tests per task: `locked` files and `acceptance` commands (T-0041)."""
import json
import unittest
from pathlib import Path

from helpers import FAIL_CMD, OK_CMD, PY, TOOL_HOME, RoomCase, git, q, read_run

from connect_room import agent, config, gitops, guards, roomtoml_edit
from connect_room.errors import ConfigError
from connect_room.state import Room

LOCKED = "tests/locked_check.py"


def _commit_locked(repo: Path, rel: str = LOCKED) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("import unittest\n", encoding="utf-8", newline="\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "manager tests")


def _marker_cmd(marker: Path, letter: str) -> str:
    return f'"{PY}" -c "open(r\'{marker}\', \'a\').write(\'{letter}\')"'


class FrontMatterTests(unittest.TestCase):
    def parse(self, extra: str):
        return config.parse_task(f"+++\ntitle = 't'\n{extra}\n+++\n")[0]

    def test_locked_and_acceptance_are_normalised(self):
        meta = self.parse("locked = ['./tests\\a.py', 'tests/a.py', ' tests/b.py ']\nacceptance = [' run x ', '']")
        self.assertEqual(meta["locked"], ["tests/a.py", "tests/b.py"])
        self.assertEqual(config.acceptance_commands(meta), ["run x"])

    def test_locked_validation(self):
        many = ", ".join(f"'t/f{i}.py'" for i in range(21))
        bad = ["locked = ['tests/*.py']", "locked = ['tests/']", "locked = ['../x.py']", "locked = ['C:/x.py']",
               "locked = ['/x.py']", f"locked = [{many}]"]
        for extra in bad:
            with self.subTest(extra=extra[:30]), self.assertRaises(ConfigError):
                self.parse(extra)
        twenty = ", ".join(f"'t/f{i}.py'" for i in range(20))
        self.assertEqual(len(self.parse(f"locked = [{twenty}]")["locked"]), 20)


class SettingsTests(unittest.TestCase):
    def test_build_settings_denies_writes_to_each_locked_path(self):
        base = (TOOL_HOME / "templates" / "agy-settings.base.json").read_text(encoding="utf-8")
        root = Path("D:/r").resolve().as_posix()
        for model in ("sandbox", "allowlist"):
            s = agent.build_settings(base, Path("D:/r"), [], [], model, locked=["tests/a.py", "tests/b.py"])
            deny = s["permissions"]["deny"]
            for rel in ("tests/a.py", "tests/b.py"):
                self.assertIn(f"write_file({root}/{rel})", deny)
                self.assertIn(f"edit_file({root}/{rel})", deny)
        plain = agent.build_settings(base, Path("D:/r"), [], [], "sandbox")
        self.assertFalse(any("tests/a.py" in r for r in plain["permissions"]["deny"]))


class LockedFileTests(RoomCase):
    def setUp(self):
        super().setUp()
        _commit_locked(self.repo)

    def task(self, **kw):
        return self.new_task(allowed=("src/", "tests/"), extra=f"locked = [{q(LOCKED)}]", **kw)

    def test_missing_locked_file_is_refused_at_dispatch(self):
        tid = self.new_task(allowed=("src/",), extra=f"locked = [{q('tests/not_committed.py')}]")
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertNotEqual(code, 0)
        self.assertIn("tests/not_committed.py", err)
        self.assertIn("locked", err)
        self.assertEqual(Room.open(self.room).load_task(tid)["status"], "DRAFT")
        self.assertFalse(gitops.branch_exists(self.repo, "room/" + tid))

    def test_settings_deny_rule_and_prompt_list(self):
        tid = self.task()
        state = self.root / "agent-state"
        code, _, err = self.dispatch(tid, "done_ok", FAKE_AGENT_STATE_DIR=state)
        self.assertEqual(code, 0, err)
        seen = json.loads((state / "argv.json").read_text(encoding="utf-8"))
        root = self.repo.resolve().as_posix()
        self.assertIn(f"write_file({root}/{LOCKED})", seen["settings"]["permissions"]["deny"])
        self.assertIn(f"edit_file({root}/{LOCKED})", seen["settings"]["permissions"]["deny"])
        self.assertIn("manager tests: read, do not edit", seen["prompt"])
        self.assertIn(LOCKED, seen["prompt"])
        self.assertNotIn("LOCKED_FILE_CHANGED", " ".join(read_run(self.room, tid)["warnings"]))

    def test_edited_locked_file_is_blocking(self):
        tid = self.task()
        code, _, err = self.dispatch(tid, "edits_locked")
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid)
        self.assertIn(f"LOCKED_FILE_CHANGED ({LOCKED})", run["warnings"])
        self.assertEqual(run["verdict_hint"], "NEEDS_ATTENTION")
        brief = (self.room / "tasks" / tid / "rounds" / "1" / "review.md").read_text(encoding="utf-8")
        self.assertIn("LOCKED_FILE_CHANGED", brief)
        self._accept_and_verify_refused(tid)

    def test_deleted_locked_file_is_blocking(self):
        tid = self.task()
        code, _, err = self.dispatch(tid, "deletes_locked")
        self.assertEqual(code, 0, err)
        self.assertIn(f"LOCKED_FILE_CHANGED ({LOCKED})", read_run(self.room, tid)["warnings"])
        self._accept_and_verify_refused(tid)

    def test_renamed_locked_file_is_blocking(self):
        tid = self.task()
        code, _, err = self.dispatch(tid, "renames_locked")
        self.assertEqual(code, 0, err)
        self.assertIn(f"LOCKED_FILE_CHANGED ({LOCKED})", read_run(self.room, tid)["warnings"])

    def test_mode_change_is_detected(self):
        base = gitops.rev(self.repo)
        git(self.repo, "update-index", "--chmod=+x", LOCKED)
        git(self.repo, "commit", "-q", "-m", "chmod")
        self.assertEqual(guards.locked_file_warnings(self.repo, base, "HEAD", [LOCKED]),
                         [f"LOCKED_FILE_CHANGED ({LOCKED})"])
        self.assertEqual(guards.locked_file_warnings(self.repo, base, "HEAD", ["src/greet.js"]), [])

    def _accept_and_verify_refused(self, tid):
        for args in (("accept", tid, "-m", "x"), ("verify", tid)):
            code, _, err = self.cli(*args)
            self.assertEqual(code, 3, (args, err))
            self.assertIn("LOCKED_FILE_CHANGED", err)
        self.assertEqual(Room.open(self.room).load_task(tid)["status"], "AWAITING_REVIEW")


class AcceptanceTests(RoomCase):
    def test_acceptance_runs_before_verify_and_is_shown_separately(self):
        marker = self.root / "order.txt"
        tid = self.new_task(verify=[_marker_cmd(marker, "V")],
                            extra=f"acceptance = [{q(_marker_cmd(marker, 'A'))}]")
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        self.assertEqual(marker.read_text(encoding="utf-8"), "AV")
        run = read_run(self.room, tid)
        self.assertEqual(run["verify"]["status"], "PASSED")
        self.assertEqual(run["verify"]["acceptance"]["status"], "PASSED")
        self.assertEqual(len(run["verify"]["acceptance"]["commands"]), 1)
        self.assertEqual(len(run["verify"]["commands"]), 1)
        brief = (self.room / "tasks" / tid / "rounds" / "1" / "review.md").read_text(encoding="utf-8")
        self.assertIn("Acceptance commands", brief)
        self.assertIn("acceptance [ok]", brief)

    def test_failed_acceptance_blocks_accept(self):
        tid = self.new_task(verify=[OK_CMD], extra=f"acceptance = [{q(FAIL_CMD)}]")
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid)
        self.assertEqual(run["verify"]["acceptance"]["status"], "FAILED")
        self.assertEqual(run["verify"]["status"], "FAILED")
        self.assertEqual(run["verdict_hint"], "NEEDS_ATTENTION")
        code, _, err = self.cli("accept", tid, "-m", "x")
        self.assertEqual(code, 3, err)
        self.assertEqual(Room.open(self.room).load_task(tid)["status"], "AWAITING_REVIEW")

    def test_failed_acceptance_blocks_auto_accept(self):
        roomtoml_edit.set_values(self.room / "room.toml", {"policy.auto_accept": True})
        tid = self.new_task(verify=[OK_CMD], extra=f"acceptance = [{q(FAIL_CMD)}]")
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        self.assertEqual(Room.open(self.room).load_task(tid)["status"], "AWAITING_REVIEW")
        decision = read_run(self.room, tid)["auto_accept"]
        self.assertFalse(decision["accepted"])
        self.assertTrue(decision["blocked_by"])

    def test_passing_acceptance_allows_auto_accept(self):
        roomtoml_edit.set_values(self.room / "room.toml", {"policy.auto_accept": True})
        tid = self.new_task(verify=[OK_CMD], extra=f"acceptance = [{q(OK_CMD)}]")
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        self.assertEqual(Room.open(self.room).load_task(tid)["status"], "ACCEPTED")


class ManualVerifyAcceptanceTests(RoomCase):
    room_run = "after_review"

    def test_manual_verify_runs_acceptance_first_and_reports_it(self):
        marker = self.root / "order.txt"
        tid = self.new_task(verify=[_marker_cmd(marker, "V")],
                            extra=f"acceptance = [{q(_marker_cmd(marker, 'A'))}]")
        self.assertEqual(self.dispatch(tid, "done_ok")[0], 0)
        self.assertFalse(marker.exists())
        self.assertEqual(read_run(self.room, tid)["verify"]["status"], "AWAITING_ROOM_RUN")
        code, out, err = self.cli("verify", tid)
        self.assertEqual(code, 0, err + out)
        self.assertEqual(marker.read_text(encoding="utf-8"), "AV")
        self.assertIn("acceptance: PASSED", out)
        rec_path = self.room / "tasks" / tid / "rounds" / "1" / "verify-manual-1.json"
        self.assertEqual(json.loads(rec_path.read_text(encoding="utf-8"))["acceptance"]["status"], "PASSED")

    def test_manual_verify_failure_in_acceptance_blocks_accept(self):
        tid = self.new_task(verify=[OK_CMD], extra=f"acceptance = [{q(FAIL_CMD)}]")
        self.assertEqual(self.dispatch(tid, "done_ok")[0], 0)
        out = self.cli("verify", tid)[1]
        self.assertIn("acceptance: FAILED", out)
        self.assertIn("FAILED", out.splitlines()[0])
        self.assertEqual(self.cli("accept", tid, "-m", "x")[0], 3)


if __name__ == "__main__":
    unittest.main()
