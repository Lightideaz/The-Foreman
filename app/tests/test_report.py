"""`room report`: short facts per round."""
import json

from helpers import RoomCase, git

from connect_room import report


class ReportTests(RoomCase):
    def test_round_facts_fit_and_name_lead_commits(self):
        tid = self.new_task(extra="acceptance = [" + json.dumps(self.verify[0]) + "]")
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        (self.repo / "src" / "lead.js").write_text("// lead fix\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "lead: tighten the check")
        code, out, err = self.cli("report", tid)
        self.assertEqual(code, 0, err)
        lines = out.strip().splitlines()
        self.assertTrue(lines[0].startswith(f"{tid} | AWAITING_REVIEW | 1 round(s)"), lines[0])
        self.assertLessEqual(len(lines) - 1, report.MAX_ROUND_LINES)
        text = "\n".join(lines)
        for part in ("round 1 |", "tokens in", "run COMPLETED", "verdict", "verify (round): PASSED",
                     "acceptance: PASSED", "denied actions: none", "warnings:"):
            self.assertIn(part, text)
        self.assertIn("lead commits after the agent: 1:", text)
        self.assertIn("lead: tighten the check", text)

    def test_unknown_round_is_a_usage_error(self):
        tid = self.new_task()
        self.dispatch(tid, "done_ok")
        code, _, err = self.cli("report", tid, "--round", "5")
        self.assertNotEqual(code, 0)
        self.assertIn("--round 5 does not exist", err)
