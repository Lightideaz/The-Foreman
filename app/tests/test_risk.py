"""Risk score per round (LOW / MEDIUM / HIGH), its place in run.json / review.md / summary, and the auto-accept gate."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import PY, TOOL_HOME, RoomCase, read_run

from connect_room import config, gitops, render, review, roomtoml_edit
from connect_room.state import Room


def _file(path, added=10, removed=0, status="M"):
    return {"path": path, "status": status, "added": added, "removed": removed, "binary": False,
            "test": review.is_test_file(path)}


PATTERNS = config.DEFAULT_HIGH_RISK


class AssessRiskTests(unittest.TestCase):
    def test_small_clean_change_is_low(self):
        risk = review.assess_risk([_file("src/greet.js", 20, 2), _file("tests/greet.test.js", 15)], [], PATTERNS)
        self.assertEqual(risk["level"], "LOW")
        self.assertEqual(risk["reasons"], [])

    def test_large_change_is_medium_then_high(self):
        medium = review.assess_risk([_file("src/a.js", 250, 100), _file("tests/a.test.js", 100)], [], PATTERNS)
        self.assertEqual(medium["level"], "MEDIUM")
        self.assertTrue(any("changed lines" in r for r in medium["reasons"]))
        high = review.assess_risk([_file("src/a.js", 900, 200), _file("tests/a.test.js", 300)], [], PATTERNS)
        self.assertEqual(high["level"], "HIGH")

    def test_high_risk_path_is_high(self):
        for path in ("src/auth/login.js", "src/auth/login.py", "auth.py", "oauth_client.ts",
                     "user_authentication.go", "middleware/authz.rs", "db/migrations/001.sql",
                     ".github/workflows/ci.yml", "package.json", "yarn.lock", "app/Crypto.py"):
            with self.subTest(path=path):
                risk = review.assess_risk([_file(path, 3)], [], PATTERNS)
                self.assertEqual(risk["level"], "HIGH")
                self.assertTrue(any("high-risk paths" in r for r in risk["reasons"]))
        for path in ("src/greet.js", "authors.md", "docs/author-guide.md"):
            with self.subTest(non_high_risk=path):
                self.assertEqual(review.assess_risk([_file(path, 3)], [], PATTERNS)["level"], "LOW")
        self.assertEqual(review.assess_risk([_file("src/auth/login.js", 3)], [], ["docs/*"])["level"], "LOW")

    def test_deleted_test_is_high(self):
        risk = review.assess_risk([_file("src/a.js", 5), _file("tests/a.test.js", 0, 30, "D")], [], PATTERNS)
        self.assertEqual(risk["level"], "HIGH")
        self.assertTrue(any("test files deleted" in r for r in risk["reasons"]))

    def test_warnings_and_test_ratio(self):
        self.assertEqual(review.assess_risk([_file("src/a.js", 5)], ["NO_SCOPE"], PATTERNS)["level"], "MEDIUM")
        self.assertEqual(review.assess_risk([_file("src/a.js", 5)], ["TESTS_WEAKENED"], PATTERNS)["level"], "HIGH")
        self.assertEqual(review.assess_risk([_file("src/a.js", 5)], ["SCOPE_VIOLATION"], PATTERNS)["level"], "HIGH")
        low_tests = review.assess_risk([_file("src/a.js", 120), _file("tests/a.test.js", 5)], [], PATTERNS)
        self.assertEqual(low_tests["level"], "MEDIUM")
        self.assertTrue(any("few tests" in r for r in low_tests["reasons"]))
        ok_tests = review.assess_risk([_file("src/a.js", 120), _file("tests/a.test.js", 40)], [], PATTERNS)
        self.assertEqual(ok_tests["level"], "LOW")


class RiskConfigAndDocsTests(unittest.TestCase):
    def test_setting_default_template_and_docs(self):
        tpl = (TOOL_HOME / "templates" / "room.toml").read_text(encoding="utf-8")
        self.assertIn("high_risk_patterns", tpl)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "room.toml"
            rendered = (tpl.replace("@@NAME@@", "'demo'").replace("@@REPO@@", "'D:\\demo'")
                        .replace("@@BASE@@", "'main'").replace("@@AGENT@@", f"'{PY}'"))
            path.write_text(rendered, encoding="utf-8")
            cfg = config.load_room_config(path)
            self.assertNotIn("*auth*", cfg["policy"]["high_risk_patterns"])
            for pat in ("auth", "auth.*", "auth_*", "auth-*", "auth/*", "*/auth/*", "*_auth.*",
                        "*-auth.*", "*_auth_*", "*oauth*", "*authenticat*", "*authoriz*", "*authn*", "*authz*"):
                self.assertIn(pat, cfg["policy"]["high_risk_patterns"])
            path.write_text("[project]\nname = 'x'\nrepo = 'D:\\r'\n[agent]\ncommand = 'a'\n"
                            "[policy]\nhigh_risk_patterns = ['docs/*']\n", encoding="utf-8")
            self.assertEqual(config.load_room_config(path)["policy"]["high_risk_patterns"], ["docs/*"])
        design = (TOOL_HOME / "docs" / "DESIGN.md").read_text(encoding="utf-8")
        self.assertIn("high_risk_patterns", design)
        self.assertIn("Risk score", design)
        self.assertIn("OWNER_CHANGES_STASHED", review.WARNING_TEXT)


class RiskInRoundTests(RoomCase):
    def test_round_records_risk_and_shows_it(self):
        tid = self.new_task()
        code, out, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid)
        self.assertEqual(set(run["risk"]), {"level", "reasons"})
        self.assertEqual(run["risk"]["level"], "LOW")
        brief = (self.room / "tasks" / tid / "rounds" / "1" / "review.md").read_text(encoding="utf-8")
        self.assertIn("Risk: **LOW**", brief)
        self.assertIn("risk: LOW", out)

    def test_summary_lists_reasons(self):
        run = {"task_id": "T-0001", "round": 1, "run_status": "COMPLETED", "verdict_hint": "NEEDS_ATTENTION",
               "risk": {"level": "HIGH", "reasons": ["high-risk paths changed: package.json"]}}
        self.assertIn("risk: HIGH - high-risk paths changed: package.json", render.summary(run, "x"))

    def test_auto_accept_needs_low_risk(self):
        roomtoml_edit.set_values(self.room / "room.toml", {"policy.auto_accept": True})
        tid = self.new_task()
        medium = {"level": "MEDIUM", "reasons": ["300+ lines"]}
        with mock.patch.object(review, "compute_risk", return_value=medium):
            code, out, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        task = Room.open(self.room).load_task(tid)
        self.assertEqual(task["status"], "AWAITING_REVIEW")
        run = read_run(self.room, tid)
        self.assertFalse(run["auto_accept"]["accepted"])
        self.assertTrue(any(b.startswith("risk is MEDIUM") for b in run["auto_accept"]["blocked_by"]))
        self.assertEqual(run["risk"]["level"], "MEDIUM")

    def test_auto_accept_allowed_for_low(self):
        roomtoml_edit.set_values(self.room / "room.toml", {"policy.auto_accept": True})
        tid = self.new_task()
        code, out, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        self.assertEqual(Room.open(self.room).load_task(tid)["status"], "ACCEPTED")
        run = read_run(self.room, tid)
        self.assertEqual(run["risk"]["level"], "LOW")
        self.assertIn("risk is LOW", run["auto_accept"]["reasons"])
        self.assertTrue(gitops.branch_exists(self.repo, f"room/{tid}"))


if __name__ == "__main__":
    unittest.main()
