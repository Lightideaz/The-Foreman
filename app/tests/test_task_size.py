"""Tests for agent.self_verify_minutes and pre-launch TASK_LOOKS_BIG estimation (R1-R3)."""
import json
import tempfile
import unittest
from pathlib import Path

from helpers import OK_CMD, RoomCase, q, read_run

from connect_room import agent, config, dispatch, review, roomtoml_edit, store
from connect_room.errors import ConfigError
from connect_room.state import Room


class SelfVerifyConfigTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "room.toml"

    def tearDown(self):
        self._tmp.cleanup()

    def load(self, extra: str = "") -> dict:
        base = "[project]\nname = 'x'\nrepo = 'D:\\Some Path\\repo'\n[agent]\ncommand = 'C:\\x\\agy.exe'\n"
        self.path.write_text(base + extra, encoding="utf-8")
        return config.load_room_config(self.path)

    def test_default_and_template_self_verify_minutes(self):
        cfg = self.load()
        self.assertEqual(cfg["agent"]["self_verify_minutes"], 10)
        tpl = (Path(__file__).resolve().parent.parent / "templates" / "room.toml").read_text(encoding="utf-8")
        self.assertIn("self_verify_minutes = 10", tpl)
        rendered = (
            tpl.replace("@@NAME@@", "'demo'")
            .replace("@@REPO@@", "'D:\\demo'")
            .replace("@@BASE@@", "'main'")
            .replace("@@AGENT@@", "'C:\\agy.exe'")
        )
        self.path.write_text(rendered, encoding="utf-8")
        self.assertEqual(config.load_room_config(self.path)["agent"]["self_verify_minutes"], 10)

    def test_zero_and_positive_self_verify_minutes_accepted(self):
        self.assertEqual(self.load("self_verify_minutes = 0\n")["agent"]["self_verify_minutes"], 0)
        self.assertEqual(self.load("self_verify_minutes = 5\n")["agent"]["self_verify_minutes"], 5)

    def test_negative_self_verify_minutes_refused(self):
        for val in (-1, -10):
            with self.subTest(val=val), self.assertRaisesRegex(ConfigError, "self_verify_minutes"):
                self.load(f"self_verify_minutes = {val}\n")

    def test_non_integer_self_verify_minutes_refused(self):
        for raw in ("true", '"10"', "1.5"):
            with self.subTest(raw=raw), self.assertRaisesRegex(ConfigError, "integer"):
                self.load(f"self_verify_minutes = {raw}\n")


class SelfVerifyPromptTests(RoomCase):
    def test_prompt_text_for_10_and_0(self):
        meta = {"title": "Sample", "allowed_paths": ["src/"]}
        prompt_10 = agent.build_prompt(
            "Preamble", "T-0001", 1, "room/T-0001", meta, "## Goal\nFix bug.\n",
            [OK_CMD], [], self_verify_minutes=10,
        )
        self.assertIn("run each verify command at most once", prompt_10)
        self.assertIn("10 minutes", prompt_10)
        self.assertIn("stop waiting", prompt_10)
        self.assertIn("open_issues", prompt_10)
        self.assertIn("re-runs verify on the host", prompt_10)

        prompt_0 = agent.build_prompt(
            "Preamble", "T-0001", 1, "room/T-0001", meta, "## Goal\nFix bug.\n",
            [OK_CMD], [], self_verify_minutes=0,
        )
        self.assertIn("do not run verify commands yourself", prompt_0)
        self.assertIn("not_run", prompt_0)
        self.assertIn("re-runs verify on the host", prompt_0)

    def test_preamble_mentions_self_verify_timebox(self):
        preamble = (Path(__file__).resolve().parent.parent / "prompts" / "gemini-preamble.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("Self-verify", preamble)
        self.assertIn("at most once", preamble)
        self.assertIn("open_issues", preamble)
        self.assertIn("re-runs verify on the host", preamble)

    def test_dispatch_with_self_verify_zero(self):
        roomtoml_edit.set_values(self.room / "room.toml", {"agent.self_verify_minutes": 0})
        state_dir = Path(self._tmp.name) / "agent-state"
        tid = self.new_task()
        code, _, err = self.dispatch(tid, "done_ok", FAKE_AGENT_STATE_DIR=state_dir)
        self.assertEqual(code, 0, err)
        seen = json.loads((state_dir / "argv.json").read_text(encoding="utf-8"))
        self.assertIn("do not run verify commands yourself", seen["prompt"])
        run = read_run(self.room, tid)
        self.assertEqual(run["verify"]["status"], "PASSED")
        self.assertIsNone(run["verify"]["commands"][0]["agent_exit_code"])
        self.assertEqual(run["verify"]["commands"][0]["room_exit_code"], 0)
        self.assertEqual(run["verdict_hint"], "READY_FOR_REVIEW")


class TaskSizeNoticeTests(RoomCase):
    def _seed_accepted_round(self, tid: str, duration_s: float, score: int | None, write_task_md: bool = False):
        tdir = self.room / "tasks" / tid
        (tdir / "rounds" / "1").mkdir(parents=True)
        store.write_json(tdir / "task-state.json", {"id": tid, "status": "ACCEPTED", "rounds": 1})
        run_obj = {"run_status": "COMPLETED", "duration_s": duration_s}
        if score is not None:
            run_obj["task_size"] = {"score": score}
        store.write_json(tdir / "rounds" / "1" / "run.json", run_obj)
        if write_task_md:
            (tdir / "task.md").write_text(
                f"+++\ntitle = 'Hist {tid}'\nallowed_paths = ['src/']\n+++\n\n## Goal\nDo the thing.\n",
                encoding="utf-8",
            )

    def _new_custom_task(self, allowed: tuple[str, ...], body: str, extra: str = "") -> str:
        code, out, err = self.cli("new", "Sized task")
        self.assertEqual(code, 0, err)
        tid = out.split()[0]
        lines = ["+++", 'title = "Sized task"', f"allowed_paths = [{', '.join(q(a) for a in allowed)}]"]
        if extra:
            lines.append(extra)
        lines += ["+++", "", body.strip(), ""]
        (self.room / "tasks" / tid / "task.md").write_text("\n".join(lines), encoding="utf-8")
        return tid

    def test_small_task_has_no_notice(self):
        tid = self.new_task()
        code, out, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid)
        self.assertFalse(any(n.startswith("TASK_LOOKS_BIG") for n in run["notices"]))
        self.assertNotIn("TASK_LOOKS_BIG", out)
        self.assertIsNone(run["task_size"]["notice"])
        self.assertEqual(run["verdict_hint"], "READY_FOR_REVIEW")

    def test_many_requirements_triggers_task_looks_big(self):
        reqs = "\n".join(f"R{i}. Requirement {i}." for i in range(1, 8))
        body = f"## Goal\nBig task.\n\n## Requirements\n{reqs}\n"
        tid = self._new_custom_task(("src/",), body)
        code, out, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid)
        self.assertIn("TASK_LOOKS_BIG", out)
        self.assertIn("split it", out)
        big = [n for n in run["notices"] if n.startswith("TASK_LOOKS_BIG")]
        self.assertEqual(len(big), 1)
        self.assertIn("7 requirements", big[0])
        self.assertIn("split it", big[0])
        self.assertEqual(run["task_size"]["n_requirements"], 7)
        self.assertEqual(run["task_size"]["notice"], big[0])
        brief = (self.room / "tasks" / tid / "rounds" / "1" / "review.md").read_text(encoding="utf-8")
        self.assertIn("TASK_LOOKS_BIG", brief)

    def test_many_allowed_paths_triggers_task_looks_big(self):
        paths = ("src/greet.js",) + tuple(f"src/file_{i}.js" for i in range(15))
        self.assertEqual(len(paths), 16)
        tid = self._new_custom_task(paths, "## Goal\nTouch many files.\n")
        code, out, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid)
        self.assertIn("TASK_LOOKS_BIG", out)
        self.assertIn("split it", out)
        big = [n for n in run["notices"] if n.startswith("TASK_LOOKS_BIG")]
        self.assertEqual(len(big), 1)
        self.assertIn("16 allowed_paths", big[0])
        self.assertIn("split it", big[0])
        self.assertEqual(run["task_size"]["n_allowed_paths"], 16)
        self.assertEqual(run["verdict_hint"], "READY_FOR_REVIEW")

    def test_history_based_estimate_triggers_task_looks_big(self):
        # Baseline score for a small task (0 reqs, 1 path, ~23 body chars, 1 verify) is ~73
        tid_probe = self.new_task()
        probe_size = dispatch.estimate_task_size(Room.open(self.room), [], ["src/"], "## Goal\nDo the thing.\n",
                                                 [OK_CMD], 1)
        self.assertIsNone(probe_size["notice"])
        target_score = probe_size["score"]

        # Fewer than 5 similar-size samples -> no history-based notice
        for i in range(4):
            self._seed_accepted_round(f"T-008{i}", duration_s=50.0, score=target_score)
        no_hist = dispatch.estimate_task_size(Room.open(self.room), [], ["src/"], "## Goal\nDo the thing.\n",
                                              [OK_CMD], 1)
        self.assertEqual(no_hist["history_samples"], 0)
        self.assertIsNone(no_hist["notice"])

        # 5th similar-size sample with median 50s > 70% of 60s (42s) -> TASK_LOOKS_BIG
        self._seed_accepted_round("T-0084", duration_s=45.0, score=target_score)
        code, out, err = self.dispatch(tid_probe, "done_ok")
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid_probe)
        self.assertIn("TASK_LOOKS_BIG", out)
        self.assertIn("split it", out)
        big = [n for n in run["notices"] if n.startswith("TASK_LOOKS_BIG")]
        self.assertEqual(len(big), 1)
        self.assertIn("history median", big[0])
        self.assertIn("split it", big[0])
        self.assertEqual(run["task_size"]["history_samples"], 5)
        self.assertEqual(run["task_size"]["history_median_s"], 50.0)
        self.assertEqual(run["verdict_hint"], "READY_FOR_REVIEW")

    def test_dissimilar_history_ignored_and_task_md_fallback_works(self):
        body = "## Goal\nDo the thing.\n"
        base_score = dispatch.estimate_task_size(Room.open(self.room), [], ["src/"], body, [OK_CMD], 1)["score"]
        # Seed 5 huge tasks (score 10x larger) with long durations: must not match small task
        for i in range(5):
            self._seed_accepted_round(f"T-007{i}", duration_s=55.0, score=base_score * 10)
        small = dispatch.estimate_task_size(Room.open(self.room), [], ["src/"], body, [OK_CMD], 1)
        self.assertEqual(small["history_samples"], 0)
        self.assertIsNone(small["notice"])

        # Seed 5 older rounds without run.json task_size, using task.md fallback
        for i in range(5):
            self._seed_accepted_round(f"T-008{i}", duration_s=48.0, score=None, write_task_md=True)
        with_fallback = dispatch.estimate_task_size(Room.open(self.room), [], ["src/"], body, [OK_CMD], 1)
        self.assertEqual(with_fallback["history_samples"], 5)
        self.assertEqual(with_fallback["history_median_s"], 48.0)
        self.assertIsNotNone(with_fallback["notice"])
        self.assertTrue(with_fallback["notice"].startswith("TASK_LOOKS_BIG"))

    def test_warning_text_and_design_doc(self):
        self.assertIn("TASK_LOOKS_BIG", review.WARNING_TEXT)
        design_text = (Path(__file__).resolve().parent.parent / "docs" / "DESIGN.md").read_text(encoding="utf-8")
        app_d = design_text[design_text.index("## Appendix D"):]
        self.assertIn("TASK_LOOKS_BIG", app_d)
        self.assertIn("task_size", app_d)
        self.assertIn("self_verify_minutes", app_d)


if __name__ == "__main__":
    unittest.main()
