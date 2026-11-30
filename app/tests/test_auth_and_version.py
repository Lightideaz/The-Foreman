"""Tests for AUTH_REQUIRED handling, empty-round cap/feedback exemption, and single-baseline version checks (R1-R6)."""
import json
import os
import re
import subprocess
import time
import unittest
from pathlib import Path

# Avoid taskkill waiting on stdin in sandbox (same guard as test_foundation.py)
_real_subprocess_run = subprocess.run


def _safe_subprocess_run(*args, **kwargs):
    if args and args[0] and isinstance(args[0], list) and args[0][0] == "taskkill" and "stdin" not in kwargs:
        kwargs["stdin"] = subprocess.DEVNULL
    return _real_subprocess_run(*args, **kwargs)


subprocess.run = _safe_subprocess_run

from helpers import PY, TOOL_HOME, RoomCase, read_run, run_cli, scenario

from connect_room import config, review


class AuthRequiredTests(RoomCase):
    def test_r1_auth_required_kills_promptly_records_status_and_redacts_url(self):
        secret_url = "https://accounts.google.com/o/oauth2/v2/auth?client_id=test&state=ONE_TIME_SECRET_STATE_XYZ"
        tid = self.new_task()
        code, out, err = self.dispatch(
            tid,
            "auth_required",
            FAKE_AGENT_AUTH_URL=secret_url,
            FAKE_AGENT_SLEEP="60",
        )
        self.assertEqual(code, 0, err)

        run = read_run(self.room, tid, 1)
        self.assertLess(run["duration_s"], 5.0)
        self.assertEqual(run["run_status"], "AUTH_REQUIRED")
        self.assertIsNone(run["agent_status"])
        self.assertIn("AUTH_REQUIRED", review.WARNING_TEXT)
        self.assertTrue(
            any("AUTH_REQUIRED" in n and ("Antigravity" in n or "agy" in n) and "sign in" in n.lower()
                for n in run["notices"]),
            f"expected AUTH_REQUIRED sign-in notice, got {run['notices']}",
        )

        rdir = self.room / "tasks" / tid / "rounds" / "1"
        for text_blob in (
            (rdir / "run.json").read_text(encoding="utf-8"),
            (rdir / "review.md").read_text(encoding="utf-8"),
            (rdir / "report.md").read_text(encoding="utf-8"),
            (self.room / "events.jsonl").read_text(encoding="utf-8"),
            out,
            err,
        ):
            self.assertNotIn("ONE_TIME_SECRET_STATE_XYZ", text_blob)
            self.assertNotIn("accounts.google.com", text_blob)

    def test_r1_auth_required_triggers_on_each_prompt_phrase_and_fast_exit(self):
        phrases = (
            "Authentication required\n",
            "Please visit the URL to log in: https://example.test/auth?state=SECRET_TOKEN_1\n",
            "Waiting for authentication...\n",
        )
        for phrase in phrases:
            with self.subTest(phrase=phrase.strip()):
                tid = self.new_task()
                code, out, err = self.dispatch(
                    tid,
                    "auth_required",
                    FAKE_AGENT_AUTH_PROMPT=phrase,
                    FAKE_AGENT_SLEEP="0",
                )
                self.assertEqual(code, 0, err)
                run = read_run(self.room, tid, 1)
                self.assertEqual(run["run_status"], "AUTH_REQUIRED")
                self.assertIsNone(run["agent_status"])
                self.assertNotIn("SECRET_TOKEN_1", out)
                self.assertNotIn("SECRET_TOKEN_1", (self.room / "tasks" / tid / "rounds" / "1" / "run.json").read_text(encoding="utf-8"))
                self.assertEqual(self.cli("reject", tid)[0], 0)

    def test_r1_auth_required_does_not_trigger_model_fallback(self):
        toml = self.room / "room.toml"
        toml.write_text(
            toml.read_text(encoding="utf-8").replace(
                'mode = "accept-edits"',
                'mode = "accept-edits"\nmodel = "small-model"\nfallback_model = "backup-model"',
            ),
            encoding="utf-8",
        )
        tid = self.new_task()
        code, _, err = self.dispatch(tid, "auth_required", FAKE_AGENT_SLEEP="60")
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid, 1)
        self.assertEqual(run["run_status"], "AUTH_REQUIRED")
        self.assertEqual(len(run["agent"]["attempts"]), 1)
        self.assertIsNone(run["agent"]["model_fallback"])

    def test_r2_auth_required_does_not_consume_cap_and_allows_plain_dispatch(self):
        tid = self.new_task(extra="max_rounds = 1")
        self.assertEqual(self.dispatch(tid, "auth_required", FAKE_AGENT_SLEEP="60")[0], 0)
        self.assertEqual(read_run(self.room, tid, 1)["run_status"], "AUTH_REQUIRED")

        # Plain dispatch again without rework or feedback.md succeeds and does not hit the 1-round cap
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        r2 = read_run(self.room, tid, 2)
        self.assertEqual((r2["run_status"], r2["agent_status"]), ("COMPLETED", "DONE"))

        # Now round 2 consumed the 1-round cap, so further rework requires --override-cap
        code, _, err = self.cli("rework", tid)
        self.assertEqual(code, 3)
        self.assertIn("override-cap", err)

    def test_r2_auth_required_allows_rework_then_dispatch_without_feedback(self):
        tid = self.new_task(extra="max_rounds = 1")
        self.assertEqual(self.dispatch(tid, "auth_required", FAKE_AGENT_SLEEP="60")[0], 0)
        code, _, err = self.cli("rework", tid)
        self.assertEqual(code, 0, err)
        # Dispatch immediately without editing rounds/2/feedback.md
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        self.assertEqual(read_run(self.room, tid, 2)["run_status"], "COMPLETED")

    def test_r2_empty_crashed_round_exempt_and_preserves_unused_feedback(self):
        tid = self.new_task(extra="max_rounds = 2")
        self.assertEqual(self.dispatch(tid, "done_ok")[0], 0)
        self.assertEqual(self.cli("rework", tid)[0], 0)
        (self.room / "tasks" / tid / "rounds" / "2" / "feedback.md").write_text(
            "Please add farewell handling.", encoding="utf-8"
        )
        self.assertEqual(self.dispatch(tid, "crash")[0], 0)
        self.assertEqual(read_run(self.room, tid, 2)["run_status"], "CRASHED")

        # Round 2 had no activity and no changes, so cap (2) is not consumed and feedback is not demanded
        code, _, err = self.cli("rework", tid)
        self.assertEqual(code, 0, err)
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        prompt3 = (self.room / "tasks" / tid / "rounds" / "3" / "prompt.md").read_text(encoding="utf-8")
        self.assertIn("Please add farewell handling.", prompt3)


class VersionBaselineTests(RoomCase):
    def test_r3_check_reads_room_tested_version_when_given_and_template_otherwise(self):
        # Room has tested_version = "1.5.9"; template has a different tested_version ("1.5.14")
        with scenario("done_ok", FAKE_AGENT_VERSION="1.5.9"):
            rc_room, out_room, err_room = run_cli("--project", self.room, "check", "--json")
        self.assertEqual(rc_room, 0, err_room)
        room_checks = {r["check"]: r for r in json.loads(out_room)}
        self.assertEqual(room_checks["agent_version"]["level"], "OK")
        self.assertIn("1.5.9", room_checks["agent_version"]["text"])

        # Without a room, check uses the template's tested_version (which is not 1.5.9)
        with scenario("done_ok", FAKE_AGENT_VERSION="1.5.9"):
            # Write a tiny wrapper script for --agent since check without room passes no args_prefix
            wrapper = self.root / "fake_agy.cmd"
            wrapper.write_text(f'@"{PY}" "{TOOL_HOME / "tests" / "fake_agent.py"}" %*\n', encoding="utf-8")
            rc_no_room, out_no_room, err_no_room = run_cli("check", "--agent", str(wrapper), "--json")
        self.assertEqual(rc_no_room, 0, err_no_room)
        no_room_checks = {r["check"]: r for r in json.loads(out_no_room)}
        self.assertEqual(no_room_checks["agent_version"]["level"], "WARN")
        self.assertIn("tested with", no_room_checks["agent_version"]["text"])

    def test_r3_agent_version_accept_updates_room_toml_preserving_comments(self):
        toml_path = self.room / "room.toml"
        original = toml_path.read_text(encoding="utf-8")
        commented = original.replace(
            'tested_version = "1.5.9"',
            '# agy baseline comment\ntested_version = "1.5.9"  # inline version comment',
        )
        toml_path.write_text(commented, encoding="utf-8")

        with scenario("done_ok", FAKE_AGENT_VERSION="1.5.14"):
            rc, out, err = self.cli("agent-version")
            self.assertEqual(rc, 0, err)
            self.assertIn("1.5.14", out)
            self.assertIn("1.5.9", out)

            rc, out, err = self.cli("agent-version", "--accept")
            self.assertEqual(rc, 0, err)
            self.assertIn("accepted agent version 1.5.14", out)

            updated = toml_path.read_text(encoding="utf-8")
            self.assertIn("# agy baseline comment", updated)
            self.assertIn("# inline version comment", updated)
            self.assertEqual(config.load_room_config(toml_path)["agent"]["tested_version"], "1.5.14")

            rc_chk, out_chk, _ = self.cli("check", "--json")
            self.assertEqual(rc_chk, 0)
            checks = {r["check"]: r for r in json.loads(out_chk)}
            self.assertEqual(checks["agent_version"]["level"], "OK")

    def test_r4_version_changed_notice_shown_once_per_version_while_status_keeps_showing(self):
        tid = self.new_task()
        with scenario("done_ok", FAKE_AGENT_VERSION="1.5.14"):
            # Before dispatch, status shows the mismatch
            rc, status_out, err = self.cli("status")
            self.assertEqual(rc, 0, err)
            self.assertIn("AGENT_VERSION_CHANGED (1.5.14; tested 1.5.9)", status_out)

            # Round 1 emits AGENT_VERSION_CHANGED once
            self.assertEqual(self.cli("dispatch", tid)[0], 0)
            r1 = read_run(self.room, tid, 1)
            self.assertIn("AGENT_VERSION_CHANGED (1.5.14; tested 1.5.9)", r1["notices"])

            # Round 2 does NOT repeat AGENT_VERSION_CHANGED
            self.assertEqual(self.cli("rework", tid)[0], 0)
            (self.room / "tasks" / tid / "rounds" / "2" / "feedback.md").write_text("second round", encoding="utf-8")
            self.assertEqual(self.cli("dispatch", tid)[0], 0)
            r2 = read_run(self.room, tid, 2)
            self.assertFalse(any(n.startswith("AGENT_VERSION_CHANGED") for n in r2["notices"]))

            # status keeps showing it until accepted
            _, status_after, _ = self.cli("status")
            self.assertIn("AGENT_VERSION_CHANGED (1.5.14; tested 1.5.9)", status_after)
            _, status_json, _ = self.cli("status", "--json")
            self.assertIn("AGENT_VERSION_CHANGED (1.5.14; tested 1.5.9)", json.loads(status_json)["notices"])

        # A newer installed version (1.5.15) triggers the notice once again
        with scenario("done_ok", FAKE_AGENT_VERSION="1.5.15"):
            self.assertEqual(self.cli("rework", tid)[0], 0)
            (self.room / "tasks" / tid / "rounds" / "3" / "feedback.md").write_text("third round", encoding="utf-8")
            self.assertEqual(self.cli("dispatch", tid)[0], 0)
            r3 = read_run(self.room, tid, 3)
            self.assertIn("AGENT_VERSION_CHANGED (1.5.15; tested 1.5.9)", r3["notices"])

            # Accepting clears the notice in status and on future rounds
            self.assertEqual(self.cli("agent-version", "--accept")[0], 0)
            _, status_accepted, _ = self.cli("status")
            self.assertNotIn("AGENT_VERSION_CHANGED", status_accepted)


class AuthUIStringsTests(unittest.TestCase):
    STATIC = TOOL_HOME / "foreman_ui" / "static"

    def test_r5_ui_renders_auth_required_message_with_matching_i18n(self):
        en = json.loads((self.STATIC / "i18n" / "en.json").read_text(encoding="utf-8"))
        ar = json.loads((self.STATIC / "i18n" / "ar.json").read_text(encoding="utf-8"))
        self.assertEqual(set(en), set(ar))
        self.assertEqual(en["auth.required_msg"], "Sign in to Antigravity, then dispatch again")
        self.assertTrue(ar["auth.required_msg"].strip())
        self.assertTrue(en["badge.auth_required"].strip())
        self.assertTrue(ar["badge.auth_required"].strip())

        js = (self.STATIC / "app.js").read_text(encoding="utf-8")
        self.assertIn("AUTH_REQUIRED", js)
        self.assertIn('t("auth.required_msg")', js)
        self.assertIn("badge.auth_required", js)
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML"):
            self.assertNotIn(forbidden, js)


if __name__ == "__main__":
    unittest.main()
