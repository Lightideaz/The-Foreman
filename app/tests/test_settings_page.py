"""Tests for the Settings page, update banner, settings_store and API routes."""
import http.client
import json
import re
import tempfile
import threading
import unittest
from pathlib import Path

from helpers import TOOL_HOME  # noqa: F401 - puts app/ on sys.path

from connect_room import __version__
from foreman_ui import server, settings_store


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
            {"updates": {"mode": "auto", "check_hours": 24}},
        )

        self.foreman_dir.mkdir(parents=True, exist_ok=True)
        settings_path = self.foreman_dir / "settings.json"

        settings_path.write_text("{not valid json", encoding="utf-8")
        self.assertEqual(
            settings_store.load(self.home),
            {"updates": {"mode": "auto", "check_hours": 24}},
        )

        settings_path.write_text("[]", encoding="utf-8")
        self.assertEqual(
            settings_store.load(self.home),
            {"updates": {"mode": "auto", "check_hours": 24}},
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

    def test_save_validation_and_bounds(self):
        saved_min = settings_store.save(self.home, "manual", 1)
        self.assertEqual(saved_min, {"updates": {"mode": "manual", "check_hours": 1}})
        self.assertEqual(settings_store.load(self.home), saved_min)

        saved_max = settings_store.save(self.home, "auto", 168)
        self.assertEqual(saved_max, {"updates": {"mode": "auto", "check_hours": 168}})
        self.assertEqual(settings_store.load(self.home), saved_max)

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

        # Failed saves must not overwrite the previously saved valid settings.
        self.assertEqual(settings_store.load(self.home), saved_max)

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
        }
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
        self.assertEqual(json.loads(body), {"updates": {"mode": "auto", "check_hours": 24}})

        settings_path = self.home / ".foreman" / "settings.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(
            json.dumps({"other": "keep", "updates": {"mode": "auto", "check_hours": 24, "extra": 7}}),
            encoding="utf-8",
        )

        payload = {"updates": {"mode": "manual", "check_hours": 12}}
        r1, b1 = self.request("PUT", "/api/settings", body=payload)
        r2, b2 = self.request("PUT", "/api/settings", body=payload)
        self.assertEqual(r1.status, 200)
        self.assertEqual(r2.status, 200)
        expected = {"other": "keep", "updates": {"mode": "manual", "check_hours": 12, "extra": 7}}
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

        for token in (
            '"/api/settings"',
            '"/api/update-status"',
            '"PUT"',
            "python app/room.py update",
            "localStorage",
            '"installed"',
            '"failed"',
            '"rolled_back"',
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
            "settings.current_version",
            "settings.last_check",
            "settings.save",
            "settings.saved_chip",
            "settings.saved_state",
            "updates.banner_available",
            "updates.banner_installed",
            "updates.dismiss",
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
