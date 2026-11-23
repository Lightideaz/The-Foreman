"""1.4 quality gates: failure classification of verify logs."""
import unittest

from helpers import PY, RoomCase, q, read_run

from connect_room import classify, review


class ClassifyTests(unittest.TestCase):
    def test_classes(self):
        self.assertEqual(classify.classify(0, False, "")["class"], None)
        self.assertEqual(classify.classify(None, True, "")["class"], "timeout")
        self.assertEqual(classify.classify(9009, False, "")["class"], "environment")
        env = classify.classify(1, False, "running\nError: connect ECONNREFUSED 127.0.0.1:5432\n  at x\n")
        self.assertEqual(env["class"], "environment")
        self.assertIn("ECONNREFUSED", env["evidence"])
        self.assertEqual(classify.classify(1, False, "'pnpmx' is not recognized as an internal or external "
                                                    "command,")["class"], "environment")
        code = classify.classify(1, False, "ok 1\nnot ok 2 - adds numbers\n  expected 3 received 4\n")
        self.assertEqual(code["class"], "code")
        self.assertIn("not ok 2", code["evidence"])

    def test_excerpt_keeps_failures_and_trims(self):
        log = "\n".join([f"pass {i}" for i in range(500)] + ["FAIL src/a.test.ts", "  expected 1", "done"])
        ex = classify.failure_excerpt(log)
        self.assertIn("FAIL src/a.test.ts", ex)
        self.assertNotIn("pass 10\n", ex)
        self.assertLess(len(ex.splitlines()), 12)
        self.assertEqual(classify.failure_excerpt("a\nb"), "a\nb")  # nothing matched: the tail

    def test_dominant(self):
        self.assertEqual(classify.dominant(["code", None, "environment"]), "environment")
        self.assertIsNone(classify.dominant([None]))


class ReviewBriefTests(unittest.TestCase):
    def test_section_and_risky_hunks(self):
        body = "## Goal\nx\n## Requirements\n1. R1 do a\n2. R2 do b\n## Do not\nnothing\n"
        self.assertEqual(review._section(body, ("requirements",)), "1. R1 do a\n2. R2 do b")
        diff = ("diff --git a/src/a.test.js b/src/a.test.js\n--- a/src/a.test.js\n+++ b/src/a.test.js\n"
                "@@ -1,2 +1,2 @@\n-expect(x).toBe(1)\n+it.only('x', () => {})\n"
                "diff --git a/docs/x.md b/docs/x.md\n--- a/docs/x.md\n+++ b/docs/x.md\n@@ -1 +1 @@\n-a\n+b\n"
                "diff --git a/src/ok.js b/src/ok.js\n--- a/src/ok.js\n+++ b/src/ok.js\n@@ -1 +1 @@\n-a\n+b\n")
        hunks = review.risky_hunks(diff, ["docs/"], [])
        self.assertEqual([h["path"] for h in hunks], ["src/a.test.js", "docs/x.md"])
        self.assertIn("assertion removed", hunks[0]["reasons"])
        self.assertIn("test skipped or focused", hunks[0]["reasons"])
        self.assertEqual(hunks[1]["reasons"], ["protected path"])


class ReviewBriefRound(RoomCase):
    def test_round_writes_review_md(self):
        tid = self.new_task()
        task_md = self.room / "tasks" / tid / "task.md"
        task_md.write_text(task_md.read_text(encoding="utf-8")
                           + "\n## Requirements\n- R1 greet the user\n\n## Acceptance criteria\n- tests pass\n",
                           encoding="utf-8")
        code, out, err = self.dispatch(tid, "risky")
        self.assertEqual(code, 0, err)
        self.assertIn("read review.md first", out)
        run = read_run(self.room, tid)
        self.assertEqual(run["review"], "review.md")
        text = (self.room / "tasks" / tid / "rounds" / "1" / "review.md").read_text(encoding="utf-8")
        for part in ("# Review brief", "R1 greet the user", "tests pass", "## Checks", "## Diff: 2 files",
                     "`src/greet.test.js` (test)", "test skipped or focused", "TODO left in", "error swallowed",
                     "added greeting with tests"):
            self.assertIn(part, text)


class VerifyClassification(RoomCase):
    def test_environment_failure_is_named_in_run_and_summary(self):
        cmd = f'"{PY}" -c "import sys; print(\'connect ECONNREFUSED 127.0.0.1:5432\'); sys.exit(1)"'
        tid = self.new_task(verify=[cmd])
        code, out, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid)
        self.assertEqual(run["verify"]["status"], "FAILED")
        self.assertEqual(run["verify"]["failure_class"], "environment")
        self.assertEqual(run["verify"]["commands"][0]["failure_class"], "environment")
        self.assertNotIn("reruns", run["verify"]["commands"][0])  # environment failures are not rerun
        self.assertIn("FAIL env", out)
        self.assertIn("not the code", out)

    def test_flaky_command_passes_on_rerun_with_a_warning(self):
        flag = self.root / "flaky.flag"
        cmd = (f'"{PY}" -c "import pathlib,sys; p=pathlib.Path({q(flag)!r}); '
               f'sys.exit(0) if p.exists() else (p.write_text(\'x\'), print(\'FAIL first\'), sys.exit(1))"')
        tid = self.new_task(verify=[cmd])
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        row = read_run(self.room, tid)["verify"]["commands"][0]
        run = read_run(self.room, tid)
        self.assertEqual(run["verify"]["status"], "PASSED")
        self.assertEqual((row["failure_class"], row["first_exit_code"], row["room_exit_code"]), ("flaky", 1, 0))
        self.assertEqual(len(row["reruns"]), 1)
        self.assertIn("FLAKY_VERIFY", run["warnings"])

    def test_code_failure_in_manual_verify(self):
        self.room_run = "after_review"
        bad = f'"{PY}" -c "import sys; print(\'not ok 1 - math\'); sys.exit(1)"'
        tid = self.new_task(verify=[bad])
        self.dispatch(tid, "done_ok")
        code, out, err = self.cli("verify", tid)
        self.assertEqual(code, 0, err)
        self.assertIn("FAIL code", out)
        import json
        rec = json.loads((self.room / "tasks" / tid / "rounds" / "1" / "verify-manual-1.json")
                         .read_text(encoding="utf-8"))
        self.assertEqual(rec["failure_class"], "code")
        self.assertEqual(rec["commands"][0]["reruns"][0]["exit_code"], 1)


class LessonsTests(RoomCase):
    def test_lessons_are_added_listed_and_injected(self):
        code, out, _ = self.cli("lesson", "list")
        self.assertIn("no lessons yet", out)
        code, out, err = self.cli("lesson", "add", "  Use the shared error codes,   never literal strings ")
        self.assertEqual(code, 0, err)
        self.assertIn("1 lesson(s)", out)
        code, out, _ = self.cli("lesson", "add", "Use the shared error codes, never literal strings")
        self.assertIn("already there", out)
        self.cli("lesson", "add", "Every list query filters by workspace")
        self.assertEqual(self.cli("lesson", "add", "")[0], 2)
        code, out, _ = self.cli("lesson", "list")
        self.assertIn("2. Every list query filters by workspace", out)
        text = (self.room / "LESSONS.md").read_text(encoding="utf-8")
        self.assertIn("- Use the shared error codes, never literal strings\n", text)
        state_dir = self.root / "agent-state"
        tid = self.new_task()
        code, _, err = self.dispatch(tid, "done_ok", FAKE_AGENT_STATE_DIR=state_dir)
        self.assertEqual(code, 0, err)
        import json
        prompt = json.loads((state_dir / "argv.json").read_text(encoding="utf-8"))["prompt"]
        self.assertIn("## Known pitfalls in this project", prompt)
        self.assertIn("- Every list query filters by workspace", prompt)
        self.assertLess(prompt.index("## Task"), prompt.index("## Known pitfalls"))
        self.assertEqual(read_run(self.room, tid)["lessons_count"], 2)
        self.assertIn("lesson_added", (self.room / "events.jsonl").read_text(encoding="utf-8"))

    def test_comments_and_headings_are_ignored(self):
        from connect_room import lessons
        (self.room / "LESSONS.md").write_text("# Lessons\n<!-- a\nmulti-line comment -->\n\n* one\ntwo\n- one\n",
                                             encoding="utf-8")
        self.assertEqual(lessons.read(self.room), ["one", "two"])


class RequirementMapTests(unittest.TestCase):
    def test_ids_come_from_the_requirements_section(self):
        from connect_room import reqmap
        body = "## Goal\nSee R7 elsewhere\n## Requirements\n- R1 greet\n- R2 farewell (like R1)\n- R10 log\n## Do not\nR3\n"
        self.assertEqual(reqmap.requirement_ids(body), ["R1", "R2", "R10"])
        self.assertEqual(reqmap.requirement_ids("## Goal\nno numbers, PR12 and R2D2 do not count\n"), [])
        self.assertEqual(reqmap.requirement_ids("Do R1 and R2.\n"), ["R1", "R2"])

    def test_check(self):
        from connect_room import reqmap
        out = reqmap.check(["R1", "R2"], [{"id": "R1", "files": ["a.js"], "tests": ["adds"]}],
                           ["a.js"], "test('adds', ...)")
        self.assertEqual(out["rows"][0]["check"], "ok")
        self.assertEqual(out["gaps"], ["R2: not mapped"])


class RequirementMapRound(RoomCase):
    def test_round_checks_the_map_against_the_diff(self):
        state_dir = self.root / "agent-state"
        tid = self.new_task()
        task_md = self.room / "tasks" / tid / "task.md"
        task_md.write_text(task_md.read_text(encoding="utf-8")
                           + "\n## Requirements\n- R1 greet by name\n- R2 say goodbye\n- R3 log it\n", encoding="utf-8")
        code, _, err = self.dispatch(tid, "reqmap", FAKE_AGENT_STATE_DIR=state_dir)
        self.assertEqual(code, 0, err)
        import json
        prompt = json.loads((state_dir / "argv.json").read_text(encoding="utf-8"))["prompt"]
        self.assertIn("requirement_map, give one entry per requirement (R1, R2, R3)", prompt)
        run = read_run(self.room, tid)
        self.assertEqual(run["result_status"], "VALID")
        rmap = run["requirement_map"]
        self.assertEqual([r["check"] for r in rmap["rows"]][0], "ok")
        gaps = "\n".join(rmap["gaps"])
        self.assertIn("R2: files not changed in this task: src/other.js", gaps)
        self.assertIn("R2: test names not found in the diff: a test nobody wrote", gaps)
        self.assertIn("R3: not mapped", gaps)
        self.assertIn("R9: mapped, but the task has no such requirement", gaps)
        self.assertIn("REQUIREMENT_MAP_GAPS", run["warnings"])
        brief = (self.room / "tasks" / tid / "rounds" / "1" / "review.md").read_text(encoding="utf-8")
        self.assertIn("| R1 | src/greet.js, src/greet.test.js | greets the user by name | ok |", brief)

    def test_no_numbered_requirements_means_no_map(self):
        tid = self.new_task()
        self.dispatch(tid, "done_ok")
        run = read_run(self.room, tid)
        self.assertIsNone(run["requirement_map"])
        self.assertNotIn("REQUIREMENT_MAP_GAPS", run["warnings"])


class ToolPruneTests(RoomCase):
    def test_denied_tools_are_named_recorded_and_flagged(self):
        state_dir = self.root / "agent-state"
        tid = self.new_task()
        code, _, err = self.dispatch(tid, "uses_denied_tool", FAKE_AGENT_STATE_DIR=state_dir)
        self.assertEqual(code, 0, err)
        import json
        prompt = json.loads((state_dir / "argv.json").read_text(encoding="utf-8"))["prompt"]
        self.assertIn("Tools you must not use in this project: *browser*, run_workflow", prompt)
        run = read_run(self.room, tid)
        t = run["tools"]
        self.assertEqual(t["enforcement"], "detect")
        self.assertEqual(t["offered"], 9)
        self.assertEqual(t["denied_offered"], ["browser_click_element", "generate_image", "invoke_subagent",
                                               "open_browser_url", "run_workflow", "search_web"])
        self.assertEqual(t["used_denied"], ["search_web"])
        self.assertIn("DENIED_TOOL_USED", run["warnings"])

    def test_essential_tools_cannot_be_denied(self):
        from connect_room import config
        from connect_room.errors import ConfigError
        toml = self.room / "room.toml"
        toml.write_text(toml.read_text(encoding="utf-8").replace(
            'mode = "accept-edits"', 'mode = "accept-edits"\ndenied_tools = ["run_*"]'), encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "run_command"):
            config.load_room_config(toml)


class LikelyStuckTests(RoomCase):
    def seed_history(self, durations):
        from connect_room import store
        for i, d in enumerate(durations, 90):
            tdir = self.room / "tasks" / f"T-{i:04d}"
            (tdir / "rounds" / "1").mkdir(parents=True)
            store.write_json(tdir / "task-state.json", {"id": f"T-{i:04d}", "status": "ACCEPTED", "rounds": 1})
            store.write_json(tdir / "rounds" / "1" / "run.json", {"run_status": "COMPLETED", "duration_s": d})

    def test_usual_round_needs_five_accepted_rounds(self):
        from connect_room import history
        from connect_room.state import Room
        self.seed_history([10, 20, 30, 40])
        self.assertIsNone(history.usual_round(Room.open(self.room)))
        from connect_room import store
        tdir = self.room / "tasks" / "T-0099"
        (tdir / "rounds" / "1").mkdir(parents=True)
        store.write_json(tdir / "task-state.json", {"id": "T-0099", "status": "ACCEPTED", "rounds": 1})
        store.write_json(tdir / "rounds" / "1" / "run.json", {"run_status": "COMPLETED", "duration_s": 50})
        self.assertEqual(history.usual_round(Room.open(self.room)),
                         {"median_s": 30.0, "samples": 5, "threshold_s": 75.0})

    def test_a_slow_round_is_flagged_but_not_killed(self):
        self.seed_history([0.2, 0.2, 0.3, 0.3, 0.4])
        tid = self.new_task()
        code, out, err = self.dispatch(tid, "slow", FAKE_AGENT_SLEEP="2.5")
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid)
        self.assertEqual(run["run_status"], "COMPLETED")
        sw = run["stuck_watch"]
        self.assertEqual((sw["median_s"], sw["samples"], sw["threshold_s"]), (0.3, 5, 0.8))
        self.assertIsNotNone(sw["flagged_at_s"])
        self.assertTrue(any(n.startswith("LIKELY_STUCK") for n in run["notices"]))
        self.assertIn("LIKELY_STUCK", out)
        self.assertIn("round_likely_stuck", (self.room / "events.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(run["verdict_hint"], "READY_FOR_REVIEW")  # a notice, not a warning

    def test_no_history_means_no_watch(self):
        tid = self.new_task()
        self.dispatch(tid, "done_ok")
        sw = read_run(self.room, tid)["stuck_watch"]
        self.assertEqual((sw["samples"], sw["threshold_s"], sw["flagged_at_s"]), (0, None, None))
