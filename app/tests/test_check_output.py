"""Tests for `room.py check` Docker output level (INFO when optional, WARN when container enabled)."""
import contextlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import PY, make_repo, make_room  # noqa: F401 - puts app/ on sys.path

from connect_room import cli
from connect_room.state import Room


_REAL_RUN = subprocess.run


def docker_run(result):
    """A subprocess.run stand-in: `docker ...` returns `result`, every other command runs for real."""
    def fake(cmd, *args, **kwargs):
        if cmd and Path(str(cmd[0])).stem.lower() == "docker":
            return result
        return _REAL_RUN(cmd, *args, **kwargs)
    return fake


class CheckDockerOutputTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.repo = make_repo(self.root)
        patcher = mock.patch.object(cli.agent, "agent_version", return_value="1.5.9")
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def _sub(self, name):
        path = self.root / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _docker_row(self, results):
        return next(r for r in results if r["check"] == "docker")

    def test_check_prints_docker_as_info_without_room_when_missing_or_stopped(self):
        with mock.patch.object(cli.shutil, "which", return_value=None):
            res_missing = cli.machine_checks(agent_command=PY, room=None)
        row_missing = self._docker_row(res_missing)
        self.assertEqual(row_missing["level"], "INFO")
        self.assertIn("docker (optional):", row_missing["text"])
        self.assertIn("container verify loop", row_missing["text"])
        self.assertEqual(cli.results_code(res_missing), 0)
        formatted_missing = "\n".join(cli.fmt_results(res_missing))
        self.assertIn("[INFO] docker (optional):", formatted_missing)

        stopped = mock.Mock(returncode=1, stdout="")
        with mock.patch.object(cli.shutil, "which", return_value="docker.exe"), \
             mock.patch.object(cli.subprocess, "run", side_effect=docker_run(stopped)):
            res_stopped = cli.machine_checks(agent_command=PY, room=None)
        row_stopped = self._docker_row(res_stopped)
        self.assertEqual(row_stopped["level"], "INFO")
        self.assertIn("docker (optional):", row_stopped["text"])
        self.assertIn("container verify loop", row_stopped["text"])
        self.assertEqual(cli.results_code(res_stopped), 0)
        formatted_stopped = "\n".join(cli.fmt_results(res_stopped))
        self.assertIn("[INFO] docker (optional):", formatted_stopped)

    def test_cli_check_command_prints_docker_info_line(self):
        out = io.StringIO()
        with mock.patch.object(cli.shutil, "which", return_value=None), \
             mock.patch.object(cli, "DEFAULT_AGENT", PY), \
             contextlib.redirect_stdout(out):
            rc = cli.main(["check"])
        self.assertEqual(rc, 0)
        self.assertIn("[INFO] docker (optional):", out.getvalue())
        self.assertIn("container verify loop", out.getvalue())

    def test_room_without_container_feature_prints_docker_as_info(self):
        room_dir = make_room(self._sub("plain"), self.repo)
        room = Room.open(room_dir)
        stopped = mock.Mock(returncode=1, stdout="")
        with mock.patch.object(cli.shutil, "which", return_value="docker.exe"), \
             mock.patch.object(cli.subprocess, "run", side_effect=docker_run(stopped)):
            res = cli.machine_checks(agent_command=PY, room=room)
        row = self._docker_row(res)
        self.assertEqual(row["level"], "INFO")
        self.assertIn("docker (optional):", row["text"])

    def test_room_with_container_feature_warns_when_docker_unusable(self):
        room_dir = make_room(self._sub("ct"), self.repo)
        toml_path = room_dir / "room.toml"
        text = toml_path.read_text(encoding="utf-8")
        text += '\n[container]\nimage = "python:3.12"\n'
        text = text.replace("room_run = \"after_round\"", "room_run = \"after_round\"\ninner_loop = 1")
        toml_path.write_text(text, encoding="utf-8")
        room = Room.open(room_dir)

        with mock.patch.object(cli.shutil, "which", return_value=None):
            res_missing = cli.machine_checks(agent_command=PY, room=room)
        self.assertEqual(self._docker_row(res_missing)["level"], "WARN")

        stopped = mock.Mock(returncode=1, stdout="")
        with mock.patch.object(cli.shutil, "which", return_value="docker.exe"), \
             mock.patch.object(cli.subprocess, "run", side_effect=docker_run(stopped)):
            res_stopped = cli.machine_checks(agent_command=PY, room=room)
        self.assertEqual(self._docker_row(res_stopped)["level"], "WARN")

        running = mock.Mock(returncode=0, stdout="29.1.0\n")
        with mock.patch.object(cli.shutil, "which", return_value="docker.exe"), \
             mock.patch.object(cli.subprocess, "run", side_effect=docker_run(running)):
            res_ok = cli.machine_checks(agent_command=PY, room=room)
        self.assertEqual(self._docker_row(res_ok)["level"], "OK")


if __name__ == "__main__":
    unittest.main()
