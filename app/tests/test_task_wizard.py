"""Tests for task_wizard.py, POST /api/task, GET /api/task/context, POST /api/task/preview, and UI wiring."""
import http.client
import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from helpers import PY, TOOL_HOME, git, make_repo, make_room  # noqa: F401 - puts app/ on sys.path

from connect_room import cli, config, reqmap
from foreman_ui import commands, server, task_wizard
from foreman_ui.commands import Commands, InvalidInput


class TaskWizardRenderTests(unittest.TestCase):
    def _base_fields(self, **overrides):
        data = {
            "title": "Add pagination",
            "goal": "Paginate the list endpoint so large tables stay fast.",
            "context": "Read app/api.py before editing.",
            "allowed_paths": ["app/api.py", "app/tests/test_api.py"],
            "requirements": ["Support limit and offset query parameters.", "Return total count in metadata."],
            "verify": ["python -m unittest discover -s tests -q"],
            "acceptance_criteria": ["Limit and offset work on edge pages.", "Unit tests pass."],
            "timeout_minutes": 30,
            "model": "gemini-4-hydrogen-low",
            "effort": "high",
            "max_rounds": 4,
            "extra_allow": [],
        }
        data.update(overrides)
        return data

    def test_render_valid_task_and_sections(self):
        rendered = task_wizard.render(self._base_fields())
        meta, body = config.parse_task(rendered)

        self.assertEqual(meta["title"], "Add pagination")
        self.assertEqual(meta["allowed_paths"], ["app/api.py", "app/tests/test_api.py"])
        self.assertEqual(meta["verify"], ["python -m unittest discover -s tests -q"])
        self.assertEqual(meta["timeout_minutes"], 30)
        self.assertEqual(meta["model"], "gemini-4-hydrogen-low")
        self.assertEqual(meta["effort"], "high")
        self.assertEqual(meta["max_rounds"], 4)
        self.assertEqual(meta["extra_allow"], [])

        for heading in ("## Goal", "## Context", "## Requirements", "## Acceptance criteria", "## Rules"):
            self.assertIn(heading, body)

        self.assertEqual(reqmap.requirement_ids(body), ["R1", "R2"])
        self.assertIn("R1. Support limit and offset query parameters.", body)
        self.assertIn("R2. Return total count in metadata.", body)

        rules_block = body.split("## Rules", 1)[1].lower()
        self.assertIn("placeholder", rules_block)
        self.assertIn("git write", rules_block)
        self.assertIn("allowed_paths", rules_block)
        self.assertIn("verification commands", rules_block)
        self.assertIn("requirement_map", rules_block)

    def test_render_defaults_and_deduplication(self):
        rendered = task_wizard.render({
            "title": "  Clean up helpers  ",
            "goal": "Simplify helper formatting.",
            "allowed_paths": ["./app\\a.py", "app/a.py", "app/b.py"],
            "requirements": ["R1. First item", "Second item", "  "],
            "verify": None,
        })
        meta, body = config.parse_task(rendered)
        self.assertEqual(meta["title"], "Clean up helpers")
        self.assertEqual(meta["allowed_paths"], ["app/a.py", "app/b.py"])
        self.assertNotIn("verify", meta)
        self.assertNotIn("model", meta)
        self.assertIn("## Context", body)
        self.assertIn("## Acceptance criteria", body)
        self.assertIn("R1. First item", body)
        self.assertNotIn("R1. R1.", body)
        self.assertIn("R2. Second item", body)

        rendered_empty_verify = task_wizard.render({
            "title": "Docs note",
            "goal": "Update docs.",
            "allowed_paths": ["README.md"],
            "requirements": ["Update readme."],
            "verify": [],
        })
        meta_empty, _ = config.parse_task(rendered_empty_verify)
        self.assertEqual(meta_empty["verify"], [])

    def test_render_validation_errors(self):
        cases = [
            "not a dict",
            self._base_fields(title=""),
            self._base_fields(title="   "),
            self._base_fields(title=None),
            self._base_fields(title="line1\nline2"),
            self._base_fields(title="bad\x00title"),
            self._base_fields(goal=""),
            self._base_fields(goal="   \n  "),
            self._base_fields(goal=None),
            self._base_fields(goal="bad\x00goal"),
            self._base_fields(context="bad\x00ctx"),
            self._base_fields(allowed_paths=[]),
            self._base_fields(allowed_paths="app/a.py"),
            self._base_fields(allowed_paths=None),
            self._base_fields(requirements=[]),
            self._base_fields(requirements=["", "   "]),
            self._base_fields(requirements="R1. Only string"),
            self._base_fields(requirements=None),
            self._base_fields(verify="python -m unittest"),
            self._base_fields(verify=["echo ok\nrm -rf /"]),
            self._base_fields(timeout_minutes=0),
            self._base_fields(timeout_minutes=-5),
            self._base_fields(timeout_minutes=True),
            self._base_fields(max_rounds=0),
            self._base_fields(max_rounds=True),
            self._base_fields(model="bad model with spaces"),
            self._base_fields(effort="ultra"),
            self._base_fields(extra_allow=["not a rule"]),
        ]
        for bad in cases:
            with self.assertRaises(InvalidInput, msg=repr(bad)):
                task_wizard.render(bad)

    def test_render_path_checks(self):
        bad_paths = [
            "",
            "   ",
            ".",
            "./",
            "/etc/passwd",
            "\\Windows\\System32",
            "C:\\repo\\file.py",
            "D:relative.py",
            "//server/share/file.py",
            "\\\\server\\share\\file.py",
            "../outside.py",
            "app/../../outside.py",
            "app\\..\\outside.py",
            "app/file.py\nother.py",
            "app/file\x00.py",
        ]
        for bad_path in bad_paths:
            with self.assertRaises(InvalidInput, msg=bad_path):
                task_wizard.render(self._base_fields(allowed_paths=[bad_path]))

        rendered = task_wizard.render(self._base_fields(allowed_paths=[r".\app\sub\file.py", "src/db/"]))
        meta, _ = config.parse_task(rendered)
        self.assertEqual(meta["allowed_paths"], ["app/sub/file.py", "src/db/"])

    def test_render_toml_escaping(self):
        tricky_title = 'Fix "quotes", \'single\', slash \\ and +++\ttab · مهمة'
        tricky_cmd = 'python -c "print(\'hi\\nthere\')"'
        tricky_path = 'src/file "with" \'quotes\'/a.py'
        rendered = task_wizard.render(self._base_fields(
            title=tricky_title,
            allowed_paths=[tricky_path],
            verify=[tricky_cmd],
        ))
        self.assertIn(r'\"quotes\"', rendered)
        self.assertIn(r"\\", rendered)
        meta, _ = config.parse_task(rendered)
        self.assertEqual(meta["title"], tricky_title)
        self.assertEqual(meta["allowed_paths"], [tricky_path])
        self.assertEqual(meta["verify"], [tricky_cmd])


class TaskWizardApiTests(unittest.TestCase):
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

    def _make_project(self, name="demo"):
        work = Path(tempfile.mkdtemp(dir=self.root))
        repo = make_repo(work)
        (repo / "src" / "with spaces.py").write_text("x = 1\n", encoding="utf-8", newline="\n")
        git(repo, "add", "src/with spaces.py")
        git(repo, "commit", "-q", "-m", "add spaced file")
        (repo / "untracked.txt").write_text("temp\n", encoding="utf-8", newline="\n")

        room = make_room(work, repo, verify=('python -m unittest discover -s tests -q',), timeout_minutes=25)
        dest = self.rooms / name
        shutil.move(str(room), str(dest))
        return dest, repo

    def request(self, method, path, body=None, headers=None, token_header=True):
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

    def test_commands_new_and_path_guard(self):
        c = Commands(self.rooms, python=PY)
        argv = c.new("demo", "-leading dash title")
        self.assertEqual(argv[-3:], ["new", "--", "-leading dash title"])
        with self.assertRaises(InvalidInput):
            c.new("demo", "line1\nline2")
        with self.assertRaises(InvalidInput):
            server.Handler._parse_new_task_output("T-0001 created: C:\\elsewhere\\task.md", self.rooms / "demo")
        with self.assertRaises(InvalidInput):
            server.Handler._parse_new_task_output("unexpected output", self.rooms / "demo")

    def test_list_tracked_files_and_context_endpoint(self):
        _, repo = self._make_project("demo")
        files, err = task_wizard.list_tracked_files(repo)
        self.assertEqual(err, "")
        self.assertEqual(files, [".env.example", "README.md", "src/greet.js", "src/with spaces.py"])
        self.assertNotIn("untracked.txt", files)

        r, payload = self.request("GET", "/api/task/context?project=demo", token_header=False)
        self.assertEqual((r.status, payload), (403, b""))

        r, _ = self.request("GET", "/api/task/context?project=missing")
        self.assertEqual(r.status, 400)

        r, body = self.request("GET", "/api/task/context?project=demo")
        self.assertEqual(r.status, 200, body)
        d = json.loads(body)
        self.assertEqual(d["project"], "demo")
        self.assertEqual(d["files"], [".env.example", "README.md", "src/greet.js", "src/with spaces.py"])
        self.assertEqual(d["verify"], ["python -m unittest discover -s tests -q"])
        self.assertEqual(d["timeout_minutes"], 25)

    def test_task_preview_with_model_suggestion(self):
        self._make_project("demo")

        r, payload = self.request("POST", "/api/task/preview", body={"project": "demo"}, token_header=False)
        self.assertEqual((r.status, payload), (403, b""))

        small_body = {
            "project": "demo",
            "title": "Small task",
            "goal": "Fix greeting",
            "allowed_paths": ["src/greet.js"],
            "requirements": ["Export hello"],
            "verify": ["python -m unittest"],
        }
        r, body = self.request("POST", "/api/task/preview", body=small_body)
        self.assertEqual(r.status, 200, body)
        d_small = json.loads(body)
        self.assertEqual(d_small["suggestion"]["model"], "gemini-4-hydrogen-low")
        self.assertIn("Small task", d_small["suggestion"]["reason"])
        self.assertIn("R1. Export hello", d_small["markdown"])

        large_body = {
            "project": "demo",
            "title": "Large task",
            "goal": "Update many files",
            "allowed_paths": ["a.py", "b.py", "c.py", "d.py"],
            "requirements": ["One", "Two"],
        }
        r, body = self.request("POST", "/api/task/preview", body=large_body)
        self.assertEqual(r.status, 200, body)
        d_large = json.loads(body)
        self.assertEqual(d_large["suggestion"]["model"], "gemini-4-hydrogen-high")
        self.assertIn("Large task", d_large["suggestion"]["reason"])

        r, _ = self.request("POST", "/api/task/preview", body={**small_body, "allowed_paths": ["../escape.py"]})
        self.assertEqual(r.status, 400)

    def test_post_api_task_runs_room_new_and_writes_task_md(self):
        room_dir, _ = self._make_project("demo")

        payload = {
            "project": "demo",
            "title": 'Implement "widget" \\ parser',
            "goal": "Parse widgets reliably.",
            "context": "Read src/greet.js first.",
            "allowed_paths": ["src/greet.js", "src/with spaces.py"],
            "requirements": ["Parse valid widgets.", "Reject empty widget input."],
            "verify": ["python -m unittest discover -s tests -q"],
            "model": "gemini-4-hydrogen-low",
        }

        r, raw = self.request("POST", "/api/task", body=payload, token_header=False)
        self.assertEqual((r.status, raw), (403, b""))

        r, _ = self.request("POST", "/api/task", body={**payload, "goal": ""})
        self.assertEqual(r.status, 400)
        self.assertFalse((room_dir / "tasks" / "T-0001").exists())

        r, _ = self.request("POST", "/api/task", body={**payload, "allowed_paths": ["../bad.py"]})
        self.assertEqual(r.status, 400)
        self.assertFalse((room_dir / "tasks" / "T-0001").exists())

        r, body = self.request("POST", "/api/task", body=payload)
        self.assertEqual(r.status, 200, body)
        d = json.loads(body)
        self.assertTrue(d["ok"])
        self.assertEqual(d["project"], "demo")
        self.assertEqual(d["task"], "T-0001")

        written_path = Path(d["path"]).resolve()
        self.assertEqual(written_path, (room_dir / "tasks" / "T-0001" / "task.md").resolve())
        self.assertTrue(written_path.is_file())
        on_disk = written_path.read_text(encoding="utf-8")
        self.assertEqual(on_disk, d["markdown"])

        meta, md_body = config.parse_task(on_disk)
        self.assertEqual(meta["title"], payload["title"])
        self.assertEqual(meta["allowed_paths"], payload["allowed_paths"])
        self.assertEqual(meta["verify"], payload["verify"])
        self.assertEqual(meta["model"], "gemini-4-hydrogen-low")
        self.assertEqual(meta["timeout_minutes"], 25)
        self.assertEqual(reqmap.requirement_ids(md_body), ["R1", "R2"])

        rc, show_out, show_err = commands.run(Commands(self.rooms, python=PY).show("demo", "T-0001"))
        self.assertEqual(rc, 0, show_err)
        shown = json.loads(show_out)
        self.assertEqual(shown["task"], "T-0001")
        self.assertEqual(shown["title"], payload["title"])
        self.assertEqual(shown["status"], "DRAFT")


class TaskWizardUiTests(unittest.TestCase):
    STATIC = TOOL_HOME / "foreman_ui" / "static"

    def test_task_wizard_ui_markup_and_wiring(self):
        html = (self.STATIC / "index.html").read_text(encoding="utf-8")
        js = (self.STATIC / "app.js").read_text(encoding="utf-8")

        self.assertIn('id="view-new-task"', html)
        self.assertIn('id="tw-stepper"', html)
        for step in range(1, 6):
            self.assertIn(f'data-tw-step="{step}"', html)
            self.assertIn(f'data-tw-panel="{step}"', html)

        for elem_id in (
            'id="room-new-task"',
            'id="tw-project"',
            'id="tw-title"',
            'id="tw-goal"',
            'id="tw-context"',
            'id="tw-files-filter"',
            'id="tw-files-list"',
            'id="tw-manual-path"',
            'id="tw-reqs-list"',
            'id="tw-acceptance"',
            'id="tw-verify-list"',
            'id="tw-model-slot"',
            'id="tw-preview"',
            'id="tw-create-btn"',
        ):
            self.assertIn(elem_id, html)

        for token in (
            "/api/task/context",
            '"/api/task/preview"',
            '"/api/task"',
            "openTaskWizard",
            "loadTaskContext",
            "twAddManualPath",
            "renderTwReqs",
            "renderTwVerify",
            "loadTwPreview",
            "twCreate",
        ):
            self.assertIn(token, js)

        self.assertNotIn("innerHTML", js)
        self.assertNotIn("outerHTML", js)
        self.assertNotIn("insertAdjacentHTML", js)


if __name__ == "__main__":
    unittest.main()
