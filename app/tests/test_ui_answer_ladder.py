"""Tests for UI answer endpoint, review risk/questions/can_answer, project ladder setting, and auth risk patterns."""
import http.client
import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from helpers import OK_CMD, PY, git, make_repo, make_room, write_task  # noqa: F401

from connect_room import config, review, store
from foreman_ui import commands, review_view, server
from foreman_ui.commands import Commands, InvalidInput


def _init_question_task(
    room_dir: Path,
    repo: Path,
    tid: str = "T-0001",
    *,
    task_status: str = "AWAITING_REVIEW",
    agent_status: str = "NEEDS_INPUT",
    verdict_hint: str = "NEEDS_ANSWER",
    questions: list[str] | None = None,
    risk: dict | None = None,
) -> tuple[str, str]:
    base_sha = git(repo, "rev-parse", "HEAD")
    branch = f"room/{tid}"
    git(repo, "checkout", "-q", "-b", branch)
    (repo / "src" / "feature.py").write_text("def hello():\n    return 'hi'\n", encoding="utf-8", newline="\n")
    git(repo, "add", "src/feature.py")
    git(repo, "commit", "-q", "-m", "work")
    head_sha = git(repo, "rev-parse", "HEAD")

    tdir = room_dir / "tasks" / tid
    rdir = tdir / "rounds" / "1"
    rdir.mkdir(parents=True, exist_ok=True)
    write_task(room_dir, tid, allowed=("src/",), title="Question task")
    store.write_json(tdir / "task-state.json", {
        "schema": 1,
        "id": tid,
        "title": "Question task",
        "status": task_status,
        "rounds": 1,
        "branch": branch,
        "base_sha": base_sha,
        "created_at": "2026-12-01T10:00:00+00:00",
        "last_conversation_id": "conv-123",
        "history": [
            {"ts": "2026-12-01T10:00:00+00:00", "status": "DRAFT", "note": "created"},
            {"ts": "2026-12-01T10:05:00+00:00", "status": task_status, "note": "round 1"},
        ],
    })
    st = store.read_json(room_dir / "state.json")
    st["open_task"] = tid
    st["next_task_number"] = 2
    store.write_json(room_dir / "state.json", st)

    run_doc: dict = {
        "schema": 1,
        "task_id": tid,
        "round": 1,
        "run_status": "COMPLETED",
        "agent_status": agent_status,
        "verdict_hint": verdict_hint,
        "questions": questions if questions is not None else ["Which DB driver?", "Keep v1 endpoint?"],
        "warnings": [],
        "checks": {"scope_violations": [], "protected_paths_touched": [], "sensitive_files": []},
        "agent": {"conversation_id": "conv-123"},
        "git": {"branch": branch, "base_sha": base_sha, "snapshot_sha": head_sha},
    }
    if risk is not None:
        run_doc["risk"] = risk
    store.write_json(rdir / "run.json", run_doc)
    return base_sha, head_sha


class AnswerAndLadderApiTests(unittest.TestCase):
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

    def make_project(self, name: str = "demo") -> tuple[Path, Path]:
        work = Path(tempfile.mkdtemp(dir=self.root))
        repo = make_repo(work)
        room = make_room(work, repo, verify=(OK_CMD,), room_run="after_review")
        dest = self.rooms / name
        shutil.move(str(room), str(dest))
        return dest, repo

    def request(self, method: str, path: str, body=None, token_header: bool = True):
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=60)
        h = {}
        if token_header:
            h["X-Foreman-Token"] = self.srv.token
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            h["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=h)
        r = conn.getresponse()
        payload = r.read()
        conn.close()
        return r, payload

    def test_answer_command_builder_and_allowed(self):
        self.assertIn("answer", commands.ALLOWED)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            c = Commands(Path(tmp), python=PY)
            draft = Path(tmp) / "app" / "tasks" / "T-0001" / "answer-draft.txt"
            argv = c.answer("app", "T-0001", draft)
            self.assertEqual(argv[-4:], ["answer", "T-0001", "--file", str(draft)])
            with self.assertRaises(InvalidInput):
                c.answer("app", "T-0001", "")
            with self.assertRaises(InvalidInput):
                c.answer("app", "T-0001", "-badflag")
            with self.assertRaises(InvalidInput):
                c.answer("app", "bad", draft)

    def test_answer_api_happy_path_multiline_and_cleanup(self):
        room_dir, repo = self.make_project("demo")
        _init_question_task(room_dir, repo, tid="T-0001")
        tdir = room_dir / "tasks" / "T-0001"
        draft_path = tdir / "answer-draft.txt"
        multiline = "1. Use sqlite3.\n2. Keep v1 endpoint — with UTF-8 مرحبا.\n\nThanks!"

        recorded: dict = {}

        def fake_run(argv, timeout=120):
            recorded["argv"] = list(argv)
            file_idx = argv.index("--file") + 1
            file_arg = Path(argv[file_idx])
            recorded["file_arg"] = file_arg
            recorded["exists_during_run"] = file_arg.is_file()
            recorded["content"] = file_arg.read_text(encoding="utf-8")
            return 0, "T-0001 answered; next round prepared", ""

        with mock.patch.object(server, "run", side_effect=fake_run):
            r, body = self.request("POST", "/api/review/answer", body={
                "project": "demo",
                "task": "T-0001",
                "answer": f"  {multiline}  ",
            })

        self.assertEqual(r.status, 200, body)
        self.assertEqual(json.loads(body), {
            "code": 0,
            "output": "T-0001 answered; next round prepared",
            "error": "",
        })
        self.assertTrue(recorded["exists_during_run"])
        self.assertEqual(recorded["file_arg"].resolve(), draft_path.resolve())
        self.assertEqual(recorded["content"], multiline)
        self.assertEqual(recorded["argv"][-4:-1], ["answer", "T-0001", "--file"])
        self.assertEqual(Path(recorded["argv"][-1]).resolve(), draft_path.resolve())  # 8.3 short paths
        self.assertFalse(draft_path.exists())

        # Draft file is also deleted when the CLI command returns non-zero or raises
        with mock.patch.object(server, "run", return_value=(2, "", "refused")):
            r2, body2 = self.request("POST", "/api/review/answer", body={
                "project": "demo",
                "task": "T-0001",
                "answer": "fallback answer",
            })
        self.assertEqual(r2.status, 200)
        self.assertEqual(json.loads(body2)["code"], 2)
        self.assertFalse(draft_path.exists())

    def test_answer_api_rejects_invalid_answers(self):
        room_dir, repo = self.make_project("demo")
        _init_question_task(room_dir, repo, tid="T-0001")
        draft_path = room_dir / "tasks" / "T-0001" / "answer-draft.txt"

        r, payload = self.request("POST", "/api/review/answer", body={
            "project": "demo", "task": "T-0001", "answer": "hi"
        }, token_header=False)
        self.assertEqual((r.status, payload), (403, b""))

        for bad_answer in (
            None,
            123,
            ["a"],
            "",
            "   \n\t  ",
            "line1\x00line2",
            "x" * 32769,
        ):
            with mock.patch.object(server, "run") as mrun:
                r, _ = self.request("POST", "/api/review/answer", body={
                    "project": "demo",
                    "task": "T-0001",
                    "answer": bad_answer,
                })
            self.assertEqual(r.status, 400, repr(bad_answer)[:80])
            mrun.assert_not_called()
            self.assertFalse(draft_path.exists())

    def test_review_data_can_answer_questions_and_risk(self):
        room_dir, repo = self.make_project("demo")
        base_sha, head_sha = _init_question_task(
            room_dir, repo, tid="T-0001",
            questions=["Q1?", "Q2?"],
            risk={"level": "HIGH", "reasons": ["high-risk paths changed: auth.py"]},
        )

        # True case: AWAITING_REVIEW + last round + NEEDS_INPUT + NEEDS_ANSWER
        d = review_view.review_data(room_dir, "T-0001")
        self.assertTrue(d["can_answer"])
        self.assertEqual(d["questions"], ["Q1?", "Q2?"])
        self.assertEqual(d["risk"], {"level": "HIGH", "reasons": ["high-risk paths changed: auth.py"]})

        # False when agent_status or verdict_hint is not NEEDS_INPUT + NEEDS_ANSWER
        run_path = room_dir / "tasks" / "T-0001" / "rounds" / "1" / "run.json"
        r1 = store.read_json(run_path)
        r1["agent_status"] = "DONE"
        store.write_json(run_path, r1)
        self.assertFalse(review_view.review_data(room_dir, "T-0001")["can_answer"])

        r1["agent_status"] = "NEEDS_INPUT"
        r1["verdict_hint"] = "NEEDS_ATTENTION"
        store.write_json(run_path, r1)
        self.assertFalse(review_view.review_data(room_dir, "T-0001")["can_answer"])

        # Restore NEEDS_ANSWER on round 1, then test wrong task status
        r1["verdict_hint"] = "NEEDS_ANSWER"
        store.write_json(run_path, r1)
        tstate_path = room_dir / "tasks" / "T-0001" / "task-state.json"
        tstate = store.read_json(tstate_path)
        tstate["status"] = "REWORK_READY"
        store.write_json(tstate_path, tstate)
        self.assertFalse(review_view.review_data(room_dir, "T-0001")["can_answer"])

        # Restore AWAITING_REVIEW, add round 2 -> round 1 is no longer last round
        tstate["status"] = "AWAITING_REVIEW"
        tstate["rounds"] = 2
        store.write_json(tstate_path, tstate)
        r2_dir = room_dir / "tasks" / "T-0001" / "rounds" / "2"
        r2_dir.mkdir(parents=True, exist_ok=True)
        store.write_json(r2_dir / "run.json", {
            "schema": 1, "task_id": "T-0001", "round": 2, "run_status": "COMPLETED",
            "agent_status": "DONE", "verdict_hint": "READY_FOR_REVIEW", "warnings": [],
            "risk": {"level": "BOGUS"},
            "git": {"branch": "room/T-0001", "base_sha": base_sha, "snapshot_sha": head_sha},
        })
        self.assertFalse(review_view.review_data(room_dir, "T-0001", round_no=1)["can_answer"])
        d2 = review_view.review_data(room_dir, "T-0001", round_no=2)
        self.assertFalse(d2["can_answer"])
        self.assertEqual(d2["questions"], [])
        self.assertIsNone(d2["risk"])

    def test_ladder_project_setting_validation_and_persistence(self):
        self.assertIn("agent.ladder", server.PROJECT_SETTING_KEYS)
        room_dir, _ = self.make_project("demo")

        # Initial GET includes empty agent.ladder
        r, body = self.request("GET", "/api/project-settings?project=demo")
        self.assertEqual(r.status, 200)
        self.assertEqual(json.loads(body)["settings"]["agent.ladder"], [])

        # Valid list saved to room.toml and read back
        ladder = ["gemini-2.5-flash", "gemini-2.5-pro", "claude-sonnet-4"]
        r, body = self.request("PUT", "/api/project-settings", body={
            "project": "demo",
            "settings": {"agent.ladder": ladder},
        })
        self.assertEqual(r.status, 200, body)
        self.assertEqual(json.loads(body)["settings"]["agent.ladder"], ladder)
        self.assertEqual(config.load_room_config(room_dir / "room.toml")["agent"]["ladder"], ladder)

        r, body = self.request("GET", "/api/project-settings?project=demo")
        self.assertEqual((r.status, json.loads(body)["settings"]["agent.ladder"]), (200, ladder))

        # Empty list is allowed
        r, body = self.request("PUT", "/api/project-settings", body={
            "project": "demo",
            "settings": {"agent.ladder": []},
        })
        self.assertEqual((r.status, json.loads(body)["settings"]["agent.ladder"]), (200, []))

        # Reject invalid ladder values
        before = (room_dir / "room.toml").read_bytes()
        bad_ladders = [
            "gemini-2.5-pro",                           # non-list
            123,                                        # non-list
            [123],                                      # non-string entry
            [""],                                       # empty string
            ["a" * 101],                                # > 100 chars
            ["bad model"],                              # internal whitespace
            [" gemini-2.5-pro"],                        # leading whitespace
            ["model\x07id"],                            # control character
            ["m-1", "m-1"],                             # duplicate
            [f"m-{i}" for i in range(11)],              # 11 items (> 10)
        ]
        for bad in bad_ladders:
            r, _ = self.request("PUT", "/api/project-settings", body={
                "project": "demo",
                "settings": {"agent.ladder": bad},
            })
            self.assertEqual(r.status, 400, bad)
            self.assertEqual((room_dir / "room.toml").read_bytes(), before, bad)

    def test_auth_high_risk_patterns(self):
        for non_auth in ("authors.md", "docs/author-guide.md"):
            self.assertFalse(review.matches_high_risk(non_auth, config.DEFAULT_HIGH_RISK), non_auth)
        for auth_path in ("src/auth/login.py", "auth.py", "oauth_client.ts", "user_authentication.go", "middleware/authz.rs"):
            self.assertTrue(review.matches_high_risk(auth_path, config.DEFAULT_HIGH_RISK), auth_path)


class UiAnswerAndLadderMarkupTests(unittest.TestCase):
    STATIC = Path(__file__).resolve().parent.parent / "foreman_ui" / "static"

    def test_ui_and_i18n_for_answer_risk_and_ladder(self):
        html = (self.STATIC / "index.html").read_text(encoding="utf-8")
        js = (self.STATIC / "app.js").read_text(encoding="utf-8")
        en = json.loads((self.STATIC / "i18n" / "en.json").read_text(encoding="utf-8"))
        ar = json.loads((self.STATIC / "i18n" / "ar.json").read_text(encoding="utf-8"))

        for marker in ('id="rv-answer-box"', 'id="rv-questions"', 'id="rv-answer-text"', 'id="rv-answer-btn"', 'id="ps-ladder"'):
            self.assertIn(marker, html)
        self.assertNotIn("innerHTML", js)
        for token in ("/api/review/answer", "reviewAnswer", "riskChip(r.risk)", "ps-ladder", '"agent.ladder"'):
            self.assertIn(token, js)
        self.assertEqual(set(en), set(ar))
        for key in ("rv.answer_title", "rv.btn_answer", "ps.ladder", "ps.ladder_hint"):
            self.assertIn(key, en)
            self.assertTrue(ar[key].strip())
        self.assertIn("room.py models", en["ps.ladder_hint"])
        self.assertIn("room.py models", ar["ps.ladder_hint"])


if __name__ == "__main__":
    unittest.main()
