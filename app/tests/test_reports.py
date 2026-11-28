"""Reports (docs/UI-DESIGN.md §8): every measure on small fixture rooms with a fake git reader."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from helpers import make_repo, make_room

from foreman_ui import manager_cost, reports

T0 = datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc)
FOREMAN = "foreman@localhost"
OWNER = "owner@example.com"
OK = [{"command": "npm run typecheck", "room_exit_code": 0}, {"command": "npm test", "room_exit_code": 0}]
TEST_FAIL = [{"command": "npm run typecheck", "room_exit_code": 0}, {"command": "npm test", "room_exit_code": 1}]


class FakeGit:
    def __init__(self, commits=None, between=None):
        self.commits, self.between = commits or {}, between or {}

    def branch_commits(self, base, branch):
        return self.commits.get(branch, [])

    def commits_between(self, older, newer):
        return self.between.get((older, newer), 0)


class ReportCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self._tmp.name)
        self.repo = make_repo(root)
        self.room = make_room(root, self.repo)
        self.git = FakeGit()
        self.claude_home = root / "claude-home"

    def tearDown(self):
        self._tmp.cleanup()

    def task(self, n, status="ACCEPTED", rounds=None, created=None, timeout=None, commits=(), manual=None):
        """rounds: list of dicts with run_status, duration_s, snapshot, verify (run.json verify), extra run fields."""
        tid = f"T-{n:04d}"
        tdir = self.room / "tasks" / tid
        tdir.mkdir(parents=True)
        created = created or (T0 + timedelta(hours=n))
        rounds = rounds or [{"run_status": "COMPLETED", "duration_s": 600, "snapshot": f"s{n}"}]
        state = {"id": tid, "title": f"Task {n}", "status": status, "rounds": len(rounds), "branch": f"room/{tid}",
                 "base_sha": "base", "created_at": created.isoformat(),
                 "history": [{"ts": created.isoformat(), "status": "DRAFT"}], "accepted_commit": "abcdef1234"}
        (tdir / "task-state.json").write_text(json.dumps(state), encoding="utf-8")
        front = "+++\n" + 'title = "x"\n' + (f"timeout_minutes = {timeout}\n" if timeout else "") + "+++\n"
        (tdir / "task.md").write_text(front, encoding="utf-8")
        for i, r in enumerate(rounds, start=1):
            rd = tdir / "rounds" / str(i)
            rd.mkdir(parents=True)
            run = {"run_status": r["run_status"], "duration_s": r.get("duration_s"), "warnings": r.get("warnings", []),
                   "git": {"snapshot_sha": r.get("snapshot")}, "verify": r.get("verify", {"status": "AWAITING_ROOM_RUN"})}
            run.update(r.get("extra", {}))
            (rd / "run.json").write_text(json.dumps(run), encoding="utf-8")
        for k, (rnd, status, head, cmds, extra) in enumerate(manual or [], start=1):
            rd = tdir / "rounds" / str(rnd)
            (rd / f"verify-manual-{k}.json").write_text(json.dumps(
                {"status": status, "head": head, "commands": cmds, **extra}), encoding="utf-8")
        self.git.commits[f"room/{tid}"] = [{"sha": f"{tid}{i:034d}", "email": e, "subject": s} for i, (e, s) in enumerate(commits)]
        return tid

    def report(self, range_key="all", now=None):
        return reports.build_report(self.room, range_key, now=now or T0 + timedelta(days=2),
                                    git_factory=lambda repo: self.git, claude_home=self.claude_home)

    def by_id(self, report):
        return {t["id"]: t for t in report["tasks"]}


class FirstPassTests(ReportCase):
    def test_strict_first_pass_and_clean_verify(self):
        a = self.task(1, manual=[(1, "PASSED", "s1", OK, {})], commits=[(FOREMAN, "snapshot")])
        b = self.task(2, manual=[(1, "PASSED", "m2", OK, {})], commits=[(FOREMAN, "snapshot"), (OWNER, "fix tests")])
        self.git.between[("s2", "m2")] = 1
        c = self.task(3, manual=[(1, "FAILED", "s3", TEST_FAIL, {}), (1, "PASSED", "m3", OK, {})])
        d = self.task(4, rounds=[{"run_status": "COMPLETED", "snapshot": "s4"}, {"run_status": "COMPLETED", "snapshot": "t4"}],
                      manual=[(1, "PASSED", "s4", OK, {})])
        e = self.task(5, rounds=[{"run_status": "CRASHED", "duration_s": 100, "snapshot": "s5"}],
                      manual=[(1, "PASSED", "s5", OK, {})])
        f = self.task(6, rounds=[{"run_status": "COMPLETED", "snapshot": "s6",
                                  "verify": {"status": "PASSED", "source": "room", "commands": OK}}])
        rep = self.report()
        t = self.by_id(rep)
        self.assertEqual({k: (t[k]["first_pass"], t[k]["clean_verify"]) for k in (a, b, c, d, e, f)},
                         {a: (True, True), b: (False, True), c: (False, False), d: (False, True),
                          e: (False, False), f: (True, True)})
        self.assertEqual((rep["counts"]["first_pass"], rep["counts"]["clean_verify"], rep["counts"]["finished"]), (2, 4, 6))
        self.assertEqual(rep["rates"], {"first_pass": round(2 / 6, 4), "clean_verify": round(4 / 6, 4)})

    def test_open_tasks_count_only_in_outcome(self):
        self.task(1, manual=[(1, "PASSED", "s1", OK, {})])
        self.task(2, status="RUNNING", rounds=[{"run_status": None, "snapshot": None}])
        self.task(3, status="REJECTED")
        c = self.report()["counts"]
        self.assertEqual((c["tasks"], c["finished"], c["open"], c["accepted"], c["rejected"], c["first_pass"]),
                         (3, 2, 1, 1, 1, 1))

    def test_empty_room(self):
        rep = self.report()
        self.assertEqual(rep["rates"], {"first_pass": None, "clean_verify": None})
        self.assertEqual((rep["counts"]["tasks"], rep["trend"]["unit"], rep["rounds"]["median_s"]), (0, None, None))


class TimingTests(ReportCase):
    def test_timeouts_interruptions_and_aborts(self):
        a = self.task(1, timeout=30, rounds=[{"run_status": "CRASHED", "duration_s": 1790, "snapshot": "s"}])
        b = self.task(2, rounds=[{"run_status": "TIMED_OUT", "duration_s": 100, "snapshot": "s"}])
        c = self.task(3, timeout=45, rounds=[{"run_status": "INTERRUPTED", "duration_s": 300, "snapshot": "s"}])
        d = self.task(4, rounds=[{"run_status": "ABORTED_PERMISSION", "duration_s": 50, "snapshot": None},
                                 {"run_status": "COMPLETED", "duration_s": 400, "snapshot": "s"}])
        rep = self.report()
        t = self.by_id(rep)
        self.assertEqual([t[x]["timed_out"] for x in (a, b, c, d)], [True, True, False, False])
        self.assertEqual((t[c]["interrupted"], t[d]["aborted"]), (True, True))
        self.assertEqual((rep["counts"]["timeouts"], rep["counts"]["interrupted"], rep["counts"]["aborted"]), (2, 1, 1))
        self.assertEqual(rep["rounds"]["median_s"], 300)   # rounds 50, 100, 300, 400, 1790
        self.assertEqual(rep["rounds"]["longest_s"], 1790)
        self.assertEqual(rep["rounds"]["per_task"], 1.25)
        self.assertEqual(t[d]["duration_s"], 450)


class FailureTests(ReportCase):
    def test_failures_by_check_and_class(self):
        self.task(1, manual=[(1, "FAILED", "s1", TEST_FAIL, {})])
        self.task(2, manual=[(1, "FAILED", "s2", [{"command": "pnpm run lint", "room_exit_code": 2},
                                                  {"command": "pnpm run format:check", "room_exit_code": 1}],
                              {"failure_class": "environment"})])
        self.task(3, manual=[(1, "FAILED", "s3", [{"command": "tsc --noEmit", "room_exit_code": 0, "timed_out": True}],
                              {"failure_class": "nonsense"})])
        self.task(4, manual=[(1, "PASSED", "s4", OK, {})])
        f = self.report()["failures"]
        self.assertEqual(f["tasks"], 3)
        self.assertEqual(f["by_check"], {"test": 1, "typecheck": 1, "lint": 1, "format": 1, "other": 0})
        self.assertEqual(f["by_class"], {"code": 0, "environment": 1, "flaky": 0, "unknown": 2})

    def test_check_kinds(self):
        cases = {"pnpm run typecheck": "typecheck", "python -m pytest": "test", "npm run test:coverage": "test",
                 "ruff check .": "lint", "prettier --check .": "format", "make build": "other"}
        self.assertEqual({c: reports.check_kind(c) for c in cases}, cases)


class InterventionTests(ReportCase):
    def test_manager_commits_merges_and_skips(self):
        a = self.task(1, commits=[(FOREMAN, "snapshot"), ("connect-room@localhost", "old snapshot"),
                                  (OWNER, "Merge branch 'main' into room/T-0001"), (OWNER, "fix a test")],
                      rounds=[{"run_status": "COMPLETED", "snapshot": "s1", "warnings": ["CLAIM_MISMATCH", "DENIED_BY_RULE"]}])
        self.task(2, commits=[(FOREMAN, "snapshot")])
        with open(self.room / "events.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"event": "verify_gate_skipped", "task": a}) + "\nnot json\n")
        rep = self.report()
        c = rep["counts"]
        self.assertEqual((c["with_manager_commits"], c["manager_commits"], c["merges"], c["skipped_verify"],
                          c["claim_mismatch"], c["denied_tasks"]), (1, 2, 1, 1, 1, 1))
        self.assertEqual(rep["interventions"][0]["task"], a)
        self.assertEqual([x["merge"] for x in rep["interventions"][0]["commits"]], [True, False])

    def test_missing_git_history_is_reported(self):
        self.task(1)
        self.git.commits = {}
        self.git.branch_commits = lambda base, branch: None
        self.assertEqual(self.report()["counts"]["git_unknown"], 1)


class RangeAndTrendTests(ReportCase):
    def test_range_filters_by_creation(self):
        self.task(1, created=T0)
        self.task(2, created=T0 + timedelta(days=20))
        self.task(3, created=T0 + timedelta(days=28))
        now = T0 + timedelta(days=30)
        self.assertEqual(self.report("7d", now)["counts"]["tasks"], 1)
        self.assertEqual(self.report("30d", now)["counts"]["tasks"], 3)
        with self.assertRaises(ValueError):
            self.report("90d")

    def test_trend_needs_five_finished_tasks(self):
        for n in range(1, 5):
            self.task(n)
        tr = self.report()["trend"]
        self.assertEqual((tr["unit"], tr["finished"], tr["needed"], tr["points"]), (None, 4, 5, []))

    def test_trend_groups_of_five_then_weekly(self):
        for n in range(1, 8):
            self.task(n, manual=[(1, "PASSED", f"s{n}", OK, {})] if n <= 3 else None)
        tr = self.report()["trend"]
        self.assertEqual(tr["unit"], "group")
        self.assertEqual([(p["label"], p["size"], p["small"], p["first_pass"]) for p in tr["points"]],
                         [("1-5", 5, False, 0.6), ("6-7", 2, True, 0.0)])
        self.assertEqual([(p["from"], p["to"]) for p in tr["points"]],
                         [("2026-11-01", "2026-11-01"), ("2026-11-01", "2026-11-01")])
        for n in range(8, 12):
            self.task(n, created=T0 + timedelta(days=7 * (n - 7)))
        tr = self.report(now=T0 + timedelta(days=60))["trend"]
        self.assertEqual(tr["unit"], "week")
        self.assertEqual(tr["points"][0]["label"], "2026-10-26")
        self.assertEqual(sum(p["size"] for p in tr["points"]), 11)


class ExecutorFieldTests(ReportCase):
    def test_new_run_fields_are_optional(self):
        self.task(1)
        ex = self.report()["executor"]
        self.assertEqual(ex["source"], "room")
        self.task(2, rounds=[{"run_status": "COMPLETED", "snapshot": "s", "extra": {"model": "model-a", "effort": "high",
                                                                                   "iterations": 3}}])
        self.task(3, rounds=[{"run_status": "COMPLETED", "snapshot": "s", "extra": {"model": "model-a"}}])
        ex = self.report()["executor"]
        self.assertEqual((ex["source"], ex["models"], ex["efforts"]), ("rounds", {"model-a": 2}, {"high": 1}))

    def test_damaged_files_are_skipped(self):
        self.task(1)
        bad = self.room / "tasks" / "T-0009"
        bad.mkdir()
        (bad / "task-state.json").write_text("{broken", encoding="utf-8")
        (self.room / "tasks" / "T-0001" / "rounds" / "1" / "verify-manual-1.json").write_text("[]", encoding="utf-8")
        self.assertEqual(self.report()["counts"]["tasks"], 1)


class ManagerCostReportTests(ReportCase):
    def _transcript_line(self, ts: datetime, msg_id: str, model: str, inp=0, out=0, cw=0, cr=0) -> str:
        return json.dumps({
            "type": "assistant",
            "timestamp": ts.isoformat(),
            "message": {
                "id": msg_id,
                "model": model,
                "usage": {
                    "input_tokens": inp,
                    "output_tokens": out,
                    "cache_creation_input_tokens": cw,
                    "cache_read_input_tokens": cr,
                },
            },
        })

    def _write_transcripts(self, name: str, lines: list[str]) -> None:
        tdir = manager_cost.transcript_dir(self.repo, self.claude_home)
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / name).write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_per_task_windows_manager_and_executor_tokens(self):
        t1_start, t1_end = T0, T0 + timedelta(minutes=30)
        t2_start, t2_end = T0 + timedelta(hours=2), T0 + timedelta(hours=2, minutes=20)
        t3_start = T0 + timedelta(hours=4)
        now = T0 + timedelta(hours=5)

        a = self.task(
            1,
            status="ACCEPTED",
            created=t1_start,
            rounds=[{
                "run_status": "COMPLETED",
                "snapshot": "s1",
                "extra": {
                    "agent": {"usage": {"input_tokens": 1000, "output_tokens": 200, "total_tokens": 1200}},
                    "inner_loop": {"iterations": [
                        {"k": 0, "agent": None},
                        {"k": 1, "agent": {"usage": {"input_tokens": 300, "output_tokens": 50, "total_tokens": 350}}},
                    ]},
                },
            }],
        )
        b = self.task(2, status="REJECTED", created=t2_start)
        b_state = json.loads((self.room / "tasks" / b / "task-state.json").read_text(encoding="utf-8"))
        b_state["history"].append({"ts": t2_end.isoformat(), "status": "REJECTED", "note": "nope"})
        (self.room / "tasks" / b / "task-state.json").write_text(json.dumps(b_state), encoding="utf-8")
        c = self.task(3, status="RUNNING", created=t3_start, rounds=[{"run_status": None, "snapshot": None}])

        with open(self.room / "events.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": t1_start.isoformat(), "event": "task_created", "task": a}) + "\n")
            fh.write(json.dumps({"ts": t1_end.isoformat(), "event": "task_accepted", "task": a}) + "\n")

        self._write_transcripts(
            "session.jsonl",
            [
                self._transcript_line(t1_start + timedelta(minutes=5), "m1", "claude-sonnet-5-5", inp=500_000, out=50_000),
                self._transcript_line(t1_start + timedelta(minutes=6), "m1", "claude-sonnet-5-5", inp=500_000, out=50_000),
                self._transcript_line(t1_end + timedelta(minutes=15), "between", "claude-sonnet-5-5", inp=999_999, out=1),
                self._transcript_line(t2_start + timedelta(minutes=5), "m2", "claude-haiku-5-5", inp=1_000_000, out=200_000),
                self._transcript_line(t3_start + timedelta(minutes=10), "m3", "claude-opus-5-5", inp=250_000, out=25_000),
                self._transcript_line(now + timedelta(minutes=1), "future", "claude-opus-5-5", inp=999_999),
            ],
        )

        rep = self.report(now=now)
        by_id = self.by_id(rep)

        self.assertEqual(by_id[a]["executor_usage"], {"input": 1300, "output": 250, "total": 1550})
        self.assertIsNone(by_id[b]["executor_usage"])
        self.assertEqual(by_id[a]["manager_usage"]["total"], 550_000)
        self.assertEqual(by_id[a]["manager_usage"]["requests"], 1)
        self.assertAlmostEqual(by_id[a]["manager_usage"]["cost_usd"], 1.5, places=6)
        self.assertEqual(by_id[a]["manager_usage"]["cost_label"], "API-equivalent estimate")

        self.assertEqual(by_id[b]["manager_usage"]["total"], 1_200_000)
        self.assertAlmostEqual(by_id[b]["manager_usage"]["cost_usd"], 0.2, places=6)

        self.assertEqual(by_id[c]["manager_usage"]["total"], 275_000)
        self.assertAlmostEqual(by_id[c]["manager_usage"]["cost_usd"], 1.5, places=6)

        # Room total sums only messages inside task windows (excludes "between" and "future").
        room_mgr = rep["tokens"]["manager"]
        self.assertTrue(room_mgr["transcripts_found"])
        self.assertEqual(room_mgr["total"], 2_025_000)
        self.assertEqual(room_mgr["requests"], 3)
        self.assertAlmostEqual(room_mgr["cost_usd"], 3.2, places=6)
        self.assertEqual(rep["tokens"]["executor"], {"input": 1300, "output": 250, "total": 1550, "tasks_with_usage": 1})

    def test_room_total_deduplicates_overlapping_task_windows(self):
        a = self.task(1, status="ACCEPTED", created=T0)
        b = self.task(2, status="ACCEPTED", created=T0 + timedelta(minutes=10))
        with open(self.room / "events.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": (T0 + timedelta(minutes=30)).isoformat(), "event": "task_accepted", "task": a}) + "\n")
            fh.write(json.dumps({"ts": (T0 + timedelta(minutes=40)).isoformat(), "event": "task_accepted", "task": b}) + "\n")

        self._write_transcripts(
            "overlap.jsonl",
            [
                self._transcript_line(T0 + timedelta(minutes=20), "shared", "claude-sonnet-5-5", inp=1_000_000, out=100_000),
            ],
        )
        rep = self.report()
        by_id = self.by_id(rep)
        self.assertEqual(by_id[a]["manager_usage"]["total"], 1_100_000)
        self.assertEqual(by_id[b]["manager_usage"]["total"], 1_100_000)
        self.assertEqual(rep["tokens"]["manager"]["total"], 1_100_000)
        self.assertEqual(rep["tokens"]["manager"]["requests"], 1)

    def test_missing_transcript_folder_and_unknown_model_in_report(self):
        self.task(1, status="ACCEPTED", created=T0)
        rep_missing = self.report()
        self.assertFalse(rep_missing["tokens"]["manager"]["transcripts_found"])
        self.assertEqual(rep_missing["tokens"]["manager"]["total"], 0)
        self.assertIsNone(rep_missing["tokens"]["manager"]["cost_usd"])

        with open(self.room / "events.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": (T0 + timedelta(minutes=10)).isoformat(), "event": "task_accepted", "task": "T-0001"}) + "\n")
        self._write_transcripts(
            "unknown.jsonl",
            [self._transcript_line(T0 + timedelta(minutes=5), "u1", "mystery-model-1", inp=1000, out=500)],
        )
        rep_unknown = self.report()
        t1 = self.by_id(rep_unknown)["T-0001"]["manager_usage"]
        self.assertEqual(t1["total"], 1500)
        self.assertIsNone(t1["cost_usd"])
        self.assertIsNone(rep_unknown["tokens"]["manager"]["cost_usd"])
        self.assertEqual(rep_unknown["tokens"]["manager"]["unpriced_models"], ["mystery-model-1"])


if __name__ == "__main__":
    unittest.main()
