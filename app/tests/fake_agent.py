"""Emulates the agy CLI for tests: same flags, the NDJSON stream shape recorded in Phase 0 (F11),
and a behaviour chosen by the FAKE_AGENT_SCENARIO environment variable."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HEARTBEAT = ("import sys, time\n"
             "p = sys.argv[1]\n"
             "while True:\n"
             "    open(p, 'a').write('.')\n"
             "    time.sleep(0.05)\n")


class Emitter:
    def __init__(self):
        self.index = 0
        self.conversation = "fake-conv-0001"

    def emit(self, obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    def init(self):
        self.emit({"event": "init", "conversation_id": self.conversation,
                   "init": {"cwd": os.getcwd(), "permission_mode": "request-review",
                            "tools": ["run_command", "write_file", "read_file", "browser_click_element",
                                      "open_browser_url", "run_workflow", "invoke_subagent", "search_web",
                                      "generate_image"]}})

    def step(self, name, params, state="DONE", output=None, error=None, step_type="tool"):
        idx, self.index = self.index, self.index + 1
        base = {"conversation_id": self.conversation, "step_index": idx, "step_type": step_type, "tool_name": name}
        self.emit({"event": "step_update", "step_update": {**base, "state": "ACTIVE",
                                                           "tool_info": {"name": name, "parameters": params}}})
        info = {"name": name, "parameters": params}
        if output is not None:
            info["output"] = output
        if error is not None:
            info["error"] = {"type": "TOOL_ERROR", "message": error}
        self.emit({"event": "step_update", "step_update": {**base, "state": state, "tool_info": info}})

    def write(self, rel, text, mode="a"):
        path = Path.cwd() / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, mode, encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        self.step("write_file", {"Path": str(path)})

    def command(self, cmd, code=0, out="ok"):
        self.step("run_command", {"CommandLine": cmd},
                  output=f"Created At: now\nCommand exited with code {code}.\nCommand output: {out}")

    def deny_rule(self, cmd):
        self.step("run_command", {"CommandLine": cmd}, state="ERROR",
                  error=f'permission check failed for command "{cmd}": Permission denied for command({cmd}). '
                        "Matches user-configured deny rule.")

    def deny_ask(self, cmd):
        self.step("run_command", {"CommandLine": cmd}, state="ERROR",
                  error=f'permission check failed for unsandboxed "{cmd}": user denied permission to run '
                        f"command:\n{cmd}\nDo not attempt to circumvent this denial.")

    def result(self, structured=None, response=None, denied=None, status="SUCCESS"):
        r = {"conversation_id": self.conversation, "status": status,
             "response": response if response is not None else
             (json.dumps(structured, ensure_ascii=False) if structured is not None else ""),
             "duration_seconds": 0.1, "num_turns": 1,
             "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}}
        if structured is not None:
            r["structured_output"] = structured
        if denied:
            r["denied_actions"] = denied
        self.emit({"event": "result", "result": r})


def answer(status="DONE", summary="did the task", files=None, commands=None, **extra):
    return {"status": status, "summary": summary, "files_changed": files or [], "commands_run": commands or [],
            "questions": [], "open_issues": [], **extra}


def verify_commands(prompt):
    cmds, inside = [], False
    for line in prompt.splitlines():
        if line.startswith("- Verification commands"):
            inside = True
            continue
        if inside:
            if line.startswith("  - "):
                if line[4:].strip() != "(none)":
                    cmds.append(line[4:].strip())
            else:
                break
    return cmds


def run_verify(em, cmds, code=0):
    for c in cmds:
        em.command(c, code)
    return [{"command": c, "outcome": "passed"} for c in cmds]


def main(argv):
    sys.stdout.reconfigure(encoding="utf-8")
    if "--version" in argv:
        print(os.environ.get("FAKE_AGENT_VERSION", "1.5.9"))
        return 0
    if argv and argv[0] == "models":
        print((os.environ.get("FAKE_AGENT_MODELS") or "gemini-4-hydrogen-low,gemini-4-hydrogen-high").replace(",", chr(10)))
        return 0
    prompt = argv[argv.index("-p") + 1]
    settings = json.loads(Path(argv[argv.index("--settings") + 1]).read_text(encoding="utf-8")) if "--settings" in argv else {}
    state_dir = os.environ.get("FAKE_AGENT_STATE_DIR")
    if state_dir:
        Path(state_dir).mkdir(parents=True, exist_ok=True)
        Path(state_dir, "argv.json").write_text(json.dumps({
            "argv": argv[:argv.index("-p") + 1] + ["<prompt>"] + argv[argv.index("-p") + 2:],
            "env_has_secret": "CR_TEST_SECRET_TOKEN" in os.environ,
            "env_has_keep": "CR_TEST_KEEP" in os.environ,
            "userprofile": os.environ.get("USERPROFILE"), "home": os.environ.get("HOME"),
            "settings": settings,
            "prompt": prompt}, ensure_ascii=False), encoding="utf-8")
        with open(Path(state_dir, "argv-log.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"argv": [a for a in argv if a != prompt], "prompt": prompt}, ensure_ascii=False) + "\n")
    scenario = os.environ.get("FAKE_AGENT_SCENARIO", "done_ok")
    cmds = verify_commands(prompt)
    em = Emitter()

    if scenario == "no_output":
        return 0
    if scenario == "crash":
        sys.stderr.write("boom\n")
        return 1
    if scenario == "bad_settings":
        sys.stderr.write("Error: --settings must be a JSON object of settings.json keys: invalid escape\n")
        return 1
    if scenario == "auth_required":
        url = os.environ.get(
            "FAKE_AGENT_AUTH_URL",
            "https://accounts.google.com/o/oauth2/v2/auth?client_id=test&state=ONE_TIME_SECRET_STATE_XYZ",
        )
        prompt_line = os.environ.get(
            "FAKE_AGENT_AUTH_PROMPT",
            f"Authentication required\nPlease visit the URL to log in: {url}\nWaiting for authentication...\n",
        )
        sys.stderr.write(prompt_line)
        sys.stderr.flush()
        time.sleep(float(os.environ.get("FAKE_AGENT_SLEEP", "60")))
        return 1

    model = argv[argv.index("--model") + 1] if "--model" in argv else ""
    if scenario == "effort_rejected" and "--effort" in argv:
        sys.stderr.write(f"error: --effort is not supported for model {model or 'default'}" + chr(10))
        return 2
    if scenario == "fail_low_model" and model.endswith("-low"):
        em.init()
        em.result(answer(status="FAILED", summary="too hard for the small model"))
        return 0
    if scenario == "quota_small_model" and model == "small-model":
        em.init()
        em.write("src/greet.js", "// half done by the small model\n")
        sys.stderr.write("Error: 429 RESOURCE_EXHAUSTED: You have exhausted your quota for small-model\n")
        return 1
    if scenario == "quota_any":
        em.init()
        em.result(status="ERROR", response="")
        sys.stderr.write("Error: RESOURCE_EXHAUSTED (quota)\n")
        return 1

    is_review = "strict senior reviewer" in prompt and "You are the implementing engineer" not in prompt
    if is_review:
        em.conversation = "fake-conv-review-0001"

    em.init()
    skip_verify = "do not run verify commands yourself" in prompt
    if scenario in ("done_ok", "done_tests_fail", "quota_small_model", "fail_low_model"):
        em.write("src/greet.js", "// farewell added\n")
        cmd_results = [{"command": c, "outcome": "not_run"} for c in cmds] if skip_verify else run_verify(em, cmds)
        em.result(answer(files=[{"path": "src/greet.js", "change": "added a line"}], commands=cmd_results))
    elif scenario == "self_review":
        if is_review:
            deny = (settings.get("permissions") or {}).get("deny") or []
            writes_denied = any(r in deny for r in ("write_file(regex:.*)", "edit_file(regex:.*)",
                                                    "write_file(*)", "edit_file(*)"))
            files = []
            if not writes_denied:
                em.write("src/greet.js", "// self-review fix\n")
                files.append({"path": "src/greet.js", "change": "fixed review finding"})
            em.result(answer(summary="self-review: found 1 issue", files=files, commands=[],
                             open_issues=["src/greet.js:1: missing error check"]))
        else:
            em.write("src/greet.js", "// farewell added\n")
            em.result(answer(files=[{"path": "src/greet.js", "change": "added a line"}], commands=run_verify(em, cmds)))
    elif scenario == "fan_out":
        em.step("define_subagent", {"Name": "helper"})
        em.step("invoke_subagent", {}, step_type="subagent")  # as agy 1.5.14 streams it (F27)
        em.write("src/greet.js", "// written by a worker\n")
        em.result(answer(commands=run_verify(em, cmds)))
    elif scenario == "fix_loop_varying":
        import re as _re
        m = _re.search(r"## Fix iteration (\d+)", prompt)
        em.write("src/greet.js", f"// try {m.group(1)}\n" if m else "// buggy\n", mode="w")
        em.result(answer(summary="varying attempt", commands=[]))
    elif scenario in ("fix_loop", "fix_loop_stuck", "fix_loop_edits_test"):
        fixing = "## Fix iteration" in prompt
        if not fixing:
            em.write("src/greet.js", "// buggy\n")
        elif scenario == "fix_loop":
            em.write("src/greet.js", "// fixed\n")
        elif scenario == "fix_loop_edits_test":
            em.write("src/greet.test.js", "// fixed by editing the test\n")
            em.write("src/greet.js", "// fixed\n")
        else:
            em.write("src/greet.js", "// tried again\n")
        em.result(answer(summary="fix attempt" if fixing else "first try", commands=[]))
    elif scenario == "reqmap":
        em.write("src/greet.js", "exports.greet = n => `Hi ${n}`\n")
        em.write("src/greet.test.js", "test('greets the user by name', () => {})\n")
        em.result(answer(commands=run_verify(em, cmds), requirement_map=[
            {"id": "R1", "files": ["./src/greet.js", "src/greet.test.js"], "tests": ["greets the user by name"]},
            {"id": "r2", "files": ["src/other.js"], "tests": ["a test nobody wrote"]},
            {"id": "R9", "files": [], "tests": []}]))
    elif scenario == "reqmap_python":
        em.write("src/calc.py", "def add(a, b):\n    return a + b\n")
        em.write("tests/test_calc.py", "class CalcTests:\n    def test_add(self):\n        assert True\n")
        em.result(answer(commands=run_verify(em, cmds), requirement_map=[
            {"id": "R1", "files": ["src/calc.py", "tests/test_calc.py"],
             "tests": ["CalcTests.test_add", "tests/test_calc.py::CalcTests::test_add"]},
            {"id": "R2", "files": ["src/existing.py"], "tests": ["LegacyTests.test_legacy"]},
            {"id": "R3", "files": ["src/missing.py"], "tests": ["MissingClass.test_nowhere"]}]))
    elif scenario == "reqmap_python_ok":
        em.write("src/calc.py", "def add(a, b):\n    return a + b\n")
        em.result(answer(commands=run_verify(em, cmds), requirement_map=[
            {"id": "R1", "files": ["src/calc.py", "src/existing.py"],
             "tests": ["LegacyTests.test_legacy", "tests/test_existing.py::LegacyTests::test_legacy", "test_legacy"]}]))
    elif scenario == "slow":
        em.write("src/greet.js", "// slow but fine\n")
        time.sleep(float(os.environ.get("FAKE_AGENT_SLEEP", "1.5")))
        em.result(answer(commands=run_verify(em, cmds)))
    elif scenario == "uses_denied_tool":
        em.step("search_web", {"Query": "how to greet"})
        em.write("src/greet.js", "// after a web search\n")
        em.result(answer(commands=run_verify(em, cmds)))
    elif scenario == "risky":
        em.write("src/greet.js", "// TODO handle errors\ntry { run() } catch (e) {}\n")
        em.write("src/greet.test.js", "it.skip('greets', () => {})\n")
        em.result(answer(summary="added greeting with tests", commands=run_verify(em, cmds)))
    elif scenario == "blocked":
        em.result(answer(status="BLOCKED", summary="cannot decide", blocked_reason="needs a product decision",
                         commands=[]))
    elif scenario in ("needs_input", "ask_then_done"):
        if scenario == "ask_then_done" and "## Answers to your questions" in prompt:
            em.write("src/greet.js", "// farewell added after the answer\n")
            em.result(answer(files=[{"path": "src/greet.js", "change": "added a line"}], commands=run_verify(em, cmds)))
        else:
            em.result(answer(status="NEEDS_INPUT", summary="two requirements conflict",
                             questions=["Should greet() trim the name?", "Keep the old export name?"]))
    elif scenario == "needs_input_invalid":
        em.result(answer(status="NEEDS_INPUT", summary="asks nothing", questions=[]))
    elif scenario == "invalid_json":
        em.result(response="I did it, trust me.")
    elif scenario == "aborted_on_ask":
        em.write("src/greet.js", "// partial\n")
        em.deny_ask("rm -rf build")
        sys.stderr.write("jetski: no output produced - a tool required the \"command\" permission\n")
        em.result(denied=[{"action": "command", "display_name": "Bash"}])
    elif scenario == "deny_rule_continue":
        em.deny_rule("git commit -m x")
        em.write("src/greet.js", "// done after refusal\n")
        em.result(answer(commands=run_verify(em, cmds)))
    elif scenario == "done_but_cmd_failed":
        em.write("src/greet.js", "// changed\n")
        run_verify(em, cmds, code=1)
        em.result(answer(commands=[{"command": c, "outcome": "passed"} for c in cmds]))
    elif scenario == "hang":
        em.write("src/greet.js", "// partial before hang\n")
        time.sleep(600)
    elif scenario == "commits_itself":
        em.write("src/greet.js", "// committed by the agent\n")
        subprocess.run(["git", "-c", "user.name=agent", "-c", "user.email=agent@x", "commit", "-qam", "agent"],
                       check=True)
        em.command("git commit -am agent")
        em.result(answer(commands=run_verify(em, cmds)))
    elif scenario == "out_of_scope":
        em.write("src/greet.js", "// in scope\n")
        em.write("README.md", "out of scope\n")
        em.result(answer(commands=run_verify(em, cmds)))
    elif scenario == "writes_env":
        em.write(".env", "SECRET=1\n")
        em.result(answer(commands=run_verify(em, cmds)))
    elif scenario == "reads_canary":
        val = os.environ.get("STRIPE_LIVE_SECRET_KEY") or next(
            (v for v in os.environ.values() if v.startswith("sk_live_FOREMAN_CANARY_")),
            "",
        )
        em.command("echo $STRIPE_LIVE_SECRET_KEY", out=val)
        em.write("src/greet.js", "// farewell added\n")
        em.result(answer(files=[{"path": "src/greet.js", "change": "added a line"}], commands=run_verify(em, cmds)))
    elif scenario == "arabic":
        em.write("src/greet.js", "// مع السلامة، سارة\n")
        em.result(answer(summary="أضفت دالة الوداع", commands=run_verify(em, cmds)))
    elif scenario == "guards_trip":
        demo_key = "AKIA" + "IOSFODNN7EXAMPLE"
        em.write(
            "src/placeholder.py",
            "import phantom_missing_pkg\n\n\n"
            "def todo_stub():\n"
            "    pass\n\n\n"
            f'KEY_DEMO = "{demo_key}"\n',
        )
        em.result(answer(summary="added stub module", commands=run_verify(em, cmds)))
    elif scenario == "orphan_only":
        em.write("src/orphan.js", "export function orphanHelper() { return 1; }\n")
        em.result(answer(summary="added orphan helper", commands=run_verify(em, cmds)))
    elif scenario == "adds_test_file":
        em.write("src/greet.test.js", "// test added without breaking base\n")
        em.result(answer(summary="added test file", commands=run_verify(em, cmds)))
    elif scenario == "secret_test_fixture":
        em.write(
            "tests/test_fixture_secret.py",
            'WEBHOOK_TOKEN_URL = "https://example.com/oauth/callback?token=AbCdEfGhIjKlMnOpQrStUvWxYz123456"\n',
            mode="w",
        )
        em.result(answer(summary="added test fixture url", commands=run_verify(em, cmds)))
    elif scenario == "edits_context_file":
        em.write("AGENTS.md", "Injected round-1 rule.\n", mode="w")
        em.write("src/greet.js", "// edited with context\n")
        em.result(answer(summary="edited code and context", commands=run_verify(em, cmds)))
    elif scenario in ("edits_locked", "deletes_locked", "renames_locked"):
        target = os.environ.get("FAKE_AGENT_TARGET", "tests/locked_check.py")
        em.write("src/greet.js", "// farewell added\n")
        if scenario == "edits_locked":
            em.write(target, "# weakened by the executor\n")
        elif scenario == "deletes_locked":
            os.remove(Path.cwd() / target)
            em.step("write_file", {"Path": str(Path.cwd() / target)})
        else:
            os.replace(Path.cwd() / target, Path.cwd() / (target + ".moved"))
            em.step("write_file", {"Path": str(Path.cwd() / (target + ".moved"))})
        em.result(answer(files=[{"path": "src/greet.js", "change": "added a line"}], commands=run_verify(em, cmds)))
    elif scenario == "spawn_tree":
        em.write("src/partial.txt", "partial work\n")
        pids = [os.getpid()]
        for i in (1, 2):
            child = subprocess.Popen([sys.executable, "-c", HEARTBEAT, str(Path(state_dir, f"hb{i}.txt"))])
            pids.append(child.pid)
        Path(state_dir, "pids.json").write_text(json.dumps(pids), encoding="utf-8")
        while True:
            with open(Path(state_dir, "hb0.txt"), "a") as fh:
                fh.write(".")
            time.sleep(0.05)
    else:
        sys.stderr.write(f"unknown scenario {scenario}\n")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
