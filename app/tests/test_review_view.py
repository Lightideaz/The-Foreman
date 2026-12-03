"""Tests for review_view.py, review API endpoints, commands.py review actions, and review UI."""
import http.client
import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path

from helpers import OK_CMD, PY, git, make_repo, make_room, write_task  # noqa: F401

from connect_room import store
from foreman_ui import commands, review_view, server
from foreman_ui.commands import Commands, InvalidInput


def _init_review_task(room_dir: Path, repo: Path, tid: str = "T-0001", verify_status: str = "AWAITING_ROOM_RUN",
                      verdict: str = "READY_FOR_REVIEW", warnings: list[str] | None = None) -> tuple[str, str]:
    """Create a task branch with a commit and round 1 artifacts in AWAITING_REVIEW."""
    base_sha = git(repo, "rev-parse", "HEAD")
    branch = f"room/{tid}"
    git(repo, "checkout", "-q", "-b", branch)
    (repo / "src" / "feature.py").write_text("def hello():\n    return 'world'\n", encoding="utf-8", newline="\n")
    git(repo, "add", "src/feature.py")
    git(repo, "commit", "-q", "-m", "add feature")
    head_sha = git(repo, "rev-parse", "HEAD")

    tdir = room_dir / "tasks" / tid
    rdir = tdir / "rounds" / "1"
    rdir.mkdir(parents=True, exist_ok=True)
    write_task(room_dir, tid, allowed=("src/",), title="Add feature")
    store.write_json(tdir / "task-state.json", {
        "schema": 1,
        "id": tid,
        "title": "Add feature",
        "status": "AWAITING_REVIEW",
        "rounds": 1,
        "branch": branch,
        "base_sha": base_sha,
        "created_at": "2026-11-28T10:00:00+00:00",
        "last_conversation_id": None,
        "history": [
            {"ts": "2026-11-28T10:00:00+00:00", "status": "DRAFT", "note": "created"},
            {"ts": "2026-11-28T10:05:00+00:00", "status": "AWAITING_REVIEW", "note": "round 1"},
        ],
    })
    st = store.read_json(room_dir / "state.json")
    st["open_task"] = tid
    st["next_task_number"] = 2
    store.write_json(room_dir / "state.json", st)

    store.write_json(rdir / "run.json", {
        "schema": 1,
        "task_id": tid,
        "round": 1,
        "run_status": "COMPLETED",
        "agent_status": "DONE",
        "verdict_hint": verdict,
        "warnings": warnings if warnings is not None else [],
        "checks": {"scope_violations": [], "protected_paths_touched": [], "sensitive_files": []},
        "verify": {
            "status": verify_status,
            "source": "room" if verify_status == "PASSED" else None,
            "head": head_sha if verify_status == "PASSED" else None,
            "commands": [{"command": OK_CMD, "agent_exit_code": 0,
                          "room_exit_code": 0 if verify_status == "PASSED" else None, "timed_out": False}],
        },
        "git": {"branch": branch, "base_sha": base_sha, "snapshot_sha": head_sha},
    })
    (rdir / "review.md").write_text(
        "# Review brief - T-0001 round 1\n\n## What the task asked for\n\nAdd feature.\n\n- Check edge cases\n",
        encoding="utf-8",
    )
    return base_sha, head_sha


class DiffParsingTests(unittest.TestCase):
    def test_parse_diff_unit_cases(self):
        raw = "\n".join([
            "diff --git a/added.py b/added.py",
            "new file mode 100644",
            "index 0000000..1111111",
            "--- /dev/null",
            "+++ b/added.py",
            "@@ -0,0 +1,2 @@",
            "+line1",
            "+line2",
            "diff --git a/deleted.py b/deleted.py",
            "deleted file mode 100644",
            "index 1111111..0000000",
            "--- a/deleted.py",
            "+++ /dev/null",
            "@@ -1,2 +0,0 @@",
            "-gone1",
            "-gone2",
            "diff --git a/old name.txt b/new name.txt",
            "similarity index 100%",
            "rename from old name.txt",
            "rename to new name.txt",
            "diff --git a/edited_old.txt b/edited_new.txt",
            "similarity index 75%",
            "rename from edited_old.txt",
            "rename to edited_new.txt",
            "index 1111111..2222222 100644",
            "--- a/edited_old.txt",
            "+++ b/edited_new.txt",
            "@@ -1,2 +1,2 @@",
            "-before",
            "+after",
            " same",
            "diff --git a/img.png b/img.png",
            "new file mode 100644",
            "index 0000000..3333333",
            "Binary files /dev/null and b/img.png differ",
        ])
        parsed = review_view.parse_diff(raw)
        self.assertFalse(parsed["truncated"])
        by_path = {f["path"]: f for f in parsed["files"]}
        self.assertEqual(set(by_path), {"added.py", "deleted.py", "new name.txt", "edited_new.txt", "img.png"})

        self.assertEqual((by_path["added.py"]["status"], by_path["added.py"]["added"], by_path["added.py"]["removed"]),
                         ("A", 2, 0))
        self.assertEqual(by_path["added.py"]["hunks"][0]["lines"], ["+line1", "+line2"])

        self.assertEqual((by_path["deleted.py"]["status"], by_path["deleted.py"]["added"], by_path["deleted.py"]["removed"]),
                         ("D", 0, 2))
        self.assertEqual(by_path["deleted.py"]["hunks"][0]["lines"], ["-gone1", "-gone2"])

        self.assertEqual((by_path["new name.txt"]["status"], by_path["new name.txt"]["old_path"],
                          by_path["new name.txt"]["hunks"]), ("R", "old name.txt", []))

        self.assertEqual((by_path["edited_new.txt"]["status"], by_path["edited_new.txt"]["old_path"],
                          by_path["edited_new.txt"]["added"], by_path["edited_new.txt"]["removed"]),
                         ("R", "edited_old.txt", 1, 1))

        self.assertTrue(by_path["img.png"]["binary"])
        self.assertEqual((by_path["img.png"]["status"], by_path["img.png"]["hunks"]), ("A", []))

    def test_diff_parses_added_deleted_renamed_and_binary_from_git(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            repo = make_repo(root)
            (repo / "keep_rename.txt").write_text("alpha\nbeta\ngamma\ndelta\n", encoding="utf-8", newline="\n")
            (repo / "to_delete.txt").write_text("bye\n", encoding="utf-8", newline="\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "base extra")
            room = make_room(root, repo)

            base_sha = git(repo, "rev-parse", "HEAD")
            git(repo, "checkout", "-q", "-b", "room/T-0001")
            (repo / "src" / "new_file.py").write_text("x = 1\ny = 2\n", encoding="utf-8", newline="\n")
            (repo / "src" / "greet.js").write_text("module.exports = { ok: true };\n", encoding="utf-8", newline="\n")
            (repo / "to_delete.txt").unlink()
            (repo / "keep_rename.txt").rename(repo / "renamed_file.txt")
            (repo / "bin.dat").write_bytes(b"\x00\x01\x02\x03\xff\xfe\x00binary")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "task changes")

            # Advance main to ensure three-dot diff (<base>...<branch>) ignores main-only commits.
            git(repo, "checkout", "-q", "main")
            (repo / "main_only.txt").write_text("main moved\n", encoding="utf-8", newline="\n")
            git(repo, "add", "main_only.txt")
            git(repo, "commit", "-q", "-m", "main moved")
            git(repo, "checkout", "-q", "room/T-0001")

            tdir = room / "tasks" / "T-0001"
            tdir.mkdir(parents=True)
            write_task(room, "T-0001")
            store.write_json(tdir / "task-state.json", {
                "schema": 1, "id": "T-0001", "title": "Test", "status": "AWAITING_REVIEW",
                "rounds": 1, "branch": "room/T-0001", "base_sha": base_sha,
            })

            res = review_view.diff(room, "T-0001")
            self.assertFalse(res["truncated"])
            self.assertEqual((res["base"], res["branch"]), ("main", "room/T-0001"))
            by_path = {f["path"]: f for f in res["files"]}
            self.assertNotIn("main_only.txt", by_path)
            self.assertEqual(set(by_path), {"src/new_file.py", "src/greet.js", "to_delete.txt", "renamed_file.txt", "bin.dat"})
            self.assertEqual((by_path["src/new_file.py"]["status"], by_path["src/new_file.py"]["added"]), ("A", 2))
            self.assertEqual((by_path["src/greet.js"]["status"], by_path["src/greet.js"]["added"],
                              by_path["src/greet.js"]["removed"]), ("M", 1, 1))
            self.assertEqual((by_path["to_delete.txt"]["status"], by_path["to_delete.txt"]["removed"]), ("D", 1))
            self.assertEqual((by_path["renamed_file.txt"]["status"], by_path["renamed_file.txt"]["old_path"]),
                             ("R", "keep_rename.txt"))
            self.assertTrue(by_path["bin.dat"]["binary"])
            self.assertEqual(by_path["bin.dat"]["status"], "A")

    def test_diff_truncation_at_400kb(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            repo = make_repo(root)
            room = make_room(root, repo)
            base_sha = git(repo, "rev-parse", "HEAD")
            git(repo, "checkout", "-q", "-b", "room/T-0001")

            big_lines = [f"line_{i:05d}_" + ("x" * 90) for i in range(5200)]  # > 500 KB
            (repo / "src" / "huge.txt").write_text("\n".join(big_lines) + "\n", encoding="utf-8", newline="\n")
            git(repo, "add", "src/huge.txt")
            git(repo, "commit", "-q", "-m", "huge diff")

            tdir = room / "tasks" / "T-0001"
            tdir.mkdir(parents=True)
            write_task(room, "T-0001")
            store.write_json(tdir / "task-state.json", {
                "schema": 1, "id": "T-0001", "title": "Huge", "status": "AWAITING_REVIEW",
                "rounds": 1, "branch": "room/T-0001", "base_sha": base_sha,
            })

            res = review_view.diff(room, "T-0001")
            self.assertTrue(res["truncated"])
            encoded_len = len(json.dumps(res, ensure_ascii=False).encode("utf-8"))
            self.assertLessEqual(encoded_len, review_view.MAX_DIFF_BYTES)
            self.assertGreater(len(res["files"]), 0)
            self.assertGreater(len(res["files"][0]["hunks"][0]["lines"]), 0)


class ReviewApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.root = Path(cls._tmp.name)
        cls.rooms = cls.root / "rooms"
        cls.rooms.mkdir()
        cls.home = cls.root / "home"
        cls.home.mkdir()
        cls.srv = server.UIServer(cls.rooms, settings_home=cls.home)
        cls.thread = threading.Thread(target=cls.srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls._tmp.cleanup()

    def setUp(self):
        for child in self.rooms.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink()

    def make_project(self, name: str = "demo", room_run: str = "after_review", verify=(OK_CMD,)) -> tuple[Path, Path]:
        work = Path(tempfile.mkdtemp(dir=self.root))
        repo = make_repo(work)
        room = make_room(work, repo, verify=verify, room_run=room_run)
        dest = self.rooms / name
        shutil.move(str(room), str(dest))
        return dest, repo

    def request(self, method: str, path: str, body=None, headers=None, token_header: bool = True):
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=60)
        h = dict(headers or {})
        if token_header:
            h["X-Foreman-Token"] = self.srv.token
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            h.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=data, headers=h)
        r = conn.getresponse()
        payload = r.read()
        conn.close()
        return r, payload

    def test_get_review_endpoint_and_guards(self):
        room_dir, repo = self.make_project("demo")
        _init_review_task(room_dir, repo, warnings=["PROTECTED_PATH"])

        # Token & origin guards
        for method, path, body in (
            ("GET", "/api/review?project=demo&task=T-0001", None),
            ("POST", "/api/review/verify", {"project": "demo", "task": "T-0001"}),
            ("POST", "/api/review/accept", {"project": "demo", "task": "T-0001", "message": "ok"}),
            ("POST", "/api/review/rework", {"project": "demo", "task": "T-0001", "feedback": "fix"}),
            ("POST", "/api/review/reject", {"project": "demo", "task": "T-0001", "reason": "no"}),
        ):
            r, payload = self.request(method, path, body=body, token_header=False)
            self.assertEqual((r.status, payload), (403, b""), (method, path))

        r, _ = self.request("OPTIONS", "/api/review", token_header=False)
        self.assertEqual(r.status, 405)

        for bad_q in ("project=&task=T-0001", "project=nope&task=T-0001", "project=demo&task=bad", "project=demo&task=T-9999"):
            r, _ = self.request("GET", f"/api/review?{bad_q}")
            self.assertEqual(r.status, 400, bad_q)

        r, body = self.request("GET", "/api/review?project=demo&task=T-0001")
        self.assertEqual(r.status, 200, body)
        d = json.loads(body)
        self.assertEqual(d["project"], "demo")
        self.assertEqual(d["task"], "T-0001")
        self.assertEqual(d["verdict"], "READY_FOR_REVIEW")
        self.assertEqual(d["warnings"], ["PROTECTED_PATH"])
        self.assertIn("# Review brief - T-0001 round 1", d["review_md"])
        self.assertEqual(d["verify"]["status"], "AWAITING_ROOM_RUN")
        self.assertFalse(d["verify_passed_on_head"])
        self.assertFalse(d["can_accept"])
        self.assertFalse(d["can_answer"])
        self.assertEqual(d["questions"], [])
        self.assertIsNone(d["risk"])
        self.assertEqual([f["path"] for f in d["diff"]["files"]], ["src/feature.py"])
        self.assertFalse(d["diff"]["truncated"])

    def test_review_data_questions_can_answer_and_risk(self):
        room_dir, repo = self.make_project("demo")
        base_sha, head_sha = _init_review_task(room_dir, repo, verdict="NEEDS_ANSWER")
        run_path = room_dir / "tasks" / "T-0001" / "rounds" / "1" / "run.json"
        run_data = store.read_json(run_path)
        run_data["agent_status"] = "NEEDS_INPUT"
        run_data["questions"] = ["Keep legacy format?", "Add migration?"]
        run_data["risk"] = {"level": "MEDIUM", "reasons": ["350 changed lines (more than 300)"]}
        store.write_json(run_path, run_data)

        d = review_view.review_data(room_dir, "T-0001")
        self.assertTrue(d["can_answer"])
        self.assertEqual(d["questions"], ["Keep legacy format?", "Add migration?"])
        self.assertEqual(d["risk"], {"level": "MEDIUM", "reasons": ["350 changed lines (more than 300)"]})

        # Non-last round cannot be answered even if round 1 had NEEDS_INPUT
        r2_dir = room_dir / "tasks" / "T-0001" / "rounds" / "2"
        r2_dir.mkdir(parents=True, exist_ok=True)
        store.write_json(r2_dir / "run.json", {
            "schema": 1, "task_id": "T-0001", "round": 2, "run_status": "COMPLETED",
            "agent_status": "DONE", "verdict_hint": "READY_FOR_REVIEW", "warnings": [],
            "risk": {"level": "LOW", "reasons": []},
            "git": {"branch": "room/T-0001", "base_sha": base_sha, "snapshot_sha": head_sha},
        })
        tstate = store.read_json(room_dir / "tasks" / "T-0001" / "task-state.json")
        tstate["rounds"] = 2
        store.write_json(room_dir / "tasks" / "T-0001" / "task-state.json", tstate)

        r1_view = review_view.review_data(room_dir, "T-0001", round_no=1)
        self.assertFalse(r1_view["can_answer"])
        self.assertEqual(r1_view["questions"], ["Keep legacy format?", "Add migration?"])
        self.assertEqual(r1_view["risk"], {"level": "MEDIUM", "reasons": ["350 changed lines (more than 300)"]})
        r2_view = review_view.review_data(room_dir, "T-0001", round_no=2)
        self.assertFalse(r2_view["can_answer"])
        self.assertEqual(r2_view["questions"], [])
        self.assertEqual(r2_view["risk"], {"level": "LOW", "reasons": []})

    def test_accept_refused_before_verify_and_allowed_after_verify(self):
        room_dir, repo = self.make_project("demo", room_run="after_review")
        _init_review_task(room_dir, repo)
        main_before = git(repo, "rev-parse", "main")

        # Empty commit message rejected with 400
        r, _ = self.request("POST", "/api/review/accept", body={"project": "demo", "task": "T-0001", "message": "   "})
        self.assertEqual(r.status, 400)

        # Accept refused before verify
        r, body = self.request("POST", "/api/review/accept", body={"project": "demo", "task": "T-0001", "message": "feat: add"})
        d = json.loads(body)
        self.assertEqual(r.status, 200)
        self.assertNotEqual(d["code"], 0)
        self.assertIn("no passing verification", d["error"])
        self.assertEqual(git(repo, "rev-parse", "main"), main_before)
        self.assertEqual(store.read_json(room_dir / "tasks" / "T-0001" / "task-state.json")["status"], "AWAITING_REVIEW")

        # Run verify via API
        r, body = self.request("POST", "/api/review/verify", body={"project": "demo", "task": "T-0001"})
        vd = json.loads(body)
        self.assertEqual((r.status, vd["code"]), (200, 0), vd)
        self.assertIn("PASSED", vd["output"])

        # Now review says can_accept is True
        r, body = self.request("GET", "/api/review?project=demo&task=T-0001")
        rev = json.loads(body)
        self.assertTrue(rev["verify_passed_on_head"])
        self.assertTrue(rev["can_accept"])
        self.assertEqual(rev["verify"]["status"], "PASSED")

        # New commit on branch invalidates verify on current head
        (repo / "src" / "feature.py").write_text("def hello():\n    return 'updated'\n", encoding="utf-8", newline="\n")
        git(repo, "add", "src/feature.py")
        git(repo, "commit", "-q", "-m", "tweak feature")

        r, body = self.request("GET", "/api/review?project=demo&task=T-0001")
        rev = json.loads(body)
        self.assertFalse(rev["verify_passed_on_head"])
        self.assertFalse(rev["can_accept"])

        r, body = self.request("POST", "/api/review/accept", body={"project": "demo", "task": "T-0001", "message": "feat: add"})
        self.assertNotEqual(json.loads(body)["code"], 0)

        # Re-verify current head, then accept succeeds
        r, body = self.request("POST", "/api/review/verify", body={"project": "demo", "task": "T-0001"})
        self.assertEqual(json.loads(body)["code"], 0)
        r, body = self.request("POST", "/api/review/accept", body={"project": "demo", "task": "T-0001", "message": "-feat: add"})
        ad = json.loads(body)
        self.assertEqual((r.status, ad["code"]), (200, 0), ad)
        self.assertIn("T-0001 accepted", ad["output"])
        self.assertNotEqual(git(repo, "rev-parse", "main"), main_before)
        self.assertEqual(store.read_json(room_dir / "tasks" / "T-0001" / "task-state.json")["status"], "ACCEPTED")

    def test_rework_writes_feedback_and_reject_closes_task(self):
        room_dir, repo = self.make_project("demo")
        _init_review_task(room_dir, repo, tid="T-0001")

        # Rework with feedback text
        r, body = self.request("POST", "/api/review/rework", body={
            "project": "demo",
            "task": "T-0001",
            "feedback": "Please handle empty input.",
        })
        rd = json.loads(body)
        self.assertEqual((r.status, rd["code"]), (200, 0), rd)
        self.assertEqual(store.read_json(room_dir / "tasks" / "T-0001" / "task-state.json")["status"], "REWORK_READY")
        fb_text = (room_dir / "tasks" / "T-0001" / "rounds" / "2" / "feedback.md").read_text(encoding="utf-8")
        self.assertIn("## Manager notes", fb_text)
        self.assertIn("Please handle empty input.", fb_text)

        # Reject from REWORK_READY with reason
        r, body = self.request("POST", "/api/review/reject", body={
            "project": "demo",
            "task": "T-0001",
            "reason": "superseded",
        })
        jd = json.loads(body)
        self.assertEqual((r.status, jd["code"]), (200, 0), jd)
        self.assertEqual(store.read_json(room_dir / "tasks" / "T-0001" / "task-state.json")["status"], "REJECTED")
        self.assertEqual(git(repo, "rev-parse", "--abbrev-ref", "HEAD"), "main")


class ReviewCommandsAndUiTests(unittest.TestCase):
    STATIC = Path(__file__).resolve().parent.parent / "foreman_ui" / "static"

    def test_commands_builders(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            c = Commands(Path(tmp), python=PY)
            self.assertEqual(c.verify("app", "T-0001")[-2:], ["verify", "T-0001"])
            self.assertEqual(c.accept("app", "T-0001", "-dash msg")[-3:], ["accept", "T-0001", "--message=-dash msg"])
            self.assertEqual(c.rework("app", "T-0001")[-2:], ["rework", "T-0001"])
            self.assertEqual(c.reject("app", "T-0001", "-why")[-3:], ["reject", "T-0001", "--reason=-why"])
            with self.assertRaises(InvalidInput):
                c.accept("app", "T-0001", "")
            with self.assertRaises(InvalidInput):
                c.accept("app", "T-0001", "line1\nline2")
            with self.assertRaises(InvalidInput):
                c.verify("app", "bad")

    def test_review_ui_markup_and_script_safety(self):
        html = (self.STATIC / "index.html").read_text(encoding="utf-8")
        js = (self.STATIC / "app.js").read_text(encoding="utf-8")
        for marker in (
            'id="view-review"',
            'id="rv-brief"',
            'id="rv-files"',
            'id="rv-diff"',
            'id="rv-rework-text"',
            'id="rv-verify-btn"',
            'id="rv-accept-btn"',
            'id="rv-rework-btn"',
            'id="rv-reject-btn"',
            'id="rv-answer-box"',
            'id="rv-questions"',
            'id="rv-answer-text"',
            'id="rv-answer-btn"',
            'id="rv-cmd-output"',
        ):
            self.assertIn(marker, html)
        self.assertNotIn("innerHTML", js)
        for token in (
            "/api/review",
            "/api/review/verify",
            "/api/review/accept",
            "/api/review/rework",
            "/api/review/answer",
            "/api/review/reject",
            "riskChip(r.risk)",
            "rv-add",
            "rv-del",
            "renderReviewBrief",
        ):
            self.assertIn(token, js)


if __name__ == "__main__":
    unittest.main()
