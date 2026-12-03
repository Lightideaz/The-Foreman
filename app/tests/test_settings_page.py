"""Tests for the Settings page, update banner, settings_store, project settings and API routes."""
import http.client
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from helpers import TOOL_HOME, make_room  # noqa: F401 - puts app/ on sys.path

from connect_room import __version__, config, lock
from foreman_ui import commands, server, settings_store


DEFAULT_SETTINGS = {
    "updates": {"mode": "auto", "check_hours": 24},
    "notifications": {"enabled": True},
    "usage": {"alert_tokens_5h": 0, "alert_tokens_7d": 0},
    "ui": {"sounds": False, "window": "app"},
}


class SettingsStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.home = Path(self._tmp.name)
        self.foreman_dir = self.home / ".foreman"

    def tearDown(self):
        self._tmp.cleanup()

    def test_defaults_when_missing_or_corrupt(self):
        self.assertEqual(
            settings_store.load(self.home),
            DEFAULT_SETTINGS,
        )

        self.foreman_dir.mkdir(parents=True, exist_ok=True)
        settings_path = self.foreman_dir / "settings.json"

        settings_path.write_text("{not valid json", encoding="utf-8")
        self.assertEqual(
            settings_store.load(self.home),
            DEFAULT_SETTINGS,
        )

        settings_path.write_text("[]", encoding="utf-8")
        self.assertEqual(
            settings_store.load(self.home),
            DEFAULT_SETTINGS,
        )

        for bad_updates in (
            "bad",
            {"mode": "weekly", "check_hours": 12},
            {"mode": "manual", "check_hours": 0},
            {"mode": "manual", "check_hours": 169},
            {"mode": "manual", "check_hours": True},
            {"mode": "manual", "check_hours": "12"},
            {"mode": "manual", "check_hours": 12.5},
        ):
            settings_path.write_text(json.dumps({"updates": bad_updates}), encoding="utf-8")
            loaded = settings_store.load(self.home)
            self.assertIn(loaded["updates"]["mode"], ("auto", "manual"))
            if isinstance(bad_updates, dict) and bad_updates.get("mode") == "manual":
                self.assertEqual(loaded["updates"], {"mode": "manual", "check_hours": 24})
            else:
                expected_hours = 12 if isinstance(bad_updates, dict) and bad_updates.get("check_hours") == 12 else 24
                self.assertEqual(loaded["updates"], {"mode": "auto", "check_hours": expected_hours})
            self.assertEqual(loaded["notifications"], {"enabled": True})
            self.assertEqual(loaded["usage"], {"alert_tokens_5h": 0, "alert_tokens_7d": 0})
            self.assertEqual(loaded["ui"], {"sounds": False, "window": "app"})

        settings_path.write_text(json.dumps({"ui": {"sounds": "yes"}}), encoding="utf-8")
        self.assertEqual(settings_store.load(self.home)["ui"], {"sounds": False, "window": "app"})
        settings_path.write_text(json.dumps({"ui": {"sounds": 1}}), encoding="utf-8")
        self.assertEqual(settings_store.load(self.home)["ui"], {"sounds": False, "window": "app"})
        for bad_window in ("tab", 123, None, True, ""):
            settings_path.write_text(json.dumps({"ui": {"window": bad_window}}), encoding="utf-8")
            self.assertEqual(settings_store.load(self.home)["ui"], {"sounds": False, "window": "app"})

    def test_save_validation_and_bounds(self):
        saved_min = settings_store.save(self.home, "manual", 1)
        expected_min = {
            "updates": {"mode": "manual", "check_hours": 1},
            "notifications": {"enabled": True},
            "usage": {"alert_tokens_5h": 0, "alert_tokens_7d": 0},
            "ui": {"sounds": False, "window": "app"},
        }
        self.assertEqual(saved_min, expected_min)
        self.assertEqual(settings_store.load(self.home), saved_min)

        saved_max = settings_store.save(self.home, "auto", 168)
        expected_max = {
            "updates": {"mode": "auto", "check_hours": 168},
            "notifications": {"enabled": True},
            "usage": {"alert_tokens_5h": 0, "alert_tokens_7d": 0},
            "ui": {"sounds": False, "window": "app"},
        }
        self.assertEqual(saved_max, expected_max)

        # Test notifications, usage alert, and ui settings saving
        saved_custom = settings_store.save(
            self.home,
            notifications_enabled=False,
            alert_tokens_5h=5000,
            alert_tokens_7d=25000,
            ui={"sounds": True, "window": "browser"},
        )
        self.assertFalse(saved_custom["notifications"]["enabled"])
        self.assertEqual(saved_custom["usage"]["alert_tokens_5h"], 5000)
        self.assertEqual(saved_custom["usage"]["alert_tokens_7d"], 25000)
        self.assertTrue(saved_custom["ui"]["sounds"])
        self.assertEqual(saved_custom["ui"]["window"], "browser")
        self.assertEqual(settings_store.load(self.home)["ui"], {"sounds": True, "window": "browser"})

        # Partial ui update preserves sibling keys
        saved_partial = settings_store.save(self.home, ui={"window": "app"})
        self.assertEqual(saved_partial["ui"], {"sounds": True, "window": "app"})
        saved_custom = settings_store.save(self.home, ui={"window": "browser"})
        self.assertEqual(saved_custom["ui"], {"sounds": True, "window": "browser"})

        leftovers = [p.name for p in self.foreman_dir.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

        for bad_mode, bad_hours in (
            ("weekly", 24),
            (None, 24),
            (123, 24),
            ("auto", 0),
            ("auto", -1),
            ("auto", 169),
            ("auto", True),
            ("auto", 12.5),
            ("auto", "24"),
            ("auto", None),
        ):
            with self.assertRaises(ValueError, msg=(bad_mode, bad_hours)):
                settings_store.save(self.home, bad_mode, bad_hours)

        with self.assertRaises(ValueError):
            settings_store.save(self.home, notifications_enabled="yes")
        with self.assertRaises(ValueError):
            settings_store.save(self.home, alert_tokens_5h=-1)
        with self.assertRaises(ValueError):
            settings_store.save(self.home, alert_tokens_5h="bad")
        with self.assertRaises(ValueError):
            settings_store.save(self.home, alert_tokens_7d=-5)
        for bad_ui in (
            "yes",
            {"sounds": "yes"},
            {"sounds": 1},
            {"sounds": 0},
            {"sounds": None},
            {"window": "tab"},
            {"window": ""},
            {"window": 1},
            {"window": True},
            {"window": None},
        ):
            with self.assertRaises(ValueError, msg=bad_ui):
                settings_store.save(self.home, ui=bad_ui)

        # Failed saves must not overwrite the previously saved valid settings.
        self.assertEqual(settings_store.load(self.home), saved_custom)

    def test_unknown_keys_kept_on_save(self):
        self.foreman_dir.mkdir(parents=True, exist_ok=True)
        settings_path = self.foreman_dir / "settings.json"
        settings_path.write_text(
            json.dumps(
                {
                    "profile": "work",
                    "telemetry": {"enabled": False},
                    "updates": {"mode": "auto", "check_hours": 24, "channel": "stable"},
                }
            ),
            encoding="utf-8",
        )

        saved = settings_store.save(self.home, "manual", 48)
        expected = {
            "profile": "work",
            "telemetry": {"enabled": False},
            "updates": {"mode": "manual", "check_hours": 48, "channel": "stable"},
            "notifications": {"enabled": True},
            "usage": {"alert_tokens_5h": 0, "alert_tokens_7d": 0},
            "ui": {"sounds": False, "window": "app"},
        }
        self.assertEqual(saved, expected)
        self.assertEqual(settings_store.load(self.home), expected)
        self.assertEqual(saved, expected)
        self.assertEqual(settings_store.load(self.home), expected)

    def test_update_status_missing_and_present(self):
        self.assertIsNone(settings_store.update_status(self.home))

        self.foreman_dir.mkdir(parents=True, exist_ok=True)
        status_path = self.foreman_dir / "update-status.json"

        status_path.write_text("not json", encoding="utf-8")
        self.assertIsNone(settings_store.update_status(self.home))

        status_path.write_text("[1, 2]", encoding="utf-8")
        self.assertIsNone(settings_store.update_status(self.home))

        payload = {
            "checked_at": "2026-11-28T10:00:00+00:00",
            "current": "1.4.0",
            "latest": "1.4.1",
            "available": True,
            "state": "idle",
            "message": "",
        }
        status_path.write_text(json.dumps(payload), encoding="utf-8")
        self.assertEqual(settings_store.update_status(self.home), payload)


class SettingsApiTests(unittest.TestCase):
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

    def make_project(self, name="demo"):
        work = Path(tempfile.mkdtemp(dir=self.root))
        repo = work / "repo"
        repo.mkdir()
        room = make_room(work, repo)
        toml_path = room / "room.toml"
        text = toml_path.read_text(encoding="utf-8")
        toml_path.write_text(
            text.replace('mode = "accept-edits"', 'mode = "accept-edits"\nmodel = "" # keep model comment'),
            encoding="utf-8",
        )
        dest = self.rooms / name
        shutil.move(str(room), str(dest))
        return dest

    def request(self, method, path, body=None, headers=None, token_header=True):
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

    def test_api_token_required_and_guards(self):
        for method, path, body in (
            ("GET", "/api/settings", None),
            ("PUT", "/api/settings", {"updates": {"mode": "manual", "check_hours": 12}}),
            ("GET", "/api/update-status", None),
            ("GET", "/api/models", None),
            ("GET", "/api/project-settings?project=demo", None),
            ("PUT", "/api/project-settings", {"project": "demo", "settings": {"policy.max_rounds": 4}}),
        ):
            r, payload = self.request(method, path, body=body, token_header=False)
            self.assertEqual((r.status, payload), (403, b""), (method, path))

            r, _ = self.request(method, path, body=body, headers={"X-Foreman-Token": "wrong-token"}, token_header=False)
            self.assertEqual(r.status, 403, (method, path))

        r, _ = self.request(
            "PUT",
            "/api/settings",
            body={"updates": {"mode": "manual", "check_hours": 12}},
            headers={"Origin": "http://evil.example"},
        )
        self.assertEqual(r.status, 403)

        r, _ = self.request("OPTIONS", "/api/settings", token_header=False)
        self.assertEqual(r.status, 405)

        self.assertEqual(
            server.check_request(
                "PUT",
                "/api/settings",
                None,
                {"host": "127.0.0.1:5555", "origin": None, "sec-fetch-site": None,
                 "content-type": "text/plain", "x-foreman-token": "t"},
                "t",
                5555,
            ),
            "PUT needs application/json",
        )
        self.assertEqual(
            server.check_request(
                "PUT",
                "/",
                "t",
                {"host": "127.0.0.1:5555", "origin": None, "sec-fetch-site": None,
                 "content-type": "application/json", "x-foreman-token": None},
                "t",
                5555,
            ),
            "method not allowed",
        )

    def test_get_and_put_settings_round_trip_and_idempotency(self):
        r, body = self.request("GET", "/api/settings")
        self.assertEqual(r.status, 200)
        self.assertEqual(json.loads(body), DEFAULT_SETTINGS)

        settings_path = self.home / ".foreman" / "settings.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(
            json.dumps({"other": "keep", "updates": {"mode": "auto", "check_hours": 24, "extra": 7}}),
            encoding="utf-8",
        )

        payload = {
            "updates": {"mode": "manual", "check_hours": 12},
            "notifications": {"enabled": False},
            "usage": {"alert_tokens_5h": 1000, "alert_tokens_7d": 5000},
            "ui": {"sounds": True, "window": "browser"},
        }
        r1, b1 = self.request("PUT", "/api/settings", body=payload)
        r2, b2 = self.request("PUT", "/api/settings", body=payload)
        self.assertEqual(r1.status, 200)
        self.assertEqual(r2.status, 200)
        expected = {
            "other": "keep",
            "updates": {"mode": "manual", "check_hours": 12, "extra": 7},
            "notifications": {"enabled": False},
            "usage": {"alert_tokens_5h": 1000, "alert_tokens_7d": 5000},
            "ui": {"sounds": True, "window": "browser"},
        }
        self.assertEqual(json.loads(b1), expected)
        self.assertEqual(json.loads(b2), expected)

        r, body = self.request("GET", "/api/settings")
        self.assertEqual((r.status, json.loads(body)), (200, expected))

        for bad in (
            {},
            {"updates": "bad"},
            {"updates": {"mode": "weekly", "check_hours": 12}},
            {"updates": {"mode": "manual", "check_hours": 0}},
            {"updates": {"mode": "manual", "check_hours": 169}},
            {"updates": {"mode": "manual", "check_hours": True}},
            {"notifications": "bad"},
            {"notifications": {"enabled": "yes"}},
            {"usage": "bad"},
            {"usage": {"alert_tokens_5h": -1}},
            {"usage": {"alert_tokens_7d": "nope"}},
            {"ui": "bad"},
            {"ui": {"sounds": "yes"}},
            {"ui": {"sounds": 1}},
            {"ui": {"window": "tab"}},
            {"ui": {"window": ""}},
            {"ui": {"window": 1}},
            {"ui": {"window": None}},
        ):
            r, _ = self.request("PUT", "/api/settings", body=bad)
            self.assertEqual(r.status, 400, bad)

    def test_update_status_endpoint_missing_and_present(self):
        r, body = self.request("GET", "/api/update-status")
        self.assertEqual(r.status, 200)
        self.assertEqual(json.loads(body), {"status": None, "current": __version__})

        status_path = self.home / ".foreman" / "update-status.json"
        status_path.parent.mkdir(parents=True, exist_ok=True)
        sample = {
            "checked_at": "2026-11-28T12:00:00+00:00",
            "current": "1.4.0",
            "latest": "1.4.1",
            "available": True,
            "state": "idle",
            "message": "",
        }
        status_path.write_text(json.dumps(sample), encoding="utf-8")

        r, body = self.request("GET", "/api/update-status")
        self.assertEqual(r.status, 200)
        self.assertEqual(json.loads(body), {"status": sample, "current": __version__})

    def test_project_settings_get_and_put_round_trip(self):
        room_dir = self.make_project("demo")

        for bad_q in ("", "nope", "../x"):
            r, _ = self.request("GET", f"/api/project-settings?project={bad_q}")
            self.assertEqual(r.status, 400, bad_q)

        r, body = self.request("GET", "/api/project-settings?project=demo")
        self.assertEqual(r.status, 200)
        data = json.loads(body)
        self.assertEqual(data["project"], "demo")
        self.assertFalse(data["running"])
        self.assertEqual(data["settings"], {
            "agent.model": "",
            "agent.fallback_model": "",
            "agent.ladder": [],
            "agent.effort": "",
            "agent.timeout_minutes": 1,
            "policy.max_rounds": 3,
            "verify.room_run": "after_round",
            "verify.inner_loop": 0,
            "verify.review_pass": False,
            "policy.shadow": [],
            "policy.protected_paths": ["docs/"],
            "policy.auto_accept": False,
        })

        updated_payload = {
            "project": "demo",
            "settings": {
                "agent.model": "gemini-2.5-pro",
                "agent.fallback_model": "gemini-2.5-flash",
                "agent.ladder": ["gemini-2.5-flash", "gemini-2.5-pro"],
                "agent.effort": "high",
                "agent.timeout_minutes": 30,
                "policy.max_rounds": 5,
                "verify.room_run": "after_review",
                "verify.inner_loop": 0,
                "verify.review_pass": True,
                "policy.shadow": ["inner_loop", "review_pass"],
                "policy.protected_paths": ["src/db/", "infra/"],
                "policy.auto_accept": False,
            },
        }
        r, body = self.request("PUT", "/api/project-settings", body=updated_payload)
        self.assertEqual(r.status, 200, body)
        self.assertEqual(json.loads(body)["settings"], updated_payload["settings"])

        toml_text = (room_dir / "room.toml").read_text(encoding="utf-8")
        self.assertIn("# keep model comment", toml_text)
        self.assertTrue((room_dir / "room.toml.bak").is_file())

        r, body = self.request("GET", "/api/project-settings?project=demo")
        self.assertEqual((r.status, json.loads(body)["settings"]), (200, updated_payload["settings"]))

        before_bad = (room_dir / "room.toml").read_bytes()
        for bad in (
            {"project": "demo", "settings": {}},
            {"project": "demo", "settings": {"project.repo": "C:/other"}},
            {"project": "demo", "settings": {"policy.max_rounds": 0}},
            {"project": "demo", "settings": {"policy.max_rounds": True}},
            {"project": "demo", "settings": {"agent.timeout_minutes": -1}},
            {"project": "demo", "settings": {"agent.effort": "turbo"}},
            {"project": "demo", "settings": {"verify.room_run": "always"}},
            {"project": "demo", "settings": {"verify.inner_loop": 2}},  # container.image is empty
            {"project": "demo", "settings": {"verify.inner_loop": 6}},
            {"project": "demo", "settings": {"verify.review_pass": "yes"}},
            {"project": "demo", "settings": {"policy.shadow": ["bogus"]}},
            {"project": "demo", "settings": {"policy.protected_paths": ["../outside"]}},
            {"project": "demo", "settings": {"agent.model": "bad model"}},
        ):
            r, _ = self.request("PUT", "/api/project-settings", body=bad)
            self.assertEqual(r.status, 400, bad)
            self.assertEqual((room_dir / "room.toml").read_bytes(), before_bad, bad)

    def test_project_settings_refuses_while_round_is_running(self):
        room_dir = self.make_project("demo")
        before = (room_dir / "room.toml").read_bytes()

        lock.acquire(room_dir, "dispatch T-0001")
        try:
            r, body = self.request("GET", "/api/project-settings?project=demo")
            self.assertEqual(r.status, 200)
            self.assertTrue(json.loads(body)["running"])

            r, body = self.request("PUT", "/api/project-settings", body={
                "project": "demo",
                "settings": {"policy.max_rounds": 7},
            })
            self.assertEqual(r.status, 400)
            self.assertIn("running", json.loads(body)["error"].lower())
            self.assertEqual((room_dir / "room.toml").read_bytes(), before)
        finally:
            lock.release(room_dir)

        # Stale lock (dead PID) must not block edits
        (room_dir / lock.LOCK_NAME).write_text(
            json.dumps({"pid": 99999999, "command": "dispatch T-0001", "started_at": "2026-01-01T00:00:00+00:00",
                        "image": "python.exe"}),
            encoding="utf-8",
        )
        r, body = self.request("PUT", "/api/project-settings", body={
            "project": "demo",
            "settings": {"policy.max_rounds": 4},
        })
        self.assertEqual(r.status, 200, body)
        self.assertEqual(config.load_room_config(room_dir / "room.toml")["policy"]["max_rounds"], 4)

        # Live dispatcher PID in state.json also blocks edits
        state_path = room_dir / "state.json"
        st = json.loads(state_path.read_text(encoding="utf-8"))
        st["running"] = {"task": "T-0001", "round": 1, "dispatcher_pid": os.getpid(),
                         "dispatcher_image": sys.executable, "agent_pid": None, "agent_image": None}
        state_path.write_text(json.dumps(st), encoding="utf-8")
        r, _ = self.request("PUT", "/api/project-settings", body={
            "project": "demo",
            "settings": {"policy.max_rounds": 8},
        })
        self.assertEqual(r.status, 400)

    def test_models_endpoint_and_parser(self):
        self.assertEqual(
            commands.parse_models_output(
                "\x1b[1mAvailable models:\x1b[0m\n"
                "ID                 Name\n"
                "----------------   ----------------\n"
                "gemini-2.5-pro     Gemini 2.5 Pro\n"
                "gemini-2.5-flash   Gemini 2.5 Flash\n"
                "- claude-sonnet-4  Claude Sonnet\n"
            ),
            ["gemini-2.5-pro", "gemini-2.5-flash", "claude-sonnet-4"],
        )
        self.assertEqual(
            commands.parse_models_output('[{"id": "m-1"}, {"name": "m-2"}, {"id": "m-1"}]'),
            ["m-1", "m-2"],
        )

        with mock.patch.object(commands.room_cli, "resolve_agent", return_value=sys.executable), \
             mock.patch.object(commands, "run", return_value=(0, "gemini-2.5-pro\ngemini-2.5-flash\n", "")) as mrun:
            res = commands.agy_models()
        self.assertEqual(res, {"ok": True, "models": ["gemini-2.5-pro", "gemini-2.5-flash"], "error": ""})
        self.assertEqual(mrun.call_args.kwargs.get("timeout"), 30)

        with mock.patch.object(server, "agy_models", return_value={"ok": True, "models": ["m-a", "m-b"], "error": ""}):
            r, body = self.request("GET", "/api/models")
        self.assertEqual((r.status, json.loads(body)), (200, {"ok": True, "models": ["m-a", "m-b"], "error": ""}))

        with mock.patch.object(server, "agy_models", return_value={"ok": False, "models": [], "error": "timed out"}):
            r, body = self.request("GET", "/api/models")
        self.assertEqual((r.status, json.loads(body)), (200, {"ok": False, "models": [], "error": "timed out"}))


class SettingsUiAndI18nTests(unittest.TestCase):
    STATIC = TOOL_HOME / "foreman_ui" / "static"

    def test_settings_page_and_banner_markup_and_script(self):
        html = (self.STATIC / "index.html").read_text(encoding="utf-8")
        js = (self.STATIC / "app.js").read_text(encoding="utf-8")

        reports_pos = html.index('data-view="reports"')
        settings_pos = html.index('data-view="settings"')
        start_pos = html.index('data-view="start"')
        self.assertLess(reports_pos, settings_pos)
        self.assertLess(settings_pos, start_pos)

        self.assertIn('id="update-banner"', html)
        self.assertLess(html.index('id="update-banner"'), html.index('id="view-rooms"'))
        self.assertIn('id="view-settings"', html)
        self.assertIn('id="settings-mode-auto"', html)
        self.assertIn('id="settings-mode-manual"', html)
        self.assertIn('id="settings-check-hours"', html)
        self.assertIn('id="settings-current-version"', html)
        self.assertIn('id="settings-last-check"', html)
        self.assertIn('id="settings-save"', html)
        self.assertIn('id="settings-save-state"', html)
        self.assertIn('id="settings-notifications-enabled"', html)
        self.assertIn('id="settings-ui-sounds"', html)
        self.assertIn('id="settings-ui-window-app"', html)
        self.assertIn('id="settings-ui-window-browser"', html)
        self.assertIn('id="settings-alert-5h"', html)
        self.assertIn('id="settings-alert-7d"', html)
        self.assertIn('id="usage-banner"', html)
        self.assertIn('id="rp-usage-panel"', html)
        for ps_id in (
            'id="project-settings-panel"',
            'id="ps-project"',
            'id="ps-model-slot"',
            'id="ps-fallback-model-slot"',
            'id="ps-effort"',
            'id="ps-room-run"',
            'id="ps-timeout"',
            'id="ps-max-rounds"',
            'id="ps-inner-loop"',
            'id="ps-review-pass"',
            'id="ps-shadow-inner_loop"',
            'id="ps-shadow-lessons_auto"',
            'id="ps-shadow-review_pass"',
            'id="ps-protected-paths"',
            'id="ps-save"',
        ):
            self.assertIn(ps_id, html)

        for token in (
            '"/api/settings"',
            '"/api/update-status"',
            '"/api/models"',
            '"/api/project-settings"',
            '"/api/usage"',
            "renderUsageBanner",
            "renderUsageMeter",
            '"PUT"',
            "python app/room.py update",
            "localStorage",
            '"installed"',
            '"failed"',
            '"rolled_back"',
            "loadModelsOnce",
            "saveProjectSettings",
        ):
            self.assertIn(token, js)

    def test_i18n_keys_present_and_matched(self):
        en = json.loads((self.STATIC / "i18n" / "en.json").read_text(encoding="utf-8"))
        ar = json.loads((self.STATIC / "i18n" / "ar.json").read_text(encoding="utf-8"))
        self.assertEqual(set(en), set(ar))

        expected = {
            "nav.settings",
            "settings.title",
            "settings.updates_title",
            "settings.mode_auto",
            "settings.mode_manual",
            "settings.check_hours",
            "settings.notifications_title",
            "settings.notifications_enabled",
            "settings.ui_title",
            "settings.ui_sounds",
            "settings.ui_window_label",
            "settings.ui_window_app",
            "settings.ui_window_browser",
            "settings.ui_window_hint",
            "settings.usage_alerts_title",
            "settings.alert_5h",
            "settings.alert_7d",
            "usage.banner_alert",
            "usage.dismiss",
            "rp.usage_title",
            "rp.usage_5h_title",
            "rp.usage_7d_title",
            "settings.current_version",
            "settings.last_check",
            "settings.save",
            "settings.saved_chip",
            "settings.saved_state",
            "updates.banner_available",
            "updates.banner_installed",
            "updates.dismiss",
            "ps.title",
            "ps.project",
            "ps.model",
            "ps.fallback_model",
            "ps.effort",
            "ps.timeout_minutes",
            "ps.max_rounds",
            "ps.room_run",
            "ps.inner_loop",
            "ps.review_pass",
            "ps.shadow",
            "ps.protected_paths",
            "ps.saved_state",
        }
        self.assertTrue(expected <= set(en))
        self.assertEqual(
            en["settings.mode_auto"],
            "Automatic (recommended): install signed updates when no task is running",
        )
        self.assertEqual(en["settings.mode_manual"], "Manual: tell me, I install")
        self.assertEqual(en["updates.banner_available"], "Version {version} is available")
        self.assertEqual(en["updates.banner_installed"], "Updated to {version}")
        for key in expected:
            self.assertEqual(
                set(re.findall(r"\{(\w+)\}", en[key])),
                set(re.findall(r"\{(\w+)\}", ar[key])),
                key,
            )
            self.assertTrue(ar[key].strip(), key)


if __name__ == "__main__":
    unittest.main()
