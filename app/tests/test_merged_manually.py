"""Tests for `room.py mark-merged` and MERGED_MANUALLY across lifecycle, reports, receipt, and UI (R3, R4)."""
import json
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from helpers import TOOL_HOME, RoomCase, git, make_repo, make_room

from connect_room import gitops, receipt, review, state
from connect_room.state import Room
from foreman_ui import reports


class MarkMergedCliTests(RoomCase):
    def _commit_on_main(self, filename: str = "manual.txt", content: str = "merged\n", msg: str = "manual merge") -> str:
        git(self.repo, "switch", "-q", "main")
        (self.repo / filename).write_text(content, encoding="utf-8")
        git(self.repo, "add", filename)
        git(self.repo, "commit", "-qm", msg)
        return gitops.rev(self.repo, "main")

    def test_mark_merged_from_rejected_and_awaiting_review_success(self):
        self.assertIn("MERGED_MANUALLY", review.WARNING_TEXT)

        # 1. REJECTED -> MERGED_MANUALLY
        t1 = self.new_task()
        self.assertEqual(self.dispatch(t1, "done_ok")[0], 0)
        self.assertEqual(self.cli("reject", t1, "--reason", "old reject")[0], 0)
        sha1 = self._commit_on_main("m1.txt", "work1\n", "manual T-0001")

        main_before = gitops.rev(self.repo, "main")
        branches_before = git(self.repo, "branch", "--list")
        dirty_before = gitops.dirty_entries(self.repo)

        code, out, err = self.cli("mark-merged", t1, "--commit", sha1[:7], "--reason", "cherry-picked onto main")
        self.assertEqual(code, 0, err)
        self.assertIn("MERGED_MANUALLY", out)
        self.assertIn(sha1[:7], out)

        task1 = Room.open(self.room).load_task(t1)
        self.assertEqual(task1["status"], "MERGED_MANUALLY")
        self.assertEqual(task1["merged_commit"], sha1)
        self.assertEqual(task1["merged_reason"], "cherry-picked onto main")
        self.assertEqual(task1["history"][-1]["status"], "MERGED_MANUALLY")
        self.assertEqual(task1["history"][-1]["commit"], sha1)
        self.assertEqual(task1["history"][-1]["reason"], "cherry-picked onto main")
        self.assertIn(sha1[:7], task1["history"][-1]["note"])

        # Never touches git
        self.assertEqual(gitops.rev(self.repo, "main"), main_before)
        self.assertEqual(git(self.repo, "branch", "--list"), branches_before)
        self.assertEqual(gitops.dirty_entries(self.repo), dirty_before)
        events = (self.room / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn("task_merged_manually", events)

        # 2. AWAITING_REVIEW -> MERGED_MANUALLY (also clears open_task)
        t2 = self.new_task()
        self.assertEqual(self.dispatch(t2, "done_ok")[0], 0)
        self.assertEqual(Room.open(self.room).load_state()["open_task"], t2)
        sha2 = self._commit_on_main("m2.txt", "work2\n", "manual T-0002")

        code2, out2, err2 = self.cli("mark-merged", t2, "--commit", sha2, "--reason", "applied outside accept")
        self.assertEqual(code2, 0, err2)
        self.assertIn("MERGED_MANUALLY", out2)
        room = Room.open(self.room)
        self.assertEqual(room.load_task(t2)["status"], "MERGED_MANUALLY")
        self.assertIsNone(room.load_state()["open_task"])

    def test_mark_merged_from_draft(self):
        tid = self.new_task()
        self.assertEqual(Room.open(self.room).load_task(tid)["status"], "DRAFT")
        code, _, err = self.cli("mark-merged", tid, "--commit", "deadbeef1234", "--reason", "why")
        self.assertEqual(code, 3, err)
        self.assertEqual(Room.open(self.room).load_task(tid)["status"], "DRAFT")
        manager_sha = self._commit_on_main("manager.txt", "by hand\n", "manager work")
        git(self.repo, "switch", "-q", "-c", "side")
        (self.repo / "side.txt").write_text("x\n", encoding="utf-8")
        git(self.repo, "add", "side.txt")
        git(self.repo, "commit", "-qm", "side")
        side = gitops.rev(self.repo, "side")
        git(self.repo, "switch", "-q", "main")
        code, _, err = self.cli("mark-merged", tid, "--commit", side, "--reason", "why")
        self.assertEqual(code, 3, err)
        self.assertIn("not an ancestor", err)
        code, out, err = self.cli("mark-merged", tid, "--commit", manager_sha, "--reason", "done by the manager")
        self.assertEqual(code, 0, err)
        self.assertIn("MERGED_MANUALLY", out)
        task = Room.open(self.room).load_task(tid)
        self.assertEqual(task["status"], "MERGED_MANUALLY")
        self.assertEqual(task["merged_commit"], manager_sha)
        self.assertEqual(task["history"][-1]["status"], "MERGED_MANUALLY")

    def test_mark_merged_refused_for_unknown_commit(self):
        tid = self.new_task()
        self.assertEqual(self.dispatch(tid, "done_ok")[0], 0)
        for bad_args in (("--commit", "deadbeef1234"), ("--commit", "nonexistent"), ("--commit=-badflag",)):
            code, _, err = self.cli("mark-merged", tid, *bad_args, "--reason", "why")
            self.assertEqual(code, 3, (bad_args, err))
            self.assertEqual(Room.open(self.room).load_task(tid)["status"], "AWAITING_REVIEW")

    def test_mark_merged_refused_for_commit_not_on_base_branch(self):
        tid = self.new_task()
        self.assertEqual(self.dispatch(tid, "done_ok")[0], 0)
        branch_sha = gitops.rev(self.repo, f"room/{tid}")
        # branch_sha is ahead of main, so it is NOT an ancestor of main
        code, _, err = self.cli("mark-merged", tid, "--commit", branch_sha, "--reason", "only on task branch")
        self.assertEqual(code, 3, err)
        self.assertIn("not an ancestor", err)
        self.assertEqual(Room.open(self.room).load_task(tid)["status"], "AWAITING_REVIEW")

    def test_mark_merged_refused_for_other_states(self):
        sha = gitops.rev(self.repo, "main")

        # REWORK_READY
        t_draft = self.new_task()
        self.assertEqual(self.dispatch(t_draft, "done_ok")[0], 0)
        self.assertEqual(self.cli("rework", t_draft)[0], 0)
        code, _, _ = self.cli("mark-merged", t_draft, "--commit", sha, "--reason", "nope")
        self.assertEqual(code, 3)

        # RUNNING (simulated in state)
        room = Room.open(self.room)
        t_run = self.new_task()
        t_data = room.load_task(t_run)
        t_data["status"] = "RUNNING"
        room.save_task(t_data)
        code, _, _ = self.cli("mark-merged", t_run, "--commit", sha, "--reason", "nope")
        self.assertEqual(code, 3)

        # ACCEPTED -> refused, and MERGED_MANUALLY -> refused
        t_acc = self.new_task()
        t_acc_data = room.load_task(t_acc)
        t_acc_data["status"] = "ACCEPTED"
        room.save_task(t_acc_data)
        code, _, _ = self.cli("mark-merged", t_acc, "--commit", sha, "--reason", "nope")
        self.assertEqual(code, 3)

        self.assertNotIn("MERGED_MANUALLY", state.TRANSITIONS)


class MarkMergedReportsAndUiTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self._tmp.name)
        self.repo = make_repo(root)
        self.room = make_room(root, self.repo)
        self.claude_home = root / "claude-home"

    def tearDown(self):
        self._tmp.cleanup()

    def _seed(self, n: int, status: str, commit_field: dict | None = None):
        tid = f"T-{n:04d}"
        tdir = self.room / "tasks" / tid
        rdir = tdir / "rounds" / "1"
        rdir.mkdir(parents=True)
        created = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc) + timedelta(hours=n)
        st = {
            "id": tid, "title": f"Task {n}", "status": status, "rounds": 1,
            "branch": f"room/{tid}", "base_sha": "base", "created_at": created.isoformat(),
            "history": [{"ts": created.isoformat(), "status": status, "note": "seeded"}],
            **(commit_field or {}),
        }
        (tdir / "task-state.json").write_text(json.dumps(st), encoding="utf-8")
        (tdir / "task.md").write_text("+++\ntitle = \"x\"\n+++\n\nBody\n", encoding="utf-8")
        (rdir / "run.json").write_text(json.dumps({
            "run_status": "COMPLETED", "duration_s": 100, "warnings": [],
            "git": {"snapshot_sha": f"s{n}"},
            "verify": {"status": "PASSED", "source": "room", "commands": [{"command": "pytest", "room_exit_code": 0}]},
        }), encoding="utf-8")
        return tid

    def test_reports_count_merged_manually_as_done_and_finished(self):
        self._seed(1, "ACCEPTED", {"accepted_commit": "aaa1111222"})
        m_id = self._seed(2, "MERGED_MANUALLY", {"merged_commit": "bbb2222333", "merged_reason": "by hand"})
        self._seed(3, "REJECTED")
        self._seed(4, "RUNNING")

        rep = reports.build_report(self.room, "all", now=datetime(2026, 11, 12, tzinfo=timezone.utc),
                                   git_factory=lambda repo: None, claude_home=self.claude_home)
        c = rep["counts"]
        self.assertEqual(c["tasks"], 4)
        self.assertEqual(c["finished"], 3)
        self.assertEqual(c["open"], 1)
        self.assertEqual(c["accepted"], 1)
        self.assertEqual(c["merged_manually"], 1)
        self.assertEqual(c["done"], 2)
        self.assertEqual(c["rejected"], 1)
        self.assertEqual(rep["trend"]["finished"], 3)

        by_id = {t["id"]: t for t in rep["tasks"]}
        self.assertEqual(by_id[m_id]["status"], "MERGED_MANUALLY")
        self.assertEqual(by_id[m_id]["accepted_commit"], "bbb2222")
        self.assertEqual(by_id[m_id]["merged_commit"], "bbb2222")

        md = receipt.build(Room.open(self.room), m_id)
        self.assertIn("MERGED_MANUALLY", md)
        self.assertIn("bbb2222333", md)

    def test_ui_and_i18n_have_merged_manually_labels(self):
        static = TOOL_HOME / "foreman_ui" / "static"
        js = (static / "app.js").read_text(encoding="utf-8")
        en = json.loads((static / "i18n" / "en.json").read_text(encoding="utf-8"))
        ar = json.loads((static / "i18n" / "ar.json").read_text(encoding="utf-8"))
        self.assertIn("MERGED_MANUALLY", js)
        self.assertIn("task_merged_manually", js)
        self.assertNotIn("innerHTML", js)
        for key in ("task.MERGED_MANUALLY", "badge.merged_manually", "act.task_merged_manually", "rp.done"):
            self.assertIn(key, en)
            self.assertIn(key, ar)
            self.assertTrue(ar[key].strip(), key)
            self.assertEqual(set(re.findall(r"\{(\w+)\}", en[key])), set(re.findall(r"\{(\w+)\}", ar[key])))


if __name__ == "__main__":
    unittest.main()
