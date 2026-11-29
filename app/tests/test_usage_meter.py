"""Tests for notify.py, usage_meter.py, and UI server round watcher notifications."""
import base64
import http.client
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from helpers import TOOL_HOME, make_room  # noqa: F401 - puts app/ on sys.path

from connect_room import proc
from foreman_ui import notify, server, settings_store, usage_meter


class NotifyTests(unittest.TestCase):
    """Tests for notify.toast Windows notifications."""

    def test_toast_encoded_arguments_and_powershell_call(self):
        with mock.patch("sys.platform", "win32"), mock.patch("subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")

            title = "Task T-0015 finished"
            body = "Verdict: READY_FOR_REVIEW & special <xml> 'quotes' $"

            notify.toast(title, body)

            mock_run.assert_called_once()
            cmd = mock_run.call_args[0][0]
            self.assertIsInstance(cmd, list)
            self.assertEqual(cmd[:3], ["powershell", "-NoProfile", "-Command"])

            # Verify title and body are NOT interpolated directly in the PowerShell script text
            script_text = cmd[3]
            self.assertNotIn(title, script_text)
            self.assertNotIn(body, script_text)
            self.assertIn("Windows.UI.Notifications.ToastNotificationManager", script_text)
            self.assertIn("Windows.Data.Xml.Dom.XmlDocument", script_text)

            # Trailing arguments must be base64-encoded title and body
            self.assertEqual(len(cmd), 6)
            encoded_title = cmd[4]
            encoded_body = cmd[5]

            decoded_title = base64.b64decode(encoded_title).decode("utf-8")
            decoded_body = base64.b64decode(encoded_body).decode("utf-8")
            self.assertEqual(decoded_title, title)
            self.assertEqual(decoded_body, body)

            # Check subprocess flags on Windows
            if os.name == "nt":
                kwargs = mock_run.call_args[1]
                self.assertEqual(kwargs.get("creationflags"), proc.no_window()["creationflags"])

    def test_toast_noop_off_windows(self):
        for non_win in ("linux", "darwin", "freebsd", "java"):
            with mock.patch("sys.platform", non_win), mock.patch("subprocess.run") as mock_run:
                notify.toast("Title", "Body")
                mock_run.assert_not_called()

    def test_toast_swallows_and_logs_exceptions(self):
        with mock.patch("sys.platform", "win32"):
            with mock.patch("subprocess.run", side_effect=subprocess.CalledProcessError(1, ["powershell"])):
                with self.assertLogs("foreman_ui.notify", level="WARNING") as log_cm:
                    notify.toast("Title", "Body")
                    self.assertTrue(any("Toast notification failed" in msg for msg in log_cm.output))

            with mock.patch("subprocess.run", side_effect=OSError("powershell not found")):
                with self.assertLogs("foreman_ui.notify", level="WARNING") as log_cm:
                    notify.toast("Title", "Body")
                    self.assertTrue(any("Toast notification failed" in msg for msg in log_cm.output))


class UsageMeterTests(unittest.TestCase):
    """Tests for usage_meter functions and calculations."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.rooms_dir = self.root / "rooms"
        self.rooms_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def test_parse_iso(self):
        # UTC Z suffix
        dt_z = usage_meter.parse_iso("2026-11-28T12:00:00Z")
        self.assertIsNotNone(dt_z)
        self.assertEqual(dt_z.year, 2026)
        self.assertEqual(dt_z.tzinfo, timezone.utc)

        # Offset +00:00
        dt_offset = usage_meter.parse_iso("2026-11-28T12:00:00+00:00")
        self.assertIsNotNone(dt_offset)
        self.assertEqual(dt_offset, dt_z)

        # Offset -05:00 converted to UTC
        dt_est = usage_meter.parse_iso("2026-11-28T07:00:00-05:00")
        self.assertIsNotNone(dt_est)
        self.assertEqual(dt_est, dt_z)

        # Naive assumed UTC
        dt_naive = usage_meter.parse_iso("2026-11-28T12:00:00")
        self.assertIsNotNone(dt_naive)
        self.assertEqual(dt_naive, dt_z)

        # Invalid strings and non-string values
        self.assertIsNone(usage_meter.parse_iso(""))
        self.assertIsNone(usage_meter.parse_iso("   "))
        self.assertIsNone(usage_meter.parse_iso("invalid-date"))
        self.assertIsNone(usage_meter.parse_iso(None))
        self.assertIsNone(usage_meter.parse_iso(123456))

    def test_extract_usages(self):
        # Main agent usage with total_tokens
        run1 = {
            "model": "model-a",
            "agent": {
                "usage": {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150}
            }
        }
        records1 = usage_meter.extract_usages(run1)
        self.assertEqual(records1, [("model-a", 150, 100, 50)])

        # Main agent fallback when total_tokens is missing
        run2 = {
            "agent": {
                "model": "model-b",
                "usage": {"input_tokens": 200, "output_tokens": 80}
            }
        }
        records2 = usage_meter.extract_usages(run2)
        self.assertEqual(records2, [("model-b", 280, 200, 80)])

        # Inner loop iterations with distinct models
        run3 = {
            "model": "model-main",
            "agent": {
                "usage": {"input_tokens": 1000, "output_tokens": 200, "total_tokens": 1200}
            },
            "inner_loop": {
                "iterations": [
                    {
                        "agent": {
                            "model": "model-fast",
                            "usage": {"input_tokens": 300, "output_tokens": 50, "total_tokens": 350}
                        }
                    },
                    {
                        "agent": {
                            # Inherits default_model when iteration model missing
                            "usage": {"input_tokens": 400, "output_tokens": 60, "total_tokens": 460}
                        }
                    }
                ]
            }
        }
        records3 = usage_meter.extract_usages(run3)
        self.assertEqual(records3, [
            ("model-main", 1200, 1000, 200),
            ("model-fast", 350, 300, 50),
            ("model-main", 460, 400, 60),
        ])

        # Missing or empty usages
        self.assertEqual(usage_meter.extract_usages({}), [])
        self.assertEqual(usage_meter.extract_usages({"agent": {}}), [])
        self.assertEqual(usage_meter.extract_usages({"agent": {"usage": None}}), [])

    def test_compute_usage_windows_and_scan_fixtures(self):
        # Setup fixtures across projects and tasks
        ref_now = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)

        # Proj 1
        p1 = self.rooms_dir / "proj-1"
        # Round 1: 2h ago (in 5h and in 7d)
        r1_dir = p1 / "tasks" / "T-0001" / "rounds" / "1"
        r1_dir.mkdir(parents=True)
        r1_ts = (ref_now - timedelta(hours=2)).isoformat()
        (r1_dir / "run.json").write_text(json.dumps({
            "ended_at": r1_ts,
            "model": "model-pro",
            "agent": {"usage": {"input_tokens": 1000, "output_tokens": 200, "total_tokens": 1200}},
            "inner_loop": {
                "iterations": [{
                    "agent": {
                        "model": "model-flash",
                        "usage": {"input_tokens": 300, "output_tokens": 50, "total_tokens": 350}
                    }
                }]
            }
        }), encoding="utf-8")

        # Round 2: 6h ago (outside 5h, in 7d)
        r2_dir = p1 / "tasks" / "T-0001" / "rounds" / "2"
        r2_dir.mkdir(parents=True)
        r2_ts = (ref_now - timedelta(hours=6)).isoformat()
        (r2_dir / "run.json").write_text(json.dumps({
            "ended_at": r2_ts,
            "model": "model-pro",
            "agent": {"usage": {"input_tokens": 2000, "output_tokens": 500, "total_tokens": 2500}}
        }), encoding="utf-8")

        # Proj 2
        p2 = self.rooms_dir / "proj-2"
        # Task T-0002, round 1: 1h ago (in 5h and in 7d)
        r3_dir = p2 / "tasks" / "T-0002" / "rounds" / "1"
        r3_dir.mkdir(parents=True)
        r3_ts = (ref_now - timedelta(hours=1)).isoformat()
        (r3_dir / "run.json").write_text(json.dumps({
            "ended_at": r3_ts,
            "model": "model-sonnet",
            "agent": {"usage": {"input_tokens": 400, "output_tokens": 100, "total_tokens": 500}}
        }), encoding="utf-8")

        # Task T-0003, round 1: 8 days ago (outside 5h, outside 7d)
        r4_dir = p2 / "tasks" / "T-0003" / "rounds" / "1"
        r4_dir.mkdir(parents=True)
        r4_ts = (ref_now - timedelta(days=8)).isoformat()
        (r4_dir / "run.json").write_text(json.dumps({
            "ended_at": r4_ts,
            "model": "model-pro",
            "agent": {"usage": {"input_tokens": 5000, "output_tokens": 1000, "total_tokens": 6000}}
        }), encoding="utf-8")

        # Malformed files/folders that scan must ignore
        (p2 / "tasks" / "not-a-task").mkdir()
        bad_r = p2 / "tasks" / "T-9999" / "rounds" / "1"
        bad_r.mkdir(parents=True)
        (bad_r / "run.json").write_text("{not valid json", encoding="utf-8")

        rounds = usage_meter.scan_project_rounds(self.rooms_dir)
        self.assertEqual(len(rounds), 4)

        windows = usage_meter.compute_usage_windows(rounds, now=ref_now)

        # 5h window: contains r1 (1200 + 350) and r3 (500) = 2050
        w5 = windows["5h"]
        self.assertEqual(w5["total_tokens"], 2050)
        self.assertEqual(w5["input_tokens"], 1000 + 300 + 400)
        self.assertEqual(w5["output_tokens"], 200 + 50 + 100)
        self.assertEqual(w5["models"], {
            "model-flash": 350,
            "model-pro": 1200,
            "model-sonnet": 500,
        })

        # 7d window: contains r1 (1550) + r3 (500) + r2 (2500) = 4550 (r4 excluded)
        w7 = windows["7d"]
        self.assertEqual(w7["total_tokens"], 4550)
        self.assertEqual(w7["models"], {
            "model-flash": 350,
            "model-pro": 3700,  # 1200 + 2500
            "model-sonnet": 500,
        })

    def test_meter_thresholds_and_alerts(self):
        ref_now = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
        p = self.rooms_dir / "proj-a"
        r_dir = p / "tasks" / "T-0010" / "rounds" / "1"
        r_dir.mkdir(parents=True)
        (r_dir / "run.json").write_text(json.dumps({
            "ended_at": (ref_now - timedelta(hours=2)).isoformat(),
            "model": "model-test",
            "agent": {"usage": {"total_tokens": 1000}}
        }), encoding="utf-8")

        # Case 1: Thresholds off (0)
        res_off = usage_meter.meter(self.rooms_dir, {"usage": {"alert_tokens_5h": 0, "alert_tokens_7d": 0}}, now=ref_now)
        self.assertFalse(res_off["windows"]["5h"]["exceeded"])
        self.assertFalse(res_off["windows"]["7d"]["exceeded"])
        self.assertEqual(res_off["alerts"], [])

        # Case 2: 5h threshold crossed (1000 >= 800), 7d threshold not crossed (1000 < 2000)
        res_5h = usage_meter.meter(self.rooms_dir, {"usage": {"alert_tokens_5h": 800, "alert_tokens_7d": 2000}}, now=ref_now)
        self.assertTrue(res_5h["windows"]["5h"]["exceeded"])
        self.assertFalse(res_5h["windows"]["7d"]["exceeded"])
        self.assertEqual(len(res_5h["alerts"]), 1)
        self.assertEqual(res_5h["alerts"][0]["window"], "5h")
        self.assertEqual(res_5h["alerts"][0]["tokens"], 1000)
        self.assertEqual(res_5h["alerts"][0]["threshold"], 800)

        # Case 3: Exactly at threshold
        res_eq = usage_meter.meter(self.rooms_dir, {"usage": {"alert_tokens_5h": 1000, "alert_tokens_7d": 1000}}, now=ref_now)
        self.assertTrue(res_eq["windows"]["5h"]["exceeded"])
        self.assertTrue(res_eq["windows"]["7d"]["exceeded"])
        self.assertEqual(len(res_eq["alerts"]), 2)


class ServerUsageAndNotificationTests(unittest.TestCase):
    """Tests for UI server /api/usage route and background ended rounds toast notification."""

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
        self.srv._alerted_rounds.clear()
        self.srv.last_round_check = None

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

    def test_api_usage_endpoint_success_and_auth(self):
        # Unauthenticated request rejected
        r_unauth, _ = self.request("GET", "/api/usage", token_header=False)
        self.assertEqual(r_unauth.status, 403)

        # Authenticated request
        r_ok, payload = self.request("GET", "/api/usage")
        self.assertEqual(r_ok.status, 200)
        data = json.loads(payload.decode("utf-8"))
        self.assertIn("windows", data)
        self.assertIn("5h", data["windows"])
        self.assertIn("7d", data["windows"])
        self.assertIn("alerts", data)

    def test_check_ended_rounds_fires_toast_when_enabled(self):
        p = self.rooms / "proj-notif"
        r_dir = p / "tasks" / "T-0012" / "rounds" / "1"
        r_dir.mkdir(parents=True)
        (r_dir / "run.json").write_text(json.dumps({
            "ended_at": datetime.now(timezone.utc).isoformat(),
            "verdict_hint": "READY_FOR_REVIEW",
            "model": "model-a",
            "agent": {"usage": {"total_tokens": 100}}
        }), encoding="utf-8")

        with mock.patch("foreman_ui.notify.toast") as mock_toast:
            alerted = self.srv.check_ended_rounds()
            self.assertEqual(alerted, ["T-0012 finished: READY_FOR_REVIEW"])
            mock_toast.assert_called_once_with("T-0012 finished: READY_FOR_REVIEW")

            # Calling again should deduplicate and not fire another toast
            mock_toast.reset_mock()
            alerted_again = self.srv.check_ended_rounds()
            self.assertEqual(alerted_again, [])
            mock_toast.assert_not_called()

    def test_check_ended_rounds_verdict_hint_fallback_needs_attention(self):
        p = self.rooms / "proj-notif-attn"
        r_dir = p / "tasks" / "T-0013" / "rounds" / "1"
        r_dir.mkdir(parents=True)
        # Without verdict_hint, but run_status = FAILED
        (r_dir / "run.json").write_text(json.dumps({
            "ended_at": datetime.now(timezone.utc).isoformat(),
            "run_status": "FAILED",
            "model": "model-a",
        }), encoding="utf-8")

        with mock.patch("foreman_ui.notify.toast") as mock_toast:
            alerted = self.srv.check_ended_rounds()
            self.assertEqual(alerted, ["T-0013 finished: NEEDS_ATTENTION"])
            mock_toast.assert_called_once_with("T-0013 finished: NEEDS_ATTENTION")

    def test_check_ended_rounds_no_toast_when_disabled(self):
        settings_store.save(self.home, notifications={"enabled": False})

        p = self.rooms / "proj-disabled"
        r_dir = p / "tasks" / "T-0014" / "rounds" / "1"
        r_dir.mkdir(parents=True)
        (r_dir / "run.json").write_text(json.dumps({
            "ended_at": datetime.now(timezone.utc).isoformat(),
            "verdict_hint": "READY_FOR_REVIEW",
            "model": "model-a",
        }), encoding="utf-8")

        with mock.patch("foreman_ui.notify.toast") as mock_toast:
            alerted = self.srv.check_ended_rounds()
            self.assertEqual(alerted, ["T-0014 finished: READY_FOR_REVIEW"])
            mock_toast.assert_not_called()


if __name__ == "__main__":
    unittest.main()
