"""Tests for task queue (connect_room/queue.py, CLI `queue`, auto-dispatch on accept/reject, and Queue UI/API)."""
import http.client
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from helpers import OK_CMD, PY, TOOL_HOME, RoomCase, make_repo, make_room, write_task  # noqa: F401

from connect_room import queue
from connect_room.errors import NotFound, Refused, UsageError
from connect_room.state import Room
from foreman_ui import commands, server
from foreman_ui.commands import Commands, InvalidInput


class QueueStoreAndCliTests(RoomCase):
    def test_load_defaults_and_sanitizes_corrupt_file(self):
        self.assertEqual(queue.load(self.room), {"autorun": False, "tasks": []})
        qpath = self.room / queue.FILE
        qpath.write_text("{not valid json", encoding="utf-8")
        self.assertEqual(queue.load(self.room), {"autorun": False, "tasks": []})
        qpath.write_text(json.dumps({"autorun": "yes", "tasks": ["bad", "T-0001", "T-0001", 42]}), encoding="utf-8")
        self.assertEqual(queue.load(self.room), {"autorun": False, "tasks": ["T-0001"]})

    def test_queue_edits_and_only_draft_allowed(self):
        t1 = self.new_task(title="First")
        t2 = self.new_task(title="Second")
        t3 = self.new_task(title="Third")
        room = Room.open(self.room)

        self.assertEqual(queue.add(room, t1)[1], True)
        self.assertEqual(queue.add(room, t1)[1], False)  # duplicate is a no-op
        queue.add(room, t2)
        queue.add(room, t3)
        self.assertEqual(queue.list_queue(room), {"autorun": False, "tasks": [t1, t2, t3]})

        # Boundary moves are no-ops; interior moves swap neighbors
        self.assertFalse(queue.move_up(room, t1)[1])
        self.assertFalse(queue.move_down(room, t3)[1])
        self.assertTrue(queue.move_up(room, t3)[1])
        self.assertEqual(queue.list_queue(room)["tasks"], [t1, t3, t2])
        self.assertTrue(queue.move_down(room, t1)[1])
        self.assertEqual(queue.list_queue(room)["tasks"], [t3, t1, t2])

        # Remove existing and non-existing
        self.assertTrue(queue.remove(room, t1)[1])
        self.assertFalse(queue.remove(room, t1)[1])
        self.assertEqual(queue.list_queue(room)["tasks"], [t3, t2])

        # Invalid/unqueued IDs raise appropriate errors
        with self.assertRaises(UsageError):
            queue.add(room, "bad")
        with self.assertRaises(NotFound):
            queue.move_up(room, t1)
        with self.assertRaises(NotFound):
            queue.move_down(room, "T-9999")

        # Only DRAFT tasks can be queued
        self.dispatch(t1, "done_ok")
        with self.assertRaises(Refused):
            queue.add(room, t1)
        self.cli("rework", t1)
        with self.assertRaises(Refused):
            queue.add(room, t1)
        self.cli("reject", t1)
        with self.assertRaises(Refused):
            queue.add(room, t1)

        # Auto flag persists
        queue.set_auto(room, True)
        self.assertEqual(queue.load(self.room), {"autorun": True, "tasks": [t3, t2]})

    def test_cli_queue_subcommands(self):
        t1 = self.new_task(title="Alpha")
        t2 = self.new_task(title="Beta")
        write_task(self.room, t1, title="Alpha")
        write_task(self.room, t2, title="Beta")

        rc, out, err = self.cli("queue", "list")
        self.assertEqual(rc, 0, err)
        self.assertIn("autorun: off", out)
        self.assertIn("queue: empty", out)

        rc, out, err = self.cli("queue", "add", t1)
        self.assertEqual(rc, 0, err)
        self.assertIn("position 1", out)

        rc, out, err = self.cli("queue", "add", t2)
        self.assertEqual(rc, 0, err)
        rc, out, err = self.cli("queue", "up", t2)
        self.assertEqual(rc, 0, err)
        self.assertIn("position 1", out)

        rc, out, err = self.cli("queue", "down", t2)
        self.assertEqual(rc, 0, err)
        self.assertIn("position 2", out)

        rc, out, err = self.cli("queue", "autorun", "on")
        self.assertEqual(rc, 0, err)
        self.assertIn("autorun: on", out)

        rc, out, err = self.cli("queue", "list", "--json")
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(data["autorun"], True)
        self.assertEqual(data["tasks"], [t1, t2])
        self.assertEqual([item["title"] for item in data["items"]], ["Alpha", "Beta"])

        rc, out, err = self.cli("queue", "remove", t1)
        self.assertEqual(rc, 0, err)
        self.assertEqual(queue.load(self.room)["tasks"], [t2])

        rc, out, err = self.cli("queue", "autorun", "off")
        self.assertEqual(rc, 0, err)
        self.assertFalse(queue.load(self.room)["autorun"])

        # Non-DRAFT refused via CLI
        self.dispatch(t1, "done_ok")
        rc, _, err = self.cli("queue", "add", t1)
        self.assertEqual(rc, 3)
        self.assertIn("DRAFT", err)

        # Usage errors
        for bad_args in (("add",), ("autorun", "maybe"), ("list", t1), ("autorun", "on", "--json")):
            rc, _, _ = self.cli("queue", *bad_args)
            self.assertEqual(rc, 2, bad_args)


class AutoDispatchTests(RoomCase):
    def _patch_dispatch_popen(self, fake_pid=54321, fail_exc=None):
        real_popen = subprocess.Popen
        calls = []

        def fake_popen(argv, *args, **kwargs):
            if argv and argv[0] == "git":
                return real_popen(argv, *args, **kwargs)
            calls.append((argv, kwargs))
            if fail_exc is not None:
                raise fail_exc
            return mock.Mock(pid=fake_pid)

        return mock.patch("subprocess.Popen", side_effect=fake_popen), calls

    def test_auto_dispatch_after_accept_mocks_popen_and_pops_task(self):
        t1 = self.new_task(title="First")
        t2 = self.new_task(title="Second")
        t3 = self.new_task(title="Third")
        self.dispatch(t1, "done_ok")

        self.assertEqual(self.cli("queue", "add", t2)[0], 0)
        self.assertEqual(self.cli("queue", "add", t3)[0], 0)
        self.assertEqual(self.cli("queue", "autorun", "on")[0], 0)

        patcher, calls = self._patch_dispatch_popen()
        with patcher:
            rc, out, err = self.cli("accept", t1, "-m", "feat: done first")
        self.assertEqual(rc, 0, err)
        self.assertIn(f"queued: dispatching {t2}", out)
        self.assertEqual(len(calls), 1)

        argv, kwargs = calls[0]
        self.assertEqual([argv[-4], Path(argv[-3]).resolve(), argv[-2], argv[-1]],
                         ["--room", self.room.resolve(), "dispatch", t2])
        self.assertTrue(argv[1].endswith("room.py"))
        self.assertFalse(kwargs.get("shell", False))
        self.assertEqual(kwargs.get("stdin"), subprocess.DEVNULL)
        self.assertEqual(kwargs.get("stderr"), subprocess.STDOUT)
        self.assertTrue(kwargs.get("close_fds"))
        if os.name == "nt":
            self.assertEqual(kwargs.get("creationflags"),
                             subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS)
        else:
            self.assertTrue(kwargs.get("start_new_session"))
        self.assertTrue((self.room / "tasks" / t2 / "queue-dispatch.log").is_file())
        self.assertEqual(queue.load(self.room)["tasks"], [t3])

    def test_auto_dispatch_after_reject(self):
        t1 = self.new_task(title="First")
        t2 = self.new_task(title="Second")
        self.dispatch(t1, "done_ok")
        self.cli("queue", "add", t2)
        self.cli("queue", "autorun", "on")

        patcher, calls = self._patch_dispatch_popen()
        with patcher:
            rc, out, err = self.cli("reject", t1, "--reason", "drop")
        self.assertEqual(rc, 0, err)
        self.assertIn(f"queued: dispatching {t2}", out)
        self.assertEqual(len(calls), 1)
        self.assertEqual(queue.load(self.room)["tasks"], [])

    def test_paused_project_does_nothing_on_accept(self):
        t1 = self.new_task(title="First")
        t2 = self.new_task(title="Second")
        self.dispatch(t1, "done_ok")
        self.cli("queue", "add", t2)
        self.cli("queue", "autorun", "on")
        self.cli("pause", "maintenance")

        patcher, calls = self._patch_dispatch_popen()
        with patcher:
            rc, out, err = self.cli("accept", t1, "-m", "feat: first")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("queued:", out)
        self.assertEqual(calls, [])
        self.assertEqual(queue.load(self.room)["tasks"], [t2])

    def test_auto_off_or_failed_accept_does_nothing(self):
        t1 = self.new_task(title="First")
        t2 = self.new_task(title="Second")
        self.dispatch(t1, "done_ok")
        self.cli("queue", "add", t2)

        # Auto is off
        patcher, calls = self._patch_dispatch_popen()
        with patcher:
            rc, out, err = self.cli("accept", t1, "-m", "feat: first")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("queued:", out)
        self.assertEqual(calls, [])
        self.assertEqual(queue.load(self.room)["tasks"], [t2])

        # Failed accept (empty commit message) with auto on
        t3 = self.new_task(title="Third")
        self.dispatch(t3, "done_ok")
        self.cli("queue", "autorun", "on")
        patcher, calls = self._patch_dispatch_popen()
        with patcher:
            rc, out, err = self.cli("accept", t3, "-m", "   ")
        self.assertEqual(rc, 2)
        self.assertEqual(calls, [])
        self.assertEqual(queue.load(self.room)["tasks"], [t2])

    def test_popen_failure_keeps_task_queued_and_prints_reason(self):
        t1 = self.new_task(title="First")
        t2 = self.new_task(title="Second")
        self.dispatch(t1, "done_ok")
        self.cli("queue", "add", t2)
        self.cli("queue", "autorun", "on")

        patcher, calls = self._patch_dispatch_popen(fail_exc=OSError("spawn blocked"))
        with patcher:
            rc, out, err = self.cli("accept", t1, "-m", "feat: first")
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(calls), 1)
        self.assertIn(f"queued: could not dispatch {t2}: spawn blocked", out)
        self.assertEqual(queue.load(self.room)["tasks"], [t2])

    def test_skips_stale_non_draft_queued_entry(self):
        t1 = self.new_task(title="First")
        t2 = self.new_task(title="Second")
        t3 = self.new_task(title="Third")
        self.dispatch(t1, "done_ok")
        # Manually write a stale non-DRAFT entry ahead of a DRAFT entry
        queue.save(self.room, {"autorun": True, "tasks": [t1, t2, t3]})

        patcher, calls = self._patch_dispatch_popen()
        with patcher:
            rc, out, err = self.cli("accept", t1, "-m", "feat: first")
        self.assertEqual(rc, 0, err)
        self.assertIn(f"queued: dispatching {t2}", out)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0][-1], t2)
        self.assertEqual(queue.load(self.room)["tasks"], [t1, t3])


class QueueApiAndUiTests(unittest.TestCase):
    STATIC = TOOL_HOME / "foreman_ui" / "static"

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.root = Path(cls._tmp.name)
        cls.rooms = cls.root / "rooms"
        cls.rooms.mkdir()
        cls.srv = server.UIServer(cls.rooms)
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

    def make_project(self, name="demo"):
        work = Path(tempfile.mkdtemp(dir=self.root))
        repo = make_repo(work)
        room = make_room(work, repo)
        dest = self.rooms / name
        shutil.move(str(room), str(dest))
        return dest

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

    def test_queue_api_guards_and_round_trip(self):
        room_dir = self.make_project("demo")
        room = Room.open(room_dir)
        from connect_room import lifecycle
        t1, _ = lifecycle.new_task(room, "Draft one")
        t2, _ = lifecycle.new_task(room, "Draft two")
        t3, _ = lifecycle.new_task(room, "Non draft")
        t3_state = room.load_task(t3)
        t3_state["status"] = "ACCEPTED"
        room.save_task(t3_state)

        for method, path, body in (
            ("GET", "/api/queue?project=demo", None),
            ("POST", "/api/queue", {"project": "demo", "action": "autorun", "autorun": True}),
        ):
            r, payload = self.request(method, path, body=body, token_header=False)
            self.assertEqual((r.status, payload), (403, b""), (method, path))
            r, _ = self.request(method, path, body=body, headers={"X-Foreman-Token": "wrong"}, token_header=False)
            self.assertEqual(r.status, 403, (method, path))

        r, _ = self.request("OPTIONS", "/api/queue", token_header=False)
        self.assertEqual(r.status, 405)

        r, body = self.request("GET", "/api/queue?project=demo")
        self.assertEqual(r.status, 200, body)
        d = json.loads(body)
        self.assertEqual(d["project"], "demo")
        self.assertFalse(d["autorun"])
        self.assertEqual(d["tasks"], [])
        self.assertEqual([x["id"] for x in d["drafts"]], [t1, t2])

        # Add drafts, reorder, toggle auto, remove
        r, body = self.request("POST", "/api/queue", body={"project": "demo", "action": "add", "task": t1})
        self.assertEqual(r.status, 200, body)
        r, body = self.request("POST", "/api/queue", body={"project": "demo", "action": "add", "task": t2})
        self.assertEqual(r.status, 200, body)
        self.assertEqual(json.loads(body)["tasks"], [t1, t2])
        self.assertEqual(json.loads(body)["drafts"], [])

        r, body = self.request("POST", "/api/queue", body={"project": "demo", "action": "up", "task": t2})
        self.assertEqual(r.status, 200, body)
        self.assertEqual(json.loads(body)["tasks"], [t2, t1])

        r, body = self.request("POST", "/api/queue", body={"project": "demo", "action": "down", "task": t2})
        self.assertEqual(r.status, 200, body)
        self.assertEqual(json.loads(body)["tasks"], [t1, t2])

        r, body = self.request("POST", "/api/queue", body={"project": "demo", "action": "autorun", "autorun": True})
        self.assertEqual(r.status, 200, body)
        self.assertTrue(json.loads(body)["autorun"])

        r, body = self.request("POST", "/api/queue", body={"project": "demo", "action": "remove", "task": t1})
        self.assertEqual(r.status, 200, body)
        d = json.loads(body)
        self.assertEqual(d["tasks"], [t2])
        self.assertEqual([x["id"] for x in d["drafts"]], [t1])

        # Refused inputs
        for bad in (
            {"project": "demo", "action": "add", "task": t3},
            {"project": "demo", "action": "add", "task": "bad"},
            {"project": "demo", "action": "autorun", "autorun": "yes"},
            {"project": "demo", "action": "bogus"},
            {"project": "nope", "action": "autorun", "autorun": True},
        ):
            r, _ = self.request("POST", "/api/queue", body=bad)
            self.assertEqual(r.status, 400, bad)

    def test_commands_builders_and_ui_script_i18n(self):
        c = Commands(self.rooms, python=PY)
        self.assertEqual(c.queue_list("app")[-2:], ["list", "--json"])
        self.assertEqual(c.queue_add("app", "T-0001")[-2:], ["add", "T-0001"])
        self.assertEqual(c.queue_remove("app", "T-0001")[-2:], ["remove", "T-0001"])
        self.assertEqual(c.queue_up("app", "T-0001")[-2:], ["up", "T-0001"])
        self.assertEqual(c.queue_down("app", "T-0001")[-2:], ["down", "T-0001"])
        self.assertEqual(c.queue_auto("app", True)[-2:], ["autorun", "on"])
        self.assertEqual(c.queue_auto("app", False)[-2:], ["autorun", "off"])
        with self.assertRaises(InvalidInput):
            c.queue_auto("app", "on")  # type: ignore[arg-type]
        with self.assertRaises(InvalidInput):
            c.queue_add("app", "bad")

        js = (self.STATIC / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("innerHTML", js)
        for token in (
            "/api/queue",
            "room-queue-panel",
            "queue-auto",
            "queue-draft-select",
            "queue-add-btn",
            "renderQueuePanel",
        ):
            self.assertIn(token, js)

        en = json.loads((self.STATIC / "i18n" / "en.json").read_text(encoding="utf-8"))
        ar = json.loads((self.STATIC / "i18n" / "ar.json").read_text(encoding="utf-8"))
        self.assertEqual(set(en), set(ar))
        for key in (
            "queue.title",
            "queue.auto",
            "queue.empty",
            "queue.up",
            "queue.down",
            "queue.remove",
            "queue.add",
        ):
            self.assertIn(key, en)
            self.assertEqual(set(re.findall(r"\{(\w+)\}", en[key])),
                             set(re.findall(r"\{(\w+)\}", ar[key])), key)
            self.assertTrue(ar[key].strip(), key)


if __name__ == "__main__":
    unittest.main()
