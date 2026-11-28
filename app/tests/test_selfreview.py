"""Unit and dispatch tests for the self-review pass."""
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("GIT_CONFIG_COUNT", "1")
os.environ.setdefault("GIT_CONFIG_KEY_0", "safe.directory")
os.environ.setdefault("GIT_CONFIG_VALUE_0", "*")

from helpers import TOOL_HOME, RoomCase, git, read_run, set_shadow

from connect_room import config, gitops, selfreview
from connect_room.errors import ConfigError


class SelfReviewConfigTests(unittest.TestCase):
    BASE = "[project]\nname = 'x'\nrepo = 'D:\\Some Path\\repo'\n[agent]\ncommand = 'C:\\x\\agy.exe'\n"

    def _load(self, extra: str = "") -> dict:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "room.toml"
            path.write_text(self.BASE + extra, encoding="utf-8")
            return config.load_room_config(path)

    def test_r1_config_default_and_validation(self):
        cfg = self._load()
        self.assertIs(cfg["verify"]["review_pass"], False)
        cfg_on = self._load("[verify]\nreview_pass = true\n")
        self.assertIs(cfg_on["verify"]["review_pass"], True)
        with self.assertRaisesRegex(ConfigError, "true/false"):
            self._load("[verify]\nreview_pass = 1\n")

    def test_r1_shadow_modes_includes_review_pass(self):
        self.assertIn("review_pass", config.SHADOW_MODES)
        cfg = self._load("[policy]\nshadow = ['review_pass']\n")
        self.assertEqual(cfg["policy"]["shadow"], ["review_pass"])

    def test_r1_template_documents_review_pass(self):
        text = (TOOL_HOME / "templates" / "room.toml").read_text(encoding="utf-8")
        self.assertIn("review_pass", text)
        self.assertIn('"review_pass"', text)
        rendered = (text.replace("@@NAME@@", "'demo'")
                        .replace("@@REPO@@", "'D:\\demo'")
                        .replace("@@BASE@@", "'main'")
                        .replace("@@AGENT@@", "'C:\\agy.exe'"))
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "room.toml"
            path.write_text(rendered, encoding="utf-8")
            cfg = config.load_room_config(path)
        self.assertIs(cfg["verify"]["review_pass"], False)


class ShouldRunTests(unittest.TestCase):
    def _cfg(self, review_pass: bool = True, shadow: list[str] | None = None) -> dict:
        return {"verify": {"review_pass": review_pass}, "policy": {"shadow": shadow or []}}

    def _round(self, **overrides) -> dict:
        base = {
            "run_status": "COMPLETED",
            "agent_status": "DONE",
            "git": {"snapshot": "COMMITTED", "snapshot_sha": "abc1234"},
            "warnings": [],
        }
        base.update(overrides)
        return base

    def test_r2_should_run_when_eligible(self):
        self.assertTrue(selfreview.should_run(self._cfg(True), self._round()))
        self.assertTrue(selfreview.should_run(self._cfg(True, ["review_pass"]), self._round()))
        self.assertTrue(selfreview.should_run(
            self._cfg(True),
            self._round(warnings=["VERIFY_SKIPPED", "ELIDED_CODE (a.py:10)", "NO_SCOPE"]),
        ))

    def test_r2_should_run_disabled_or_incomplete_or_uncommitted(self):
        self.assertFalse(selfreview.should_run(self._cfg(False), self._round()))
        self.assertFalse(selfreview.should_run({}, self._round()))
        self.assertFalse(selfreview.should_run(None, self._round()))
        self.assertFalse(selfreview.should_run(self._cfg(True), None))
        for bad_run in ("TIMED_OUT", "INTERRUPTED", "CRASHED", "ABORTED_PERMISSION", "ROOM_ERROR"):
            with self.subTest(run_status=bad_run):
                self.assertFalse(selfreview.should_run(self._cfg(True), self._round(run_status=bad_run)))
        for bad_agent in ("BLOCKED", "FAILED", None):
            with self.subTest(agent_status=bad_agent):
                self.assertFalse(selfreview.should_run(self._cfg(True), self._round(agent_status=bad_agent)))
        for bad_snap in ("NO_CHANGES", "SKIPPED_SENSITIVE", "FAILED_HOOK", None):
            with self.subTest(snapshot=bad_snap):
                self.assertFalse(selfreview.should_run(
                    self._cfg(True), self._round(git={"snapshot": bad_snap})
                ))
        self.assertFalse(selfreview.should_run(self._cfg(True), self._round(git=None)))

    def test_r2_should_run_blocked_by_blocking_warnings(self):
        for warning in selfreview.BLOCKING:
            with self.subTest(warning=warning):
                self.assertFalse(selfreview.should_run(self._cfg(True), self._round(warnings=[warning])))
                self.assertFalse(selfreview.should_run(self._cfg(True), self._round(warnings=[f"{warning} (detail)"])))


class BuildReviewPromptTests(unittest.TestCase):
    EXPECTED_TAIL = (
        "Review this diff as a strict senior reviewer against the brief: list each problem "
        "(file:line, why), then fix them in the repository. Do not change scope."
    )

    def test_r3_build_review_prompt_includes_brief_lessons_diff_and_ending(self):
        prompt = selfreview.build_review_prompt(
            "# Review brief\nAll checks passed.",
            ["Always validate empty strings", "Keep UTF-8 encoding"],
            "diff --git a/a.py b/a.py\n+print('hi')\n",
        )
        self.assertIn("# Review brief", prompt)
        self.assertIn("Always validate empty strings", prompt)
        self.assertIn("Keep UTF-8 encoding", prompt)
        self.assertIn("diff --git a/a.py b/a.py", prompt)
        self.assertNotIn("[diff trimmed]", prompt)
        self.assertTrue(prompt.endswith(self.EXPECTED_TAIL))

        prompt_minimal = selfreview.build_review_prompt("", [], "")
        self.assertNotIn("[diff trimmed]", prompt_minimal)
        self.assertTrue(prompt_minimal.endswith(self.EXPECTED_TAIL))

    def test_r3_build_review_prompt_trims_long_diff(self):
        exact = "a" * 12000
        prompt_exact = selfreview.build_review_prompt("brief", None, exact)
        self.assertIn(exact, prompt_exact)
        self.assertNotIn("[diff trimmed]", prompt_exact)
        self.assertTrue(prompt_exact.endswith(self.EXPECTED_TAIL))

        long_diff = ("x" * 12000) + "SHOULD_NOT_APPEAR"
        prompt_trimmed = selfreview.build_review_prompt("brief", ["pitfall"], long_diff)
        self.assertIn("x" * 12000, prompt_trimmed)
        self.assertNotIn("SHOULD_NOT_APPEAR", prompt_trimmed)
        self.assertIn("[diff trimmed]", prompt_trimmed)
        self.assertTrue(prompt_trimmed.endswith(self.EXPECTED_TAIL))


class ReviewSettingsTests(unittest.TestCase):
    def test_r4_review_settings_active_copies_without_mutating(self):
        base = {
            "toolPermission": "proceed-in-sandbox",
            "permissions": {"allow": ["read_file(a.py)"], "deny": ["write_file(D:/repo/.git/)"]},
        }
        snapshot = copy.deepcopy(base)
        out = selfreview.review_settings(base, shadow=False)
        self.assertEqual(out, base)
        self.assertIsNot(out, base)
        self.assertIsNot(out["permissions"], base["permissions"])
        self.assertIsNot(out["permissions"]["deny"], base["permissions"]["deny"])
        out["permissions"]["deny"].append("extra")
        self.assertEqual(base, snapshot)

    def test_r4_review_settings_shadow_adds_deny_rules_without_mutating(self):
        base = {
            "toolPermission": "proceed-in-sandbox",
            "permissions": {"allow": ["command(git diff)"], "deny": ["write_file(D:/repo/.git/)"]},
        }
        snapshot = copy.deepcopy(base)
        out = selfreview.review_settings(base, shadow=True)
        self.assertEqual(base, snapshot)
        deny = out["permissions"]["deny"]
        self.assertIn("write_file(D:/repo/.git/)", deny)
        self.assertTrue(any(r.startswith("write_file(") and r != "write_file(D:/repo/.git/)" for r in deny))
        self.assertTrue(any(r.startswith("edit_file(") for r in deny))
        self.assertEqual(out["permissions"]["allow"], ["command(git diff)"])

        out_again = selfreview.review_settings(out, shadow=True)
        self.assertEqual(out_again["permissions"]["deny"], deny)

        minimal = selfreview.review_settings({}, shadow=True)
        self.assertTrue(any(r.startswith("write_file(") for r in minimal["permissions"]["deny"]))
        self.assertTrue(any(r.startswith("edit_file(") for r in minimal["permissions"]["deny"]))


class RecordTests(unittest.TestCase):
    def test_r5_record_shape_and_keys(self):
        findings = ["a.py:12: missing null check"]
        files_changed = ["a.py"]
        rec = selfreview.record("active", "conv-42", findings, files_changed, 3.4)
        self.assertEqual(
            set(rec.keys()),
            {"mode", "conversation", "findings", "files_changed", "duration_s"},
        )
        self.assertEqual(rec, {
            "mode": "active",
            "conversation": "conv-42",
            "findings": ["a.py:12: missing null check"],
            "files_changed": ["a.py"],
            "duration_s": 3.4,
        })
        findings.append("mutated")
        files_changed.append("mutated.py")
        self.assertEqual(rec["findings"], ["a.py:12: missing null check"])
        self.assertEqual(rec["files_changed"], ["a.py"])

        rec_empty = selfreview.record("shadow", None, None, None, 0.0)
        self.assertEqual(
            set(rec_empty.keys()),
            {"mode", "conversation", "findings", "files_changed", "duration_s"},
        )
        self.assertEqual(rec_empty["findings"], [])
        self.assertEqual(rec_empty["files_changed"], [])


class SelfReviewDispatchTests(RoomCase):
    def _enable_review_pass(self) -> None:
        toml = self.room / "room.toml"
        text = toml.read_text(encoding="utf-8")
        toml.write_text(text.replace('room_run = "after_round"', 'room_run = "after_round"\nreview_pass = true'),
                        encoding="utf-8")

    def _launch_log(self, state_dir: Path) -> list[dict]:
        path = state_dir / "argv-log.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def test_disabled_runs_one_launch_only(self):
        state_dir = self.root / "agent-state"
        tid = self.new_task()
        code, out, err = self.dispatch(tid, "self_review", FAKE_AGENT_STATE_DIR=state_dir)
        self.assertEqual(code, 0, f"{out}\n{err}")
        run = read_run(self.room, tid)
        self.assertIsNone(run["review_pass"])
        calls = self._launch_log(state_dir)
        self.assertEqual(len(calls), 1)
        log = git(self.repo, "log", "--format=%s", f"main..room/{tid}")
        self.assertNotIn("self-review", log)

    def test_enabled_records_findings_and_creates_self_review_commit(self):
        self._enable_review_pass()
        self.cli("lesson", "add", "Always validate null inputs")
        state_dir = self.root / "agent-state"
        tid = self.new_task()
        code, out, err = self.dispatch(tid, "self_review", FAKE_AGENT_STATE_DIR=state_dir)
        self.assertEqual(code, 0, f"{out}\n{err}")
        run = read_run(self.room, tid)
        rp = run["review_pass"]
        self.assertIsInstance(rp, dict)
        self.assertEqual(rp["mode"], "active")
        self.assertEqual(rp["conversation"], "fake-conv-review-0001")
        self.assertNotEqual(rp["conversation"], run["agent"]["conversation_id"])
        self.assertEqual(rp["findings"], ["src/greet.js:1: missing error check"])
        self.assertEqual(rp["files_changed"], ["src/greet.js"])
        self.assertIsInstance(rp["duration_s"], float)

        calls = self._launch_log(state_dir)
        self.assertEqual(len(calls), 2)
        sr_argv = calls[1]["argv"]
        self.assertNotIn("--conversation", sr_argv)
        self.assertIn("--sandbox", sr_argv)
        self.assertIn("--print-timeout", sr_argv)
        sr_prompt = calls[1]["prompt"]
        self.assertIn("strict senior reviewer", sr_prompt)
        self.assertIn("# Review brief", sr_prompt)
        self.assertIn("Always validate null inputs", sr_prompt)
        self.assertIn("diff --git a/src/greet.js b/src/greet.js", sr_prompt)

        log = git(self.repo, "log", "--format=%s", f"main..room/{tid}").splitlines()
        self.assertEqual(len(log), 2)
        self.assertIn("round 1 self-review", log[0])
        self.assertIn("round 1 snapshot", log[1])
        self.assertEqual(run["git"]["snapshot_sha"], gitops.rev(self.repo))
        self.assertEqual(run["verify"]["head"], gitops.rev(self.repo))
        self.assertIn("// self-review fix", (self.repo / "src" / "greet.js").read_text(encoding="utf-8"))

        # The final self-review head is verified, so accept passes cleanly.
        acode, _, aerr = self.cli("accept", tid, "-m", "feat: add greet")
        self.assertEqual(acode, 0, aerr)

    def test_shadow_denies_write_tools_and_makes_no_file_changes(self):
        self._enable_review_pass()
        set_shadow(self.room, ["review_pass"])
        state_dir = self.root / "agent-state"
        tid = self.new_task()
        code, out, err = self.dispatch(tid, "self_review", FAKE_AGENT_STATE_DIR=state_dir)
        self.assertEqual(code, 0, f"{out}\n{err}")
        run = read_run(self.room, tid)
        rp = run["review_pass"]
        self.assertIsInstance(rp, dict)
        self.assertEqual(rp["mode"], "shadow")
        self.assertEqual(rp["conversation"], "fake-conv-review-0001")
        self.assertEqual(rp["findings"], ["src/greet.js:1: missing error check"])
        self.assertEqual(rp["files_changed"], [])

        calls = self._launch_log(state_dir)
        self.assertEqual(len(calls), 2)
        sr_settings = json.loads(
            (self.room / "tasks" / tid / "rounds" / "1" / "self-review" / "agy-settings.json").read_text(
                encoding="utf-8"
            )
        )
        deny = sr_settings["permissions"]["deny"]
        self.assertIn("write_file(regex:.*)", deny)
        self.assertIn("edit_file(regex:.*)", deny)

        log = git(self.repo, "log", "--format=%s", f"main..room/{tid}").splitlines()
        self.assertEqual(len(log), 1)
        self.assertIn("round 1 snapshot", log[0])
        self.assertNotIn("// self-review fix", (self.repo / "src" / "greet.js").read_text(encoding="utf-8"))

    def test_blocking_warning_skips_self_review(self):
        self._enable_review_pass()
        state_dir = self.root / "agent-state"
        tid = self.new_task()
        code, out, err = self.dispatch(tid, "out_of_scope", FAKE_AGENT_STATE_DIR=state_dir)
        self.assertEqual(code, 0, f"{out}\n{err}")
        run = read_run(self.room, tid)
        self.assertIn("SCOPE_VIOLATION", run["warnings"])
        self.assertIsNone(run["review_pass"])
        calls = self._launch_log(state_dir)
        self.assertEqual(len(calls), 1)
        log = git(self.repo, "log", "--format=%s", f"main..room/{tid}")
        self.assertNotIn("self-review", log)


if __name__ == "__main__":
    unittest.main()
