"""Tests for executor token usage tracking (R1), rendering/reports/timeline (R2), and null handling (R4)."""
import json
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from helpers import PY, TOOL_HOME, RoomCase, make_repo, make_room, q, read_run

from connect_room import dispatch, receipt, render, review
from connect_room.state import Room
from foreman_ui import live, reports


def _stream_with_usage(usage: dict | None, status: str = "DONE", conv: str = "conv-u1") -> str:
    init = json.dumps({"event": "init", "conversation_id": conv, "init": {"cwd": ".", "tools": ["write_file"]}})
    answer = {
        "status": status,
        "summary": "did work",
        "files_changed": [{"path": "src/greet.js", "change": "updated"}],
        "commands_run": [],
        "questions": [],
        "open_issues": [],
    }
    res_obj: dict = {
        "conversation_id": conv,
        "status": "SUCCESS",
        "response": json.dumps(answer),
        "structured_output": answer,
        "duration_seconds": 1.2,
        "num_turns": 1,
    }
    if usage is not None:
        res_obj["usage"] = usage
    return init + "\n" + json.dumps({"event": "result", "result": res_obj}) + "\n"


class UsageNormalizationTests(unittest.TestCase):
    def test_normalize_usage_all_five_counters_and_missing_null(self):
        full = {
            "input_tokens": 282000,
            "output_tokens": 38000,
            "thinking_tokens": 25000,
            "cache_read_tokens": 6100000,
            "total_tokens": 6445000,
        }
        self.assertEqual(render.normalize_usage(full), full)

        # Partial usage: missing counters must stay None, never invented as 0 or summed
        partial = {"input_tokens": 100, "output_tokens": 20, "thinking_tokens": 0}
        self.assertEqual(
            render.normalize_usage(partial),
            {
                "input_tokens": 100,
                "output_tokens": 20,
                "thinking_tokens": 0,
                "cache_read_tokens": None,
                "total_tokens": None,
            },
        )

        # Invalid or absent usage -> None
        for bad in (None, {}, [], "100", {"input_tokens": None}, {"input_tokens": True}, {"input_tokens": -5}):
            self.assertIsNone(render.normalize_usage(bad), bad)

    def test_sum_usages_preserves_null_for_absent_counters(self):
        self.assertIsNone(render.sum_usages([None, {}, None]))
        u1 = {"input_tokens": 100, "output_tokens": 20}
        u2 = {"input_tokens": 200, "output_tokens": 30, "thinking_tokens": 15}
        self.assertEqual(
            render.sum_usages([u1, None, u2]),
            {
                "input_tokens": 300,
                "output_tokens": 50,
                "thinking_tokens": 15,
                "cache_read_tokens": None,
                "total_tokens": None,
            },
        )


class UsageDispatchTests(RoomCase):
    def test_dispatch_records_per_attempt_fallback_and_null_when_absent(self):
        tid = self.new_task(extra='model = "small-model"\ntimeout_minutes = 5')
        attempt_no = {"n": 0}

        def fake_attempt(room, task_id, n, argv, env, out_path, err_path, marker, deadline, watch=None, auth_out=None):
            attempt_no["n"] += 1
            if attempt_no["n"] == 1:
                # Attempt 1: partial usage (no thinking/cache/total) and quota error
                Path(out_path).write_text(
                    _stream_with_usage({"input_tokens": 500, "output_tokens": 50}, conv="conv-a1"),
                    encoding="utf-8",
                )
                Path(err_path).write_text("429 RESOURCE_EXHAUSTED quota\n", encoding="utf-8")
                return 1, False
            # Attempt 2: all 5 counters
            Path(out_path).write_text(
                _stream_with_usage(
                    {
                        "input_tokens": 1500,
                        "output_tokens": 250,
                        "thinking_tokens": 100,
                        "cache_read_tokens": 4000,
                        "total_tokens": 1850,
                    },
                    conv="conv-a2",
                ),
                encoding="utf-8",
            )
            Path(err_path).write_text("", encoding="utf-8")
            return 0, False

        with mock.patch.object(dispatch.agent, "agent_version", return_value="1.5.9"), \
             mock.patch.object(dispatch, "_attempt", side_effect=fake_attempt):
            lines = dispatch.dispatch(Room.open(self.room), tid)

        run = read_run(self.room, tid)
        attempts = run["agent"]["attempts"]
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0]["usage"], {
            "input_tokens": 500, "output_tokens": 50,
            "thinking_tokens": None, "cache_read_tokens": None, "total_tokens": None,
        })
        self.assertEqual(attempts[1]["usage"], {
            "input_tokens": 1500, "output_tokens": 250,
            "thinking_tokens": 100, "cache_read_tokens": 4000, "total_tokens": 1850,
        })
        expected_sum = {
            "input_tokens": 2000, "output_tokens": 300,
            "thinking_tokens": 100, "cache_read_tokens": 4000, "total_tokens": 1850,
        }
        self.assertEqual(run["agent"]["usage"], expected_sum)
        self.assertEqual(run["usage"], expected_sum)
        self.assertTrue(any(ln.startswith("tokens: in 2k | out 300 | thinking 100 | cache 4k") for ln in lines))

    def test_dispatch_null_usage_when_absent_from_stream(self):
        tid = self.new_task()

        def fake_attempt(room, task_id, n, argv, env, out_path, err_path, marker, deadline, watch=None, auth_out=None):
            Path(out_path).write_text(_stream_with_usage(None), encoding="utf-8")
            Path(err_path).write_text("", encoding="utf-8")
            return 0, False

        with mock.patch.object(dispatch.agent, "agent_version", return_value="1.5.9"), \
             mock.patch.object(dispatch, "_attempt", side_effect=fake_attempt):
            lines = dispatch.dispatch(Room.open(self.room), tid)

        run = read_run(self.room, tid)
        self.assertIsNone(run["agent"]["attempts"][0]["usage"])
        self.assertIsNone(run["agent"]["usage"])
        self.assertIsNone(run["usage"])
        self.assertIn("tokens: - (default)", lines)

    def test_dispatch_records_inner_loop_and_self_review_subtotals(self):
        toml_path = self.room / "room.toml"
        text = toml_path.read_text(encoding="utf-8")
        text = text.replace('room_run = "after_round"', 'room_run = "after_round"\nreview_pass = true\ninner_loop = 1')
        text = text.replace('mode = "accept-edits"', 'mode = "accept-edits"\nmodel = "main-model"')
        text += f'\n[container]\nengine = {q(PY)}\nimage = "example/test-image@sha256:{"a" * 64}"\n'
        toml_path.write_text(text, encoding="utf-8")

        tid = self.new_task()

        def fake_attempt(room, task_id, n, argv, env, out_path, err_path, marker, deadline, watch=None, auth_out=None):
            Path(out_path).write_text(
                _stream_with_usage({
                    "input_tokens": 1000, "output_tokens": 200, "thinking_tokens": 50,
                    "cache_read_tokens": 3000, "total_tokens": 1250,
                }),
                encoding="utf-8",
            )
            Path(err_path).write_text("", encoding="utf-8")
            return 0, False

        def fake_inner_run(room, c, launch, conv, warnings, eligible, canary_value=None):
            record = {
                "max": 1, "budget_minutes": 30, "container": {},
                "iterations": [
                    {"k": 0, "agent": None, "files": [], "warnings": []},
                    {
                        "k": 1, "files": [], "warnings": [],
                        "agent": {
                            "run_status": "COMPLETED", "exit_code": 0, "conversation_id": conv,
                            "result_status": "VALID", "agent_status": "DONE", "duration_s": 1.0,
                            "usage": {
                                "input_tokens": 400, "output_tokens": 80, "thinking_tokens": 20,
                                "cache_read_tokens": 1000, "total_tokens": 500,
                            },
                            "summary": "fixed",
                        },
                    },
                ],
                "stopped_because": "passed",
                "final": {"status": "PASSED", "head": "abc", "failure_class": None},
            }
            return record, None

        def fake_sr_run(room, c, review_launch, brief, run, warnings, git_part, head_before):
            sr_dir = c["rdir"] / "self-review"
            sr_dir.mkdir(parents=True, exist_ok=True)
            (sr_dir / "agy-stdout.jsonl").write_text(
                _stream_with_usage({
                    "input_tokens": 600, "output_tokens": 120,
                    "cache_read_tokens": 2000, "total_tokens": 720,
                }, conv="conv-sr"),
                encoding="utf-8",
            )
            (sr_dir / "agy-stderr.log").write_text("", encoding="utf-8")
            return {"mode": "active", "conversation": "conv-sr", "findings": [], "files_changed": [], "duration_s": 0.5}, False

        with mock.patch.object(dispatch.agent, "agent_version", return_value="1.5.9"), \
             mock.patch.object(dispatch, "_attempt", side_effect=fake_attempt), \
             mock.patch.object(dispatch.innerloop, "run", side_effect=fake_inner_run), \
             mock.patch.object(dispatch.selfreview, "run", side_effect=fake_sr_run):
            dispatch.dispatch(Room.open(self.room), tid)

        run = read_run(self.room, tid)
        self.assertEqual(run["agent"]["usage"], {
            "input_tokens": 1000, "output_tokens": 200, "thinking_tokens": 50,
            "cache_read_tokens": 3000, "total_tokens": 1250,
        })
        self.assertEqual(run["inner_loop"]["usage"], {
            "input_tokens": 400, "output_tokens": 80, "thinking_tokens": 20,
            "cache_read_tokens": 1000, "total_tokens": 500,
        })
        self.assertEqual(run["review_pass"]["usage"], {
            "input_tokens": 600, "output_tokens": 120, "thinking_tokens": None,
            "cache_read_tokens": 2000, "total_tokens": 720,
        })
        self.assertEqual(run["usage"], {
            "input_tokens": 2000, "output_tokens": 400, "thinking_tokens": 70,
            "cache_read_tokens": 6000, "total_tokens": 2470,
        })
        brief = (self.room / "tasks" / tid / "rounds" / "1" / "review.md").read_text(encoding="utf-8")
        self.assertIn("- Tokens: in 2k | out 400 | thinking 70 | cache 6k (main-model)", brief)
        self.assertIn("Self-review (active): tokens: in 600 | out 120 | thinking - | cache 2k (main-model)", brief)


class UsageRenderReportTimelineTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self._tmp.name)
        self.repo = make_repo(root)
        self.room = make_room(root, self.repo)
        self.claude_home = root / "claude-home"

    def tearDown(self):
        self._tmp.cleanup()

    def test_render_line_format_matches_spec_example(self):
        run = {
            "task_id": "T-0001", "round": 1, "run_status": "COMPLETED", "agent_status": "DONE",
            "verdict_hint": "READY_FOR_REVIEW", "duration_s": 12.0,
            "agent": {
                "model": "gemini-4-hydrogen-high", "exit_code": 0, "version": "1.5.9", "conversation_id": "abcd1234",
                "attempts": [{"model": "gemini-4-hydrogen-high"}],
            },
            "usage": {
                "input_tokens": 282000,
                "output_tokens": 38000,
                "thinking_tokens": 25000,
                "cache_read_tokens": 6100000,
                "total_tokens": 6445000,
            },
            "git": {"branch": "room/T-0001", "snapshot": "COMMITTED", "snapshot_sha": "1234567", "files": []},
            "checks": {}, "verify": {"status": "PASSED", "commands": []}, "activity": {}, "warnings": [], "notices": [],
        }
        lines = render.summary(run, "rounds/1")
        self.assertIn("tokens: in 282k | out 38k | thinking 25k | cache 6.1M (gemini-4-hydrogen-high)", lines)

        brief = review.build("T-0001", 1, "Task", "## Goal\nx", run, self.repo, [])
        self.assertIn("- Tokens: in 282k | out 38k | thinking 25k | cache 6.1M (gemini-4-hydrogen-high)", brief)

    def test_receipt_reports_and_timeline_include_usage_and_models(self):
        t0 = datetime(2026, 11, 2, 10, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(days=7)

        def seed(tid: str, created: datetime, model: str, usage: dict | None, sr_usage: dict | None = None):
            tdir = self.room / "tasks" / tid
            rdir = tdir / "rounds" / "1"
            rdir.mkdir(parents=True)
            (tdir / "task.md").write_text("+++\ntitle = \"Task\"\n+++\n\nBody\n", encoding="utf-8")
            (tdir / "task-state.json").write_text(json.dumps({
                "id": tid, "title": "Task", "status": "ACCEPTED", "rounds": 1,
                "created_at": created.isoformat(), "accepted_commit": "abc1234",
                "history": [{"ts": created.isoformat(), "status": "ACCEPTED"}],
            }), encoding="utf-8")
            run_obj = {
                "schema": 1, "task_id": tid, "round": 1, "run_status": "COMPLETED", "duration_s": 10.0,
                "agent": {
                    "model": model, "sandbox": True, "permission_model": "sandbox",
                    "attempts": [{"model": model, "usage": usage}],
                    "usage": usage,
                },
                "review_pass": ({"mode": "active", "model": model, "usage": sr_usage} if sr_usage else None),
                "usage": render.sum_usages([usage, sr_usage]),
                "warnings": [], "git": {"files": []}, "verify": {"status": "PASSED", "commands": []},
            }
            (rdir / "run.json").write_text(json.dumps(run_obj), encoding="utf-8")

        seed("T-0001", t0, "model-alpha",
             {"input_tokens": 1000, "output_tokens": 200, "thinking_tokens": 50, "cache_read_tokens": 3000, "total_tokens": 1250},
             {"input_tokens": 200, "output_tokens": 40, "thinking_tokens": None, "cache_read_tokens": 500, "total_tokens": 240})
        seed("T-0002", t1, "model-beta",
             {"input_tokens": 282000, "output_tokens": 38000, "thinking_tokens": 25000, "cache_read_tokens": 6100000, "total_tokens": 6445000})
        seed("T-0003", t1, "model-beta", None)

        md = receipt.build(Room.open(self.room), "T-0002")
        self.assertIn("- **Tokens**: in 282k | out 38k | thinking 25k | cache 6.1M (model-beta)", md)

        rep = reports.build_report(self.room, "all", now=t1 + timedelta(days=1),
                                   git_factory=lambda repo: None, claude_home=self.claude_home)
        by_id = {t["id"]: t for t in rep["tasks"]}
        self.assertEqual(by_id["T-0001"]["executor_usage_detail"]["total_tokens"], 1490)
        self.assertEqual(by_id["T-0001"]["executor_usage_detail"]["by_model"]["model-alpha"]["thinking_tokens"], 50)
        self.assertIsNone(by_id["T-0003"]["executor_usage_detail"])

        weekly = rep["tokens"]["weekly"]
        self.assertEqual(len(weekly), 2)
        self.assertEqual(weekly[0]["week"], "2026-11-02")
        self.assertIn("model-alpha", weekly[0]["by_model"])
        self.assertEqual(weekly[1]["week"], "2026-11-09")
        self.assertEqual(weekly[1]["by_model"]["model-beta"]["cache_read_tokens"], 6100000)

        tl = live.task_timeline(self.room, "T-0001")
        self.assertEqual(tl["rounds"][0]["model"], "model-alpha")
        self.assertEqual(tl["rounds"][0]["models"], ["model-alpha"])
        self.assertEqual(tl["rounds"][0]["usage"]["total_tokens"], 1490)
        self.assertEqual(tl["rounds"][0]["review_pass_usage"]["input_tokens"], 200)

        tl_none = live.task_timeline(self.room, "T-0003")
        self.assertIsNone(tl_none["rounds"][0]["usage"])

    def test_ui_includes_weekly_usage_and_timeline_tokens_without_innerhtml(self):
        static = TOOL_HOME / "foreman_ui" / "static"
        html = (static / "index.html").read_text(encoding="utf-8")
        js = (static / "app.js").read_text(encoding="utf-8")
        en = json.loads((static / "i18n" / "en.json").read_text(encoding="utf-8"))
        ar = json.loads((static / "i18n" / "ar.json").read_text(encoding="utf-8"))
        self.assertIn('id="rp-usage-weekly"', html)
        self.assertIn('id="rp-usage-weekly-list"', html)
        self.assertNotIn("innerHTML", js)
        self.assertIn("renderWeeklyUsage", js)
        self.assertIn("renderExecutorTokensCell", js)
        self.assertIn("tl.tokens_model", js)
        for k in ("rp.usage_weekly_title", "rp.usage_weekly_none", "rp.tok_exec_tip_full", "tl.tokens_model"):
            self.assertIn(k, en)
            self.assertIn(k, ar)
            self.assertEqual(set(re.findall(r"\{(\w+)\}", en[k])), set(re.findall(r"\{(\w+)\}", ar[k])))


if __name__ == "__main__":
    unittest.main()
