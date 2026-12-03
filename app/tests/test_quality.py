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

    def test_capped_output_keeps_root_cause_and_summary(self):
        small = "ok 1\nok 2\n"
        self.assertEqual(classify.capped_output(small), small)
        log = "\n".join([f"pass {i} " + "x" * 60 for i in range(400)]
                        + ["FAIL src/a.test.ts", "  expected 1 received 2"]
                        + [f"later {i} " + "y" * 60 for i in range(400)]
                        + ["Tests: 1 failed, 799 passed", "Time: 3.2s"])
        out = classify.capped_output(log)
        self.assertLessEqual(len(out), classify.OUTPUT_CAP)
        self.assertIn("FAIL src/a.test.ts", out)
        self.assertIn("expected 1 received 2", out)
        self.assertTrue(out.endswith("Tests: 1 failed, 799 passed\nTime: 3.2s"))
        self.assertIn("lines folded", out)
        self.assertNotIn("pass 100 ", out)
        plain = "\n".join(f"line {i} " + "z" * 60 for i in range(500))  # no failure lines: head and tail
        out = classify.capped_output(plain, 2000)
        self.assertLessEqual(len(out), 2000)
        self.assertTrue(out.startswith("line 0 ") and "line 499 " in out)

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

    def test_auto_proposal_in_shadow_records_candidate_without_writing_file(self):
        from helpers import set_shadow
        set_shadow(self.room, ["lessons_auto"])
        cmd = f'"{PY}" -c "import sys; print(\'FAIL greet: expected fixed\'); sys.exit(1)"'
        # Round 1 of task 1: appears once -> not a candidate yet
        tid1 = self.new_task(verify=[cmd])
        code, _, err = self.dispatch(tid1, "done_ok")
        self.assertEqual(code, 0, err)
        run1 = read_run(self.room, tid1)
        self.assertEqual(run1["lessons"]["candidates"], [])
        self.assertFalse((self.room / "LESSONS.md").exists())

        # Round 1 of task 2: same failure line appears in 2nd round -> candidate recorded
        self.cli("reject", tid1, "--reason", "next")
        tid2 = self.new_task(verify=[cmd])
        code, _, err = self.dispatch(tid2, "done_ok")
        self.assertEqual(code, 0, err)
        run2 = read_run(self.room, tid2)
        self.assertIn("FAIL greet: expected fixed", run2["lessons"]["candidates"])
        # Under shadow, LESSONS.md is NEVER written
        self.assertFalse((self.room / "LESSONS.md").exists())

    def test_candidates_are_recorded_but_never_written_without_the_manager(self):
        cmd = f'"{PY}" -c "import sys; print(\'FAIL greet: expected fixed\'); sys.exit(1)"'
        tid1 = self.new_task(verify=[cmd])
        code, _, err = self.dispatch(tid1, "done_ok")
        self.assertEqual(code, 0, err)
        self.assertEqual(read_run(self.room, tid1)["lessons"]["candidates"], [])

        self.cli("reject", tid1, "--reason", "next")

        tid2 = self.new_task(verify=[cmd])
        code, _, err = self.dispatch(tid2, "done_ok")
        self.assertEqual(code, 0, err)
        self.assertIn("FAIL greet: expected fixed", read_run(self.room, tid2)["lessons"]["candidates"])
        # Without the manager's `lesson add`, LESSONS.md is never written
        self.assertFalse((self.room / "LESSONS.md").exists())

class LessonsUnitTests(unittest.TestCase):
    def test_find_candidates_unit(self):
        from connect_room import lessons
        run_a = {"verify": {"commands": [{"failure_evidence": "  FAIL  greet   "}]}}
        run_b = {"verify": {"commands": [{"failure_evidence": "FAIL greet"}]}}
        self.assertEqual(lessons.round_failure_lines(run_a), {"FAIL greet"})
        self.assertEqual(lessons.round_failure_lines(run_b), {"FAIL greet"})

    def test_find_candidates_across_tasks_and_rounds(self):
        import tempfile
        from pathlib import Path
        from connect_room import lessons, store
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            class MockRoom:
                dir = root
                def task_ids(self):
                    return ["T-0001", "T-0002"]
                def task_dir(self, tid):
                    return root / "tasks" / tid
            room = MockRoom()
            # T-0001 round 1: failure line A
            r1 = root / "tasks" / "T-0001" / "rounds" / "1"
            r1.mkdir(parents=True)
            store.write_json(r1 / "run.json", {"verify": {"commands": [{"failure_evidence": "FAIL test_a"}]}})
            # T-0002 round 1: failure line B
            r2 = root / "tasks" / "T-0002" / "rounds" / "1"
            r2.mkdir(parents=True)
            store.write_json(r2 / "run.json", {"verify": {"commands": [{"failure_evidence": "FAIL test_b"}]}})

            # Current run (T-0002 round 2) has failure line A and line C
            current_run = {"verify": {"commands": [
                {"failure_evidence": "FAIL test_a"},
                {"failure_evidence": "FAIL test_c"}
            ]}}
            cands = lessons.find_candidates(room, "T-0002", 2, current_run)
            self.assertEqual(cands, ["FAIL test_a"])

    def test_set_shadow_helper(self):
        import tempfile
        from pathlib import Path
        from helpers import set_shadow
        from connect_room import config
        with tempfile.TemporaryDirectory() as d:
            room_dir = Path(d)
            toml_path = room_dir / "room.toml"
            toml_path.write_text("[project]\nname='p'\nrepo='r'\n[agent]\ncommand='c'\n[policy]\nmax_rounds=3\n", encoding="utf-8")
            set_shadow(room_dir, ["inner_loop"])
            cfg = config.load_room_config(toml_path)
            self.assertEqual(cfg["policy"]["shadow"], ["inner_loop"])
            set_shadow(room_dir, ["inner_loop", "lessons_auto"])
            cfg = config.load_room_config(toml_path)
            self.assertEqual(cfg["policy"]["shadow"], ["inner_loop", "lessons_auto"])
            set_shadow(room_dir, [])
            cfg = config.load_room_config(toml_path)
            self.assertEqual(cfg["policy"]["shadow"], [])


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
        self.assertIn("R2: files not found: src/other.js", gaps)
        self.assertIn("R2: test names not found in diff or test files: a test nobody wrote", gaps)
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
        code, out, err = self.dispatch(tid, "slow", FAKE_AGENT_SLEEP="1.5")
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


class ElidedCodeTests(unittest.TestCase):
    def test_elided_lines_positives(self):
        diff = (
            "diff --git a/src/app.py b/src/app.py\n"
            "--- a/src/app.py\n"
            "+++ b/src/app.py\n"
            "@@ -1,3 +1,15 @@\n"
            " context 1\n"
            "+// rest of the code\n"
            "+# rest of code\n"
            "+// remain same\n"
            "+# remains the same\n"
            "+// ... existing code ...\n"
            "+// unchanged\n"
            "+# unchanged\n"
            "+/* unchanged */\n"
            "+ * logic unchanged\n"
            "+...\n"
            "+# ...\n"
            "+// ...\n"
            "+// TODO: implement\n"
            "+# TODO: implement\n"
            " context 2\n"
        )
        hits = review.elided_lines(diff)
        self.assertEqual(len(hits), 14)
        expected_patterns = [
            (2, "// rest of the code"),
            (3, "# rest of code"),
            (4, "// remain same"),
            (5, "# remains the same"),
            (6, "// ... existing code ..."),
            (7, "// unchanged"),
            (8, "# unchanged"),
            (9, "/* unchanged */"),
            (10, " * logic unchanged"),
            (11, "..."),
            (12, "# ..."),
            (13, "// ..."),
            (14, "// TODO: implement"),
            (15, "# TODO: implement"),
        ]
        for (line, text), (p, l, t) in zip(expected_patterns, hits):
            self.assertEqual(p, "src/app.py")
            self.assertEqual(l, line)
            self.assertEqual(t, text)

    def test_elided_lines_negatives(self):
        # 1. Removed lines with the same patterns
        diff_removed = (
            "diff --git a/src/app.py b/src/app.py\n"
            "--- a/src/app.py\n"
            "+++ b/src/app.py\n"
            "@@ -1,8 +1,2 @@\n"
            "-// rest of the code\n"
            "-# remains the same\n"
            "-// existing code\n"
            "-// unchanged\n"
            "-...\n"
            "-# ...\n"
            "-// ...\n"
            "-// TODO: implement\n"
            " context\n"
            "+int real_code = 1;\n"
        )
        self.assertEqual(review.elided_lines(diff_removed), [])

        # 2. Markdown files are ignored
        diff_md = (
            "diff --git a/README.md b/README.md\n"
            "--- a/README.md\n"
            "+++ b/README.md\n"
            "@@ -1 +1,7 @@\n"
            "+rest of the code\n"
            "+remains the same\n"
            "+existing code\n"
            "+// unchanged\n"
            "+...\n"
            "+TODO: implement\n"
            "diff --git a/docs/spec.markdown b/docs/spec.markdown\n"
            "--- a/docs/spec.markdown\n"
            "+++ b/docs/spec.markdown\n"
            "@@ -1 +1,2 @@\n"
            "+# ...\n"
        )
        self.assertEqual(review.elided_lines(diff_md), [])

        # 3. Ordinary prose strings that are not comments
        diff_prose = (
            "diff --git a/src/app.py b/src/app.py\n"
            "--- a/src/app.py\n"
            "+++ b/src/app.py\n"
            "@@ -1 +1,9 @@\n"
            '+status = "unchanged"\n'
            "+msg = 'the file is unchanged'\n"
            '+print("unchanged")\n'
            '+if status == "unchanged":\n'
            '+url = "https://example.com/unchanged"\n'
            '+/* note */ call("unchanged")\n'
            '+def bar(): ...\n'
            '+foo(...)\n'
            '+// TODO: fix something else\n'
        )
        self.assertEqual(review.elided_lines(diff_prose), [])

    def test_elided_lines_ignores_quoted_dots_and_catches_comment_elisions(self):
        diff = (
            "diff --git a/src/app.py b/src/app.py\n"
            "--- a/src/app.py\n"
            "+++ b/src/app.py\n"
            "@@ -1 +1,11 @@\n"
            "+single_q = '...'\n"
            '+double_q = "..."\n'
            '+triple_q_inline = """..."""\n'
            '+multi_triple = """\n'
            "+...\n"
            '+"""\n'
            "+# ... rest unchanged\n"
            "+...\n"
            "diff --git a/src/ui.ts b/src/ui.ts\n"
            "--- a/src/ui.ts\n"
            "+++ b/src/ui.ts\n"
            "@@ -1 +1,7 @@\n"
            "+const tplInline = `...`;\n"
            "+const tplMulti = `\n"
            "+...\n"
            "+`;\n"
            "+// ...\n"
            "+/* ... */\n"
        )
        hits = review.elided_lines(diff)
        self.assertEqual(
            hits,
            [
                ("src/app.py", 7, "# ... rest unchanged"),
                ("src/app.py", 8, "..."),
                ("src/ui.ts", 5, "// ..."),
                ("src/ui.ts", 6, "/* ... */"),
            ],
        )

    def test_elided_lines_stub_and_protocol_ellipsis_require_base_pattern(self):
        stub_diff = (
            "diff --git a/src/types.pyi b/src/types.pyi\n"
            "--- a/src/types.pyi\n"
            "+++ b/src/types.pyi\n"
            "@@ -1,2 +1,4 @@\n"
            " def existing() -> None: ...\n"
            "+def added() -> int:\n"
            "+    ...\n"
        )
        self.assertEqual(
            review.elided_lines(stub_diff, base_files={"src/types.pyi": "def existing() -> None: ...\n"}),
            [],
        )
        self.assertEqual(
            review.elided_lines(stub_diff, base_files={"src/types.pyi": "X = 1\n"}),
            [("src/types.pyi", 3, "    ...")],
        )

        proto_diff = (
            "diff --git a/src/iface.py b/src/iface.py\n"
            "--- a/src/iface.py\n"
            "+++ b/src/iface.py\n"
            "@@ -1,3 +1,8 @@\n"
            " from typing import Protocol\n"
            " class Store(Protocol):\n"
            "     def get(self, k: str) -> str: ...\n"
            "+    def put(self, k: str, v: str) -> None:\n"
            "+        ...\n"
            "+def real_fn() -> None:\n"
            "+    ...\n"
        )
        proto_base = (
            "from typing import Protocol\n"
            "class Store(Protocol):\n"
            "    def get(self, k: str) -> str: ...\n"
        )
        self.assertEqual(
            review.elided_lines(proto_diff, base_files={"src/iface.py": proto_base}),
            [("src/iface.py", 7, "    ...")],
        )
        new_proto_diff = (
            "diff --git a/src/new_iface.py b/src/new_iface.py\n"
            "--- /dev/null\n"
            "+++ b/src/new_iface.py\n"
            "@@ -0,0 +1,4 @@\n"
            "+from typing import Protocol\n"
            "+class Store(Protocol):\n"
            "+    def put(self, k: str) -> None:\n"
            "+        ...\n"
        )
        self.assertEqual(
            review.elided_lines(new_proto_diff),
            [("src/new_iface.py", 4, "        ...")],
        )

    def test_warning_formatting_and_limit(self):
        from pathlib import Path
        from connect_room import render
        lines = ["--- a/src/app.py", "+++ b/src/app.py", "@@ -1,3 +1,18 @@", " context"]
        for i in range(15):
            lines.append(f"+// unchanged line {i}")
        diff = "\n".join(lines) + "\n"
        hits = review.elided_lines(diff)
        self.assertEqual(len(hits), 15)
        entries = [f"{f}:{line}" for f, line, _ in hits[:10]]
        warning = f"ELIDED_CODE ({', '.join(entries)})"
        self.assertEqual(len(entries), 10)
        self.assertEqual(entries[0], "src/app.py:2")
        self.assertEqual(entries[9], "src/app.py:11")
        self.assertIn("src/app.py:11", warning)
        self.assertNotIn("src/app.py:12", warning)

        run = {
            "task_id": "T-0001", "round": 1, "run_status": "COMPLETED",
            "verdict_hint": "NEEDS_ATTENTION", "warnings": [warning],
        }
        summary_lines = render.summary(run, "/tmp/round-1")
        summary_text = "\n".join(summary_lines)
        self.assertIn(f"warnings: {warning}", summary_text)

        self.assertIn("ELIDED_CODE", review.WARNING_TEXT)
        brief = review.build("T-0001", 1, "Task Title", "## Goal\nfoo", run, Path("."), [])
        self.assertIn(f"- **{warning}**: {review.WARNING_TEXT['ELIDED_CODE']}", brief)



class ElidedCodeRound(RoomCase):
    def _set_agent_script(self, code_to_write: str):
        agent_script = self.root / "fake_elided.py"
        escaped_code = repr(code_to_write)
        agent_script.write_text(
            "import sys, json\n"
            "from pathlib import Path\n"
            "argv = sys.argv[1:]\n"
            "if '--version' in argv:\n"
            "    print('1.5.9')\n"
            "    sys.exit(0)\n"
            f"Path('src/greet.js').write_text({escaped_code}, encoding='utf-8')\n"
            "print(json.dumps({'event': 'init', 'conversation_id': 'c1', 'init': {'tools': []}}))\n"
            "res = {'status': 'SUCCESS', 'conversation_id': 'c1', 'structured_output': "
            "{'status': 'DONE', 'summary': 'done', 'files_changed': [{'path': 'src/greet.js', 'change': 'edit'}], "
            "'commands_run': [], 'questions': [], 'open_issues': []}}\n"
            "print(json.dumps({'event': 'result', 'result': res}))\n",
            encoding="utf-8"
        )
        from helpers import FAKE_AGENT
        toml_path = self.room / "room.toml"
        toml_text = toml_path.read_text(encoding="utf-8")
        toml_path.write_text(toml_text.replace(q(FAKE_AGENT), q(agent_script)), encoding="utf-8")

    def test_elided_code_warning_in_round(self):
        tid = self.new_task()
        self._set_agent_script("// unchanged\n")
        code, out, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid)
        self.assertIn("ELIDED_CODE (src/greet.js:1)", run["warnings"])
        self.assertIn("ELIDED_CODE (src/greet.js:1)", out)
        brief = (self.room / "tasks" / tid / "rounds" / "1" / "review.md").read_text(encoding="utf-8")
        self.assertIn("- **ELIDED_CODE (src/greet.js:1)**: placeholder text was written instead of code", brief)
        self.assertEqual(run["verdict_hint"], "NEEDS_ATTENTION")

    def test_elided_code_warning_limits_to_ten(self):
        tid = self.new_task()
        lines = "\n".join([f"// unchanged line {i}" for i in range(15)]) + "\n"
        self._set_agent_script(lines)
        code, out, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid)
        warning = [w for w in run["warnings"] if w.startswith("ELIDED_CODE")][0]
        inside = warning[warning.index("(") + 1:warning.rindex(")")]
        entries = [e.strip() for e in inside.split(",")]
        self.assertEqual(len(entries), 10)
        self.assertEqual(entries[0], "src/greet.js:1")
        self.assertEqual(entries[9], "src/greet.js:10")

    def test_clean_round_has_no_elided_code_warning(self):
        tid = self.new_task()
        code, out, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid)
        self.assertFalse(any(w.startswith("ELIDED_CODE") for w in run["warnings"]))


class ElidedCodeDesignTests(unittest.TestCase):
    def test_elided_code_documented_in_design(self):
        from helpers import TOOL_HOME
        design_text = (TOOL_HOME / "docs" / "DESIGN.md").read_text(encoding="utf-8")
        self.assertIn("Appendix D", design_text)
        app_d = design_text[design_text.index("## Appendix D"):]
        self.assertIn("ELIDED_CODE", app_d)
        self.assertIn("SECRET_IN_TEST_FIXTURE", app_d)
        self.assertIn("DIRTY_AFTER_ROUND", app_d)
        self.assertIn("CONTEXT_FILE_CHANGED", app_d)
        self.assertIn("leftovers", app_d)


if __name__ == "__main__":
    unittest.main()


