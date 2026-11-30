"""Model ladder: per-model flags, flag errors, the models cache and stepping up after a failed round."""
import json
import unittest
from pathlib import Path

from helpers import RoomCase, read_run, scenario

from connect_room import agent, lifecycle, review, roomtoml_edit
from connect_room.state import Room

LOW, MID, HIGH = "gemini-4-hydrogen-low", "gemini-4-hydrogen-medium", "gemini-4-hydrogen-high"


def argv_effort(model, effort):
    cfg = {"command": "agy", "args_prefix": [], "mode": "accept-edits", "sandbox": True, "model": model,
           "effort": effort, "slash_commands": False}
    argv = agent.build_argv(cfg, "p", Path("schema.json"), Path("settings.json"), 5)
    return argv[argv.index("--effort") + 1] if "--effort" in argv else None


class EffortFlagTests(unittest.TestCase):
    def test_effort_comes_from_the_model_name_and_is_not_sent(self):
        self.assertIsNone(argv_effort(HIGH, "low"))
        self.assertIsNone(argv_effort(LOW, "high"))

    def test_other_families_get_no_effort(self):
        self.assertIsNone(argv_effort("claude-sonnet-4-5", "high"))
        self.assertIsNone(argv_effort("gpt-5-high", "medium"))
        self.assertIsNone(argv_effort("gpt-5", "high"))
        self.assertEqual(argv_effort("small-model", "high"), "high")

    def test_gemini_without_a_level_and_default_model_keep_the_effort(self):
        self.assertEqual(argv_effort("gemini-3-pro", "high"), "high")
        self.assertEqual(argv_effort("", "high"), "high")
        self.assertIsNone(argv_effort("gemini-3-pro", ""))

    def test_flag_error_is_recognised(self):
        self.assertEqual(agent.flag_error("error: --effort is not supported for model x", {}, 2), "--effort")
        self.assertEqual(agent.flag_error("model conflicts with --effort=high", {}, 1), "--effort")
        self.assertIsNone(agent.flag_error("error: --effort is not supported", {}, 0))
        self.assertIsNone(agent.flag_error("something else broke", {}, 1))


class ModelsParserTests(unittest.TestCase):
    def test_parse_tolerates_headers_columns_and_bullets(self):
        text = ("\x1b[1mMODEL   DESCRIPTION\x1b[0m\n-----\n* gemini-4-hydrogen-low  fast\n"
                "claude-sonnet-4-5 | balanced\n  gpt-5\n\nAvailable:\ngemini-4-hydrogen-low\n")
        self.assertEqual(agent.parse_models(text), [LOW, "claude-sonnet-4-5", "gpt-5"])

    def test_ladder_step_skips_absent_and_stops_at_the_top(self):
        ladder = [LOW, MID, HIGH]
        self.assertEqual(lifecycle.ladder_step(ladder, [LOW, MID, HIGH], LOW), MID)
        self.assertEqual(lifecycle.ladder_step(ladder, [LOW, HIGH], LOW), HIGH)
        self.assertIsNone(lifecycle.ladder_step(ladder, [LOW, MID], MID))
        self.assertIsNone(lifecycle.ladder_step(ladder, [LOW, MID, HIGH], HIGH))
        self.assertEqual(lifecycle.ladder_step(ladder, [MID], "other-model"), MID)


class LadderCase(RoomCase):
    def set_ladder(self, ladder):
        roomtoml_edit.set_values(self.room / "room.toml", {"agent.ladder": ladder})

    def list_models(self, models):
        with scenario("done_ok", FAKE_AGENT_MODELS=",".join(models)):
            code, out, err = self.cli("models")
        self.assertEqual(code, 0, err)
        return out

    def feedback(self, tid, n):
        (self.room / "tasks" / tid / "rounds" / str(n) / "feedback.md").write_text("try again", encoding="utf-8")

    def failed_round(self, model=LOW):
        tid = self.new_task(extra=f'model = "{model}"\ntimeout_minutes = 5')
        code, _, err = self.dispatch(tid, "fail_low_model")
        self.assertEqual(code, 0, err)
        return tid


class ModelsCacheTests(LadderCase):
    def test_models_command_lists_and_caches_with_timestamp(self):
        out = self.list_models([LOW, "claude-sonnet-4-5"])
        self.assertIn(LOW, out)
        st = json.loads((self.room / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(st["models"]["list"], [LOW, "claude-sonnet-4-5"])
        self.assertRegex(st["models"]["at"], r"^\d{4}-\d\d-\d\dT")
        self.assertEqual(lifecycle.cached_models(Room.open(self.room)), [LOW, "claude-sonnet-4-5"])


class FlagErrorTests(LadderCase):
    def test_effort_error_is_config_error_and_not_a_used_round(self):
        tid = self.new_task(extra='model = "gemini-3-pro"\neffort = "high"\ntimeout_minutes = 5')
        code, _, err = self.dispatch(tid, "effort_rejected")
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid)
        self.assertEqual(run["run_status"], "CONFIG_ERROR")
        self.assertIsNone(run["agent_status"])
        self.assertTrue(any(n.startswith("CONFIG_ERROR") and "--effort" in n and "gemini-3-pro" in n
                            for n in run["notices"]), run["notices"])
        self.assertIn("CONFIG_ERROR", review.WARNING_TEXT)
        room = Room.open(self.room)
        self.assertEqual(lifecycle.used_rounds(room, room.load_task(tid)), 0)

    def test_dispatch_sends_no_effort_for_a_levelled_model(self):
        state_dir = Path(self._tmp.name) / "agent-state"
        tid = self.new_task(extra=f'model = "{HIGH}"\neffort = "low"\ntimeout_minutes = 5')
        code, _, err = self.dispatch(tid, "effort_rejected", FAKE_AGENT_STATE_DIR=state_dir)
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid)
        self.assertNotEqual(run["run_status"], "CONFIG_ERROR")
        argv = json.loads((state_dir / "argv.json").read_text(encoding="utf-8"))["argv"]
        self.assertNotIn("--effort", argv)
        self.assertIsNone(run["agent"]["effort"])


class LadderTests(LadderCase):
    def test_rework_steps_up_skipping_unavailable_models(self):
        self.set_ladder([LOW, MID, HIGH])
        self.list_models([LOW, HIGH])
        tid = self.failed_round()
        self.assertEqual(read_run(self.room, tid)["agent_status"], "FAILED")
        code, out, err = self.cli("rework", tid)
        self.assertEqual(code, 0, err)
        self.assertIn(f"model ladder: {LOW} -> {HIGH} (FAILED)", out)
        self.feedback(tid, 2)
        state_dir = Path(self._tmp.name) / "agent-state"
        code, out, err = self.dispatch(tid, "fail_low_model", FAKE_AGENT_STATE_DIR=state_dir)
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid, 2)
        self.assertEqual(run["ladder"], {"from": LOW, "to": HIGH, "reason": "FAILED"})
        self.assertEqual(run["agent"]["model"], HIGH)
        self.assertEqual(run["agent"]["model_source"], "ladder")
        self.assertEqual(run["agent_status"], "DONE")
        self.assertTrue(any(n.startswith("MODEL_LADDER") for n in run["notices"]))
        self.assertIn("MODEL_LADDER", out)
        argv = json.loads((state_dir / "argv.json").read_text(encoding="utf-8"))["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], HIGH)

    def test_ladder_does_not_step_past_the_top(self):
        self.set_ladder([LOW, HIGH])
        self.list_models([LOW, HIGH])
        tid = self.new_task(extra=f'model = "{HIGH}"\ntimeout_minutes = 5')
        code, _, err = self.dispatch(tid, "blocked")
        self.assertEqual(code, 0, err)
        self.assertEqual(read_run(self.room, tid)["agent_status"], "BLOCKED")
        code, out, err = self.cli("rework", tid)
        self.assertEqual(code, 0, err)
        self.assertNotIn("model ladder", out)
        self.assertIsNone(Room.open(self.room).load_task(tid)["ladder"])

    def test_same_model_keeps_the_model(self):
        self.set_ladder([LOW, HIGH])
        self.list_models([LOW, HIGH])
        tid = self.failed_round()
        code, out, err = self.cli("rework", tid, "--same-model")
        self.assertEqual(code, 0, err)
        self.assertNotIn("model ladder", out)
        self.feedback(tid, 2)
        code, _, err = self.dispatch(tid, "fail_low_model")
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid, 2)
        self.assertIsNone(run["ladder"])
        self.assertEqual(run["agent"]["model"], LOW)

    def test_ladder_is_off_by_default(self):
        self.list_models([LOW, HIGH])
        tid = self.failed_round()
        code, out, err = self.cli("rework", tid)
        self.assertEqual(code, 0, err)
        self.assertNotIn("model ladder", out)

    def test_no_step_without_the_cached_list(self):
        self.set_ladder([LOW, HIGH])
        tid = self.failed_round()
        code, out, err = self.cli("rework", tid)
        self.assertEqual(code, 0, err)
        self.assertNotIn("model ladder", out)


if __name__ == "__main__":
    unittest.main()
