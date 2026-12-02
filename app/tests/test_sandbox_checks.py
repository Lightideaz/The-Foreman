"""Checks the executor cannot run in its sandbox: deny-rule preflight at dispatch and the doctor check."""
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from helpers import OK_CMD, RoomCase, q, read_run

from connect_room import agent, cli

DENY_PNPM_EXEC = "command(regex:^pnpm (add|dlx|exec)( .*)?$)"


class DeniedCommandsTests(unittest.TestCase):
    def test_matches_command_deny_rules_only(self):
        rules = [DENY_PNPM_EXEC, "write_file(/repo/.git/)", "command(regex:([)"]
        hits = agent.denied_commands(rules, ["pnpm exec vitest run a.test.ts", "pnpm run test", " pnpm dlx x "])
        self.assertEqual([c for c, _ in hits], ["pnpm exec vitest run a.test.ts", " pnpm dlx x "])
        self.assertEqual(hits[0][1], DENY_PNPM_EXEC)

    def test_prompt_names_denied_checks(self):
        prompt = agent.build_prompt("pre", "T-0001", 1, "room/T-0001", {}, "body", ["pnpm exec x"], [],
                                    denied_checks=["pnpm exec x"])
        self.assertIn("Checks the room rules deny you", prompt)
        self.assertIn("pnpm exec x", prompt)
        self.assertNotIn("deny you", agent.build_prompt("pre", "T-0001", 1, "b", {}, "body", ["x"], []))


class DispatchPreflightTests(RoomCase):
    def test_acceptance_command_matching_a_deny_rule_is_a_notice(self):
        path = self.room / "agy-settings.base.json"
        settings = json.loads(path.read_text(encoding="utf-8"))
        word = OK_CMD.split()[0]
        settings["permissions"]["deny"].append(f"command(regex:^{agent.re2_escape(word)} -c .*$)")
        path.write_text(json.dumps(settings), encoding="utf-8")
        tid = self.new_task(extra=f"acceptance = [{q(OK_CMD)}]")
        code, out, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid)
        self.assertTrue(any(n.startswith("CHECK_DENIED_TO_EXECUTOR") for n in run["notices"]), run["notices"])
        prompt = (self.room / "tasks" / tid / "rounds" / "1" / "prompt.md").read_text(encoding="utf-8")
        self.assertIn("Checks the room rules deny you", prompt)


class DoctorSandboxTests(unittest.TestCase):
    def test_flags_executables_under_roaming(self):
        roaming = Path(os.environ.get("APPDATA") or "/home/u/.config")
        exe = roaming / "fnm" / "aliases" / "default" / "pnpm.cmd"
        with mock.patch.dict(os.environ, {"APPDATA": str(roaming)}), \
                mock.patch("connect_room.cli.shutil.which", side_effect=lambda n: str(exe) if n == "pnpm" else None):
            hits = cli.sandbox_unreadable(["pnpm run test", "python -m x", '"pnpm" run lint', "pnpm run test"])
        self.assertEqual(hits, [("pnpm", str(exe))])

    def test_nothing_without_appdata(self):
        with mock.patch.dict(os.environ, {"APPDATA": ""}):
            self.assertEqual(cli.sandbox_unreadable(["pnpm run test"]), [])


if __name__ == "__main__":
    unittest.main()
