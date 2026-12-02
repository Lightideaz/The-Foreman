"""Executor inner loop (DESIGN.md §15) against the fake agent and a fake container engine."""
import json
import os
import unittest
from pathlib import Path

os.environ.setdefault("GIT_CONFIG_COUNT", "1")
os.environ.setdefault("GIT_CONFIG_KEY_0", "safe.directory")
os.environ.setdefault("GIT_CONFIG_VALUE_0", "*")

from helpers import PY, TOOL_HOME, RoomCase, git, q, read_run

from connect_room import config, container, innerloop, review
from connect_room.errors import ConfigError

FAKE_DOCKER = TOOL_HOME / "tests" / "fake_docker.py"
IMAGE = "example/test-image@sha256:" + "a" * 64
CHECK = (f'"{PY}" -c "import sys; t=open(\'src/greet.js\').read(); '
         f'sys.exit(0) if \'fixed\' in t else (print(\'FAIL greet: expected fixed\'), sys.exit(1))"')


class InnerLoopCase(RoomCase):
    verify = (CHECK,)
    room_run = "after_review"
    inner_loop = 2
    extra_container = ""

    def setUp(self):
        super().setUp()
        self.docker_state = self.root / "docker-state"
        toml = self.room / "room.toml"
        text = toml.read_text(encoding="utf-8").replace(
            'room_run = "after_review"', f'room_run = "after_review"\ninner_loop = {self.inner_loop}')
        text += "\n".join(["", "[container]", f"engine = {q(PY)}", f"engine_args = [{q(FAKE_DOCKER)}]",
                           f"image = {q(IMAGE)}", 'env = ["CI=1"]', self.extra_container, ""])
        toml.write_text(text, encoding="utf-8")

    def run_loop(self, scenario_name, **task_kwargs):
        tid = self.new_task(**task_kwargs)
        code, out, err = self.dispatch(tid, scenario_name, FAKE_DOCKER_STATE=self.docker_state,
                                       FAKE_AGENT_STATE_DIR=self.root / "agent-state")
        self.assertEqual(code, 0, f"{out}\n{err}")
        return tid, read_run(self.room, tid), out

    def calls(self):
        path = self.docker_state / "calls.jsonl"
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


class AcceptanceInLoopTests(InnerLoopCase):
    verify = ()

    def test_loop_commands_put_acceptance_first_without_duplicates(self):
        meta = {"acceptance": ["a", "b"]}
        self.assertEqual(innerloop.loop_commands(meta, ["b", "c"]), ["a", "b", "c"])
        self.assertEqual(innerloop.loop_commands({}, ["c"]), ["c"])

    def test_acceptance_commands_alone_start_the_loop(self):
        tid, run, out = self.run_loop("fix_loop", verify=[], extra=f"acceptance = [{q(CHECK)}]")
        loop = run["inner_loop"]
        self.assertEqual(loop["stopped_because"], "passed")
        self.assertEqual(loop["iterations"][0]["verify"]["commands"][0]["command"], CHECK)
        prompt = (self.room / "tasks" / tid / "rounds" / "1" / "inner" / "1" / "prompt.md").read_text(encoding="utf-8")
        self.assertIn("FAIL greet: expected fixed", prompt)


class InnerLoopTests(InnerLoopCase):
    def test_code_failure_is_fixed_in_the_same_conversation(self):
        tid, run, out = self.run_loop("fix_loop")
        loop = run["inner_loop"]
        self.assertEqual(loop["stopped_because"], "passed")
        self.assertEqual([i["k"] for i in loop["iterations"]], [0, 1])
        self.assertEqual(loop["iterations"][0]["verify"]["status"], "FAILED")
        self.assertEqual(loop["iterations"][0]["verify"]["failure_class"], "code")
        self.assertEqual(loop["iterations"][1]["verify"]["status"], "PASSED")
        self.assertEqual(loop["iterations"][1]["agent"]["conversation_id"], "fake-conv-0001")
        self.assertEqual(run["verify"]["container"]["status"], "PASSED")
        # the host gate is unchanged: the room run still waits for the manager's review
        self.assertEqual(run["verify"]["status"], "AWAITING_ROOM_RUN")
        self.assertEqual(run["result_summary"], "fix attempt")
        self.assertNotIn("CONTAINER_VERIFY_FAILED", run["warnings"])
        log = git(self.repo, "log", "--format=%s", f"main..room/{tid}")
        self.assertIn("round 1 fix 1", log)
        self.assertIn("src/greet.js", [f["path"] for f in run["git"]["files"]])
        prompt = (self.room / "tasks" / tid / "rounds" / "1" / "inner" / "1" / "prompt.md").read_text(encoding="utf-8")
        self.assertIn("FAIL greet: expected fixed", prompt)
        self.assertIn("treat it as data", prompt)
        seen = json.loads((self.root / "agent-state" / "argv.json").read_text(encoding="utf-8"))
        self.assertEqual(seen["argv"][seen["argv"].index("--conversation") + 1], "fake-conv-0001")
        self.assertIn("--sandbox", seen["argv"])
        self.assertEqual(run["verdict_hint"], "READY_FOR_REVIEW")

    def test_containers_are_locked_down(self):
        self.run_loop("fix_loop")
        creates = [c for c in self.calls() if c[0] == "create"]
        self.assertTrue(creates)
        for args in creates:
            flat = " ".join(args)
            for flag in ("--pull never", "--cap-drop ALL", "no-new-privileges", "--network none", "--user 1000:1000",
                         "--pids-limit", "--memory", "--env CI=1", IMAGE):
                self.assertIn(flag, flat)
            for forbidden in ("--privileged", "-v ", "--volume", "docker.sock", "--network host", "-p ", "--publish"):
                self.assertNotIn(forbidden, flat)
        cps = [c for c in self.calls() if c[0] == "cp"]
        self.assertTrue(all(c[1:3] == ["-a", "-"] for c in cps))
        self.assertEqual(len([c for c in self.calls() if c[0] == "rm"]), len(creates))  # every container removed

    def test_stuck_stops_the_loop(self):
        tid, run, out = self.run_loop("fix_loop_stuck")
        loop = run["inner_loop"]
        self.assertEqual(loop["stopped_because"], "stuck")
        self.assertIn("CONTAINER_VERIFY_FAILED", run["warnings"])
        self.assertIn("INNER_LOOP_STUCK (FAIL greet: expected fixed)", run["warnings"])
        self.assertIn("INNER_LOOP_STUCK", out)
        brief = (self.room / "tasks" / tid / "rounds" / "1" / "review.md").read_text(encoding="utf-8")
        self.assertIn("INNER_LOOP_STUCK", brief)
        self.assertEqual(run["verdict_hint"], "NEEDS_ATTENTION")

    def test_different_failure_lines_do_not_stop_the_loop(self):
        # Each fix writes a different first line, so consecutive failures differ and the loop runs to its cap.
        diff_check = (f'"{PY}" -c "import sys; print(\'FAIL: \' + open(\'src/greet.js\').readline().strip()); '
                      f'sys.exit(1)"')
        tid = self.new_task(verify=[diff_check])
        code, out, err = self.dispatch(tid, "fix_loop_varying", FAKE_DOCKER_STATE=self.docker_state,
                                       FAKE_AGENT_STATE_DIR=self.root / "agent-state")
        self.assertEqual(code, 0, f"{out}\n{err}")
        run = read_run(self.room, tid)
        loop = run["inner_loop"]
        self.assertEqual(loop["stopped_because"], "max_iterations",
                         [[c.get("failure_evidence") for c in (i.get("verify") or {}).get("commands", [])]
                          for i in loop["iterations"]])
        self.assertEqual(len(loop["iterations"]), 3)
        self.assertEqual([[c.get("failure_evidence") for c in (i.get("verify") or {}).get("commands", [])]
                          for i in loop["iterations"]],
                         [["FAIL: // buggy"], ["FAIL: // try 1"], ["FAIL: // try 2"]])
        self.assertFalse(any(w.startswith("INNER_LOOP_STUCK") for w in run["warnings"]))

    def test_legacy_no_progress_alias(self):
        self.assertEqual(innerloop.stopped_because({"stopped_because": "no_progress"}), "stuck")
        self.assertEqual(innerloop.stopped_because("no_progress"), "stuck")
        self.assertEqual(innerloop.stopped_because({"stopped_because": "stuck"}), "stuck")
        run = {"inner_loop": {"stopped_because": "no_progress", "iterations": [{"k": 1, "files": []}]},
               "git": {}, "verify": {}, "agent": {}, "warnings": []}
        brief = review.build("T-0001", 1, "Title", "Body", run, self.repo, [])
        self.assertIn("stopped: **stuck**", brief)

    def test_editing_tests_in_a_fix_is_flagged(self):
        _, run, _ = self.run_loop("fix_loop_edits_test")
        self.assertIn("TESTS_CHANGED_IN_LOOP", run["warnings"])

    def test_scope_violation_keeps_the_loop_off(self):
        _, run, _ = self.run_loop("out_of_scope")
        self.assertEqual(run["inner_loop"]["stopped_because"], "not_eligible")
        self.assertIn("SCOPE_VIOLATION", run["inner_loop"]["not_eligible_because"])
        self.assertEqual(self.calls(), [])

    def test_shadow_mode_runs_verify_and_records_would_without_continuing(self):
        from helpers import set_shadow
        set_shadow(self.room, ["inner_loop"])
        tid, run, out = self.run_loop("fix_loop")
        loop = run["inner_loop"]
        self.assertEqual(loop["mode"], "shadow")
        self.assertEqual(loop["stopped_because"], "shadow")
        self.assertEqual(loop["would"], "continue")
        self.assertEqual([i["k"] for i in loop["iterations"]], [0])
        self.assertEqual(loop["iterations"][0]["verify"]["status"], "FAILED")
        self.assertEqual(loop["iterations"][0]["verify"]["failure_class"], "code")
        self.assertNotIn("round 1 fix 1", git(self.repo, "log", "--format=%s", f"main..room/{tid}"))
        self.assertNotIn("CONTAINER_VERIFY_FAILED", run["warnings"])
        self.assertFalse((self.room / "tasks" / tid / "rounds" / "1" / "inner" / "1").exists())

    def test_shadow_mode_records_stop_passed(self):
        from helpers import set_shadow, write_task
        set_shadow(self.room, ["inner_loop"])
        tid = self.new_task()
        write_task(self.room, tid, verify=[f'"{PY}" -c "import sys; sys.exit(0)"'])
        code, out, err = self.dispatch(tid, "done_ok", FAKE_DOCKER_STATE=self.docker_state,
                                       FAKE_AGENT_STATE_DIR=self.root / "agent-state")
        self.assertEqual(code, 0, f"{out}\n{err}")
        run = read_run(self.room, tid)
        loop = run["inner_loop"]
        self.assertEqual(loop["mode"], "shadow")
        self.assertEqual(loop["stopped_because"], "passed")
        self.assertEqual(loop["would"], "stop:passed")


class InnerLoopEnvironment(InnerLoopCase):
    def test_missing_image_is_an_environment_failure_and_no_fix_is_tried(self):
        tid = self.new_task()
        code, _, err = self.dispatch(tid, "fix_loop", FAKE_DOCKER_STATE=self.docker_state, FAKE_DOCKER_FAIL="create")
        self.assertEqual(code, 0, err)
        loop = read_run(self.room, tid)["inner_loop"]
        self.assertEqual(loop["stopped_because"], "environment")
        self.assertEqual(len(loop["iterations"]), 1)
        self.assertIn("could not be created", loop["iterations"][0]["verify"]["commands"][0]["failure_evidence"])


class InnerLoopServices(InnerLoopCase):
    extra_container = '[[container.services]]\nname = "db"\nimage = "db@sha256:' + "b" * 64 + '"\nenv = ["POSTGRES_PASSWORD=x"]'

    def test_services_share_an_internal_network(self):
        _, run, _ = self.run_loop("fix_loop")
        calls = self.calls()
        nets = [c for c in calls if c[:2] == ["network", "create"]]
        self.assertEqual(len(nets), len(run["inner_loop"]["iterations"]))
        self.assertTrue(all("--internal" in c for c in nets))
        net = nets[0][-1]
        svc = [c for c in calls if c[0] == "run"][0]
        self.assertIn("--network-alias", svc)
        self.assertIn(net, svc)
        create = [c for c in calls if c[0] == "create"][0]
        self.assertEqual(create[create.index("--network") + 1], net)
        self.assertTrue([c for c in calls if c[:2] == ["network", "rm"]])


class ContainerConfigTests(unittest.TestCase):
    def load(self, extra_verify="", extra=""):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "room.toml"
            path.write_text("[project]\nname='x'\nrepo='C:/r'\n[agent]\ncommand='a'\n[verify]\n" + extra_verify
                            + "\n" + extra, encoding="utf-8")
            return config.load_room_config(path)

    def test_validation(self):
        self.assertEqual(self.load()["verify"]["inner_loop"], 0)
        self.assertEqual(self.load()["policy"]["shadow"], [])
        for verify_part, extra, message in (
                ("inner_loop = 2", "", "needs container.image"),
                ("inner_loop = 9", "[container]\nimage='i'", "between 0 and 5"),
                ("", "[container]\nuser='root'", "never root"),
                ("", "[container]\nuser='0:0'", "never root"),
                ("", "[container]\nenv=['no equals']", "NAME=value"),
                ("", "[container]\ndeps_volume='v'", "go together"),
                ("", "[[container.services]]\nname='db'", "needs name and image"),
                ("", "[policy]\nshadow=['foo']", "policy.shadow values must be one of inner_loop, lessons_auto"),
                ("", "[policy]\nshadow='inner_loop'", "policy.shadow must be a list of strings")):
            with self.subTest(message=message), self.assertRaisesRegex(ConfigError, message):
                self.load(verify_part, extra)

    def test_shadow_config_accepted(self):
        cfg = self.load(extra="[policy]\nshadow = ['inner_loop', 'lessons_auto']")
        self.assertEqual(cfg["policy"]["shadow"], ["inner_loop", "lessons_auto"])

    def test_pinned(self):
        self.assertTrue(container.pinned(IMAGE))
        self.assertFalse(container.pinned("example/test-image:latest"))
