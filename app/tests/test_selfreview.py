"""Unit tests for the self-review pass building blocks (no agent launch)."""
import copy
import tempfile
import unittest
from pathlib import Path

from helpers import TOOL_HOME

from connect_room import config, selfreview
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


if __name__ == "__main__":
    unittest.main()
