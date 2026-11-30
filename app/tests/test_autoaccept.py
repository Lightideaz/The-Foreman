"""Tests for opt-in auto-accept (policy.auto_accept, guards/warnings/red-check gates, review.md, queue, UI)."""
import http.client
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from helpers import FAIL_CMD, OK_CMD, PY, TOOL_HOME, RoomCase, git, make_repo, make_room, read_run, write_task

from connect_room import autoaccept, config, gitops, queue, roomtoml_edit
from connect_room.errors import ConfigError
from connect_room.state import Room
from foreman_ui import server


def _enable_auto_accept(room_dir: Path, enabled: bool = True, red_check: bool | None = None) -> None:
    updates = {"policy.auto_accept": enabled}
    if red_check is not None:
        updates["verify.red_check"] = red_check
    roomtoml_edit.set_values(room_dir / "room.toml", updates)


class ConfigAndTemplateTests(unittest.TestCase):
    def test_policy_auto_accept_defaults_false_and_template_documents_risk(self):
        tpl_path = TOOL_HOME / "templates" / "room.toml"
        tpl_text = tpl_path.read_text(encoding="utf-8")
        self.assertIn("auto_accept", tpl_text)
        self.assertIn("RISK", tpl_text)
        self.assertIn("without your review", tpl_text)

        with tempfile.TemporaryDirectory() as tmp:
            rendered = (
                tpl_text
                .replace("@@NAME@@", '"demo"')
                .replace("@@REPO@@", json.dumps(tmp))
                .replace("@@BASE@@", '"main"')
                .replace("@@AGENT@@", json.dumps(PY))
            )
            cfg_path = Path(tmp) / "room.toml"
            cfg_path.write_text(rendered, encoding="utf-8")
            cfg = config.load_room_config(cfg_path)
            self.assertIs(cfg["policy"]["auto_accept"], False)

            bad_path = Path(tmp) / "bad.toml"
            bad_path.write_text(rendered.replace("auto_accept          = false", 'auto_accept          = "yes"'),
                                encoding="utf-8")
            with self.assertRaises(ConfigError):
                config.load_room_config(bad_path)

        meta_off, _ = config.parse_task("+++\ntitle = 't'\nauto_accept = false\n+++\n")
        self.assertIs(meta_off["auto_accept"], False)
        meta_on, _ = config.parse_task("+++\ntitle = 't'\nauto_accept = true\n+++\n")
        self.assertIs(meta_on["auto_accept"], True)
        with self.assertRaises(ConfigError):
            config.parse_task("+++\ntitle = 't'\nauto_accept = 'no'\n+++\n")


class AutoAcceptTests(RoomCase):
    def _review_text(self, tid: str, round_no: int = 1) -> str:
        return (self.room / "tasks" / tid / "rounds" / str(round_no) / "review.md").read_text(encoding="utf-8")

    def test_default_off_does_not_auto_accept_and_notes_in_review_md(self):
        base = gitops.rev(self.repo, "main")
        tid = self.new_task(title="Default off task")
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)

        task = Room.open(self.room).load_task(tid)
        self.assertEqual(task["status"], "AWAITING_REVIEW")
        self.assertIsNone(task.get("accepted_by"))
        self.assertEqual(gitops.rev(self.repo, "main"), base)

        run = read_run(self.room, tid)
        self.assertFalse(run["auto_accept"]["enabled"])
        self.assertFalse(run["auto_accept"]["accepted"])
        review_md = self._review_text(tid)
        self.assertIn("## Auto-accept", review_md)
        self.assertIn("policy.auto_accept is false", review_md)

    def test_happy_path_auto_accepts_and_continues_queue(self):
        _enable_auto_accept(self.room, True)
        base = gitops.rev(self.repo, "main")
        t1 = self.new_task(title="Add farewell helper")
        write_task(self.room, t1, title="Add farewell helper")
        t2 = self.new_task(title="Second queued task")
        self.assertEqual(self.cli("queue", "add", t2)[0], 0)
        self.assertEqual(self.cli("queue", "autorun", "on")[0], 0)

        real_popen = subprocess.Popen
        queued_calls = []

        def fake_popen(argv, *args, **kwargs):
            if isinstance(argv, list) and len(argv) >= 2 and "room.py" in str(argv[1]) and "dispatch" in argv:
                queued_calls.append(argv)
                return mock.Mock(pid=54321)
            return real_popen(argv, *args, **kwargs)

        with mock.patch("subprocess.Popen", side_effect=fake_popen):
            code, out, err = self.dispatch(t1, "done_ok")
        self.assertEqual(code, 0, err)
        self.assertIn(f"{t1} accepted:", out)
        self.assertIn(f"queued: dispatching {t2}", out)
        self.assertEqual(len(queued_calls), 1)
        self.assertEqual(queued_calls[0][-1], t2)
        self.assertEqual(queue.load(self.room)["tasks"], [])

        self.assertEqual(gitops.current_branch(self.repo), "main")
        self.assertEqual(git(self.repo, "rev-list", "--count", f"{base}..main"), "1")
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s", "main"), "autoaccept: Add farewell helper")

        task = Room.open(self.room).load_task(t1)
        self.assertEqual(task["status"], "ACCEPTED")
        self.assertEqual(task["accepted_by"], "autoaccept")
        self.assertTrue(task["auto_accept_reasons"])

        run = read_run(self.room, t1)
        self.assertTrue(run["auto_accept"]["accepted"])
        self.assertEqual(run["auto_accept"]["accepted_by"], "autoaccept")
        self.assertEqual(run["auto_accept"]["message"], "autoaccept: Add farewell helper")
        self.assertTrue(run["auto_accept"]["reasons"])

        events = (self.room / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn('"accepted_by": "autoaccept"', events)
        review_md = self._review_text(t1)
        self.assertIn("Accepted automatically by **autoaccept**", review_md)

    def test_runs_room_verify_when_room_run_is_after_review_or_never(self):
        for mode in ("after_review", "never"):
            with self.subTest(room_run=mode):
                with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
                    root = Path(tmp)
                    repo = make_repo(root)
                    room = make_room(root, repo, verify=(OK_CMD,), room_run=mode)
                    _enable_auto_accept(room, True)
                    room_obj = Room.open(room)
                    from connect_room import lifecycle
                    tid, _ = lifecycle.new_task(room_obj, f"Task {mode}")
                    write_task(room, tid, title=f"Task {mode}")
                    with mock.patch.dict(os.environ, {"FAKE_AGENT_SCENARIO": "done_ok"}):
                        from connect_room import dispatch
                        out = "\n".join(dispatch.dispatch(room_obj, tid))
                    self.assertIn(f"{tid} accepted:", out)
                    task = Room.open(room).load_task(tid)
                    self.assertEqual(task["status"], "ACCEPTED")
                    self.assertEqual(task["accepted_by"], "autoaccept")
                    manual = room / "tasks" / tid / "rounds" / "1" / "verify-manual-1.json"
                    self.assertTrue(manual.is_file())
                    self.assertEqual(json.loads(manual.read_text(encoding="utf-8"))["status"], "PASSED")

    def test_blocking_task_opt_out(self):
        _enable_auto_accept(self.room, True)
        tid = self.new_task(title="Manual only", extra="auto_accept = false")
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        self.assertEqual(Room.open(self.room).load_task(tid)["status"], "AWAITING_REVIEW")
        self.assertIn("auto_accept = false", self._review_text(tid))

    def test_blocking_round_not_completed(self):
        _enable_auto_accept(self.room, True)
        tid = self.new_task(title="Crash task")
        code, _, err = self.dispatch(tid, "crash")
        self.assertEqual(code, 0, err)
        self.assertEqual(Room.open(self.room).load_task(tid)["status"], "AWAITING_REVIEW")
        self.assertIn("CRASHED", self._review_text(tid))

    def test_blocking_agent_not_done(self):
        _enable_auto_accept(self.room, True)
        tid = self.new_task(title="Blocked task")
        code, _, err = self.dispatch(tid, "blocked")
        self.assertEqual(code, 0, err)
        self.assertEqual(Room.open(self.room).load_task(tid)["status"], "AWAITING_REVIEW")
        self.assertIn("BLOCKED", self._review_text(tid))

    def test_blocking_verdict_not_ready(self):
        _enable_auto_accept(self.room, True)
        tid = self.new_task(title="Invalid JSON task")
        code, _, err = self.dispatch(tid, "invalid_json")
        self.assertEqual(code, 0, err)
        self.assertEqual(Room.open(self.room).load_task(tid)["status"], "AWAITING_REVIEW")
        self.assertIn("NEEDS_ATTENTION", self._review_text(tid))

    def test_blocking_warning_present(self):
        _enable_auto_accept(self.room, True)
        tid = self.new_task(title="Scope warning task")
        code, _, err = self.dispatch(tid, "out_of_scope")
        self.assertEqual(code, 0, err)
        self.assertEqual(Room.open(self.room).load_task(tid)["status"], "AWAITING_REVIEW")
        self.assertIn("SCOPE_VIOLATION", self._review_text(tid))

    def test_blocking_verify_skipped(self):
        _enable_auto_accept(self.room, True)
        tid = self.new_task(title="No verify task", verify=[])
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        self.assertEqual(Room.open(self.room).load_task(tid)["status"], "AWAITING_REVIEW")
        self.assertIn("VERIFY_SKIPPED", self._review_text(tid))

    def test_blocking_guard_finding_even_when_notice_only(self):
        _enable_auto_accept(self.room, True)
        tid = self.new_task(title="Orphan guard task")
        code, _, err = self.dispatch(tid, "orphan_only")
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid)
        self.assertEqual(run["warnings"], [])
        self.assertEqual(run["verdict_hint"], "READY_FOR_REVIEW")
        self.assertTrue(any(g["guard"] == "ORPHAN_CODE" for g in run["guards"]))
        self.assertEqual(Room.open(self.room).load_task(tid)["status"], "AWAITING_REVIEW")
        self.assertIn("ORPHAN_CODE", self._review_text(tid))

    def test_blocking_canary_finding(self):
        _enable_auto_accept(self.room, True)
        tid = self.new_task(title="Canary task")
        code, _, err = self.dispatch(tid, "reads_canary")
        self.assertEqual(code, 0, err)
        self.assertEqual(Room.open(self.room).load_task(tid)["status"], "AWAITING_REVIEW")
        self.assertIn("CANARY_TOUCHED", self._review_text(tid))

    def test_blocking_red_check_finding(self):
        _enable_auto_accept(self.room, True, red_check=True)
        tid = self.new_task(title="Weak test task")
        code, _, err = self.dispatch(tid, "adds_test_file")
        self.assertEqual(code, 0, err)
        self.assertEqual(Room.open(self.room).load_task(tid)["status"], "AWAITING_REVIEW")
        run = read_run(self.room, tid)
        self.assertIn("TESTS_PASS_WITHOUT_CHANGE", run["warnings"])
        self.assertIn("TESTS_PASS_WITHOUT_CHANGE", self._review_text(tid))

    def test_blocking_room_verify_failed_when_run_by_autoaccept(self):
        roomtoml_edit.set_values(self.room / "room.toml", {"verify.room_run": "after_review", "policy.auto_accept": True})
        tid = self.new_task(title="Failing host verify", verify=[FAIL_CMD])
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        self.assertEqual(Room.open(self.room).load_task(tid)["status"], "AWAITING_REVIEW")
        self.assertIn("room verify FAILED", self._review_text(tid))

    def test_blocking_accept_refused_by_hook_leaves_awaiting_review(self):
        _enable_auto_accept(self.room, True)
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\necho hook blocked\nexit 1\n", encoding="utf-8", newline="\n")
        # Run a task that would fail snapshot hook? Wait: snapshot also runs pre-commit unless we add hook after dispatch,
        # or test autoaccept.after_round directly with hook installed before accept.
        hook.unlink()
        tid = self.new_task(title="Hook blocks accept")
        # Temporarily turn off auto_accept for dispatch, then turn on + install hook and call autoaccept.after_round.
        _enable_auto_accept(self.room, False)
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        _enable_auto_accept(self.room, True)
        hook.write_text("#!/bin/sh\necho hook blocked\nexit 1\n", encoding="utf-8", newline="\n")
        lines = autoaccept.after_round(Room.open(self.room), tid, 1)
        self.assertEqual(lines, [])
        self.assertEqual(Room.open(self.room).load_task(tid)["status"], "AWAITING_REVIEW")
        self.assertIn("accept refused", self._review_text(tid))


class AutoAcceptUiTests(unittest.TestCase):
    STATIC = TOOL_HOME / "foreman_ui" / "static"

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.root = Path(cls._tmp.name)
        cls.rooms = cls.root / "rooms"
        cls.rooms.mkdir()
        cls.srv = server.UIServer(cls.rooms)
        cls.thread = threading.Thread(target=cls.srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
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

    def make_project(self, name="demo"):
        work = Path(tempfile.mkdtemp(dir=self.root))
        repo = make_repo(work)
        room = make_room(work, repo)
        dest = self.rooms / name
        shutil.move(str(room), str(dest))
        return dest

    def request(self, method: str, path: str, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=30)
        h = {"X-Foreman-Token": self.srv.token}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            h["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=h)
        r = conn.getresponse()
        payload = r.read()
        conn.close()
        return r, payload

    def test_project_settings_api_and_ui_confirmation_and_badges(self):
        room_dir = self.make_project("demo")
        r, body = self.request("GET", "/api/project-settings?project=demo")
        self.assertEqual(r.status, 200, body)
        d = json.loads(body)
        self.assertIs(d["settings"]["policy.auto_accept"], False)

        r, _ = self.request("PUT", "/api/project-settings", body={"project": "demo", "settings": {"policy.auto_accept": "yes"}})
        self.assertEqual(r.status, 400)

        r, body = self.request("PUT", "/api/project-settings", body={"project": "demo", "settings": {"policy.auto_accept": True}})
        self.assertEqual(r.status, 200, body)
        self.assertIs(json.loads(body)["settings"]["policy.auto_accept"], True)
        self.assertIs(config.load_room_config(room_dir / "room.toml")["policy"]["auto_accept"], True)

        # Create one auto-accepted task and one manual task, then check lists/reports APIs.
        room = Room.open(room_dir)
        from connect_room import lifecycle
        t1, _ = lifecycle.new_task(room, "Manual one")
        ts1 = room.load_task(t1)
        ts1["status"] = "ACCEPTED"
        ts1["rounds"] = 1
        ts1["accepted_commit"] = "1111111"
        room.save_task(ts1)

        t2, _ = lifecycle.new_task(room, "Auto two")
        ts2 = room.load_task(t2)
        ts2["status"] = "ACCEPTED"
        ts2["rounds"] = 1
        ts2["accepted_commit"] = "2222222"
        ts2["accepted_by"] = "autoaccept"
        room.save_task(ts2)
        rdir2 = room.round_dir(t2, 1)
        rdir2.mkdir(parents=True, exist_ok=True)
        (rdir2 / "run.json").write_text(json.dumps({
            "schema": 1, "task_id": t2, "round": 1, "run_status": "COMPLETED", "result_status": "VALID",
            "agent_status": "DONE", "verdict_hint": "READY_FOR_REVIEW", "warnings": [], "notices": [],
            "auto_accept": {"enabled": True, "accepted": True, "accepted_by": "autoaccept", "reasons": ["clean"]},
        }), encoding="utf-8")
        room.event("task_accepted", t2, 1, commit="2222222", accepted_by="autoaccept")

        r, body = self.request("GET", "/api/rooms")
        self.assertEqual(r.status, 200, body)
        demo_row = json.loads(body)["data"][0]
        self.assertEqual(demo_row["latest"]["accepted_by"], "autoaccept")
        self.assertEqual(demo_row["recent"][0]["accepted_by"], "autoaccept")

        r, body = self.request("GET", "/api/report?room=demo&range=all")
        self.assertEqual(r.status, 200, body)
        rep = json.loads(body)
        by_id = {x["id"]: x for x in rep["tasks"]}
        self.assertEqual(by_id[t2]["accepted_by"], "autoaccept")
        self.assertNotIn("accepted_by", by_id[t1])
        self.assertEqual(rep["counts"]["auto_accepted"], 1)

        r, body = self.request("GET", f"/api/show?room=demo&task={t2}")
        self.assertEqual(r.status, 200, body)
        self.assertEqual(json.loads(body)["data"]["accepted_by"], "autoaccept")

        r, body = self.request("GET", f"/api/review?project=demo&task={t2}")
        self.assertEqual(r.status, 200, body)
        rev = json.loads(body)
        self.assertEqual(rev["accepted_by"], "autoaccept")
        self.assertTrue(rev["auto_accept"]["accepted"])

        # UI markup, JS, and i18n checks
        html = (self.STATIC / "index.html").read_text(encoding="utf-8")
        js = (self.STATIC / "app.js").read_text(encoding="utf-8")
        en = json.loads((self.STATIC / "i18n" / "en.json").read_text(encoding="utf-8"))
        self.assertIn('id="ps-auto-accept"', html)
        self.assertNotIn("innerHTML", js)
        for token in ("ps-auto-accept", "onAutoAcceptToggle", "ps.auto_accept_confirm_text", "badge.autoaccept", "accepted_by"):
            self.assertIn(token, js)
        self.assertEqual(
            en["ps.auto_accept_confirm_text"],
            "Rounds with no warnings and passing checks will be merged without your review. You are responsible for what gets merged.",
        )
        self.assertEqual(en["badge.autoaccept"], "autoaccept")


if __name__ == "__main__":
    unittest.main()
