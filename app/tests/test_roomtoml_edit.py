"""Tests for connect_room.roomtoml_edit: comment-preserving, schema-checked room.toml edits."""
import tempfile
import unittest
from pathlib import Path

from helpers import TOOL_HOME, make_room  # noqa: F401 - puts app/ on sys.path

from connect_room import config, roomtoml_edit
from connect_room.errors import ConfigError


class RoomTomlEditTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.room = make_room(self.root, self.repo)
        self.toml = self.room / "room.toml"

    def tearDown(self):
        self._tmp.cleanup()

    def test_replaces_supported_types_keeping_comments_and_other_lines(self):
        content = "\n".join([
            "# top header comment",
            "[project]",
            'name = "demo"',
            f"repo = {config.toml_str(str(self.repo))}",
            'base_branch = "main" # keep base comment',
            "",
            "[agent]",
            f"command = {config.toml_str(str(self.repo / 'agy'))}",
            'mode = "accept-edits"',
            'model            = ""                 # empty = agy default',
            "timeout_minutes  = 45                 # round timeout",
            "",
            "[verify]",
            "review_pass = false # second pass",
            "",
            "[policy]",
            "max_rounds = 3 # limit",
            "protected_paths = [",
            '  "docs/",',
            '  "migrations/", # inner comment',
            "] # trailing list comment",
            "shadow = [] # shadow list",
            "",
        ])
        self.toml.write_text(content, encoding="utf-8")

        cfg = roomtoml_edit.set_values(self.toml, {
            "agent.model": "gemini-2.5-pro",
            "agent.timeout_minutes": 12.5,
            "verify.review_pass": True,
            "policy.max_rounds": 5,
            "policy.protected_paths": ["src/db/", "a'b"],
            "policy.shadow": ["inner_loop", "review_pass"],
        })

        self.assertEqual(cfg["agent"]["model"], "gemini-2.5-pro")
        self.assertEqual(cfg["agent"]["timeout_minutes"], 12.5)
        self.assertIs(cfg["verify"]["review_pass"], True)
        self.assertEqual(cfg["policy"]["max_rounds"], 5)
        self.assertEqual(cfg["policy"]["protected_paths"], ["src/db/", "a'b"])
        self.assertEqual(cfg["policy"]["shadow"], ["inner_loop", "review_pass"])

        updated = self.toml.read_text(encoding="utf-8")
        for comment in (
            "# top header comment",
            "# keep base comment",
            "# empty = agy default",
            "# round timeout",
            "# second pass",
            "# limit",
            "# trailing list comment",
            "# shadow list",
        ):
            self.assertIn(comment, updated)
        self.assertIn('base_branch = "main" # keep base comment', updated)

        bak = self.room / "room.toml.bak"
        self.assertTrue(bak.is_file())
        self.assertEqual(bak.read_text(encoding="utf-8"), content)

    def test_adds_missing_keys_at_end_of_section_and_missing_section(self):
        content = "\n".join([
            "[project]",
            'name = "demo"',
            f"repo = {config.toml_str(str(self.repo))}",
            "",
            "[agent]",
            'command = "agy"',
            'mode = "accept-edits"',
            "",
            "[container]",
            'image = "python:3.12@sha256:0000"',
            "",
            "[[container.services]]",
            'name = "db"',
            'image = "postgres:16"',
            "",
        ])
        self.toml.write_text(content, encoding="utf-8")

        cfg = roomtoml_edit.set_values(self.toml, {
            "agent.fallback_model": "gemini-2.5-flash",
            "container.memory": "8g",
            "policy.max_rounds": 4,
        })

        self.assertEqual(cfg["agent"]["fallback_model"], "gemini-2.5-flash")
        self.assertEqual(cfg["container"]["memory"], "8g")
        self.assertEqual(cfg["policy"]["max_rounds"], 4)

        updated = self.toml.read_text(encoding="utf-8")
        self.assertLess(updated.index("fallback_model"), updated.index("[container]"))
        self.assertLess(updated.index("memory"), updated.index("[[container.services]]"))

    def test_refuses_schema_breaking_values_and_leaves_file_untouched(self):
        original = self.toml.read_bytes()
        bad_cases = [
            {"unknown.key": "x"},
            {"agent.unknown": "x"},
            {"agent.effort": "turbo"},
            {"agent.model": "bad model name"},
            {"agent.fallback_model": "bad model!"},
            {"agent.timeout_minutes": 0},
            {"agent.timeout_minutes": -5},
            {"agent.timeout_minutes": float("nan")},
            {"policy.max_rounds": 0},
            {"policy.max_rounds": True},
            {"policy.max_rounds": "3"},
            {"verify.room_run": "always"},
            {"verify.review_pass": "true"},
            {"verify.inner_loop": 2},  # container.image is empty
            {"policy.shadow": ["unknown_mode"]},
            {"policy.protected_paths": [123]},
            {"no_section_dot": "x"},
            {"agent.model": None},
        ]
        for bad in bad_cases:
            with self.assertRaises(ConfigError, msg=bad):
                roomtoml_edit.set_values(self.toml, bad)
            self.assertEqual(self.toml.read_bytes(), original, bad)
            self.assertFalse((self.room / "room.toml.bak").exists(), bad)

        leftovers = [p.name for p in self.room.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_backup_tracks_previous_version_across_multiple_edits(self):
        first = self.toml.read_text(encoding="utf-8")
        roomtoml_edit.set_values(self.toml, {"policy.max_rounds": 4})
        second = self.toml.read_text(encoding="utf-8")
        self.assertEqual((self.room / "room.toml.bak").read_text(encoding="utf-8"), first)

        roomtoml_edit.set_values(self.toml, {"policy.max_rounds": 6})
        self.assertEqual((self.room / "room.toml.bak").read_text(encoding="utf-8"), second)
        self.assertEqual(config.load_room_config(self.toml)["policy"]["max_rounds"], 6)


if __name__ == "__main__":
    unittest.main()
