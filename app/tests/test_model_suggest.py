"""Tests for model_suggest, front-matter single-line edits, POST /api/dispatch, and UI wiring."""
import difflib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from helpers import TOOL_HOME, make_repo, make_room  # noqa: F401 - puts app/ on sys.path

from connect_room import config, lock
from foreman_ui import commands, model_suggest, server, settings_store


def _make_task_md(
    title: str = "Sample task",
    allowed_paths: list[str] | None = None,
    reqs: list[str] | None = None,
    model_line: str = "",
    eol: str = "\n",
) -> str:
    paths = allowed_paths if allowed_paths is not None else ["app/a.py"]
    lines = [
        "+++",
        f'title = "{title}"',
        f"allowed_paths = {json.dumps(paths)}",
        "timeout_minutes = 15",
    ]
    if model_line:
        lines.append(model_line)
    lines += [
        "+++",
        "",
        "## Goal",
        "Implement the feature.",
        "",
        "## Requirements",
    ]
    for r in (reqs if reqs is not None else ["R1. First item."]):
        lines.append(r)
    lines.append("")
    return eol.join(lines)


class ModelSuggestTests(unittest.TestCase):
    def test_suggest_small_and_large_boundaries(self):
        small_md = _make_task_md(
            allowed_paths=["a.py", "b.py", "c.py"],
            reqs=["R1. One (see R1).", "R2. Two.", "R3. Three."],
        )
        res_small = model_suggest.suggest(small_md, None)
        self.assertEqual(res_small["model"], "gemini-3.8-flash-high")
        self.assertIn("small", res_small["reason"].lower())

        empty_md = _make_task_md(allowed_paths=[], reqs=[])
        self.assertEqual(model_suggest.suggest(empty_md, {})["model"], "gemini-3.8-flash-high")

        many_paths_md = _make_task_md(
            allowed_paths=["a.py", "b.py", "c.py", "d.py"],
            reqs=["R1. One."],
        )
        res_large_paths = model_suggest.suggest(many_paths_md, None)
        self.assertEqual(res_large_paths["model"], "gemini-4-hydrogen-high")
        self.assertIn("large", res_large_paths["reason"].lower())

        many_reqs_md = _make_task_md(
            allowed_paths=["a.py"],
            reqs=["R1. One.", "R2. Two.", "R3. Three.", "R4. Four."],
        )
        res_large_reqs = model_suggest.suggest(many_reqs_md, {})
        self.assertEqual(res_large_reqs["model"], "gemini-4-hydrogen-high")
        self.assertIn("large", res_large_reqs["reason"].lower())

        custom_settings = {"models": {"small": "custom-flash", "large": "custom-pro"}}
        self.assertEqual(model_suggest.suggest(small_md, custom_settings)["model"], "custom-flash")
        self.assertEqual(model_suggest.suggest(many_reqs_md, custom_settings)["model"], "custom-pro")

        blank_settings = {"models": {"small": "  ", "large": ""}}
        self.assertEqual(model_suggest.suggest(small_md, blank_settings)["model"], "gemini-3.8-flash-high")
        self.assertEqual(model_suggest.suggest(many_paths_md, blank_settings)["model"], "gemini-4-hydrogen-high")

        explicit_md = _make_task_md(
            allowed_paths=["a.py", "b.py", "c.py", "d.py"],
            reqs=["R1. One.", "R2. Two.", "R3. Three.", "R4. Four."],
            model_line='model = "pinned-model"',
        )
        res_explicit = model_suggest.suggest(explicit_md, custom_settings)
        self.assertEqual(res_explicit["model"], "pinned-model")
        self.assertIn("task.md", res_explicit["reason"])

    def test_front_matter_edit_touches_only_one_line(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)

            # 1. Replace active model line (preserving CRLF and comment)
            p1 = root / "task1.md"
            orig1 = _make_task_md(
                allowed_paths=["a.py"],
                model_line='model           = "old-model"   # keep comment',
                eol="\r\n",
            )
            p1.write_bytes(orig1.encode("utf-8"))
            changed1 = model_suggest.set_task_model(p1, "gemini-3.8-flash-high")
            self.assertTrue(changed1)
            new1 = p1.read_bytes().decode("utf-8")
            self.assertIn("\r\n", new1)
            self.assertIn("# keep comment", new1)
            diff1 = [
                ln for ln in difflib.ndiff(orig1.splitlines(), new1.splitlines())
                if ln.startswith(("+ ", "- "))
            ]
            self.assertEqual(len(diff1), 2)
            self.assertEqual(config.parse_task(new1)[0]["model"], "gemini-3.8-flash-high")

            # No-op when model already matches
            self.assertFalse(model_suggest.set_task_model(p1, "gemini-3.8-flash-high"))

            # 2. Uncomment template `# model = ...` line in place (only one line touched)
            p2 = root / "task2.md"
            orig2 = _make_task_md(
                allowed_paths=["a.py"],
                model_line='# model         = "<id from `agy models`>"   # omit to use the room model',
            )
            p2.write_text(orig2, encoding="utf-8")
            self.assertTrue(model_suggest.set_task_model(p2, "gemini-4-hydrogen-high"))
            new2 = p2.read_text(encoding="utf-8")
            self.assertEqual(len(orig2.splitlines()), len(new2.splitlines()))
            diff2 = [
                ln for ln in difflib.ndiff(orig2.splitlines(), new2.splitlines())
                if ln.startswith(("+ ", "- "))
            ]
            self.assertEqual(len(diff2), 2)
            self.assertIn("# omit to use the room model", new2)
            self.assertEqual(config.parse_task(new2)[0]["model"], "gemini-4-hydrogen-high")

            # 3. Insert one line when neither `model` nor `# model` exists
            p3 = root / "task3.md"
            orig3 = _make_task_md(allowed_paths=["a.py"], model_line="")
            p3.write_text(orig3, encoding="utf-8")
            self.assertTrue(model_suggest.set_task_model(p3, "gemini-3.8-flash-high"))
            new3 = p3.read_text(encoding="utf-8")
            diff3 = [
                ln for ln in difflib.ndiff(orig3.splitlines(), new3.splitlines())
                if ln.startswith(("+ ", "- "))
            ]
            self.assertEqual(diff3, ['+ model = "gemini-3.8-flash-high"'])
            self.assertEqual(config.parse_task(new3)[0]["model"], "gemini-3.8-flash-high")

    def test_settings_store_models_persistence_and_validation(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            home = Path(tmp)
            saved = settings_store.save(
                home,
                models={"small": "m-small", "large": "m-large"},
            )
            self.assertEqual(saved["models"], {"small": "m-small", "large": "m-large"})
            self.assertEqual(settings_store.load(home)["models"], {"small": "m-small", "large": "m-large"})

            # Subsequent save without `models` preserves existing models
            saved2 = settings_store.save(home, "manual", 12)
            self.assertEqual(saved2["models"], {"small": "m-small", "large": "m-large"})

            with self.assertRaises(ValueError):
                settings_store.save(home, models={"small": "bad model"})
            with self.assertRaises(ValueError):
                settings_store.save(home, models={"large": "bad\nmodel"})


class DispatchApiTests(unittest.TestCase):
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
        foreman = self.home / ".foreman"
        if foreman.exists():
            for child in foreman.iterdir():
                child.unlink()
        for child in self.rooms.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink()

    def make_project_with_task(
        self,
        name: str = "demo",
        tid: str = "T-0001",
        status: str = "DRAFT",
        allowed_paths: list[str] | None = None,
        reqs: list[str] | None = None,
        model_line: str = "",
    ) -> tuple[Path, Path]:
        work = Path(tempfile.mkdtemp(dir=self.root))
        repo = make_repo(work)
        room = make_room(work, repo)
        dest = self.rooms / name
        shutil.move(str(room), str(dest))

        tdir = dest / "tasks" / tid
        tdir.mkdir(parents=True)
        (tdir / "task.md").write_text(
            _make_task_md(allowed_paths=allowed_paths, reqs=reqs, model_line=model_line),
            encoding="utf-8",
        )
        (tdir / "task-state.json").write_text(
            json.dumps({
                "schema": 1,
                "id": tid,
                "title": "Sample task",
                "status": status,
                "rounds": 0 if status == "DRAFT" else 1,
                "branch": None,
                "base_sha": None,
            }),
            encoding="utf-8",
        )
        return dest, tdir

    def request(self, method: str, path: str, body=None, token_header: bool = True):
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=30)
        headers = {}
        if token_header:
            headers["X-Foreman-Token"] = self.srv.token
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=headers)
        r = conn.getresponse()
        payload = r.read()
        conn.close()
        return r, payload

    def test_suggest_and_settings_models_endpoints(self):
        self.make_project_with_task("demo", "T-0001", allowed_paths=["a.py"], reqs=["R1. One."])

        r_no_tok, _ = self.request("GET", "/api/suggest?project=demo&task=T-0001", token_header=False)
        self.assertEqual(r_no_tok.status, 403)

        r, body = self.request("GET", "/api/suggest?project=demo&task=T-0001")
        self.assertEqual(r.status, 200, body)
        d = json.loads(body)
        self.assertEqual((d["project"], d["task"], d["model"]), ("demo", "T-0001", "gemini-3.8-flash-high"))
        self.assertTrue(d["reason"])

        r_put, body_put = self.request(
            "PUT",
            "/api/settings",
            body={"models": {"small": "custom-small", "large": "custom-large"}},
        )
        self.assertEqual(r_put.status, 200, body_put)
        self.assertEqual(json.loads(body_put)["models"], {"small": "custom-small", "large": "custom-large"})

        r2, body2 = self.request("GET", "/api/suggest?project=demo&task=T-0001")
        self.assertEqual(json.loads(body2)["model"], "custom-small")

    def test_dispatch_writes_model_and_starts_detached_popen(self):
        room_dir, tdir = self.make_project_with_task(
            "demo",
            "T-0001",
            allowed_paths=["a.py", "b.py"],
            reqs=["R1. One."],
            model_line='# model         = "<id from `agy models`>"   # omit',
        )
        task_md = tdir / "task.md"
        before_lines = task_md.read_text(encoding="utf-8").splitlines()

        r_no_tok, _ = self.request("POST", "/api/dispatch", body={"project": "demo", "task": "T-0001"}, token_header=False)
        self.assertEqual(r_no_tok.status, 403)

        fake_proc = mock.Mock(pid=43210)
        with mock.patch("subprocess.Popen", return_value=fake_proc) as mpopen:
            r, body = self.request(
                "POST",
                "/api/dispatch",
                body={"project": "demo", "task": "T-0001", "model": "gemini-3.8-flash-high"},
            )

        self.assertEqual(r.status, 200, body)
        data = json.loads(body)
        self.assertTrue(data["ok"])
        self.assertEqual((data["project"], data["task"], data["model"], data["pid"]),
                         ("demo", "T-0001", "gemini-3.8-flash-high", 43210))
        self.assertTrue(data["log"].endswith("ui-dispatch.log"))
        self.assertTrue((tdir / "ui-dispatch.log").is_file())

        after_lines = task_md.read_text(encoding="utf-8").splitlines()
        diff = [ln for ln in difflib.ndiff(before_lines, after_lines) if ln.startswith(("+ ", "- "))]
        self.assertEqual(len(diff), 2)
        self.assertEqual(config.parse_task(task_md.read_text(encoding="utf-8"))[0]["model"], "gemini-3.8-flash-high")

        mpopen.assert_called_once()
        argv = mpopen.call_args[0][0]
        kwargs = mpopen.call_args.kwargs
        self.assertEqual(argv[-3:], [str(room_dir.resolve()), "dispatch", "T-0001"])
        self.assertFalse(kwargs.get("shell", False))
        self.assertEqual(kwargs.get("stderr"), subprocess.STDOUT)
        self.assertEqual(kwargs.get("stdin"), subprocess.DEVNULL)
        if os.name == "nt":
            expected_flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
            self.assertEqual(kwargs.get("creationflags"), expected_flags)

        # Commands._base("dispatch") must remain rejected for synchronous runner
        with self.assertRaises(commands.InvalidInput):
            self.srv.commands._base("dispatch")

    def test_dispatch_refused_while_running_or_paused_or_invalid(self):
        room_dir, tdir = self.make_project_with_task("demo", "T-0001")
        task_md = tdir / "task.md"
        orig_bytes = task_md.read_bytes()

        # Refused when room lock is held by a live process
        lock.acquire(room_dir, "dispatch T-0001")
        try:
            with mock.patch("subprocess.Popen") as mpopen:
                r, body = self.request("POST", "/api/dispatch", body={"project": "demo", "task": "T-0001"})
            self.assertEqual(r.status, 400)
            self.assertIn("running", json.loads(body)["error"].lower())
            mpopen.assert_not_called()
            self.assertEqual(task_md.read_bytes(), orig_bytes)
        finally:
            lock.release(room_dir)

        # Refused when dispatcher PID in state.json is alive
        state_path = room_dir / "state.json"
        st = json.loads(state_path.read_text(encoding="utf-8"))
        st["running"] = {
            "task": "T-0001",
            "round": 1,
            "dispatcher_pid": os.getpid(),
            "dispatcher_image": sys.executable,
            "agent_pid": None,
            "agent_image": None,
        }
        state_path.write_text(json.dumps(st), encoding="utf-8")
        try:
            with mock.patch("subprocess.Popen") as mpopen:
                r, body = self.request("POST", "/api/dispatch", body={"project": "demo", "task": "T-0001"})
            self.assertEqual(r.status, 400)
            self.assertIn("running", json.loads(body)["error"].lower())
            mpopen.assert_not_called()
        finally:
            st["running"] = None
            state_path.write_text(json.dumps(st), encoding="utf-8")

        # Refused when project is paused
        (room_dir / "PAUSE").write_text("maintenance", encoding="utf-8")
        try:
            with mock.patch("subprocess.Popen") as mpopen:
                r, body = self.request("POST", "/api/dispatch", body={"project": "demo", "task": "T-0001"})
            self.assertEqual(r.status, 400)
            self.assertIn("paused", json.loads(body)["error"].lower())
            mpopen.assert_not_called()
            self.assertEqual(task_md.read_bytes(), orig_bytes)
        finally:
            (room_dir / "PAUSE").unlink()

        # Refused on bad model or non-DRAFT status
        with mock.patch("subprocess.Popen") as mpopen:
            r_bad_model, _ = self.request(
                "POST",
                "/api/dispatch",
                body={"project": "demo", "task": "T-0001", "model": "bad model"},
            )
            self.assertEqual(r_bad_model.status, 400)
            mpopen.assert_not_called()

        (tdir / "task-state.json").write_text(
            json.dumps({"schema": 1, "id": "T-0001", "status": "ACCEPTED", "rounds": 1}),
            encoding="utf-8",
        )
        with mock.patch("subprocess.Popen") as mpopen:
            r_accepted, _ = self.request("POST", "/api/dispatch", body={"project": "demo", "task": "T-0001"})
        self.assertEqual(r_accepted.status, 400)
        mpopen.assert_not_called()


class DraftDispatchUiTests(unittest.TestCase):
    STATIC = TOOL_HOME / "foreman_ui" / "static"

    def test_draft_dispatch_and_settings_models_ui(self):
        html = (self.STATIC / "index.html").read_text(encoding="utf-8")
        js = (self.STATIC / "app.js").read_text(encoding="utf-8")
        en = json.loads((self.STATIC / "i18n" / "en.json").read_text(encoding="utf-8"))
        ar = json.loads((self.STATIC / "i18n" / "ar.json").read_text(encoding="utf-8"))

        for html_id in (
            'id="room-dispatch"',
            'id="settings-model-small-slot"',
            'id="settings-model-large-slot"',
        ):
            self.assertIn(html_id, html)

        self.assertNotIn("innerHTML", js)
        for token in (
            "/api/suggest?project=",
            '"/api/dispatch"',
            "dispatch-model",
            "dispatch-send-btn",
            "dispatch-reason",
            "renderLivePanel",
            "models: { small: modelSmall, large: modelLarge }",
        ):
            self.assertIn(token, js)

        expected = {
            "settings.models_title",
            "settings.model_small",
            "settings.model_small_hint",
            "settings.model_large",
            "settings.model_large_hint",
            "dispatch.model_label",
            "dispatch.send",
            "dispatch.sending",
            "dispatch.sent",
            "dispatch.loading_suggestion",
            "dispatch.paused_hint",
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
