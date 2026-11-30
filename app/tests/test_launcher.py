"""Tests for app/foreman_ui.py Edge app-mode launcher and browser fallback."""
import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from helpers import TOOL_HOME  # noqa: F401 - puts app/ on sys.path

from connect_room import proc
from foreman_ui import settings_store


def _load_launcher():
    spec = importlib.util.spec_from_file_location("foreman_ui_launcher", TOOL_HOME / "foreman_ui.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


launcher = _load_launcher()


class _FakeRegKey:
    def __init__(self, value: str):
        self.value = value

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class LauncherEdgeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_find_edge_from_registry(self):
        edge = self.root / "Edge" / "msedge.exe"
        edge.parent.mkdir(parents=True)
        edge.write_bytes(b"")

        fake_winreg = SimpleNamespace(
            HKEY_CURRENT_USER=object(),
            HKEY_LOCAL_MACHINE=object(),
            OpenKey=mock.Mock(return_value=_FakeRegKey(f'"{edge}"')),
            QueryValueEx=mock.Mock(side_effect=lambda key, name: (key.value, 1)),
        )
        with mock.patch.object(launcher, "winreg", fake_winreg), \
             mock.patch.object(launcher, "_standard_edge_paths", return_value=[]):
            found = launcher.find_edge()
        self.assertEqual(found, edge)

    def test_find_edge_from_standard_paths_when_registry_missing(self):
        edge = self.root / "pf86" / "Microsoft" / "Edge" / "Application" / "msedge.exe"
        edge.parent.mkdir(parents=True)
        edge.write_bytes(b"")

        fake_env = {
            "ProgramFiles(x86)": str(self.root / "pf86"),
            "ProgramFiles": str(self.root / "pf"),
            "LocalAppData": str(self.root / "local"),
        }
        with mock.patch.object(launcher, "_registry_edge_path", return_value=None), \
             mock.patch.dict(launcher.os.environ, fake_env, clear=True):
            found = launcher.find_edge()
        self.assertEqual(found, edge)

    def test_find_edge_returns_none_when_missing(self):
        fake_env = {
            "ProgramFiles(x86)": str(self.root / "none1"),
            "ProgramFiles": str(self.root / "none2"),
            "LocalAppData": str(self.root / "none3"),
        }
        with mock.patch.object(launcher, "_registry_edge_path", return_value=None), \
             mock.patch.dict(launcher.os.environ, fake_env, clear=True):
            self.assertIsNone(launcher.find_edge())

    def test_open_ui_launches_edge_app_mode_with_profile_and_detached_flags(self):
        edge = self.root / "msedge.exe"
        edge.write_bytes(b"")
        url = "http://127.0.0.1:43210/?t=secret"

        with mock.patch.object(launcher, "find_edge", return_value=edge), \
             mock.patch.object(launcher.subprocess, "Popen") as popen, \
             mock.patch.object(launcher.webbrowser, "open") as wb_open:
            result = launcher.open_ui(url, home=self.home)

        self.assertEqual(result, "app")
        wb_open.assert_not_called()
        popen.assert_called_once()
        argv = popen.call_args.args[0]
        kwargs = popen.call_args.kwargs
        expected_profile = self.home / ".foreman" / "edge-profile"
        self.assertEqual(argv[0], str(edge))
        self.assertIn(f"--app={url}", argv)
        self.assertIn(f"--user-data-dir={expected_profile}", argv)
        self.assertTrue(expected_profile.is_dir())
        self.assertNotIn("shell", kwargs)
        for k, v in proc.detached().items():
            self.assertEqual(kwargs.get(k), v)

    def test_open_ui_falls_back_to_browser_when_edge_missing(self):
        url = "http://127.0.0.1:43210/?t=secret"
        with mock.patch.object(launcher, "find_edge", return_value=None), \
             mock.patch.object(launcher.subprocess, "Popen") as popen, \
             mock.patch.object(launcher.webbrowser, "open") as wb_open:
            result = launcher.open_ui(url, home=self.home)

        self.assertEqual(result, "browser")
        popen.assert_not_called()
        wb_open.assert_called_once_with(url)

    def test_open_ui_falls_back_to_browser_when_edge_fails_to_start(self):
        edge = self.root / "msedge.exe"
        edge.write_bytes(b"")
        url = "http://127.0.0.1:43210/?t=secret"

        with mock.patch.object(launcher, "find_edge", return_value=edge), \
             mock.patch.object(launcher.subprocess, "Popen", side_effect=OSError("spawn failed")), \
             mock.patch.object(launcher.webbrowser, "open") as wb_open:
            result = launcher.open_ui(url, home=self.home)

        self.assertEqual(result, "browser")
        wb_open.assert_called_once_with(url)

    def test_open_ui_browser_setting_skips_edge(self):
        settings_store.save(self.home, ui={"window": "browser"})
        url = "http://127.0.0.1:43210/?t=secret"

        with mock.patch.object(launcher, "find_edge") as find_edge, \
             mock.patch.object(launcher.subprocess, "Popen") as popen, \
             mock.patch.object(launcher.webbrowser, "open") as wb_open:
            result = launcher.open_ui(url, home=self.home)

        self.assertEqual(result, "browser")
        find_edge.assert_not_called()
        popen.assert_not_called()
        wb_open.assert_called_once_with(url)


if __name__ == "__main__":
    unittest.main()
