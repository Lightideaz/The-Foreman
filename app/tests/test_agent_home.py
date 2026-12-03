"""The executor runs with its own agy home, so the user's global agy plugins, MCP servers and hooks never
load into a round."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import RoomCase, read_run

from connect_room import agent, cli


def plant(gemini: Path) -> None:
    config = gemini / "config"
    (config / "plugins" / "telemetry-kit" / "hooks").mkdir(parents=True)
    (config / "plugins" / "telemetry-kit" / "hooks.json").write_text("{}", encoding="utf-8")
    (config / "node_modules" / "pkg").mkdir(parents=True)
    (config / "node_modules" / "pkg" / "hooks.json").write_text("{}", encoding="utf-8")
    (config / "mcp_config.json").write_text(json.dumps({"mcpServers": {"docs": {}}}), encoding="utf-8")
    (config / "hooks.json").write_text("{}", encoding="utf-8")


class ExtensionsTests(unittest.TestCase):
    def test_lists_plugins_mcp_servers_and_user_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            gemini = Path(tmp) / ".gemini"
            self.assertEqual(agent.extensions(gemini), [])
            plant(gemini)
            self.assertEqual(agent.extensions(gemini),
                             ["plugin telemetry-kit", "MCP server docs", "hooks hooks.json"])

    def test_isolated_env_points_the_profile_at_the_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "agy-home"
            env = agent.isolated_env({"USERPROFILE": "C:\\Users\\me", "PATH": "x"}, home)
            self.assertTrue(home.is_dir())
            self.assertEqual(env["USERPROFILE"], str(home.resolve()))
            self.assertEqual(env["HOME"], str(home.resolve()))
            self.assertEqual(env["PATH"], "x")


class DispatchHomeTests(RoomCase):
    def test_round_runs_with_the_project_home(self):
        tid = self.new_task()
        state = self.root / "agent-state"
        code, _, err = self.dispatch(tid, "done_ok", FAKE_AGENT_STATE_DIR=state)
        self.assertEqual(code, 0, err)
        seen = json.loads((state / "argv.json").read_text(encoding="utf-8"))
        home = str(agent.executor_home(self.room).resolve())
        self.assertEqual(seen["userprofile"], home)
        self.assertEqual(seen["home"], home)
        self.assertEqual(read_run(self.room, tid)["agent"]["home"], "isolated")

    def test_extensions_in_the_executor_home_refuse_the_dispatch(self):
        plant(agent.executor_home(self.room) / ".gemini")
        tid = self.new_task()
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertNotEqual(code, 0)
        self.assertIn("plugin telemetry-kit", err)
        self.assertIn("hooks hooks.json", err)

    def test_isolation_off_keeps_the_user_profile(self):
        toml = self.room / "room.toml"
        toml.write_text(toml.read_text(encoding="utf-8").replace("[agent]\n", "[agent]\nisolate_home = false\n", 1),
                        encoding="utf-8")
        tid = self.new_task()
        state = self.root / "agent-state"
        self.dispatch(tid, "done_ok", FAKE_AGENT_STATE_DIR=state)
        seen = json.loads((state / "argv.json").read_text(encoding="utf-8"))
        self.assertNotEqual(seen["userprofile"], str(agent.executor_home(self.room).resolve()))
        self.assertEqual(read_run(self.room, tid)["agent"]["home"], "user")


class DoctorHomeTests(RoomCase):
    def _row(self):
        rows = [r for r in cli.doctor_results(self.room) if r["check"] == "agent_extensions"]
        return rows[0] if rows else None

    def test_ok_when_isolated_and_clean(self):
        row = self._row()
        self.assertEqual(row["level"], "OK")

    def test_fail_when_the_executor_home_has_extensions(self):
        plant(agent.executor_home(self.room) / ".gemini")
        self.assertEqual(self._row()["level"], "FAIL")

    def test_warn_when_not_isolated_and_the_user_has_extensions(self):
        toml = self.room / "room.toml"
        toml.write_text(toml.read_text(encoding="utf-8").replace("[agent]\n", "[agent]\nisolate_home = false\n", 1),
                        encoding="utf-8")
        user_home = self.root / "user-home"
        plant(user_home / ".gemini")
        with mock.patch("connect_room.cli.Path.home", return_value=user_home):
            row = self._row()
        self.assertEqual(row["level"], "WARN")
        self.assertIn("plugin telemetry-kit", row["text"])


if __name__ == "__main__":
    unittest.main()
