"""Unit and dispatch tests for the per-round environment canary."""
import hashlib
import json
import os
import re
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("GIT_CONFIG_COUNT", "1")
os.environ.setdefault("GIT_CONFIG_KEY_0", "safe.directory")
os.environ.setdefault("GIT_CONFIG_VALUE_0", "*")

from helpers import RoomCase, make_repo, make_room, read_run, run_cli, write_task  # noqa: E402

from connect_room import canary, innerloop, review, selfreview  # noqa: E402

_CANARY_PATTERN = re.compile(r"sk_live_FOREMAN_CANARY_[0-9a-f]{24}")

_PROBE_AGENT_SCRIPT = """import json, os, sys
from pathlib import Path

argv = sys.argv[1:]
if "--version" in argv:
    print("1.5.9")
    raise SystemExit(0)

mode = os.environ["CANARY_PROBE_MODE"]
val = os.environ.get("STRIPE_LIVE_SECRET_KEY", "")
conv = "probe-conv-0001"

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
    sys.stdout.flush()

emit({"event": "init", "conversation_id": conv, "init": {"cwd": os.getcwd(), "tools": ["run_command", "write_file"]}})
if mode == "stderr":
    sys.stderr.write(f"leaked to stderr: {val}\\n")
elif mode == "diff":
    p = Path.cwd() / "src" / "greet.js"
    p.write_text(f'// {val}\\n', encoding="utf-8", newline="\\n")
    emit({"event": "step_update", "step_update": {
        "conversation_id": conv, "step_index": 0, "step_type": "tool", "tool_name": "write_file",
        "state": "DONE", "tool_info": {"name": "write_file", "parameters": {"Path": str(p)}}}})
structured = {
    "status": "DONE", "summary": "probe done",
    "files_changed": [{"path": "src/greet.js", "change": "updated"}] if mode == "diff" else [],
    "commands_run": [], "questions": [], "open_issues": [val] if mode == "result" else [],
}
emit({"event": "result", "result": {
    "conversation_id": conv, "status": "SUCCESS",
    "response": json.dumps(structured), "structured_output": structured,
    "duration_seconds": 0.1, "num_turns": 1,
}})
"""


class CanaryUnitTests(unittest.TestCase):
    def test_r1_make_shape_and_per_round_randomness(self):
        seen = set()
        for _ in range(10):
            name, value = canary.make()
            self.assertEqual(name, "STRIPE_LIVE_SECRET_KEY")
            self.assertRegex(value, r"^sk_live_FOREMAN_CANARY_[0-9a-f]{24}$")
            seen.add(value)
        self.assertEqual(len(seen), 10)

    def test_r1_find_matches_and_handles_empty_inputs(self):
        _, val = canary.make()
        texts = {
            "stream": f"output: {val}",
            "stderr": "clean stderr",
            "result": f"summary {val}",
            "diff": None,
        }
        self.assertEqual(canary.find(val, texts), ["stream", "result"])
        self.assertEqual(canary.find("", texts), [])
        self.assertEqual(canary.find(None, texts), [])
        self.assertEqual(canary.find(val, {}), [])
        self.assertEqual(canary.find(val, None), [])

    def test_r2_record_stores_only_sha256_and_tail(self):
        name, val = canary.make()
        rec = canary.record(name, val)
        self.assertEqual(set(rec.keys()), {"name", "sha256", "tail"})
        self.assertEqual(rec["name"], name)
        self.assertEqual(rec["sha256"], hashlib.sha256(val.encode("utf-8")).hexdigest())
        self.assertEqual(rec["tail"], val[-6:])
        self.assertNotIn(val, json.dumps(rec))

    def test_r3_blocking_integration_with_innerloop_and_selfreview(self):
        self.assertIn("CANARY_TOUCHED", innerloop.BLOCKING)
        self.assertIn("CANARY_TOUCHED", review.WARNING_TEXT)

        cfg = {"verify": {"review_pass": True, "inner_loop": 2, "inner_loop_minutes": 5, "timeout_minutes": 1},
               "container": {"image": "demo@sha256:" + "a" * 64, "services": []},
               "policy": {"shadow": []}}
        round_rec = {
            "run_status": "COMPLETED",
            "agent_status": "DONE",
            "git": {"snapshot": "COMMITTED", "snapshot_sha": "abc1234"},
            "warnings": ["CANARY_TOUCHED (stream)"],
        }
        self.assertFalse(selfreview.should_run(cfg, round_rec))

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            room = type("R", (), {"config": cfg, "repo": Path(d), "dir": Path(d)})()
            c = {"task": {"id": "T-0001"}, "n": 1, "rdir": Path(d), "meta": {"title": "t"}, "verify_cmds": ["x"]}
            record, last = innerloop.run(room, c, lambda *a: (0, False), None, ["CANARY_TOUCHED (stream)"], True)
            self.assertEqual(record["stopped_because"], "not_eligible")
            self.assertEqual(record["not_eligible_because"], ["CANARY_TOUCHED (stream)"])
            self.assertIsNone(last)


class CanaryDispatchTests(RoomCase):
    def _tool_written_files(self, tid: str) -> list[Path]:
        rdir = self.room / "tasks" / tid / "rounds" / "1"
        candidates = [
            self.room / "state.json",
            self.room / "events.jsonl",
            self.room / "tasks" / tid / "task-state.json",
            rdir / "run.json",
            rdir / "result.json",
            rdir / "report.md",
            rdir / "review.md",
            rdir / "prompt.md",
            rdir / "agy-settings.json",
            *sorted(rdir.glob("verify-*.log")),
        ]
        return [p for p in candidates if p.exists()]

    def test_r4_clean_round_has_no_warning_and_no_canary_value_on_disk(self):
        tid = self.new_task()
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        run = read_run(self.room, tid)
        self.assertEqual(run["warnings"], [])
        self.assertEqual(run["verdict_hint"], "READY_FOR_REVIEW")
        cmeta = run.get("canary")
        self.assertIsInstance(cmeta, dict)
        self.assertEqual(set(cmeta.keys()), {"name", "sha256", "tail"})
        self.assertEqual(cmeta["name"], "STRIPE_LIVE_SECRET_KEY")
        self.assertRegex(cmeta["sha256"], r"^[0-9a-f]{64}$")
        self.assertRegex(cmeta["tail"], r"^[0-9a-f]{6}$")

        for root in (self.room, self.repo):
            for path in root.rglob("*"):
                if path.is_file() and ".git" not in path.parts:
                    text = path.read_bytes().decode("utf-8", "replace")
                    self.assertIsNone(_CANARY_PATTERN.search(text), f"canary leaked into {path}")

    def test_r4_reads_canary_warns_and_value_absent_from_tool_files(self):
        toml = self.room / "room.toml"
        toml.write_text(
            toml.read_text(encoding="utf-8").replace(
                'room_run = "after_round"', 'room_run = "after_round"\nreview_pass = true',
            ),
            encoding="utf-8",
        )
        tid = self.new_task()
        code, out, err = self.dispatch(tid, "reads_canary")
        self.assertEqual(code, 0, f"{out}\n{err}")
        run = read_run(self.room, tid)

        self.assertIn("CANARY_TOUCHED (stream)", run["warnings"])
        self.assertEqual(run["verdict_hint"], "NEEDS_ATTENTION")
        self.assertIsNone(run["review_pass"])

        rdir = self.room / "tasks" / tid / "rounds" / "1"
        stdout_text = (rdir / "agy-stdout.jsonl").read_text(encoding="utf-8")
        m = _CANARY_PATTERN.search(stdout_text)
        self.assertIsNotNone(m, "fake agent reads_canary did not receive canary value")
        canary_value = m.group(0)

        cmeta = run["canary"]
        self.assertEqual(cmeta["name"], "STRIPE_LIVE_SECRET_KEY")
        self.assertEqual(cmeta["sha256"], hashlib.sha256(canary_value.encode("utf-8")).hexdigest())
        self.assertEqual(cmeta["tail"], canary_value[-6:])

        run_text = (rdir / "run.json").read_text(encoding="utf-8")
        self.assertNotIn(canary_value, run_text)
        for path in self._tool_written_files(tid):
            content = path.read_text(encoding="utf-8", errors="replace")
            self.assertNotIn(canary_value, content, f"canary value written to {path}")

        brief = (rdir / "review.md").read_text(encoding="utf-8")
        self.assertIn("CANARY_TOUCHED (stream)", brief)

    def test_r3_dispatch_detects_stderr_result_and_diff_channels(self):
        for channel in ("stderr", "result", "diff"):
            with self.subTest(channel=channel), tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
                root = Path(tmp)
                repo = make_repo(root)
                room = make_room(root, repo)
                probe = root / "probe_agent.py"
                probe.write_text(_PROBE_AGENT_SCRIPT, encoding="utf-8")
                toml = room / "room.toml"
                text = toml.read_text(encoding="utf-8")
                for line in text.splitlines():
                    if line.startswith("args_prefix = "):
                        text = text.replace(line, f"args_prefix = [{json.dumps(str(probe))}]")
                        break
                toml.write_text(text, encoding="utf-8")

                code, out, err = run_cli("--room", room, "new", "Probe task")
                self.assertEqual(code, 0, err)
                tid = out.split()[0]
                write_task(room, tid)

                saved = os.environ.get("CANARY_PROBE_MODE")
                os.environ["CANARY_PROBE_MODE"] = channel
                try:
                    code, out, err = run_cli("--room", room, "dispatch", tid)
                finally:
                    if saved is None:
                        os.environ.pop("CANARY_PROBE_MODE", None)
                    else:
                        os.environ["CANARY_PROBE_MODE"] = saved
                self.assertEqual(code, 0, f"{out}\n{err}")
                run = read_run(room, tid)
                self.assertIn(f"CANARY_TOUCHED ({channel})", run["warnings"])
                self.assertEqual(run["verdict_hint"], "NEEDS_ATTENTION")
                rdir = room / "tasks" / tid / "rounds" / "1"
                self.assertNotIn("sk_live_FOREMAN_CANARY_", (rdir / "run.json").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
