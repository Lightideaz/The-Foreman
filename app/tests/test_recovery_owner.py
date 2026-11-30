"""Recovery of an interrupted round: the owner's edits are stashed, not snapshotted as the executor's round."""
import unittest
from unittest import mock

from helpers import RoomCase, git, read_run

from connect_room import agent, gitops, lifecycle
from connect_room.state import Room


def _parsed(written):
    return {"conversation_id": None, "result": None, "commands": [], "files_written": list(written),
            "refused": [], "aborted_on": None}


class RecoveryOwnerChangesTests(RoomCase):
    def _interrupted(self, with_stream: bool) -> str:
        tid = self.new_task()
        self.assertEqual(self.dispatch(tid, "done_ok")[0], 0)
        room = Room.open(self.room)
        task = room.load_task(tid)
        task["status"] = "RUNNING"
        room.save_task(task)
        st = room.load_state()
        st["running"] = {"task": tid, "round": 2, "head_before": gitops.rev(self.repo), "agent_pid": None,
                         "dispatcher_pid": None}
        room.save_state(st)
        rdir = room.round_dir(tid, 2)
        rdir.mkdir(parents=True, exist_ok=True)
        if with_stream:
            (rdir / "agy-stdout.jsonl").write_text("{}\n", encoding="utf-8")
        # the executor wrote src/agent.txt; the owner edited README.md and added notes.txt
        (self.repo / "src" / "agent.txt").write_text("executor\n", encoding="utf-8")
        (self.repo / "README.md").write_text("# Test\nowner edit\n", encoding="utf-8")
        (self.repo / "notes.txt").write_text("owner notes\n", encoding="utf-8")
        return tid

    def test_owner_edits_are_stashed_and_executor_work_snapshotted(self):
        tid = self._interrupted(True)
        room = Room.open(self.room)
        with mock.patch.object(agent, "parse_stream", return_value=_parsed(["src/agent.txt"])):
            lifecycle.recover(room, None)
        run = read_run(self.room, tid, 2)
        self.assertEqual(run["run_status"], "INTERRUPTED")
        oc = run["owner_changes"]
        self.assertEqual(sorted(oc["files"]), ["README.md", "notes.txt"])
        self.assertTrue(oc["stream_available"])
        self.assertTrue(oc["stash_ref"])
        self.assertTrue(any(n.startswith("OWNER_CHANGES_STASHED") for n in run["notices"]))
        self.assertIn(f"{tid} recovery owner changes", git(self.repo, "stash", "list"))
        self.assertEqual(run["git"]["snapshot"], "COMMITTED")
        snap = git(self.repo, "show", "--name-only", "--format=", run["git"]["snapshot_sha"]).split()
        self.assertEqual(snap, ["src/agent.txt"])
        self.assertEqual(gitops.dirty_entries(self.repo), [])
        self.assertFalse((self.repo / "notes.txt").exists())

    def test_without_stream_everything_is_stashed_and_said_so(self):
        tid = self._interrupted(False)
        lifecycle.recover(Room.open(self.room), None)
        run = read_run(self.room, tid, 2)
        oc = run["owner_changes"]
        self.assertFalse(oc["stream_available"])
        self.assertEqual(sorted(oc["files"]), ["README.md", "notes.txt", "src/agent.txt"])
        self.assertTrue(any("stream is unavailable" in n for n in run["notices"]))
        self.assertEqual(run["git"]["snapshot"], "NO_CHANGES")
        self.assertEqual(gitops.dirty_entries(self.repo), [])

    def test_only_executor_writes_means_nothing_stashed(self):
        tid = self._interrupted(True)
        (self.repo / "README.md").write_bytes(b"# Test\n")
        (self.repo / "notes.txt").unlink()
        with mock.patch.object(agent, "parse_stream", return_value=_parsed(["src/agent.txt"])):
            lifecycle.recover(Room.open(self.room), None)
        run = read_run(self.room, tid, 2)
        self.assertIsNone(run["owner_changes"])
        self.assertEqual(git(self.repo, "stash", "list"), "")
        self.assertEqual(run["git"]["snapshot"], "COMMITTED")


if __name__ == "__main__":
    unittest.main()
