"""1.4 quality gates: failure classification of verify logs."""
import unittest

from helpers import PY, RoomCase, q, read_run

from connect_room import classify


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
