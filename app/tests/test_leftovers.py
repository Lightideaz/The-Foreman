"""Tests for stashing and recording dirty leftovers after a round's snapshot commit."""
import unittest
from unittest import mock

from helpers import PY, RoomCase, git, read_run

from connect_room import gitops, review


class LeftoversRoundTests(RoomCase):
    def test_dirty_after_round_stashes_leftovers_warns_and_cleans_for_verify(self):
        (self.repo / ".gitignore").write_text("*.log\n", encoding="utf-8", newline="\n")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-qm", "ignore logs")

        real_snapshot = gitops.snapshot

        def snapshot_leaving_dirty(repo, message, timeout=300):
            res = real_snapshot(repo, message, timeout=timeout)
            (repo / "leftover.txt").write_text("leftover\n", encoding="utf-8", newline="\n")
            (repo / "README.md").write_text("# Dirty after snapshot\n", encoding="utf-8", newline="\n")
            (repo / "build.log").write_text("ignored\n", encoding="utf-8", newline="\n")
            return res

        clean_verify = (
            f'"{PY}" -c "import pathlib, subprocess; '
            "s = subprocess.check_output(['git', 'status', '--porcelain'], text=True).strip(); "
            "assert not s, f'dirty tree: {s}'; "
            "assert not pathlib.Path('leftover.txt').exists()\""
        )
        tid = self.new_task(verify=[clean_verify])
        with mock.patch.object(gitops, "snapshot", side_effect=snapshot_leaving_dirty):
            code, out, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)

        run = read_run(self.room, tid)
        self.assertEqual(run["verify"]["status"], "PASSED")
        self.assertEqual(gitops.dirty_entries(self.repo), [])
        self.assertTrue((self.repo / "build.log").exists())

        leftovers = run.get("leftovers")
        self.assertIsInstance(leftovers, dict)
        self.assertEqual(sorted(leftovers["files"]), ["README.md", "leftover.txt"])
        self.assertTrue(leftovers["stash_ref"])
        self.assertEqual(git(self.repo, "rev-parse", "--verify", leftovers["stash_ref"]), leftovers["stash_ref"])
        self.assertIn(f"{tid} round 1 leftovers", git(self.repo, "stash", "list"))

        self.assertIn("DIRTY_AFTER_ROUND (README.md, leftover.txt)", run["warnings"])
        self.assertIn("DIRTY_AFTER_ROUND (README.md, leftover.txt)", out)
        self.assertIn("DIRTY_AFTER_ROUND", review.WARNING_TEXT)
        brief = (self.room / "tasks" / tid / "rounds" / "1" / "review.md").read_text(encoding="utf-8")
        self.assertIn("DIRTY_AFTER_ROUND (README.md, leftover.txt)", brief)

    def test_clean_round_records_null_leftovers_and_no_warning(self):
        tid = self.new_task()
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)

        run = read_run(self.room, tid)
        self.assertIsNone(run["leftovers"])
        self.assertFalse(any(w.startswith("DIRTY_AFTER_ROUND") for w in run["warnings"]))


if __name__ == "__main__":
    unittest.main()
