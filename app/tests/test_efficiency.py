"""Fewer executor turns: work rules in the preamble, a startup snapshot in the prompt, and the round
metrics `room report` shows."""
import json
import tempfile
import unittest
from pathlib import Path

from helpers import TOOL_HOME, RoomCase, git, make_repo, read_run

from connect_room import gitops, report, startup


class PreambleWorkRulesTests(unittest.TestCase):
    def test_rule_16_asks_for_few_turns(self):
        text = (TOOL_HOME / "prompts" / "gemini-preamble.md").read_text(encoding="utf-8")
        self.assertIn("16. Work in few turns", text)
        for part in ("batch independent reads", "never re-read a file", "single multi-part edit",
                     "not with\n    run_command"):
            self.assertIn(part, text)
        self.assertIn("17. Ask a question only", text)


class StartupSnapshotTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.repo = make_repo(Path(self._tmp.name))
        (self.repo / "package.json").write_text(json.dumps({"scripts": {"test": "x", "lint": "y"}}), encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "manifest")

    def tearDown(self):
        self._tmp.cleanup()

    def test_layout_scripts_and_task_files_within_the_cap(self):
        text = startup.build(self.repo, gitops.rev(self.repo), ["src/greet.js", "src/new.ts", "src/", "./README.md"])
        self.assertLessEqual(len(text), startup.MAX_CHARS)
        self.assertIn("- src/ (", text)
        self.assertIn("package.json scripts: test, lint", text)
        self.assertIn("- src/greet.js (", text)
        self.assertIn("- src/new.ts (new file)", text)
        self.assertIn("- README.md (", text)

    def test_cap_holds_for_a_large_tree(self):
        for i in range(60):
            d = self.repo / f"area{i:02d}-{'x' * 30}" / "sub"
            d.mkdir(parents=True)
            (d / "f.txt").write_text("x", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "many")
        text = startup.build(self.repo, gitops.rev(self.repo), ["a" * 90 + ".py"] * 12)
        self.assertLessEqual(len(text), startup.MAX_CHARS)

    def test_bad_ref_gives_nothing(self):
        self.assertEqual(startup.build(self.repo, "0" * 40), "")


class SnapshotInPromptTests(RoomCase):
    def test_first_prompt_has_the_snapshot(self):
        tid = self.new_task()
        state = self.root / "agent-state"
        code, _, err = self.dispatch(tid, "done_ok", FAKE_AGENT_STATE_DIR=state)
        self.assertEqual(code, 0, err)
        prompt = json.loads((state / "argv.json").read_text(encoding="utf-8"))["prompt"]
        self.assertIn("## Repository snapshot (by The Foreman", prompt)
        self.assertIn("Layout (tracked files at the base commit):", prompt)

    def test_snapshot_can_be_turned_off(self):
        toml = self.room / "room.toml"
        toml.write_text(toml.read_text(encoding="utf-8").replace("[agent]\n", "[agent]\nstartup_snapshot = false\n", 1),
                        encoding="utf-8")
        tid = self.new_task()
        state = self.root / "agent-state"
        self.dispatch(tid, "done_ok", FAKE_AGENT_STATE_DIR=state)
        prompt = json.loads((state / "argv.json").read_text(encoding="utf-8"))["prompt"]
        self.assertNotIn("Repository snapshot", prompt)


def _step(kind, **kw):
    return json.dumps({"event": "step_update", "step_update": {"state": "DONE", "step_type": kind, **kw}})


class StreamMetricsTests(unittest.TestCase):
    def test_counts(self):
        read = lambda p: _step("tool", tool_name="read_file", tool_info={"parameters": {"Path": p}, "output": "1 lines"})
        lines = [
            _step("user_input"),
            _step("agent_response", usage={"input_tokens": 20000}),
            read("C:\\r\\a.py"), read("C:\\r\\b.py"), read("c:\\r\\A.py"),
            _step("agent_response", usage={"input_tokens": 52000}),
            _step("tool", tool_name="run_command", tool_info={"parameters": {"CommandLine": "rg foo src"},
                                                               "output": "The tool's output was truncated due to being too long."}),
            _step("tool", tool_name="run_command", tool_info={"parameters": {"CommandLine": "python -m unittest"}}),
            json.dumps({"event": "step_update", "step_update": {"state": "ACTIVE", "step_type": "tool"}}),
            "not json",
        ]
        m = report.stream_metrics(["\n".join(lines)])
        self.assertEqual((m["turns"], m["tools"], m["dup_reads"], m["max_context"], m["spills"]), (2, 5, 1, 52000, 1))
        self.assertEqual((m["search_commands"], m["run_commands"]), (1, 2))
        self.assertIsNone(report.stream_metrics(["", "garbage"]))


class ReportMetricsLineTests(RoomCase):
    def test_report_shows_metrics_line(self):
        tid = self.new_task()
        self.dispatch(tid, "done_ok")
        rdir = self.room / "tasks" / tid / "rounds" / "1"
        with open(rdir / "agy-stdout.jsonl", "a", encoding="utf-8") as fh:
            fh.write(_step("agent_response", usage={"input_tokens": 1000}) + "\n")
        code, out, err = self.cli("report", tid)
        self.assertEqual(code, 0, err)
        self.assertIn("agent turns", out)
        self.assertIn("run_command searches", out)
        self.assertEqual(read_run(self.room, tid)["run_status"], "COMPLETED")


if __name__ == "__main__":
    unittest.main()
