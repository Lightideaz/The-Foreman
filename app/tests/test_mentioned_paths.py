"""Mentioned-path check before dispatch (R3): detection, glob coverage, refusal, --allow-mentioned, --ignore-mentioned."""
import json
import os
import unittest
from pathlib import Path

os.environ.setdefault("GIT_CONFIG_COUNT", "1")
os.environ.setdefault("GIT_CONFIG_KEY_0", "safe.directory")
os.environ.setdefault("GIT_CONFIG_VALUE_0", "*")

from helpers import RoomCase, git, read_run, scenario

from connect_room import config, dispatch


class MentionedPathsTests(RoomCase):
    def setUp(self):
        super().setUp()
        (self.repo / "src" / "sub").mkdir(parents=True, exist_ok=True)
        (self.repo / "src" / "helper.py").write_text("def h():\n    return 1\n", encoding="utf-8", newline="\n")
        (self.repo / "src" / "sub" / "nested.js").write_text("export const x = 1;\n", encoding="utf-8", newline="\n")
        (self.repo / "docs").mkdir(exist_ok=True)
        (self.repo / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8", newline="\n")
        (self.repo / "other").mkdir(exist_ok=True)
        (self.repo / "other" / "mod.py").write_text("X = 1\n", encoding="utf-8", newline="\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "add fixture files")
        # Gitignored .env exists on disk without dirtying git status
        (self.repo / ".gitignore").write_text(".env\n", encoding="utf-8", newline="\n")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-qm", "ignore .env")
        (self.repo / ".env").write_text("SECRET=1\n", encoding="utf-8", newline="\n")

    def _write_body_task(self, allowed: list[str], body: str, extra: str = "", title: str = "Mention test") -> str:
        tid = self.new_task(title=title)
        allowed_toml = "[" + ", ".join(config.toml_str(a) for a in allowed) + "]"
        text = (
            "+++\n"
            f"title = {config.toml_str(title)}\n"
            f"allowed_paths = {allowed_toml}\n"
            + (extra + "\n" if extra else "")
            + "+++\n\n"
            + body
        )
        (self.room / "tasks" / tid / "task.md").write_text(text, encoding="utf-8")
        return tid

    def test_detection_ignores_non_existent_dirs_fences_and_do_not(self):
        body = (
            "## Goal\n"
            "Update `src/helper.py` and `./other\\mod.py`.\n\n"
            "## Context\n"
            "Ignore dir `src/` and `src` and missing `no/such/file.py` and `/etc/passwd` and `../outside.py`.\n"
            "Ignore URL `https://example.com/a.py` and `.git/HEAD`.\n"
            "```text\n"
            "`README.md`\n"
            "```\n\n"
            "## Requirements\n"
            "R1. Check `src/sub/nested.js` and `src/helper.py` again.\n\n"
            "## Do not\n"
            "Do not touch `README.md`.\n\n"
            "## Acceptance criteria\n"
            "- See `.env.example`.\n"
        )
        found = dispatch.extract_mentioned_paths(self.repo, body)
        self.assertEqual(found, ["src/helper.py", "other/mod.py", "src/sub/nested.js"])

    def test_glob_and_prefix_coverage_rules(self):
        self.assertTrue(dispatch.is_path_allowed("src/helper.py", []))
        self.assertTrue(dispatch.is_path_allowed("src/sub/nested.js", ["src/"]))
        self.assertTrue(dispatch.is_path_allowed("src/helper.py", ["src/helper.py"]))
        self.assertFalse(dispatch.is_path_allowed("other/mod.py", ["src/"]))
        self.assertTrue(dispatch.is_path_allowed("src/greet.js", ["src/*.js"]))
        self.assertFalse(dispatch.is_path_allowed("src/sub/nested.js", ["src/*.js"]))
        self.assertTrue(dispatch.is_path_allowed("src/sub/nested.js", ["src/**/*.js"]))
        self.assertTrue(dispatch.is_path_allowed("src/greet.js", ["src/**/*.js"]))
        self.assertTrue(dispatch.is_path_allowed("src/sub/nested.js", ["src/**"]))

        # When glob covers the mentioned path, dispatch succeeds without refusal
        tid = self._write_body_task(
            ["src/**/*.js", "src/*.py"],
            "## Goal\nRead `src/helper.py` and `src/sub/nested.js`.\n",
        )
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)

        # When allowed_paths is empty (NO_SCOPE), dispatch does not refuse
        tid_unrestricted = self._write_body_task([], "## Goal\nRead `other/mod.py`.\n")
        self.cli("reject", tid)
        code, _, err = self.dispatch(tid_unrestricted, "done_ok")
        self.assertEqual(code, 0, err)

    def test_refusal_message_lists_paths_not_addable_and_both_flags(self):
        tid = self._write_body_task(
            ["src/greet.js"],
            "## Goal\nEdit `other/mod.py`.\n\n"
            "## Context\nCheck `docs/guide.md` and `.env` and missing `src/none.py` and dir `src/sub/`.\n",
        )
        task_before = (self.room / "tasks" / tid / "task.md").read_text(encoding="utf-8")
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 3)
        self.assertIn("other/mod.py", err)
        self.assertIn("docs/guide.md", err)
        self.assertIn(".env", err)
        self.assertIn("not addable", err)
        self.assertNotIn("src/none.py", err)
        self.assertNotIn("src/sub/", err)
        self.assertIn(f"dispatch {tid} --allow-mentioned", err)
        self.assertIn(f"dispatch {tid} --ignore-mentioned", err)
        # Task and repo remained untouched
        self.assertEqual((self.room / "tasks" / tid / "task.md").read_text(encoding="utf-8"), task_before)
        self.assertFalse((self.room / "tasks" / tid / "rounds" / "1").exists())

    def test_allow_mentioned_edits_task_md_records_event_and_dispatches(self):
        state_dir = self.root / "agent-state"
        tid = self.new_task(title="تحديث")
        task_path = self.room / "tasks" / tid / "task.md"
        task_path.write_text(
            "+++\n"
            "title = 'تحديث'\n"
            "allowed_paths = [\n"
            "  'src/greet.js', # keep comment\n"
            "] # trailing\n"
            "+++\n\n"
            "## Goal\nUpdate `other/mod.py`.\n\n"
            "## Requirements\nR1. Also see `README.md`.\n",
            encoding="utf-8",
        )
        with scenario("done_ok", FAKE_AGENT_STATE_DIR=state_dir):
            code, _, err = self.cli("dispatch", tid, "--allow-mentioned")
        self.assertEqual(code, 0, err)

        meta, _ = config.parse_task(task_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["title"], "تحديث")
        self.assertEqual(meta["allowed_paths"], ["src/greet.js", "other/mod.py", "README.md"])
        self.assertIn("# trailing", task_path.read_text(encoding="utf-8"))

        seen = json.loads((state_dir / "argv.json").read_text(encoding="utf-8"))
        self.assertIn("other/mod.py", seen["prompt"])
        self.assertIn("README.md", seen["prompt"])

        events = [json.loads(line) for line in (self.room / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        added_events = [e for e in events if e["event"] == "mentioned_paths_allowed"]
        self.assertEqual(len(added_events), 1)
        self.assertEqual(added_events[0]["data"]["paths"], ["other/mod.py", "README.md"])

    def test_ignore_mentioned_dispatches_unchanged(self):
        tid = self._write_body_task(["src/greet.js"], "## Goal\nRead `other/mod.py`.\n")
        task_path = self.room / "tasks" / tid / "task.md"
        before = task_path.read_text(encoding="utf-8")

        with scenario("done_ok"):
            code, _, err = self.cli("dispatch", tid, "--ignore-mentioned")
        self.assertEqual(code, 0, err)
        self.assertEqual(task_path.read_text(encoding="utf-8"), before)
        events = (self.room / "events.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("mentioned_paths_allowed", events)
        self.assertEqual(read_run(self.room, tid)["run_status"], "COMPLETED")

    def test_protected_and_sensitive_never_added_even_with_allow_mentioned(self):
        tid = self._write_body_task(
            ["src/greet.js"],
            "## Goal\nUpdate `other/mod.py` and `.env.example`.\n\n"
            "## Context\nProtected `docs/guide.md` and secret `.env`.\n",
        )
        with scenario("done_ok"):
            code, _, err = self.cli("dispatch", tid, "--allow-mentioned")
        self.assertEqual(code, 0, err)

        meta, _ = config.parse_task((self.room / "tasks" / tid / "task.md").read_text(encoding="utf-8"))
        self.assertIn("other/mod.py", meta["allowed_paths"])
        self.assertIn(".env.example", meta["allowed_paths"])
        self.assertNotIn("docs/guide.md", meta["allowed_paths"])
        self.assertNotIn(".env", meta["allowed_paths"])

        # Only protected/sensitive mentioned: task.md stays untouched and never adds them
        self.cli("reject", tid)
        tid2 = self._write_body_task(
            ["src/greet.js"],
            "## Context\nProtected `docs/guide.md` and secret `.env`.\n",
        )
        task2_path = self.room / "tasks" / tid2 / "task.md"
        before2 = task2_path.read_text(encoding="utf-8")
        with scenario("done_ok"):
            code2, _, err2 = self.cli("dispatch", tid2, "--allow-mentioned")
        self.assertEqual(code2, 0, err2)
        self.assertEqual(task2_path.read_text(encoding="utf-8"), before2)

    def test_mutually_exclusive_flags_return_usage_error(self):
        tid = self._write_body_task(["src/greet.js"], "## Goal\nRead `other/mod.py`.\n")
        code, _, _ = self.cli("dispatch", tid, "--allow-mentioned", "--ignore-mentioned")
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
