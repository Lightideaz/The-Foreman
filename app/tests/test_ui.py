"""Local UI (docs/UI-DESIGN.md): stack detection, room.py argv building, request checks, new room.py flags."""
import http.client
import json
import re
import shutil
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

from helpers import PY, TOOL_HOME, RoomCase, make_repo, make_room, run_cli

from connect_room import cli, config
from foreman_ui import commands, server, setup, stacks, token_economizer
from foreman_ui.commands import Commands, InvalidInput


def write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def package(scripts: dict) -> str:
    return json.dumps({"name": "app", "scripts": scripts})


class StackTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def detect(self) -> dict:
        return stacks.detect(self.repo)

    def commands(self, found: dict) -> dict:
        return {v["command"]: v["checked"] for v in found["verify"]}

    def test_node_with_lockfile_suggests_existing_scripts_and_a_deny_rule(self):
        write(self.repo / "package.json", package({"typecheck": "tsc", "test": "vitest", "build": "vite", "dev": "x"}))
        write(self.repo / "pnpm-lock.yaml")
        found = self.detect()
        self.assertEqual(found["stacks"][0]["id"], "node")
        self.assertEqual(self.commands(found), {"pnpm run typecheck": True, "pnpm test": True, "pnpm run build": False})
        self.assertEqual([d["rule"] for d in found["deny"]], ["command(regex:^(pnpm|pnpx)( .*)?$)"])

    def test_node_without_lockfile_uses_npm_which_the_template_already_denies(self):
        write(self.repo / "package.json", package({"test": "jest", "lint": "eslint ."}))
        found = self.detect()
        self.assertEqual(self.commands(found), {"npm run lint": True, "npm test": True})
        self.assertEqual(found["deny"], [])

    def test_broken_package_json_still_detects_the_stack(self):
        write(self.repo / "package.json", "{not json")
        found = self.detect()
        self.assertEqual([s["id"] for s in found["stacks"]], ["node"])
        self.assertEqual(found["verify"], [])

    def test_python_pytest_or_unittest(self):
        write(self.repo / "pyproject.toml", "[tool.pytest.ini_options]\n")
        self.assertEqual(self.commands(self.detect()), {"python -m pytest": True})
        (self.repo / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
        (self.repo / "tests").mkdir()
        self.assertEqual(self.commands(self.detect()), {"python -m unittest discover -s tests": True})
        self.assertIn("poetry", self.detect()["deny"][0]["rule"])

    def test_wrapper_wins_over_global_tool_and_globs_match(self):
        write(self.repo / "gradlew.bat")
        write(self.repo / "build.gradle")
        write(self.repo / "App.sln")
        found = self.detect()
        self.assertEqual([s["id"] for s in found["stacks"]], ["gradle", "dotnet"])
        self.assertEqual(found["stacks"][1]["evidence"], ["App.sln"])
        self.assertEqual(list(self.commands(found)), [r".\gradlew.bat test", "dotnet test"])

    def test_go_optional_command_is_unticked(self):
        write(self.repo / "go.mod", "module x\n")
        found = self.detect()
        self.assertEqual(self.commands(found), {"go test ./...": True, "go vet ./...": False})
        self.assertEqual(found["deny"][0]["rule"], "command(regex:^go (get|install|mod)( .*)?$)")

    def test_protected_path_suggestions_are_unticked_and_skip_vendored_folders(self):
        write(self.repo / ".github" / "workflows" / "ci.yml")
        write(self.repo / "Cargo.lock")
        write(self.repo / "src" / "db" / "migrations" / "0001.sql")
        write(self.repo / "node_modules" / "pkg" / "migrations" / "x.sql")
        found = self.detect()
        self.assertEqual([p["path"] for p in found["protect"]], [".github/", "Cargo.lock", "src/db/migrations/"])
        self.assertFalse(any(p["checked"] for p in found["protect"]))

    def test_empty_folder(self):
        self.assertEqual(self.detect(), {"stacks": [], "verify": [], "deny": [], "protect": []})

    def test_probe_matching_follows_full_match_rules(self):
        patterns = stacks.base_deny_patterns()
        self.assertTrue(stacks.already_denied("npm install", patterns))
        self.assertFalse(stacks.already_denied("cargo add serde", patterns))
        self.assertFalse(stacks.already_denied("x", ["(unclosed"]))


class CommandTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.rooms = self.root / "rooms"
        self.repo = make_repo(self.root)
        self.c = Commands(self.rooms, python=PY)

    def tearDown(self):
        self._tmp.cleanup()

    def test_room_names(self):
        for bad in ("", "My-App", "-x", "a b", "../x", "a" * 41, "x\\y"):
            with self.assertRaises(InvalidInput, msg=bad):
                commands.room_name(bad)
        self.assertEqual(commands.room_name("my-app-2"), "my-app-2")
        self.assertEqual(commands.suggest_room_name(r"D:\Code\My App (v2)"), "my-app-v2")
        self.assertEqual(commands.suggest_room_name("///"), "project")

    def test_init_argv_passes_values_as_flag_equals_value(self):
        argv = self.c.init("app", str(self.repo), "main", ["-rf npm test"], ["src/db/"],
                           ["command(regex:^cargo add( .*)?$)"])
        self.assertEqual(argv[:5], [PY, str(commands.ROOM_PY), "--room", str(self.rooms.resolve() / "app"), "init"])
        self.assertIn("--verify=-rf npm test", argv)
        self.assertIn("--protect=src/db/", argv)
        self.assertIn(f"--repo={self.repo.resolve()}", argv)

    def test_init_refuses_bad_values(self):
        cases = [
            dict(name="app", repo="relative/path", base="main"),
            dict(name="app", repo=str(self.root / "missing"), base="main"),
            dict(name="app", repo=str(self.repo), base="-main"),
            dict(name="app", repo=str(self.repo), base="a..b"),
            dict(name="app", repo=str(self.repo), base="main", verify=["one\ntwo"]),
            dict(name="app", repo=str(self.repo), base="main", verify="npm test"),
            dict(name="app", repo=str(self.repo), base="main", protect=["../outside"]),
            dict(name="app", repo=str(self.repo), base="main", protect=["C:\\abs"]),
            dict(name="app", repo=str(self.repo), base="main", deny=["command(git push)"]),
        ]
        for case in cases:
            with self.assertRaises(InvalidInput, msg=case):
                self.c.init(**case)

    def test_room_py_always_runs_as_a_console_program(self):
        """Under pythonw, each git/tasklist that room.py starts would flash its own console window."""
        folder = self.root / "py"
        (folder).mkdir()
        (folder / "python.exe").write_text("", encoding="utf-8")
        self.assertEqual(commands.console_python(str(folder / "pythonw.exe")), str(folder / "python.exe"))
        self.assertEqual(commands.console_python(str(folder / "python.exe")), str(folder / "python.exe"))
        self.assertEqual(commands.console_python(str(self.root / "pythonw.exe")), str(self.root / "pythonw.exe"))
        self.assertNotEqual(Path(Commands(self.rooms).python).name.lower(), "pythonw.exe")

    def test_only_allowlisted_subcommands(self):
        with self.assertRaises(InvalidInput):
            self.c._base("dispatch")
        with self.assertRaises(InvalidInput):
            self.c.show("app", "7")
        self.assertEqual(self.c.pause("app", "-x")[-2:], ["--", "-x"])
        self.assertEqual(self.c.stop("app", "")[-1], "--reason=")

    def test_end_to_end_through_room_py(self):
        rc, out, err = commands.run(self.c.init("app", str(self.repo), "main", [f'"{PY}" -c "print(1)"'],
                                                ["docs/"], ["command(regex:^cargo add( .*)?$)"]))
        self.assertEqual(rc, 0, err)
        cfg = config.load_room_config(self.rooms / "app" / "room.toml")
        self.assertEqual(cfg["verify"]["default_commands"], [f'"{PY}" -c "print(1)"'])
        self.assertEqual(cfg["policy"]["protected_paths"], ["docs/"])
        settings = json.loads((self.rooms / "app" / "agy-settings.base.json").read_text(encoding="utf-8"))
        self.assertEqual(settings["permissions"]["deny"][-1], "command(regex:^cargo add( .*)?$)")

        rc, out, _ = commands.run(self.c.list())
        rows = json.loads(out)
        self.assertEqual([r["name"] for r in rows], ["app"])
        self.assertIsNone(rows[0]["latest"])

        rc, out, err = commands.run(self.c.pause("app", "-starts with a dash"))
        self.assertEqual(rc, 0, err)
        self.assertEqual((self.rooms / "app" / "PAUSE").read_text(encoding="utf-8"), "-starts with a dash")
        self.assertEqual(commands.run(self.c.unpause("app"))[0], 0)
        rc, _, err = commands.run(self.c.stop("app", "-x"))
        self.assertEqual(rc, 3, err)
        self.assertIn("no round is running", err)

        rc, out, _ = commands.run(self.c.doctor("app"))
        results = json.loads(out)
        self.assertTrue(all({"level", "check", "text", "hint", "url"} <= set(r) for r in results))
        self.assertIn("room", [r["check"] for r in results])


class RequestCheckTests(unittest.TestCase):
    TOKEN = "t0ken-abc"
    PORT = 5555

    def check(self, method="GET", path="/", query=None, **headers):
        base = {"host": f"127.0.0.1:{self.PORT}", "origin": None, "sec-fetch-site": None, "content-type": None,
                "x-foreman-token": None}
        base.update({k.replace("_", "-"): v for k, v in headers.items()})
        return server.check_request(method, path, query, base, self.TOKEN, self.PORT)

    def test_page_needs_the_query_token(self):
        self.assertIsNone(self.check(query=self.TOKEN))
        self.assertEqual(self.check(), "missing or wrong token")
        self.assertEqual(self.check(query="t0ken-abd"), "missing or wrong token")
        self.assertEqual(self.check(query="tökén"), "missing or wrong token")

    def test_api_needs_the_header_and_json_posts(self):
        self.assertIsNone(self.check(path="/api/rooms", x_foreman_token=self.TOKEN))
        self.assertEqual(self.check(path="/api/rooms", query=self.TOKEN), "missing or wrong token")
        self.assertEqual(self.check("POST", "/api/stop", x_foreman_token=self.TOKEN, content_type="text/plain"),
                         "POST needs application/json")
        self.assertIsNone(self.check("POST", "/api/stop", x_foreman_token=self.TOKEN,
                                     content_type="application/json; charset=utf-8"))

    def test_host_origin_and_cross_site_are_refused(self):
        ok = dict(query=self.TOKEN)
        self.assertEqual(self.check(host="localhost:5555", **ok), "wrong host")
        self.assertEqual(self.check(host="evil.example:5555", **ok), "wrong host")
        self.assertEqual(self.check(origin="http://evil.example", **ok), "foreign origin")
        self.assertIsNone(self.check(origin=f"http://127.0.0.1:{self.PORT}", **ok))
        self.assertEqual(self.check(sec_fetch_site="cross-site", **ok), "cross-site request")
        self.assertEqual(self.check("PUT", **ok), "method not allowed")
        self.assertEqual(self.check("POST", "/", **ok), "method not allowed")

    def test_inside(self):
        base = Path(tempfile.gettempdir())
        self.assertTrue(server.inside(base / "a" / "b", base))
        self.assertFalse(server.inside(base / ".." / "x", base))


class LiveServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.rooms = Path(cls._tmp.name) / "rooms"
        cls.rooms.mkdir()
        cls.srv = server.UIServer(cls.rooms)
        cls.thread = threading.Thread(target=cls.srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls._tmp.cleanup()

    def request(self, method, path, body=None, headers=None, token_header=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=60)
        h = dict(headers or {})
        if token_header:
            h["X-Foreman-Token"] = self.srv.token
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=data, headers=h)
        r = conn.getresponse()
        payload = r.read()
        conn.close()
        return r, payload

    def test_binds_loopback_with_a_random_port_and_strong_token(self):
        self.assertEqual(self.srv.server_address[0], "127.0.0.1")
        self.assertGreaterEqual(len(self.srv.token), 40)
        self.assertNotEqual(server.UIServer(self.rooms).token, self.srv.token)

    def test_page_and_static_files(self):
        r, body = self.request("GET", "/", token_header=False)
        self.assertEqual(r.status, 403)
        self.assertEqual(body, b"")
        r, body = self.request("GET", f"/?t={self.srv.token}", token_header=False)
        self.assertEqual(r.status, 200)
        self.assertIn(self.srv.token.encode(), body)
        self.assertNotIn(b"{{TOKEN}}", body)
        self.assertIn("default-src 'none'", r.getheader("Content-Security-Policy"))
        self.assertEqual(r.getheader("Referrer-Policy"), "no-referrer")
        self.assertFalse(any(k.lower().startswith("access-control") for k, _ in r.getheaders()))
        for path in ("/static/../server.py", "/static/stacks.toml", "/static/fonts/OFL.txt", "/static/x.css"):
            r, _ = self.request("GET", f"{path}?t={self.srv.token}", token_header=False)
            self.assertEqual(r.status, 404, path)
        r, body = self.request("GET", f"/static/fonts/Inter-Variable-Latin.woff2?t={self.srv.token}",
                               token_header=False)
        self.assertEqual((r.status, r.getheader("Content-Type"), body[:4]), (200, "font/woff2", b"wOF2"))

    def test_api_guards(self):
        r, _ = self.request("GET", "/api/info", token_header=False)
        self.assertEqual(r.status, 403)
        r, _ = self.request("OPTIONS", "/api/info", token_header=False,
                            headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "POST"})
        self.assertEqual(r.status, 405)
        r, _ = self.request("POST", "/api/heartbeat", body={}, headers={"Origin": "http://evil.example"})
        self.assertEqual(r.status, 403)
        r, body = self.request("GET", "/api/info")
        self.assertEqual(r.status, 200)
        self.assertEqual(Path(json.loads(body)["rooms_dir"]), self.rooms.resolve())
        self.assertTrue(Path(json.loads(body)["readme"]).is_file())   # .github/README.md, shown by GitHub
        r, body = self.request("POST", "/api/pause", body={"room": "../x", "reason": ""})
        self.assertEqual(r.status, 400)
        r, body = self.request("POST", "/api/open-folder", body={"room": "nope"})
        self.assertEqual(r.status, 400)
        r, body = self.request("POST", "/api/detect", body={"path": "relative"})
        self.assertEqual(r.status, 400)
        r, _ = self.request("POST", "/api/heartbeat", body=None, headers={"Content-Length": "999999",
                                                                           "Content-Type": "application/json"})
        self.assertEqual(r.status, 400)

    def test_rooms_come_with_the_attention_list(self):
        r, body = self.request("GET", "/api/rooms")
        d = json.loads(body)
        self.assertEqual(r.status, 200, d)
        self.assertIsInstance(d["attention"]["items"], list)
        self.assertIn("last_activity", d["attention"])

    def test_about(self):
        from connect_room import __version__
        r, body = self.request("GET", "/api/about")
        d = json.loads(body)
        self.assertEqual((r.status, d["version"], d["license"]), (200, __version__, "MIT License"))
        self.assertTrue(d["copyright"].startswith("© ") and d["changelog"] and d["released"])

    def test_setup_api_and_new_static_files(self):
        saved = server.PREFS
        server.PREFS = Path(self._tmp.name) / "ui-prefs.json"
        try:
            r, body = self.request("GET", "/api/setup")
            d = json.loads(body)
            self.assertEqual(r.status, 200, d)
            self.assertEqual([s["id"] for s in d["catalog"]], [1, 2, 3, 4, 5, 9, 6, 7, 8])
            self.assertEqual(d["total"], 9)
            self.assertIn("tokeneconomizer", {c["check"] for c in d["checks"]})
            r, body = self.request("POST", "/api/setup", body={"step": 5, "mark": "marked"})
            self.assertEqual(json.loads(body)["steps"][4]["done"], "marked")
            self.assertEqual(server.load_prefs()["setup"], {"5": "marked"})
            r, _ = self.request("POST", "/api/setup", body={"step": 2, "mark": "skipped"})
            self.assertEqual(r.status, 400)
            r, body = self.request("POST", "/api/setup", body={"reset": True})
            self.assertEqual(server.load_prefs()["setup"], {})
            r, body = self.request("POST", "/api/prefs", body={"lang": "ar"})
            r, body = self.request("GET", f"/?t={self.srv.token}", token_header=False)
            self.assertIn(b'<html lang="ar" dir="rtl">', body)
        finally:
            server.PREFS = saved
        for path, ctype in (("i18n/ar.json", "application/json"), ("logos/git.svg", "image/svg+xml")):
            r, _ = self.request("GET", f"/static/{path}?t={self.srv.token}", token_header=False)
            self.assertEqual((r.status, r.getheader("Content-Type").split(";")[0]), (200, ctype), path)
        for path in ("logos/ATTRIBUTION.md", "i18n/../server.py", "setup/README.txt", "other/x.json"):
            r, _ = self.request("GET", f"/static/{path}?t={self.srv.token}", token_header=False)
            self.assertEqual(r.status, 404, path)

    def test_report_api(self):
        work = Path(self._tmp.name) / "report-work"
        work.mkdir()
        room = make_room(work, make_repo(work / "repo"))
        tdir = room / "tasks" / "T-0001"
        tdir.mkdir(parents=True)
        (tdir / "task-state.json").write_text(json.dumps(
            {"id": "T-0001", "title": "One", "status": "ACCEPTED", "rounds": 1, "branch": "room/T-0001",
             "base_sha": "base", "created_at": "2026-11-01T10:00:00+00:00"}), encoding="utf-8")
        shutil.move(str(room), str(self.rooms / "reportdemo"))
        saved = server.PREFS
        server.PREFS = Path(self._tmp.name) / "report-prefs.json"
        try:
            server.save_prefs({"baseline": {"room": "reportdemo", "value": 41}})
            server.save_prefs({"start": {"room": "reportdemo", "value": "2026-11-22"}})
            r, body = self.request("GET", "/api/report?room=reportdemo&range=all")
            d = json.loads(body)
            self.assertEqual(r.status, 200, d)
            self.assertEqual((d["room"], d["counts"]["tasks"], d["baseline"]), ("reportdemo", 1, 41))
            self.assertIn("first_pass", d["rates"])
            self.assertEqual(d["start"], "2026-11-22")
            with mock.patch.object(token_economizer, "state_dir", return_value=Path(self._tmp.name) / "no-te"):
                r, body = self.request("GET", "/api/report/tokens?room=reportdemo")
            self.assertEqual((r.status, json.loads(body)), (200, {"installed": False, "status": None}))
            r, _ = self.request("GET", "/api/report/tokens?room=nope")
            self.assertEqual(r.status, 400)
        finally:
            server.PREFS = saved
        for query in ("room=reportdemo&range=1y", "room=nope", "room=../x", ""):
            r, _ = self.request("GET", f"/api/report?{query}")
            self.assertEqual(r.status, 400, query)

    def test_task_timeline_route_rejects_bad_task_ids(self):
        work = Path(self._tmp.name) / "tl-work"
        work.mkdir()
        room = make_room(work, make_repo(work / "repo"))
        tdir = room / "tasks" / "T-0001"
        tdir.mkdir(parents=True)
        (tdir / "task.md").write_text("+++\ntitle = \"One\"\n+++\n\nBody\n", encoding="utf-8")
        (tdir / "task-state.json").write_text(json.dumps({"id": "T-0001", "title": "One", "status": "ACCEPTED", "rounds": 0}),
                                             encoding="utf-8")
        shutil.move(str(room), str(self.rooms / "tldemo"))
        r, _ = self.request("GET", "/api/task-timeline?project=tldemo&task=T-0001", token_header=False)
        self.assertEqual(r.status, 403)
        for bad in ("", "bad", "T-1", "../T-0001", "T-9999"):
            r, _ = self.request("GET", f"/api/task-timeline?project=tldemo&task={bad}")
            self.assertEqual(r.status, 400, bad)
        r, body = self.request("GET", "/api/task-timeline?project=tldemo&task=T-0001")
        self.assertEqual(r.status, 200, body)
        self.assertEqual(json.loads(body)["task"], "T-0001")

    def test_detect_reads_a_repository(self):
        repo = make_repo(Path(self._tmp.name) / "detect")
        (repo / "go.mod").write_text("module x\n", encoding="utf-8")
        r, body = self.request("POST", "/api/detect", body={"path": str(repo / "src")})
        d = json.loads(body)
        self.assertEqual(r.status, 200, d)
        self.assertTrue(d["is_repo"] and d["picked_subfolder"])
        self.assertEqual((d["branch"], d["name"], d["dirty"]), ("main", "repo", 1))   # go.mod is untracked
        self.assertEqual(d["stacks"][0]["id"], "go")


class RoomPyAdditionTests(RoomCase):
    def test_doctor_json_has_hints(self):
        rc, out, _ = self.cli("doctor", "--json")
        self.assertEqual(rc, 0, out)
        results = json.loads(out)
        self.assertIn({"level": "OK", "check": "clean_tree", "text": "working tree clean", "hint": "", "url": ""},
                      results)

    def test_show_json_and_list_json(self):
        tid = self.new_task()
        rc, out, err = self.cli("show", tid, "--json")
        self.assertEqual(rc, 0, err)
        d = json.loads(out)
        self.assertEqual((d["task"], d["title"], d["round"], d["run"]), (tid, "Test task", 0, None))
        rows = cli.list_data(self.room.parent)
        self.assertEqual(rows[0]["latest"]["task"], tid)
        self.assertEqual(rows[0]["max_rounds"], 3)

    def test_check_reports_a_missing_agent_with_a_link(self):
        rc, out, _ = run_cli("check", "--json", "--agent", str(self.root / "missing.exe"))
        self.assertEqual(rc, 2)
        agent = next(r for r in json.loads(out) if r["check"] == "agent")
        self.assertEqual(agent["level"], "FAIL")
        self.assertTrue(agent["url"].startswith("https://") and agent["hint"])
        rc, out, _ = run_cli("check", "--agent", PY)
        self.assertIn("[OK] python", out)

    def test_recent_events_newest_first_without_noise(self):
        self.new_task()
        self.cli("pause", "freeze")
        with open(self.room / "events.jsonl", "a", encoding="utf-8") as fh:
            fh.write("not json\n")
            fh.write(json.dumps({"ts": "x", "event": "agent_started", "task": "T-0001", "round": 1, "data": {}}) + "\n")
        events = cli.recent_events(self.room)
        self.assertEqual([e["event"] for e in events[:2]], ["paused", "task_created"])
        self.assertEqual(events[0]["reason"], "freeze")
        self.assertNotIn("agent_started", [e["event"] for e in events])
        self.assertEqual(cli.list_data(self.room.parent)[0]["recent"], events)
        self.assertEqual(cli.recent_events(self.root / "missing"), [])

    def test_set_list_fills_only_the_named_key(self):
        text = "default_commands = []   # c\nprotected_paths = []\n"
        filled = cli._set_list(text, "default_commands", ["a \"b\"", "c'd"])
        self.assertTrue(filled.startswith("default_commands = ['a \"b\"', \"c'd\"]   # c"))
        self.assertIn("protected_paths = []", filled)

    def test_init_rejects_multiline_values(self):
        with tempfile.TemporaryDirectory() as d:
            rc, _, err = run_cli("--room", Path(d) / "r", "init", "--repo", self.repo, "--verify", "a\nb")
            self.assertEqual(rc, 2, err)
            self.assertFalse((Path(d) / "r").exists())


class AboutTests(unittest.TestCase):
    def test_parse_changelog(self):
        text = "\n".join(["# Changelog", "", "intro", "", "## 2.0.0 — 2027-01-02", "", "- Big `thing`", "- Other",
                          "", "## 1.0.0 - 2026-01-01", "- First", "not a bullet", ""])
        self.assertEqual(server.parse_changelog(text), [
            {"version": "2.0.0", "date": "2027-01-02", "items": ["Big thing", "Other"]},
            {"version": "1.0.0", "date": "2026-01-01", "items": ["First"]}])
        self.assertEqual(server.parse_changelog("nothing here"), [])

    def test_changelog_and_version_agree(self):
        from connect_room import __version__
        releases = server.parse_changelog((TOOL_HOME / "CHANGELOG.md").read_text(encoding="utf-8"))
        self.assertEqual(releases[0]["version"], __version__)
        self.assertTrue(all(r["items"] for r in releases))

    def test_copyright_line(self):
        self.assertEqual(server.copyright_line("MIT License\n\nCopyright (c) 2026 Someone\n"), "© 2026 Someone")
        self.assertEqual(server.copyright_line("no notice"), "")

    def test_layout_keeps_rooms_next_to_app(self):
        from connect_room import state, store
        self.assertEqual(store.ROOMS_HOME, TOOL_HOME.parent / "rooms")
        self.assertEqual(state.resolve_room_dir("demo"), TOOL_HOME.parent / "rooms" / "demo")
        self.assertEqual(commands.DEFAULT_ROOMS_DIR, TOOL_HOME.parent / "rooms")


class PrefsTests(unittest.TestCase):
    def test_preferences_round_trip_and_validation(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "ui-prefs.json"
            default = {"theme": "system", "lang": "en", "setup": {}, "baselines": {}, "starts": {}}
            self.assertEqual(server.load_prefs(path), default)
            saved = server.save_prefs({"theme": "dark", "extra": 1}, path)
            self.assertEqual(saved, {"theme": "dark", "lang": "en", "setup": {}, "baselines": {}, "starts": {}})
            self.assertEqual(server.save_prefs({"lang": "ar"}, path)["theme"], "dark")   # merged, not replaced
            self.assertEqual(server.save_prefs({"setup": {"4": "marked", "10": "marked", "1": "skipped"}}, path)["setup"],
                             {"4": "marked"})
            self.assertEqual(server.load_prefs(path), {"theme": "dark", "lang": "ar", "setup": {"4": "marked"},
                                                       "baselines": {}, "starts": {}})
            path.write_text('{"theme": "neon", "lang": "fr"}', encoding="utf-8")
            self.assertEqual(server.load_prefs(path), default)
            path.write_text("not json", encoding="utf-8")
            self.assertEqual(server.load_prefs(path), default)
            for bad in ({"theme": '" onload="x'}, {"lang": "fr"}, {}, {"nothing": 1}, {"baseline": 41},
                        {"baseline": {"room": "../x", "value": 4}}, {"baseline": {"room": "a", "value": 101}},
                        {"baseline": {"room": "a", "value": True}}, {"baseline": {"room": "a", "value": 4.5}},
                        {"start": "2026-11-22"}, {"start": {"room": "a", "value": "2026-02-30"}},
                        {"start": {"room": "a", "value": "22/11/2026"}}, {"start": {"room": "a", "value": 20261122}}):
                with self.assertRaises(InvalidInput, msg=bad):
                    server.save_prefs(bad, path)

    def test_baselines_per_room(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "ui-prefs.json"
            server.save_prefs({"baseline": {"room": "alpha", "value": 41}}, path)
            server.save_prefs({"baseline": {"room": "beta", "value": 0}}, path)
            self.assertEqual(server.load_prefs(path)["baselines"], {"alpha": 41, "beta": 0})
            server.save_prefs({"baseline": {"room": "alpha", "value": None}}, path)   # cleared
            self.assertEqual(server.load_prefs(path)["baselines"], {"beta": 0})
            path.write_text('{"baselines": {"ok": 50, "../bad": 5, "high": 300, "word": "x", "flag": true}}',
                            encoding="utf-8")
            self.assertEqual(server.load_prefs(path)["baselines"], {"ok": 50})

    def test_program_start_per_room(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "ui-prefs.json"
            server.save_prefs({"start": {"room": "alpha", "value": "2026-11-22"}}, path)
            self.assertEqual(server.load_prefs(path)["starts"], {"alpha": "2026-11-22"})
            server.save_prefs({"start": {"room": "alpha", "value": None}}, path)
            self.assertEqual(server.load_prefs(path)["starts"], {})
            path.write_text('{"starts": {"ok": "2026-01-31", "bad": "2026-13-01", "../x": "2026-01-01", "n": 5}}',
                            encoding="utf-8")
            self.assertEqual(server.load_prefs(path)["starts"], {"ok": "2026-01-31"})

    def test_html_attributes_are_fixed_text(self):
        self.assertEqual(server.theme_attr("dark"), b' data-theme="dark"')
        self.assertEqual(server.theme_attr("system"), b"")
        self.assertEqual(server.theme_attr('"><script>'), b"")
        self.assertEqual(server.html_attrs({"lang": "ar", "theme": "light"}), b' lang="ar" dir="rtl" data-theme="light"')
        self.assertEqual(server.html_attrs({"lang": '"><x', "theme": "x"}), b' lang="en" dir="ltr"')


def check(level, name, text=""):
    return {"level": level, "check": name, "text": text}


GOOD_CHECKS = [check("OK", "python", "python 3.12.4"), check("OK", "git", "git version 2.55.0"),
               check("WARN", "agent_version", "agent 1.5.14 (tested with 1.5.12)"), check("OK", "docker", "docker engine 29.1 running")]


def room_row(tasks=None, error=None):
    return {"name": "app", "error": error, "status": None if error else {"tasks": tasks or {}}}


class SetupStepTests(unittest.TestCase):
    def status(self, checks, rooms=(), marks=None):
        return {s["id"]: s for s in setup.statuses(list(checks), list(rooms), marks or {})["steps"]}

    def test_catalog_commands_and_links(self):
        cat = setup.catalog()
        self.assertEqual([s["id"] for s in cat], [1, 2, 3, 4, 5, 9, 6, 7, 8])   # shown by position
        for step in cat:
            if step.get("command"):
                m = re.fullmatch(r"winget install --id (\S+) -e", step["command"])
                self.assertTrue(m and setup.WINGET_ID.match(m.group(1)), step)
            if step.get("url"):
                self.assertTrue(step["url"].startswith("https://"), step)
            if step.get("logo"):
                self.assertTrue((TOOL_HOME / "foreman_ui" / "static" / "logos" / step["logo"]).is_file(), step)
        ids = {s["key"]: s.get("command") for s in cat}
        self.assertEqual(ids["agy"], "winget install --id Google.AntigravityCLI -e")
        self.assertEqual(ids["git"], "winget install --id Git.Git -e")
        tokens = next(s for s in cat if s["key"] == "tokens")
        self.assertTrue(tokens["optional"] and tokens["command"] is None)   # shown for the user to run, never run here
        self.assertEqual([c[1] for c in tokens["commands"]][0], "git clone https://github.com/microsoft/TokenEconomizer.git")
        self.assertEqual(tokens["commands"][2][1], "claude plugin install tokeneconomizer@tokeneconomizer")
        self.assertTrue(tokens["commands"][1][1].startswith('claude plugin marketplace add "$((Resolve-Path '))
        self.assertEqual(tokens["check_command"], "/tokeneconomizer:status")

    def test_token_economizer_step_is_optional(self):
        self.assertEqual(self.status([])[8]["chip"], "optional")   # not checked yet
        self.assertEqual(self.status([check("FAIL", "tokeneconomizer")])[8]["chip"], "optional")
        st = self.status([check("OK", "tokeneconomizer")])
        self.assertEqual((st[8]["done"], st[8]["chip"]), ("verified", "ready"))
        self.assertEqual(self.status([], marks={"8": "skipped"})[8]["done"], "skipped")

    def test_probes_verify_steps(self):
        st = self.status(GOOD_CHECKS, [room_row({"ACCEPTED": 1})])
        self.assertEqual({i: st[i]["done"] for i in (1, 2, 3, 6, 7)}, {i: "verified" for i in (1, 2, 3, 6, 7)})
        self.assertEqual(st[1]["detail"], "3.12.4")
        self.assertEqual((st[4]["done"], st[4]["chip"], st[4]["detail"]), (None, "signin", "1.5.14"))
        self.assertEqual((st[5]["done"], st[5]["chip"]), (None, "todo"))

    def test_sign_in_needs_the_users_tick(self):
        st = self.status(GOOD_CHECKS, marks={"4": "marked"})
        self.assertEqual((st[4]["done"], st[4]["chip"]), ("marked", "ready"))
        missing = [c for c in GOOD_CHECKS if c["check"] != "agent_version"] + [check("FAIL", "agent", "not found")]
        self.assertEqual(self.status(missing)[4]["chip"], "missing")
        self.assertEqual(self.status(missing, marks={"4": "marked"})[4]["chip"], "checkfail")

    def test_failed_and_optional_checks(self):
        checks = [check("FAIL", "python"), check("FAIL", "git"), check("WARN", "docker", "not running")]
        st = self.status(checks)
        self.assertEqual((st[1]["chip"], st[2]["chip"], st[3]["chip"]), ("missing", "missing", "notrunning"))
        st = self.status([check("INFO", "docker", "Docker not found")], marks={"3": "skipped", "1": "marked"})
        self.assertEqual((st[3]["done"], st[3]["chip"]), ("skipped", "skipped"))
        self.assertEqual(self.status([check("INFO", "docker")])[3]["chip"], "optional")
        self.assertEqual(self.status([check("FAIL", "python")], marks={"1": "marked"})[1]["chip"], "checkfail")

    def test_manage_step_turns_green_with_the_project(self):
        self.assertEqual(self.status([])[9]["chip"], "optional")
        self.assertEqual(self.status([], [room_row({"DRAFT": 1})])[9]["done"], "verified")
        self.assertEqual(self.status([], marks={"9": "skipped"})[9]["done"], "skipped")

    def test_project_and_task_steps(self):
        self.assertIsNone(self.status([], [room_row(error="bad room")])[6]["done"])
        st = self.status([], [room_row({"DRAFT": 2})])
        self.assertEqual((st[6]["done"], st[7]["done"]), ("verified", None))
        self.assertEqual(self.status([], [room_row({"REJECTED": 1})])[7]["done"], "verified")

    def test_progress_and_current_step(self):
        view = setup.statuses(GOOD_CHECKS, [], {})
        self.assertEqual((view["current"], view["done"], view["total"]), (4, 3, 9))
        view = setup.statuses(GOOD_CHECKS, [room_row({"ACCEPTED": 1})], {"4": "marked", "5": "marked"})
        self.assertEqual((view["current"], view["done"]), (8, 8))   # step 9 is green with the project; 8 is next
        view = setup.statuses(GOOD_CHECKS, [room_row({"ACCEPTED": 1})], {"4": "marked", "5": "marked", "8": "skipped"})
        self.assertEqual((view["current"], view["done"]), (None, 9))

    def test_marks_are_validated(self):
        self.assertEqual(setup.clean_marks({"1": "marked", "3": "skipped", "2": "skipped", "x": "marked", "10": "marked",
                                            "5": "verified"}), {"1": "marked", "3": "skipped"})
        self.assertEqual(setup.clean_marks("nope"), {})
        marks = setup.apply_mark({}, 5, "marked")
        self.assertEqual(setup.apply_mark(marks, 5, None), {})
        for step, mark in ((10, "marked"), ("5", "marked"), (5, "verified"), (5, "skipped")):
            with self.assertRaises(ValueError, msg=(step, mark)):
                setup.apply_mark({}, step, mark)

    def test_illustrations_are_found_by_name(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            (folder / "step-2.png").write_bytes(b"x")
            (folder / "step-5.webp").write_bytes(b"x")
            (folder / "step-5.png").write_bytes(b"x")
            (folder / "other.png").write_bytes(b"x")
            self.assertEqual(setup.illustrations(folder), {2: "step-2.png", 5: "step-5.webp"})


class CatalogTests(unittest.TestCase):
    STATIC = TOOL_HOME / "foreman_ui" / "static"

    def load(self, lang):
        return json.loads((self.STATIC / "i18n" / f"{lang}.json").read_text(encoding="utf-8"))

    def test_catalogs_match(self):
        en, ar = self.load("en"), self.load("ar")
        self.assertEqual(set(en), set(ar))
        for key in en:
            self.assertEqual(set(re.findall(r"\{(\w+)\}", en[key])), set(re.findall(r"\{(\w+)\}", ar[key])), key)
            self.assertTrue(ar[key].strip(), key)

    def test_every_key_used_exists(self):
        en = self.load("en")
        html = (self.STATIC / "index.html").read_text(encoding="utf-8")
        js = (self.STATIC / "app.js").read_text(encoding="utf-8")
        used = set(re.findall(r'data-t(?:-(?:aria|title))?="([^"]+)"', html))
        used |= set(re.findall(r'\bt\("([a-z0-9_.]+)"', js))
        used |= set(re.findall(r'"((?:theme|status|badge|machine|greet|stat|unit|gs|act|task)\.[A-Za-z0-9_.]+)"', js))
        used |= {f"gs.{key}.{part}" for key in ("python", "git", "docker", "agy", "manager", "project", "task", "tokens",
                                                "manage")
                 for part in ("title", "why")}
        used |= {f"gs.chip.{chip}" for chip in ("ready", "missing", "signin", "notrunning", "optional", "skipped", "todo",
                                                "checkfail")}
        used |= {f"task.{s}" for s in ("DRAFT", "RUNNING", "AWAITING_REVIEW", "REWORK_READY", "ACCEPTED", "REJECTED")}
        used |= set(re.findall(r'"(rp\.[a-z0-9_]+)"', js))
        used |= {f"rp.c_{k}" for k in ("test", "typecheck", "lint", "format", "other")}      # rp.c_${kind}
        used |= {f"rp.k_{k}" for k in ("code", "environment", "flaky", "unknown")}          # rp.k_${class}
        used |= {f"attn.{k}" for k in ("review", "env", "stale", "paused", "version")}       # attn.${kind}
        used |= {f"attn.act_{a}" for a in ("report", "open", "stop", "unpause", "docker", "acceptance")}
        prefixes = {f"gs.{s['key']}" for s in setup.STEPS}   # STEP_TEXT bases; full keys are added above
        missing = sorted(k for k in used - prefixes if k not in en)
        self.assertEqual(missing, [])
        steps = {s["key"] for s in setup.STEPS}
        self.assertEqual(steps, {"python", "git", "docker", "agy", "manager", "project", "task", "tokens", "manage"})
        labels = {label for s in setup.STEPS for label, _ in s.get("commands", [])}
        self.assertEqual(sorted(k for k in labels if k not in en), [])

    def test_no_hard_coded_copy_in_markup(self):
        html = (self.STATIC / "index.html").read_text(encoding="utf-8")
        body = re.sub(r"<(script|style|svg)[\s\S]*?</\1>", "", html.split("<body", 1)[1])
        texts = [t.strip() for t in re.findall(r">([^<>]+)<", body) if t.strip()]
        allowed = {"1", "2", "3", "4", "N", "R", "Foreman.cmd", "room.toml", "LOCAL · 127.0.0.1", "—", "0", "2", "00:00",
                   "01", "02", "03", "04", "Inter", "IBM Plex Mono", "Doto", "Google Antigravity CLI", "OFL 1.1",
                   "PSF", "MIT", "™", "TokenEconomizer"}
        self.assertEqual([x for x in texts if x not in allowed], [])


class ShellTests(unittest.TestCase):
    STATIC = TOOL_HOME / "foreman_ui" / "static"

    def test_dark_theme_uses_orange_accent_without_neon(self):
        css = (self.STATIC / "app.css").read_text(encoding="utf-8")
        self.assertNotIn("#e4f222", css.lower())
        self.assertNotIn("#eef75c", css.lower())
        media_dark = re.search(
            r"@media\s*\(prefers-color-scheme:\s*dark\)\s*\{\s*:root:not\(\[data-theme=\"light\"\]\)\s*\{([^}]+)\}",
            css,
        )
        attr_dark = re.search(r':root\[data-theme="dark"\]\s*\{([^}]+)\}', css)
        self.assertIsNotNone(media_dark)
        self.assertIsNotNone(attr_dark)
        for block in (media_dark.group(1), attr_dark.group(1)):
            for token in ("--primary-bg", "--primary-text", "--primary-hover", "--bar", "--signal", "--signal-text"):
                self.assertIn(token, block)
            self.assertNotIn("#e4f222", block.lower())
            self.assertNotIn("#eef75c", block.lower())

    def test_sidebar_uses_rtl_logical_properties(self):
        css = (self.STATIC / "app.css").read_text(encoding="utf-8")
        nav_rule = re.search(r"\.nav a,\s*\.nav-btn\s*\{([^}]+)\}", css)
        self.assertIsNotNone(nav_rule)
        self.assertIn("text-align: start", nav_rule.group(1))
        self.assertNotIn("text-align: left", nav_rule.group(1))
        self.assertIsNone(re.search(r"\.brand\s*\{[^}]*padding-right:", css))
        self.assertIsNone(re.search(r"\.icon-btn\s*\{[^}]*margin-left:\s*auto", css))

    def test_lang_button_in_brand_beside_theme_btn(self):
        html = (self.STATIC / "index.html").read_text(encoding="utf-8")
        brand = re.search(r'<div class="brand">([\s\S]*?)</div>', html)
        self.assertIsNotNone(brand)
        brand_html = brand.group(1)
        lang_btn = re.search(r'<button\b[^>]*id="lang-btn"[^>]*>([\s\S]*?)</button>', brand_html)
        theme_btn = re.search(r'<button\b[^>]*id="theme-btn"[^>]*>([\s\S]*?)</button>', brand_html)
        self.assertIsNotNone(lang_btn)
        self.assertIsNotNone(theme_btn)
        lang_tag = lang_btn.group(0)
        self.assertIn('class="icon-btn"', lang_tag)
        self.assertIn('data-action="lang"', lang_tag)
        self.assertIn('data-t-aria="nav.lang_label"', lang_tag)
        self.assertIn('data-t-title="nav.lang_label"', lang_tag)
        self.assertIn("<svg", lang_btn.group(1))
        lang_text = re.sub(r"<svg[\s\S]*?</svg>", "", lang_btn.group(1)).strip()
        self.assertEqual(lang_text, "")
        self.assertIsNone(re.search(r'class="nav-btn"[^>]*data-action="lang"', html))
        en = json.loads((self.STATIC / "i18n" / "en.json").read_text(encoding="utf-8"))
        ar = json.loads((self.STATIC / "i18n" / "ar.json").read_text(encoding="utf-8"))
        self.assertEqual(en["nav.lang_label"], "Switch to Arabic")
        self.assertEqual(ar["nav.lang_label"], "التبديل إلى الإنجليزية")


class MachineCheckTests(unittest.TestCase):
    def test_docker_probe(self):
        from unittest import mock
        res = cli._Results()
        with mock.patch.object(cli.shutil, "which", return_value=None):
            cli._check_docker(res)
        self.assertEqual((res[-1]["level"], res[-1]["check"]), ("INFO", "docker"))
        self.assertTrue(res[-1]["url"].startswith("https://"))
        ran = mock.Mock(returncode=0, stdout="29.1.0\n")
        with mock.patch.object(cli.shutil, "which", return_value="docker.exe"), \
             mock.patch.object(cli.subprocess, "run", return_value=ran) as run:
            cli._check_docker(res)
        self.assertEqual((res[-1]["level"], res[-1]["text"]), ("OK", "docker engine 29.1.0 running"))
        self.assertEqual(run.call_args[0][0][:2], ["docker.exe", "info"])
        stopped = mock.Mock(returncode=1, stdout="")
        with mock.patch.object(cli.shutil, "which", return_value="docker.exe"), \
             mock.patch.object(cli.subprocess, "run", return_value=stopped):
            cli._check_docker(res)
        self.assertEqual(res[-1]["level"], "WARN")

    def test_agent_found_on_path_when_default_is_missing(self):
        from unittest import mock
        missing = str(Path(tempfile.gettempdir()) / "no-such-agy.exe")
        with mock.patch.object(cli, "DEFAULT_AGENT", missing), \
             mock.patch.object(cli.shutil, "which", return_value=r"C:\Tools\agy.exe"):
            self.assertEqual(cli.resolve_agent(missing), r"C:\Tools\agy.exe")
            self.assertEqual(cli.resolve_agent(r"D:\custom\agy.exe"), r"D:\custom\agy.exe")
        with mock.patch.object(cli, "DEFAULT_AGENT", missing), mock.patch.object(cli.shutil, "which", return_value=None):
            self.assertEqual(cli.resolve_agent(missing), missing)


class NeutralityTests(unittest.TestCase):
    def test_ui_code_is_project_neutral(self):
        """Stack names live in foreman_ui/stacks.toml only; everything else stays project-neutral."""
        ui = TOOL_HOME / "foreman_ui"
        files = [TOOL_HOME / "foreman_ui.py", *ui.glob("*.py"), *(ui / "static").glob("*.*")]
        self.assertGreater(len(files), 6)
        for path in files:
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"(?i)pnpm|turbo\.json|husky|[A-Z]:\\Users\\", text),
                              f"project-specific text in {path.name}")


class GuideViewTests(unittest.TestCase):
    STATIC = TOOL_HOME / "foreman_ui" / "static"

    def _guide_html(self) -> str:
        html = (self.STATIC / "index.html").read_text(encoding="utf-8")
        m = re.search(r'<main id="view-guide"[^>]*>([\s\S]*?)</main>', html)
        self.assertIsNotNone(m, "#view-guide missing from index.html")
        return m.group(1)

    def test_guide_view_has_required_sections(self):
        guide = self._guide_html()
        for name in ("hero", "philosophy", "loop", "reading", "first-task", "glossary", "footer"):
            self.assertIn(f'id="guide-{name}"', guide)
            self.assertIn(f'data-guide-section="{name}"', guide)
        self.assertEqual(len(re.findall(r'class="guide-role(?:\s|")', guide)), 3)
        self.assertEqual(len(re.findall(r'class="guide-phil-card(?:\s|")', guide)), 3)
        self.assertEqual(len(re.findall(r'class="guide-flow-step(?:\s|")', guide)), 6)
        self.assertEqual(len(re.findall(r'class="guide-callout(?:\s|")', guide)), 4)
        self.assertEqual(len(re.findall(r'class="guide-step(?:\s|")', guide)), 5)
        terms = len(re.findall(r'class="guide-term-chip(?:\s|")', guide))
        self.assertTrue(6 <= terms <= 8, f"expected 6-8 glossary terms, got {terms}")
        self.assertIn('href="#settings"', guide)
        self.assertIn('id="guide-readme-link"', guide)
        self.assertIn("<svg", guide)
        self.assertNotIn("<img", guide)
        self.assertNotIn("style=", guide)

    def test_guide_keys_exist_in_both_catalogs(self):
        guide = self._guide_html()
        used = set(re.findall(r'data-t(?:-(?:aria|title))?="(guide\.[^"]+)"', guide))
        self.assertGreater(len(used), 20)
        en = json.loads((self.STATIC / "i18n" / "en.json").read_text(encoding="utf-8"))
        ar = json.loads((self.STATIC / "i18n" / "ar.json").read_text(encoding="utf-8"))
        en_guide = {k for k in en if k.startswith("guide.")}
        ar_guide = {k for k in ar if k.startswith("guide.")}
        self.assertEqual(en_guide, ar_guide)
        self.assertEqual(sorted(used - en_guide), [])
        self.assertEqual(sorted(used - ar_guide), [])
        for key in used:
            self.assertTrue(en[key].strip(), key)
            self.assertTrue(ar[key].strip(), key)

    def test_guide_css_animations_and_rtl(self):
        css = (self.STATIC / "app.css").read_text(encoding="utf-8")
        self.assertIn("@keyframes guide-rise", css)
        self.assertIn("#view-guide:not([hidden]) .guide-anim", css)
        self.assertRegex(
            css,
            r"@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{[^}]*#view-guide:not\(\[hidden\]\)",
        )
        self.assertIn("margin-inline: auto", css)
        self.assertIn('[dir="rtl"] .guide-flow-arrow', css)

    def test_no_innerhtml_in_ui_js(self):
        js = (self.STATIC / "app.js").read_text(encoding="utf-8")
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML"):
            self.assertNotIn(forbidden, js)

    def test_past_tasks_expander_and_i18n(self):
        html = (self.STATIC / "index.html").read_text(encoding="utf-8")
        js = (self.STATIC / "app.js").read_text(encoding="utf-8")
        en = json.loads((self.STATIC / "i18n" / "en.json").read_text(encoding="utf-8"))
        ar = json.loads((self.STATIC / "i18n" / "ar.json").read_text(encoding="utf-8"))
        self.assertIn('id="room-past-tasks-panel"', html)
        self.assertIn('id="room-past-tasks"', html)
        self.assertIn("past-task-head", js)
        self.assertIn("/api/task-timeline?project=", js)
        self.assertIn("aria-expanded", js)
        for key in ("tl.title", "tl.empty", "tl.open_review", "tl.round"):
            self.assertIn(key, en)
            self.assertIn(key, ar)


class AboutViewTests(unittest.TestCase):
    STATIC = TOOL_HOME / "foreman_ui" / "static"

    def _about_html(self) -> str:
        html = (self.STATIC / "index.html").read_text(encoding="utf-8")
        m = re.search(r'<main id="view-about"[^>]*>([\s\S]*?)</main>', html)
        self.assertIsNotNone(m, "#view-about missing from index.html")
        return m.group(1)

    def test_about_view_preserves_hero_and_stats_first_and_second(self):
        about = self._about_html()
        hero = re.search(r'<section class="about-hero">([\s\S]*?)</section>', about)
        stats = re.search(r'<div class="stats">([\s\S]*?)</div>\s*<section', about)
        self.assertIsNotNone(hero)
        self.assertIsNotNone(stats)
        self.assertLess(hero.start(), stats.start())
        first_tag = re.search(r"<(section|div)\b[^>]*>", about)
        self.assertIsNotNone(first_tag)
        self.assertIn('class="about-hero"', first_tag.group(0))
        after_hero = about[hero.end():].lstrip()
        second_tag = re.match(r"<(section|div)\b[^>]*>", after_hero)
        self.assertIsNotNone(second_tag)
        self.assertIn('class="stats"', second_tag.group(0))
        for marker in ('id="about-version"', 'id="about-released"', 'data-t="about.tagline"', 'data-t="about.mit"', 'data-t="about.windows"'):
            self.assertIn(marker, hero.group(1))
        for marker in ('data-t="about.deps"', 'data-t="about.network"', 'data-t="about.agents"', ">0<", ">2<"):
            self.assertIn(marker, stats.group(1))

    def test_about_view_has_rights_changelog_and_thanks_in_order(self):
        about = self._about_html()
        stats_end = about.index('<div class="stats">')
        rights = about.index('id="about-rights"')
        changelog = about.index('id="about-changelog"')
        thanks = about.index('id="about-thanks"')
        self.assertTrue(stats_end < rights < changelog < thanks)
        self.assertNotIn("about-grid", about)
        self.assertNotIn('class="flow"', about)
        self.assertIn('id="about-legal"', about)
        self.assertIn('class="about-rights-list"', about)
        self.assertIn('class="about-privacy"', about)
        self.assertIn('id="changelog"', about)
        thanks_html = about[thanks:]
        self.assertIn("<svg", thanks_html)
        self.assertIn('class="about-credits-list"', thanks_html)
        self.assertNotIn("<img", about)
        self.assertNotIn("http://", about)
        self.assertNotIn("https://", about)
        self.assertNotIn("style=", about)

    def test_about_keys_exist_in_both_catalogs(self):
        about = self._about_html()
        js = (self.STATIC / "app.js").read_text(encoding="utf-8")
        used = set(re.findall(r'data-t(?:-(?:aria|title))?="(about\.[^"]+)"', about))
        used |= set(re.findall(r'\bt\("(about\.[a-z0-9_]+)"', js))
        used |= {f"about.cat_{cat}" for cat in ("added", "changed", "fixed", "security")}
        used |= {"about.machine"}   # also used in #view-start
        en = json.loads((self.STATIC / "i18n" / "en.json").read_text(encoding="utf-8"))
        ar = json.loads((self.STATIC / "i18n" / "ar.json").read_text(encoding="utf-8"))
        en_about = {k for k in en if k.startswith("about.")}
        ar_about = {k for k in ar if k.startswith("about.")}
        self.assertEqual(en_about, ar_about)
        self.assertEqual(sorted(used - en_about), [])
        self.assertEqual(sorted(used - ar_about), [])
        for key in en_about:
            self.assertEqual(set(re.findall(r"\{(\w+)\}", en[key])), set(re.findall(r"\{(\w+)\}", ar[key])), key)
            self.assertTrue(en[key].strip(), key)
            self.assertTrue(ar[key].strip(), key)

    def test_about_css_single_column_rtl_and_themes(self):
        css = (self.STATIC / "app.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"#view-about\s*\{[^}]*max-width:\s*720px")
        self.assertRegex(css, r"#view-about\s*\{[^}]*margin-inline:\s*auto")
        self.assertNotIn(".about-grid", css)
        for prop in ("padding-inline-start", "border-inline-start", "inset-inline-start"):
            self.assertIn(prop, css)
        for cls in (".about-cat-added", ".about-cat-changed", ".about-cat-fixed", ".about-cat-security"):
            self.assertIn(cls, css)
        for token in ("--about-rail-line", "--about-dot-ring", "--about-sec", "--about-sec-bg"):
            self.assertGreaterEqual(css.count(token), 3, token)

    def test_about_js_groups_collapses_and_avoids_innerhtml(self):
        js = (self.STATIC / "app.js").read_text(encoding="utf-8")
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML"):
            self.assertNotIn(forbidden, js)
        self.assertIn("/api/about", js)
        self.assertIn("CHANGELOG_COLLAPSE_LIMIT = 6", js)
        self.assertIn("about.show_all", js)
        self.assertIn("about.show_less", js)
        self.assertIn("if (aboutMachine)", js)


if __name__ == "__main__":
    unittest.main()


class StaticScriptTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_ui_scripts_parse(self):
        """A syntax error in a UI script leaves the whole page blank."""
        import subprocess
        scripts = sorted((TOOL_HOME / "foreman_ui" / "static").rglob("*.js"))
        self.assertTrue(scripts)
        for path in scripts:
            r = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, f"{path.name}: {r.stderr[-600:]}")
