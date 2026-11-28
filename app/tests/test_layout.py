"""Tests for project layout, resolution order, --project alias, list marking, and migrate-layout."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

# Safe directory for git repositories created in temp directories on Windows
os.environ["GIT_CONFIG_COUNT"] = "1"
os.environ["GIT_CONFIG_KEY_0"] = "safe.directory"
os.environ["GIT_CONFIG_VALUE_0"] = "*"

from helpers import PY, TOOL_HOME, make_repo, run_cli  # noqa: E402
from connect_room import cli, lock, state, store  # noqa: E402


class LayoutTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.home = Path(self._tmp.name)
        self.rooms = self.home / "rooms"
        self.projects = self.home / "projects"
        self.real_rooms = store.ROOMS_HOME
        self.real_projects = store.PROJECTS_HOME
        store.ROOMS_HOME = self.rooms
        store.PROJECTS_HOME = self.projects

    def tearDown(self):
        store.ROOMS_HOME = self.real_rooms
        store.PROJECTS_HOME = self.real_projects
        self._tmp.cleanup()

    def test_resolution_order(self):
        """R1: Resolve a project name from projects/<name>/ first, then rooms/<name>/.
        init creates new projects under projects/ when projects/ exists, else under rooms/."""
        # Neither folder exists yet: resolve_room_dir defaults to rooms/<name>
        self.assertEqual(state.resolve_room_dir("alpha"), self.rooms / "alpha")

        # When rooms/ exists with a project, it resolves from rooms/
        self.rooms.mkdir(parents=True)
        (self.rooms / "legacy").mkdir()
        self.assertEqual(state.resolve_room_dir("legacy"), self.rooms / "legacy")

        # When projects/ exists, an uncreated project resolves under projects/
        self.projects.mkdir(parents=True)
        self.assertEqual(state.resolve_room_dir("new-one"), self.projects / "new-one")

        # When a project exists only in rooms/, it resolves from rooms/ even if projects/ exists
        self.assertEqual(state.resolve_room_dir("legacy"), self.rooms / "legacy")

        # When a project exists in BOTH projects/ and rooms/, projects/ takes precedence
        (self.projects / "legacy").mkdir()
        self.assertEqual(state.resolve_room_dir("legacy"), self.projects / "legacy")

        # Absolute paths and path-like arguments are resolved directly
        custom = self.home / "custom-dir"
        self.assertEqual(state.resolve_room_dir(str(custom)), custom.resolve())

        # Test init creates under rooms/ when projects/ does NOT exist
        store.PROJECTS_HOME = self.home / "no_projects"
        repo = make_repo(self.home)
        rc, _, err = run_cli("--room", "init-rooms", "init", "--repo", repo, "--agent", PY)
        self.assertEqual(rc, 0, err)
        self.assertTrue((self.rooms / "init-rooms" / "room.toml").exists())

        # Test init creates under projects/ when projects/ DOES exist
        store.PROJECTS_HOME = self.projects
        rc, _, err = run_cli("--project", "init-projects", "init", "--repo", repo, "--agent", PY)
        self.assertEqual(rc, 0, err)
        self.assertTrue((self.projects / "init-projects" / "room.toml").exists())

    def test_alias(self):
        """R2: --project is accepted everywhere --room is; --room keeps working; help text says 'project'."""
        self.projects.mkdir(parents=True)
        repo = make_repo(self.home)

        # --project works on init
        rc, out, err = run_cli("--project", "p1", "init", "--repo", repo, "--agent", PY)
        self.assertEqual(rc, 0, err)
        self.assertTrue((self.projects / "p1" / "room.toml").exists())

        # --project works on status
        rc, out, err = run_cli("--project", "p1", "status")
        self.assertEqual(rc, 0, err)
        self.assertIn("p1", out)

        # --project works on new
        rc, out, err = run_cli("--project", "p1", "new", "test task")
        self.assertEqual(rc, 0, err)
        self.assertIn("T-0001 created", out)

        # --room keeps working on the same project
        rc, out, err = run_cli("--room", "p1", "status")
        self.assertEqual(rc, 0, err)
        self.assertIn("p1", out)

        # Help text mentions project and --project
        rc, out, _ = run_cli("--help")
        self.assertEqual(rc, 0)
        self.assertIn("--project", out)
        self.assertIn("project", out)

        # Aliases in state module
        self.assertIs(state.resolve_project_dir, state.resolve_room_dir)
        self.assertIs(state.Project, state.Room)

    def test_list_marking(self):
        """R3: list shows projects from both folders, marking those still under rooms/."""
        self.rooms.mkdir(parents=True)
        self.projects.mkdir(parents=True)
        repo = make_repo(self.home)

        # Create one in rooms/, one in projects/
        rc, _, err = run_cli("--room", self.rooms / "in-rooms", "init", "--repo", repo, "--agent", PY)
        self.assertEqual(rc, 0, err)
        rc, _, err = run_cli("--project", self.projects / "in-projects", "init", "--repo", repo, "--agent", PY)
        self.assertEqual(rc, 0, err)

        # Run list
        rc, out, _ = run_cli("list")
        self.assertEqual(rc, 0)
        lines = out.splitlines()

        # Both projects appear in the list
        self.assertTrue(any(l.startswith("in-rooms: ") for l in lines))
        self.assertTrue(any(l.startswith("in-projects: ") for l in lines))

        # The project under rooms/ is marked
        rooms_line = next(l for l in lines if l.startswith("in-rooms: "))
        self.assertIn("(under rooms/)", rooms_line)

        # The project under projects/ is not marked as under rooms/
        projects_line = next(l for l in lines if l.startswith("in-projects: "))
        self.assertNotIn("(under rooms/)", projects_line)

        # Check list_data includes under_rooms flag
        data = cli.list_data()
        by_name = {item["name"]: item for item in data}
        self.assertTrue(by_name["in-rooms"]["under_rooms"])
        self.assertFalse(by_name["in-projects"]["under_rooms"])

    def test_migrate_refusal_lock_held(self):
        """R4: migrate-layout refuses (exit 3) when any project has a held lock or running round."""
        self.rooms.mkdir(parents=True)
        repo = make_repo(self.home)
        rc, _, err = run_cli("--room", self.rooms / "locked-proj", "init", "--repo", repo, "--agent", PY)
        self.assertEqual(rc, 0, err)

        # Acquire a live lock in locked-proj
        lock.acquire(self.rooms / "locked-proj", "test-process")
        try:
            rc, out, err = run_cli("migrate-layout")
            self.assertEqual(rc, 3)
            self.assertIn("held lock", err)
            self.assertFalse(self.projects.exists())
            self.assertTrue(self.rooms.exists())
        finally:
            lock.release(self.rooms / "locked-proj")

        # Refusal when a running round is recorded in state.json
        state_path = self.rooms / "locked-proj" / "state.json"
        st = store.read_json(state_path)
        st["running"] = {"task": "T-0001", "round": 1}
        store.write_json(state_path, st)

        rc, out, err = run_cli("migrate-layout")
        self.assertEqual(rc, 3)
        self.assertIn("running round", err)
        self.assertFalse(self.projects.exists())
        self.assertTrue(self.rooms.exists())

    def test_migrate_success(self):
        """R4: migrate-layout renames rooms/ to projects/ atomically and prints paths."""
        self.rooms.mkdir(parents=True)
        repo = make_repo(self.home)
        rc, _, err = run_cli("--room", self.rooms / "alpha", "init", "--repo", repo, "--agent", PY)
        self.assertEqual(rc, 0, err)
        rc, _, err = run_cli("--room", self.rooms / "beta", "init", "--repo", repo, "--agent", PY)
        self.assertEqual(rc, 0, err)

        # Run migrate-layout
        rc, out, err = run_cli("migrate-layout")
        self.assertEqual(rc, 0, err)

        # rooms/ is renamed to projects/
        self.assertFalse(self.rooms.exists())
        self.assertTrue(self.projects.exists())
        self.assertTrue((self.projects / "alpha" / "room.toml").exists())
        self.assertTrue((self.projects / "beta" / "room.toml").exists())

        # Printed output contains the absolute paths
        self.assertIn(str(self.projects.resolve()), out)
        self.assertIn(str((self.projects / "alpha").resolve()), out)
        self.assertIn(str((self.projects / "beta").resolve()), out)

        # Projects now resolve from projects/
        self.assertEqual(state.resolve_room_dir("alpha"), self.projects / "alpha")
        self.assertEqual(state.resolve_room_dir("beta"), self.projects / "beta")

    def test_migrate_refusal_projects_non_empty(self):
        """R4: migrate-layout refuses (exit 3) if projects/ already exists and is not empty."""
        self.rooms.mkdir(parents=True)
        repo = make_repo(self.home)
        rc, _, err = run_cli("--room", self.rooms / "alpha", "init", "--repo", repo, "--agent", PY)
        self.assertEqual(rc, 0, err)

        # Create non-empty projects/ directory
        self.projects.mkdir(parents=True)
        (self.projects / "something.txt").write_text("existing data", encoding="utf-8")

        rc, out, err = run_cli("migrate-layout")
        self.assertEqual(rc, 3)
        self.assertIn("not empty", err)

        # rooms/ was NOT moved
        self.assertTrue(self.rooms.exists())
        self.assertTrue((self.rooms / "alpha" / "room.toml").exists())

    def test_docs_document_layout(self):
        """R6: Document the layout in DESIGN.md and OPERATOR-GUIDE.md."""
        design = (TOOL_HOME / "docs" / "DESIGN.md").read_text(encoding="utf-8")
        operator = (TOOL_HOME / "docs" / "OPERATOR-GUIDE.md").read_text(encoding="utf-8")

        self.assertIn("projects/", design)
        self.assertIn("migrate-layout", design)
        self.assertIn("projects/", operator)
        self.assertIn("migrate-layout", operator)


if __name__ == "__main__":
    unittest.main()
