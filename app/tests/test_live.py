"""Tests for live round tailing, GET /api/live, and the project page live panel."""
import http.client
import json
import re
import shutil
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from helpers import TOOL_HOME, make_repo, make_room, write_task  # noqa: F401 - puts app/ on sys.path

from connect_room.errors import UsageError
from foreman_ui import commands, live, server


def _step(tool_name: str, params: dict, state: str = "DONE", error: str | None = None,
          step_index: int = 0, step_type: str = "tool", ts: str | None = None) -> str:
    info: dict = {"name": tool_name, "parameters": params}
    if error is not None:
        info["error"] = {"type": "TOOL_ERROR", "message": error}
    upd = {
        "step_index": step_index,
        "step_type": step_type,
        "tool_name": tool_name,
        "state": state,
        "tool_info": info,
    }
    payload: dict = {"event": "step_update", "step_update": upd}
    if ts is not None:
        payload["timestamp"] = ts
    return json.dumps(payload, ensure_ascii=False) + "\n"


class LiveTailTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.round_dir = self.root / "round"
        self.round_dir.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_tail_missing_and_empty_file(self):
        self.assertEqual(live.tail(self.round_dir, 0), {"offset": 0, "events": []})
        (self.round_dir / "agy-stdout.jsonl").write_bytes(b"")
        self.assertEqual(live.tail(self.round_dir, 0), {"offset": 0, "events": []})

    def test_tail_growing_file_and_offsets(self):
        stream = self.round_dir / "agy-stdout.jsonl"
        long_cmd = "python -c " + ("x" * 240)
        initial = "".join([
            json.dumps({"event": "init", "conversation_id": "c1", "init": {"cwd": str(self.repo)}}) + "\n",
            _step("write_file", {"Path": str(self.repo / "src" / "app.py")}, state="ACTIVE", step_index=0),
            _step("write_file", {"Path": str(self.repo / "src" / "app.py")}, state="DONE", step_index=0),
            _step("run_command", {"CommandLine": long_cmd}, state="DONE", step_index=1),
            _step("read_file", {"Path": str(self.repo / "README.md")}, state="DONE", step_index=2),
            _step("run_command", {"CommandLine": "git push"}, state="ERROR",
                  error="Matches user-configured deny rule.", step_index=3),
            _step("run_command", {"CommandLine": "rm -rf build"}, state="ERROR",
                  error="user denied permission to run command", step_index=4),
            json.dumps({"event": "result", "result": {"status": "SUCCESS"}}) + "\n",
        ])
        stream.write_bytes(initial.encode("utf-8"))

        res1 = live.tail(self.round_dir, 0, repo=self.repo)
        self.assertEqual(res1["offset"], stream.stat().st_size)
        self.assertEqual([e["kind"] for e in res1["events"]],
                         ["file_written", "command", "tool", "denied", "denied"])
        self.assertEqual(res1["events"][0]["text"], "src/app.py")
        self.assertEqual(res1["events"][1]["text"], long_cmd[:200])
        self.assertEqual(len(res1["events"][1]["text"]), 200)
        self.assertEqual(res1["events"][2]["text"], "read_file README.md")
        self.assertEqual(res1["events"][3]["text"], "git push")
        self.assertEqual(res1["events"][4]["text"], "rm -rf build")
        for ev in res1["events"]:
            self.assertTrue(ev["time"])

        # Re-tailing from the current offset yields nothing and keeps the offset
        res2 = live.tail(self.round_dir, res1["offset"], repo=self.repo)
        self.assertEqual(res2, {"offset": res1["offset"], "events": []})

        # Appending new lines yields only the new event
        with stream.open("ab") as fh:
            fh.write(_step("edit_file", {"TargetFile": str(self.repo / "src" / "util.py")},
                           state="DONE", step_index=5).encode("utf-8"))
        res3 = live.tail(self.round_dir, res1["offset"], repo=self.repo)
        self.assertEqual(res3["offset"], stream.stat().st_size)
        self.assertEqual(len(res3["events"]), 1)
        self.assertEqual(res3["events"][0]["kind"], "file_written")
        self.assertEqual(res3["events"][0]["text"], "src/util.py")

        # Negative offset reads from 0; offset past EOF returns EOF with no events
        res_neg = live.tail(self.round_dir, -5, repo=self.repo)
        self.assertEqual(len(res_neg["events"]), 6)
        size = stream.stat().st_size
        self.assertEqual(live.tail(self.round_dir, size + 500, repo=self.repo), {"offset": size, "events": []})

    def test_tail_partial_last_line(self):
        stream = self.round_dir / "agy-stdout.jsonl"
        line1 = _step("write_file", {"Path": str(self.repo / "a.txt")}, state="DONE", step_index=0).encode("utf-8")
        line2 = _step("write_file", {"Path": str(self.repo / "مرحبا.txt")}, state="DONE", step_index=1).encode("utf-8")

        # Cut line2 right inside a multi-byte UTF-8 sequence (no trailing newline)
        split_at = len(line2) // 2
        stream.write_bytes(line1 + line2[:split_at])

        res1 = live.tail(self.round_dir, 0, repo=self.repo)
        self.assertEqual(res1["offset"], len(line1))
        self.assertEqual(len(res1["events"]), 1)
        self.assertEqual(res1["events"][0]["text"], "a.txt")

        # Calling again while line2 is still partial does not advance offset
        res2 = live.tail(self.round_dir, res1["offset"], repo=self.repo)
        self.assertEqual(res2, {"offset": len(line1), "events": []})

        # Finish writing line2
        with stream.open("ab") as fh:
            fh.write(line2[split_at:])

        res3 = live.tail(self.round_dir, res1["offset"], repo=self.repo)
        self.assertEqual(res3["offset"], len(line1) + len(line2))
        self.assertEqual(len(res3["events"]), 1)
        self.assertEqual(res3["events"][0]["kind"], "file_written")
        self.assertEqual(res3["events"][0]["text"], "مرحبا.txt")

    def test_tail_ignores_corrupt_json_and_inactive_states(self):
        stream = self.round_dir / "agy-stdout.jsonl"
        content = (
            "\n"
            "{not valid json\n"
            + json.dumps([1, 2, 3]) + "\n"
            + _step("run_command", {"CommandLine": "pytest"}, state="ACTIVE", step_index=0)
            + _step("run_command", {"CommandLine": "pytest"}, state="PENDING", step_index=0)
            + _step("run_command", {"CommandLine": "pytest"}, state="DONE", step_index=0)
        )
        stream.write_bytes(content.encode("utf-8"))
        res = live.tail(self.round_dir, 0, repo=self.repo)
        self.assertEqual(res["offset"], stream.stat().st_size)
        self.assertEqual(len(res["events"]), 1)
        self.assertEqual(res["events"][0]["kind"], "command")
        self.assertEqual(res["events"][0]["text"], "pytest")

    def test_tail_infers_repo_from_room_layout(self):
        work = self.root / "work"
        work.mkdir()
        repo = make_repo(work)
        room = make_room(work, repo)
        rdir = room / "tasks" / "T-0001" / "rounds" / "1"
        rdir.mkdir(parents=True)
        (rdir / "agy-stdout.jsonl").write_bytes(
            _step("write_file", {"Path": str(repo / "src" / "greet.js")}, state="DONE").encode("utf-8")
        )
        res = live.tail(rdir, 0)
        self.assertEqual(len(res["events"]), 1)
        self.assertEqual(res["events"][0]["text"], "src/greet.js")


class LiveApiTests(unittest.TestCase):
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

    def make_project(self, name: str = "demo", timeout_minutes: int = 12) -> tuple[Path, Path]:
        work = Path(tempfile.mkdtemp(dir=self.root))
        repo = make_repo(work)
        room = make_room(work, repo, timeout_minutes=timeout_minutes)
        dest = self.rooms / name
        shutil.move(str(room), str(dest))
        return dest, repo

    def request(self, method: str, path: str, body=None, headers=None, token_header: bool = True):
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=30)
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

    def test_live_api_token_and_validation(self):
        self.make_project("demo")
        r, payload = self.request("GET", "/api/live?project=demo&offset=0", token_header=False)
        self.assertEqual((r.status, payload), (403, b""))

        r, _ = self.request("GET", "/api/live?project=demo&offset=0",
                            headers={"X-Foreman-Token": "wrong"}, token_header=False)
        self.assertEqual(r.status, 403)

        for bad_q in ("", "project=nope", "project=../x", "project=demo&offset=-1", "project=demo&offset=abc"):
            r, _ = self.request("GET", f"/api/live?{bad_q}")
            self.assertEqual(r.status, 400, bad_q)

    def test_live_api_no_running_round(self):
        self.make_project("demo")
        r, body = self.request("GET", "/api/live?project=demo&offset=0")
        self.assertEqual(r.status, 200)
        self.assertEqual(json.loads(body), {"running": False})

    def test_live_api_running_round_tail_elapsed_and_timeout(self):
        room_dir, repo = self.make_project("demo", timeout_minutes=15)
        tdir = room_dir / "tasks" / "T-0001"
        rdir = tdir / "rounds" / "1"
        rdir.mkdir(parents=True)
        (tdir / "task.md").write_text("+++\ntitle = \"Live test\"\ntimeout_minutes = 20\n+++\n\nBody\n",
                                      encoding="utf-8")

        started = (datetime.now(timezone.utc) - timedelta(seconds=95)).isoformat()
        state_path = room_dir / "state.json"
        st = json.loads(state_path.read_text(encoding="utf-8"))
        st["open_task"] = "T-0001"
        st["running"] = {"task": "T-0001", "round": 1, "started_at": started}
        state_path.write_text(json.dumps(st), encoding="utf-8")

        stream = rdir / "agy-stdout.jsonl"
        stream.write_bytes((
            _step("write_file", {"Path": str(repo / "src" / "greet.js")}, state="DONE", step_index=0)
            + _step("run_command", {"CommandLine": "npm test"}, state="DONE", step_index=1)
        ).encode("utf-8"))

        r, body = self.request("GET", "/api/live?project=demo&offset=0")
        self.assertEqual(r.status, 200, body)
        data = json.loads(body)
        self.assertTrue(data["running"])
        self.assertEqual((data["project"], data["task"], data["round"]), ("demo", "T-0001", 1))
        self.assertEqual(data["timeout_minutes"], 20)
        self.assertEqual(data["timeout_s"], 1200.0)
        self.assertGreaterEqual(data["elapsed_s"], 90.0)
        self.assertEqual(data["offset"], stream.stat().st_size)
        self.assertEqual([(e["kind"], e["text"]) for e in data["events"]],
                         [("file_written", "src/greet.js"), ("command", "npm test")])

        # Grow stream and tail from previous offset
        with stream.open("ab") as fh:
            fh.write(_step("run_command", {"CommandLine": "git commit -m x"}, state="ERROR",
                           error="Matches user-configured deny rule.", step_index=2).encode("utf-8"))

        r2, body2 = self.request("GET", f"/api/live?project=demo&offset={data['offset']}")
        self.assertEqual(r2.status, 200)
        data2 = json.loads(body2)
        self.assertEqual(data2["offset"], stream.stat().st_size)
        self.assertEqual([(e["kind"], e["text"]) for e in data2["events"]],
                         [("denied", "git commit -m x")])

    def test_stop_endpoint_calls_commands_stop_with_reason(self):
        self.make_project("demo")
        with mock.patch.object(self.srv.commands, "stop", return_value=["stop-argv"]) as mstop, \
             mock.patch.object(server, "run", return_value=(0, "stopped", "")) as mrun:
            r, body = self.request("POST", "/api/stop", body={"room": "demo", "reason": "stopped from the UI"})
        self.assertEqual(r.status, 200)
        self.assertEqual(json.loads(body), {"code": 0, "output": "stopped", "error": ""})
        mstop.assert_called_once_with("demo", "stopped from the UI")
        mrun.assert_called_once_with(["stop-argv"])
        self.assertIn("--reason=stopped from the UI",
                      commands.Commands(self.rooms).stop("demo", "stopped from the UI"))

    def test_task_timeline_api_guards_and_payload(self):
        room_dir, repo = self.make_project("demo")
        tdir = room_dir / "tasks" / "T-0001"
        rdir = tdir / "rounds" / "1"
        rdir.mkdir(parents=True)
        write_task(room_dir, "T-0001", allowed=("src/",), title="Timeline task")
        (tdir / "task-state.json").write_text(json.dumps({
            "id": "T-0001", "title": "Timeline task", "status": "ACCEPTED", "rounds": 1,
        }), encoding="utf-8")
        (rdir / "run.json").write_text(json.dumps({
            "run_status": "COMPLETED",
            "duration_s": 14.2,
            "warnings": ["SCOPE_VIOLATION"],
            "git": {"files": [{"status": "M", "path": "src/a.py"}]},
            "verify": {"status": "PASSED", "source": "room", "commands": []},
        }), encoding="utf-8")
        (room_dir / "events.jsonl").write_text(
            json.dumps({"ts": "2026-11-30T09:00:00+00:00", "event": "task_created", "task": "T-0001", "round": None,
                        "data": {"title": "Timeline task"}}) + "\n"
            + json.dumps({"ts": "2026-11-30T09:01:00+00:00", "event": "task_accepted", "task": "T-0001", "round": 1,
                          "data": {"commit": "abc1234"}}) + "\n",
            encoding="utf-8",
        )

        r, payload = self.request("GET", "/api/task-timeline?project=demo&task=T-0001", token_header=False)
        self.assertEqual((r.status, payload), (403, b""))

        r, _ = self.request("GET", "/api/task-timeline?project=demo&task=T-0001",
                            headers={"X-Foreman-Token": "wrong"}, token_header=False)
        self.assertEqual(r.status, 403)

        r, _ = self.request("POST", "/api/task-timeline", body={"project": "demo", "task": "T-0001"})
        self.assertEqual(r.status, 404)

        for bad_q in (
            "",
            "project=nope&task=T-0001",
            "project=../x&task=T-0001",
            "project=demo",
            "project=demo&task=bad",
            "project=demo&task=T-1",
            "project=demo&task=../T-0001",
            "project=demo&task=T-9999",
        ):
            r, _ = self.request("GET", f"/api/task-timeline?{bad_q}")
            self.assertEqual(r.status, 400, bad_q)

        r, body = self.request("GET", "/api/task-timeline?project=demo&task=T-0001")
        self.assertEqual(r.status, 200, body)
        data = json.loads(body)
        self.assertEqual((data["project"], data["task"], data["title"], data["status"]),
                         ("demo", "T-0001", "Timeline task", "ACCEPTED"))
        self.assertEqual([e["event"] for e in data["events"]], ["task_created", "task_accepted"])
        self.assertEqual(len(data["rounds"]), 1)
        self.assertEqual(data["rounds"][0]["files"], ["src/a.py"])
        self.assertEqual(data["rounds"][0]["warnings"], ["SCOPE_VIOLATION"])
        self.assertEqual(data["rounds"][0]["verify"]["status"], "PASSED")

    def test_rooms_api_includes_task_summaries(self):
        room_dir, _ = self.make_project("demo")
        tdir = room_dir / "tasks" / "T-0001"
        tdir.mkdir(parents=True)
        write_task(room_dir, "T-0001", title="Old task")
        (tdir / "task-state.json").write_text(json.dumps({
            "id": "T-0001", "title": "Old task", "status": "ACCEPTED", "rounds": 2,
            "created_at": "2026-11-29T10:00:00+00:00",
            "history": [{"ts": "2026-11-29T10:15:00+00:00", "status": "ACCEPTED"}],
        }), encoding="utf-8")
        r, body = self.request("GET", "/api/rooms")
        self.assertEqual(r.status, 200, body)
        rows = json.loads(body)["data"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["tasks"][0]["id"], "T-0001")
        self.assertEqual(rows[0]["tasks"][0]["title"], "Old task")
        self.assertEqual(rows[0]["tasks"][0]["rounds"], 2)


class TaskTimelineTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.room = self.root / "demo"
        self.room.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_timeline_order_filtering_and_round_summaries(self):
        tdir = self.room / "tasks" / "T-0001"
        r1 = tdir / "rounds" / "1"
        r2 = tdir / "rounds" / "2"
        r1.mkdir(parents=True)
        r2.mkdir(parents=True)
        (tdir / "task-state.json").write_text(json.dumps({
            "id": "T-0001", "title": "Fix bug", "status": "ACCEPTED", "rounds": 2,
        }), encoding="utf-8")
        (r1 / "run.json").write_text(json.dumps({
            "run_status": "COMPLETED",
            "duration_s": 25.4,
            "git": {"files": [{"status": "M", "path": "app/a.py"}]},
            "activity": {"files_written": ["app/a.py", "app/b.py"]},
            "warnings": ["SCOPE_VIOLATION"],
            "verify": {"status": "FAILED", "source": "room", "commands": [{"command": "pytest", "room_exit_code": 1}]},
        }), encoding="utf-8")
        (r2 / "run.json").write_text(json.dumps({
            "run_status": "COMPLETED",
            "duration_s": 12.0,
            "git": {"files": [{"status": "M", "path": "app/a.py"}]},
            "warnings": [],
            "verify": {"status": "PASSED", "source": "room", "commands": [{"command": "pytest", "room_exit_code": 0}]},
        }), encoding="utf-8")

        events_lines = [
            json.dumps({"ts": "2026-11-30T08:00:00+00:00", "event": "room_created", "task": None, "round": None, "data": {}}),
            json.dumps({"ts": "2026-11-30T08:01:00+00:00", "event": "task_created", "task": "T-0001", "round": None, "data": {"title": "Fix bug"}}),
            json.dumps({"ts": "2026-11-30T08:02:00+00:00", "event": "task_created", "task": "T-0002", "round": None, "data": {"title": "Other"}}),
            "{not valid json",
            json.dumps([1, 2, 3]),
            json.dumps({"ts": "2026-11-30T08:03:00+00:00", "event": "dispatch_started", "task": "T-0001", "round": 1, "data": {}}),
            json.dumps({"ts": "2026-11-30T08:04:00+00:00", "event": "round_recorded", "task": "T-0001", "round": 1, "data": {"run_status": "COMPLETED", "verdict": "NEEDS_ATTENTION"}}),
            json.dumps({"ts": "2026-11-30T08:05:00+00:00", "event": "dispatch_started", "task": "T-0002", "round": 1, "data": {}}),
            json.dumps({"ts": "2026-11-30T08:06:00+00:00", "event": "task_accepted", "task": "T-0001", "round": 2, "data": {"commit": "1112223"}}),
        ]
        (self.room / "events.jsonl").write_text("\n".join(events_lines) + "\n", encoding="utf-8")

        tl = live.task_timeline(self.room, "T-0001")
        self.assertEqual((tl["task"], tl["title"], tl["status"], tl["rounds_count"], tl["truncated"]),
                         ("T-0001", "Fix bug", "ACCEPTED", 2, False))
        self.assertEqual([e["event"] for e in tl["events"]],
                         ["task_created", "dispatch_started", "round_recorded", "task_accepted"])
        self.assertEqual(tl["events"][0]["title"], "Fix bug")
        self.assertEqual([r["round"] for r in tl["rounds"]], [1, 2])
        self.assertEqual(tl["rounds"][0]["duration_s"], 25.4)
        self.assertEqual(tl["rounds"][0]["files"], ["app/a.py", "app/b.py"])
        self.assertEqual(tl["rounds"][0]["warnings"], ["SCOPE_VIOLATION"])
        self.assertEqual(tl["rounds"][0]["verify"]["status"], "FAILED")
        self.assertEqual(tl["rounds"][1]["verify"]["status"], "PASSED")

    def test_timeline_missing_and_partial_files(self):
        tl_missing = live.task_timeline(self.root / "nonexistent", "T-0001")
        self.assertEqual(tl_missing["task"], "T-0001")
        self.assertEqual(tl_missing["events"], [])
        self.assertEqual(tl_missing["rounds"], [])
        self.assertFalse(tl_missing["truncated"])

        r1 = self.room / "tasks" / "T-0003" / "rounds" / "1"
        r1.mkdir(parents=True)
        (r1 / "run.json").write_text("{broken json", encoding="utf-8")
        (self.room / "events.jsonl").write_text(
            json.dumps({"ts": "2026-11-30T09:00:00+00:00", "event": "task_created", "task": "T-0003", "round": None, "data": {}})
            + "\n"
            + '{"ts": "2026-11-30T09:01:00+00:00", "event": "partial',
            encoding="utf-8",
        )
        tl = live.task_timeline(self.room, "T-0003")
        self.assertEqual([e["event"] for e in tl["events"]], ["task_created"])
        self.assertEqual(len(tl["rounds"]), 1)
        self.assertIsNone(tl["rounds"][0]["status"])
        self.assertEqual(tl["rounds"][0]["files"], [])

        with self.assertRaises(UsageError):
            live.task_timeline(self.room, "../T-0001")

    def test_timeline_caps_at_500_events(self):
        lines = []
        for i in range(550):
            lines.append(json.dumps({
                "ts": f"2026-11-30T09:{i // 60:02d}:{i % 60:02d}+00:00",
                "event": "manual_verify",
                "task": "T-0001",
                "round": 1,
                "data": {"reason": f"ev-{i}"},
            }))
            if i < 20:
                lines.append(json.dumps({
                    "ts": "2026-11-30T09:00:00+00:00",
                    "event": "task_created",
                    "task": "T-0002",
                    "round": None,
                    "data": {},
                }))
        (self.room / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        tl = live.task_timeline(self.room, "T-0001")
        self.assertTrue(tl["truncated"])
        self.assertEqual(len(tl["events"]), 500)
        self.assertEqual(tl["events"][0]["reason"], "ev-50")
        self.assertEqual(tl["events"][-1]["reason"], "ev-549")


class LiveUiMarkupTests(unittest.TestCase):
    STATIC = TOOL_HOME / "foreman_ui" / "static"

    def test_live_panel_markup_script_and_i18n(self):
        html = (self.STATIC / "index.html").read_text(encoding="utf-8")
        js = (self.STATIC / "app.js").read_text(encoding="utf-8")
        en = json.loads((self.STATIC / "i18n" / "en.json").read_text(encoding="utf-8"))
        ar = json.loads((self.STATIC / "i18n" / "ar.json").read_text(encoding="utf-8"))

        for html_id in (
            'id="room-live-panel"',
            'id="live-meta"',
            'id="live-stop-btn"',
            'id="live-time-text"',
            'id="live-bar"',
            'id="live-bar-fill"',
            'id="live-count-files"',
            'id="live-count-commands"',
            'id="live-count-refusals"',
            'id="live-events"',
        ):
            self.assertIn(html_id, html)

        self.assertNotIn("innerHTML", js)
        for token in (
            "/api/live?project=",
            "LIVE_POLL_MS = 2000",
            "LIVE_MAX_EVENTS = 50",
            '"/api/stop"',
            '"stopped from the UI"',
            "window.confirm",
            "liveStopRound",
        ):
            self.assertIn(token, js)

        expected = {
            "live.title",
            "live.elapsed",
            "live.files",
            "live.commands",
            "live.refusals",
            "live.waiting",
            "live.kind_file_written",
            "live.kind_command",
            "live.kind_tool",
            "live.kind_denied",
            "live.stop_confirm",
        }
        self.assertTrue(expected <= set(en))
        self.assertEqual(set(en), set(ar))
        for key in expected:
            self.assertEqual(
                set(re.findall(r"\{(\w+)\}", en[key])),
                set(re.findall(r"\{(\w+)\}", ar[key])),
                key,
            )
            self.assertTrue(ar[key].strip(), key)

    def test_past_tasks_timeline_markup_script_and_i18n(self):
        html = (self.STATIC / "index.html").read_text(encoding="utf-8")
        js = (self.STATIC / "app.js").read_text(encoding="utf-8")
        css = (self.STATIC / "app.css").read_text(encoding="utf-8")
        en = json.loads((self.STATIC / "i18n" / "en.json").read_text(encoding="utf-8"))
        ar = json.loads((self.STATIC / "i18n" / "ar.json").read_text(encoding="utf-8"))

        for html_id in (
            'id="room-past-tasks-panel"',
            'id="room-past-tasks"',
            'id="room-past-tasks-count"',
        ):
            self.assertIn(html_id, html)

        self.assertNotIn("innerHTML", js)
        for token in (
            "/api/task-timeline?project=",
            "togglePastTask",
            "renderPastTasks",
            "renderRoundSummaryChips",
            "past-task-head",
            "aria-expanded",
            "reviewHref",
        ):
            self.assertIn(token, js)

        for sel in (".past-task", ".past-task-head", ".tl-events", ".tl-ev"):
            self.assertIn(sel, css)

        expected = {
            "tl.title",
            "tl.empty",
            "tl.loading",
            "tl.no_events",
            "tl.open_review",
            "tl.round",
            "tl.rounds_one",
            "tl.rounds_n",
            "tl.file_one",
            "tl.files_n",
            "tl.warning_one",
            "tl.warnings_n",
            "tl.no_warnings",
            "tl.verify_none",
            "tl.duration_s",
            "tl.duration_ms",
            "tl.truncated",
            "tl.status_completed",
            "tl.status_unknown",
        }
        self.assertTrue(expected <= set(en))
        self.assertEqual(set(en), set(ar))
        for key in expected:
            self.assertEqual(
                set(re.findall(r"\{(\w+)\}", en[key])),
                set(re.findall(r"\{(\w+)\}", ar[key])),
                key,
            )
            self.assertTrue(ar[key].strip(), key)


if __name__ == "__main__":
    unittest.main()
