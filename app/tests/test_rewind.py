"""Tests for rewind (R1), owner edits on verify (R2), and review UI rewind controls (R3)."""
import http.client
import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path

from helpers import OK_CMD, PY, RoomCase, git, make_repo, make_room, read_run, write_task

from connect_room import gitops, receipt, store
from connect_room.state import Room
from foreman_ui import commands, server


class RewindTests(RoomCase):
    def _feedback(self, tid: str, n: int, text: str = "Please improve.") -> None:
        (self.room / "tasks" / tid / "rounds" / str(n) / "feedback.md").write_text(text, encoding="utf-8")

    def test_rewind_keeps_old_tip_ref_and_resets_branch(self):
        tid = self.new_task()
        self.assertEqual(self.dispatch(tid, "done_ok")[0], 0)
        r1_sha = read_run(self.room, tid, 1)["git"]["snapshot_sha"]
        r1_text = (self.repo / "src" / "greet.js").read_text(encoding="utf-8")

        self.assertEqual(self.cli("rework", tid)[0], 0)
        self._feedback(tid, 2, "Add another line.")
        self.assertEqual(self.dispatch(tid, "done_ok")[0], 0)
        r2_sha = read_run(self.room, tid, 2)["git"]["snapshot_sha"]
        self.assertNotEqual(r1_sha, r2_sha)
        self.assertNotEqual((self.repo / "src" / "greet.js").read_text(encoding="utf-8"), r1_text)

        code, out, err = self.cli("rewind", tid, "--round", "1")
        self.assertEqual(code, 0, err)
        self.assertIn("rewound to round 1", out)
        self.assertEqual(gitops.current_branch(self.repo), f"room/{tid}")
        self.assertEqual(gitops.rev(self.repo, f"room/{tid}"), r1_sha)
        self.assertEqual(gitops.dirty_entries(self.repo), [])
        self.assertEqual((self.repo / "src" / "greet.js").read_text(encoding="utf-8"), r1_text)

        refs = git(self.repo, "for-each-ref", "--format=%(refname) %(objectname)", f"refs/foreman/rewind/{tid}")
        lines = [ln for ln in refs.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1)
        ref_name, ref_sha = lines[0].split()
        self.assertTrue(ref_name.startswith(f"refs/foreman/rewind/{tid}/"))
        self.assertEqual(ref_sha, r2_sha)
        self.assertEqual(git(self.repo, "tag", "-l"), "")

        task = Room.open(self.room).load_task(tid)
        self.assertEqual(task["status"], "REWORK_READY")
        self.assertEqual(len(task["rewinds"]), 1)
        self.assertEqual(task["rewinds"][0]["to_round"], 1)
        self.assertEqual(task["rewinds"][0]["from_sha"], r2_sha)
        self.assertEqual(task["rewinds"][0]["to_sha"], r1_sha)
        self.assertEqual(task["rewinds"][0]["backup_ref"], ref_name)

        fb3 = (self.room / "tasks" / tid / "rounds" / "3" / "feedback.md").read_text(encoding="utf-8")
        self.assertIn("round 1", fb3.lower())

        events = [json.loads(ln) for ln in (self.room / "events.jsonl").read_text(encoding="utf-8").splitlines() if ln]
        rewound = [e for e in events if e["event"] == "rewound"]
        self.assertEqual(len(rewound), 1)
        self.assertEqual(rewound[0]["data"]["backup_ref"], ref_name)

        # Next dispatch works directly with the rewind feedback.md
        self.assertEqual(self.dispatch(tid, "done_ok")[0], 0)
        self.assertEqual(read_run(self.room, tid, 3)["run_status"], "COMPLETED")

    def test_rewind_no_changes_round_uses_head_before(self):
        tid = self.new_task(extra="max_rounds = 4")
        self.assertEqual(self.dispatch(tid, "done_ok")[0], 0)
        r1_sha = read_run(self.room, tid, 1)["git"]["snapshot_sha"]

        self.assertEqual(self.cli("rework", tid)[0], 0)
        self._feedback(tid, 2, "Check before changing.")
        self.assertEqual(self.dispatch(tid, "blocked")[0], 0)
        r2_run = read_run(self.room, tid, 2)
        self.assertEqual(r2_run["git"]["snapshot"], "NO_CHANGES")
        self.assertIsNone(r2_run["git"]["snapshot_sha"])
        self.assertEqual(r2_run["git"]["head_before"], r1_sha)

        self.assertEqual(self.cli("rework", tid)[0], 0)
        self._feedback(tid, 3, "Make the change.")
        self.assertEqual(self.dispatch(tid, "done_ok")[0], 0)
        r3_sha = read_run(self.room, tid, 3)["git"]["snapshot_sha"]
        self.assertNotEqual(r3_sha, r1_sha)

        code, _, err = self.cli("rewind", tid, "--round", "2")
        self.assertEqual(code, 0, err)
        self.assertEqual(gitops.rev(self.repo, f"room/{tid}"), r1_sha)
        refs = git(self.repo, "for-each-ref", "--format=%(objectname)", f"refs/foreman/rewind/{tid}")
        self.assertEqual(refs.strip(), r3_sha)

    def test_rewind_refused_while_running(self):
        tid = self.new_task()
        self.assertEqual(self.dispatch(tid, "done_ok")[0], 0)
        r1_sha = read_run(self.room, tid, 1)["git"]["snapshot_sha"]

        st = store.read_json(self.room / "state.json")
        st["running"] = {"task": tid, "round": 2, "dispatcher_pid": 999999}
        store.write_json(self.room / "state.json", st)

        code, _, err = self.cli("rewind", tid, "--round", "1")
        self.assertEqual(code, 3)
        self.assertIn("running", err.lower())
        self.assertEqual(gitops.rev(self.repo, f"room/{tid}"), r1_sha)
        self.assertEqual(git(self.repo, "for-each-ref", f"refs/foreman/rewind/{tid}"), "")

    def test_rewind_refused_on_closed_dirty_and_cap_and_allows_rework_ready(self):
        tid = self.new_task(extra="max_rounds = 1")
        self.assertEqual(self.dispatch(tid, "done_ok")[0], 0)
        r1_sha = read_run(self.room, tid, 1)["git"]["snapshot_sha"]

        # Enforces max_rounds unless --override-cap is given
        code, _, err = self.cli("rewind", tid, "--round", "1")
        self.assertEqual(code, 3)
        self.assertIn("override-cap", err)

        # Dirty working tree refused even with override-cap
        (self.repo / "src" / "greet.js").write_text("// dirty\n", encoding="utf-8")
        code, _, err = self.cli("rewind", tid, "--round", "1", "--override-cap", "approved")
        self.assertEqual(code, 3)
        self.assertIn("not clean", err)
        git(self.repo, "checkout", "--", "src/greet.js")

        # Succeeds with --override-cap and can also rewind again from REWORK_READY
        code, _, err = self.cli("rewind", tid, "--round", "1", "--override-cap", "approved")
        self.assertEqual(code, 0, err)
        self.assertEqual(Room.open(self.room).load_task(tid)["status"], "REWORK_READY")
        code, _, err = self.cli("rewind", tid, "--round", "1", "--override-cap", "again")
        self.assertEqual(code, 0, err)
        self.assertEqual(gitops.rev(self.repo, f"room/{tid}"), r1_sha)

        # Closed task is refused
        self.assertEqual(self.cli("reject", tid)[0], 0)
        code, _, err = self.cli("rewind", tid, "--round", "1")
        self.assertEqual(code, 3)
        self.assertIn("REJECTED", err)


class OwnerEditTests(RoomCase):
    def test_owner_edit_refuses_sensitive_files(self):
        tid = self.new_task()
        self.assertEqual(self.dispatch(tid, "done_ok")[0], 0)
        before_sha = gitops.rev(self.repo, f"room/{tid}")
        (self.repo / ".env").write_text("SECRET=1\n", encoding="utf-8", newline="\n")
        code, _, err = self.cli("verify", tid, "--owner-edit", "add env")
        self.assertEqual(code, 3, err)
        self.assertIn("sensitive files", err)
        self.assertEqual(gitops.rev(self.repo, f"room/{tid}"), before_sha)
        self.assertNotIn("owner_edits", Room.open(self.room).load_task(tid))

    def test_owner_edit_commits_records_and_appears_in_review_and_receipt(self):
        tid = self.new_task()
        self.assertEqual(self.dispatch(tid, "done_ok")[0], 0)
        before_sha = gitops.rev(self.repo, f"room/{tid}")

        # Owner edits a file by hand on the task branch
        (self.repo / "src" / "greet.js").write_text("// owner fixed line\n", encoding="utf-8", newline="\n")

        # Without the flag, accept still refuses and verify leaves the tree dirty
        code, _, err = self.cli("accept", tid, "-m", "feat: should refuse")
        self.assertEqual(code, 3)
        self.assertIn("working tree is not clean", err)

        code, out, err = self.cli("verify", tid)
        self.assertEqual(code, 0, err)
        self.assertIn("tree was dirty: does not count for accept", out)
        self.assertEqual(gitops.rev(self.repo, f"room/{tid}"), before_sha)
        self.assertTrue(gitops.dirty_entries(self.repo))
        self.assertNotIn("owner_edits", Room.open(self.room).load_task(tid))

        code, _, err = self.cli("accept", tid, "-m", "feat: still dirty")
        self.assertEqual(code, 3)
        self.assertIn("working tree is not clean", err)

        # Empty reason rejected
        code, _, _ = self.cli("verify", tid, "--owner-edit", "   ")
        self.assertEqual(code, 2)

        # With --owner-edit, changes are committed using git config author/committer and recorded
        code, out, err = self.cli("verify", tid, "--owner-edit", "fix trailing newline")
        self.assertEqual(code, 0, err)
        self.assertIn("PASSED", out)
        self.assertEqual(gitops.dirty_entries(self.repo), [])

        edit_sha = gitops.rev(self.repo, f"room/{tid}")
        self.assertNotEqual(edit_sha, before_sha)
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s"), "owner edit: fix trailing newline")
        self.assertEqual(git(self.repo, "log", "-1", "--format=%an <%ae>"), "Test <test@localhost>")
        self.assertEqual(git(self.repo, "log", "-1", "--format=%cn <%ce>"), "Test <test@localhost>")

        task = Room.open(self.room).load_task(tid)
        self.assertEqual(task["owner_edits"], [{
            "commit": edit_sha,
            "files": ["src/greet.js"],
            "why": "fix trailing newline",
        }])

        review_md = (self.room / "tasks" / tid / "rounds" / "1" / "review.md").read_text(encoding="utf-8")
        self.assertIn("## Owner edits", review_md)
        self.assertIn(edit_sha, review_md)
        self.assertIn("src/greet.js", review_md)
        self.assertIn("fix trailing newline", review_md)

        rc, rec_out, rec_err = self.cli("receipt", tid)
        self.assertEqual(rc, 0, rec_err)
        self.assertIn("### Owner edits", rec_out)
        self.assertIn(edit_sha, rec_out)
        self.assertIn("src/greet.js", rec_out)
        self.assertIn("fix trailing newline", rec_out)
        self.assertEqual(rec_out.strip(), receipt.build(Room.open(self.room), tid).strip())

        # Now accept succeeds on the verified clean head
        code, _, err = self.cli("accept", tid, "-m", "feat: accepted with owner edit")
        self.assertEqual(code, 0, err)

    def test_owner_edit_hook_failure_refuses_and_records_nothing(self):
        tid = self.new_task()
        self.assertEqual(self.dispatch(tid, "done_ok")[0], 0)
        before_sha = gitops.rev(self.repo, f"room/{tid}")

        hook = self.repo / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\necho hook blocked\nexit 1\n", encoding="utf-8", newline="\n")
        (self.repo / "src" / "greet.js").write_text("// owner edit\n", encoding="utf-8", newline="\n")

        code, _, err = self.cli("verify", tid, "--owner-edit", "tweak line")
        self.assertEqual(code, 3)
        self.assertIn("owner edit commit failed:", err)
        self.assertGreater(len(err.strip().splitlines()), 1)
        self.assertEqual(gitops.rev(self.repo, f"room/{tid}"), before_sha)
        self.assertTrue(gitops.dirty_entries(self.repo))
        self.assertNotIn("owner_edits", Room.open(self.room).load_task(tid))
        events = (self.room / "events.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("owner_edit", events)


class RewindUiTests(unittest.TestCase):
    STATIC = Path(__file__).resolve().parent.parent / "foreman_ui" / "static"

    def test_ui_files_have_round_picker_and_rewind_confirm_without_innerhtml(self):
        html = (self.STATIC / "index.html").read_text(encoding="utf-8")
        js = (self.STATIC / "app.js").read_text(encoding="utf-8")
        en = json.loads((self.STATIC / "i18n" / "en.json").read_text(encoding="utf-8"))
        ar = json.loads((self.STATIC / "i18n" / "ar.json").read_text(encoding="utf-8"))

        self.assertIn('id="rv-round-select"', html)
        self.assertIn('id="rv-rewind-btn"', html)
        self.assertIn('data-action="rv-rewind"', html)
        self.assertIn('data-t="rv.btn_rewind"', html)
        self.assertNotIn("innerHTML", js)
        self.assertIn("reviewRewind", js)
        self.assertIn("window.confirm", js)
        self.assertIn("/api/review/rewind", js)
        self.assertEqual(en["rv.btn_rewind"], "Rewind here")
        for key in ("rv.round_label", "rv.round_option", "rv.btn_rewind", "rv.rewind_confirm"):
            self.assertIn(key, en)
            self.assertIn(key, ar)
            self.assertTrue(ar[key].strip())

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            c = commands.Commands(Path(tmp), python=PY)
            self.assertEqual(c.rewind("app", "T-0001", 2)[-4:], ["rewind", "T-0001", "--round", "2"])
            with self.assertRaises(commands.InvalidInput):
                c.rewind("app", "T-0001", 0)

    def test_review_api_rounds_and_rewind_endpoint(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            rooms = root / "rooms"
            rooms.mkdir()
            work = root / "work"
            work.mkdir()
            repo = make_repo(work)
            room_src = make_room(work, repo, verify=(OK_CMD,), room_run="after_review")
            room_dir = rooms / "demo"
            shutil.move(str(room_src), str(room_dir))

            base_sha = git(repo, "rev-parse", "HEAD")
            git(repo, "checkout", "-q", "-b", "room/T-0001")
            (repo / "src" / "greet.js").write_text("// round 1\n", encoding="utf-8", newline="\n")
            git(repo, "add", "src/greet.js")
            git(repo, "commit", "-q", "-m", "round 1")
            r1_sha = git(repo, "rev-parse", "HEAD")

            (repo / "src" / "greet.js").write_text("// round 2\n", encoding="utf-8", newline="\n")
            git(repo, "add", "src/greet.js")
            git(repo, "commit", "-q", "-m", "round 2")
            r2_sha = git(repo, "rev-parse", "HEAD")

            tdir = room_dir / "tasks" / "T-0001"
            for r_no, sha in ((1, r1_sha), (2, r2_sha)):
                rdir = tdir / "rounds" / str(r_no)
                rdir.mkdir(parents=True)
                store.write_json(rdir / "run.json", {
                    "schema": 1, "task_id": "T-0001", "round": r_no, "duration_s": 5.0,
                    "run_status": "COMPLETED", "agent_status": "DONE", "verdict_hint": "READY_FOR_REVIEW",
                    "agent": {"sandbox": True, "permission_model": "sandbox"},
                    "warnings": [],
                    "checks": {"scope_violations": [], "protected_paths_touched": [], "sensitive_files": []},
                    "verify": {"status": "AWAITING_ROOM_RUN", "source": None, "commands": []},
                    "git": {"branch": "room/T-0001", "base_sha": base_sha, "head_before": base_sha, "snapshot_sha": sha},
                })
            write_task(room_dir, "T-0001", allowed=("src/",), verify=(OK_CMD,), title="Rewind UI")
            store.write_json(tdir / "task-state.json", {
                "schema": 1, "id": "T-0001", "title": "Rewind UI", "status": "AWAITING_REVIEW",
                "rounds": 2, "branch": "room/T-0001", "base_sha": base_sha,
            })

            srv = server.UIServer(rooms, settings_home=root / "home")
            thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=60)
                conn.request("GET", "/api/review?project=demo&task=T-0001",
                             headers={"X-Foreman-Token": srv.token})
                res = conn.getresponse()
                data = json.loads(res.read())
                conn.close()
                self.assertEqual(res.status, 200)
                self.assertEqual(data["round"], 2)
                self.assertEqual(data["total_rounds"], 2)
                self.assertEqual([x["round"] for x in data["rounds"]], [1, 2])
                self.assertTrue(data["can_rewind_task"])

                conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=60)
                conn.request("GET", "/api/review?project=demo&task=T-0001&round=1",
                             headers={"X-Foreman-Token": srv.token})
                res_r1 = conn.getresponse()
                data_r1 = json.loads(res_r1.read())
                conn.close()
                self.assertEqual(res_r1.status, 200)
                self.assertEqual(data_r1["round"], 1)

                conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=60)
                conn.request("POST", "/api/review/rewind",
                             body=json.dumps({"project": "demo", "task": "T-0001", "round": 1}).encode(),
                             headers={"X-Foreman-Token": srv.token, "Content-Type": "application/json"})
                res_rw = conn.getresponse()
                rw_body = json.loads(res_rw.read())
                conn.close()
                self.assertEqual(res_rw.status, 200)
                self.assertEqual(rw_body["code"], 0, rw_body)
                self.assertEqual(gitops.rev(repo, "room/T-0001"), r1_sha)
                self.assertEqual(Room.open(room_dir).load_task("T-0001")["status"], "REWORK_READY")
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
