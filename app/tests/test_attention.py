"""Sidebar "Needs your attention": the rules, on fixture project folders and status rows."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from foreman_ui import attention

NOW = datetime(2026, 11, 23, 12, 0, tzinfo=timezone.utc)
CHECKS_OK = [{"check": "agent_version", "level": "OK", "text": "agent 1.5.14"},
             {"check": "docker", "level": "OK", "text": "docker 28.1"}]


def iso(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).isoformat()


class AttentionCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def row(self, name="alpha", paused=None, open_task=None, running=None, lock=None, recent=()):
        d = self.root / name
        d.mkdir(exist_ok=True)
        return {"name": name, "dir": str(d), "error": None, "recent": list(recent),
                "status": {"room": name, "dir": str(d), "paused": paused, "open_task": open_task, "running": running,
                           "lock": lock, "tasks": {}, "problems": []}}

    def round_dir(self, name, tid, n=1):
        rd = self.root / name / "tasks" / tid / "rounds" / str(n)
        rd.mkdir(parents=True, exist_ok=True)
        return rd

    def completed_rounds(self, name, minutes):
        for i, m in enumerate(minutes, start=1):
            rd = self.round_dir(name, f"T-{i:04d}")
            (rd / "run.json").write_text(json.dumps({"run_status": "COMPLETED", "duration_s": m * 60}), encoding="utf-8")

    def manual_verify(self, rd, n, status, failing_log=None):
        cmds = [{"command": "npm test", "room_exit_code": 0, "log": f"verify-manual-{n}-1.log"}]
        if failing_log is not None:
            cmds.append({"command": "npm run test:db", "room_exit_code": 1, "log": f"verify-manual-{n}-2.log"})
            (rd / f"verify-manual-{n}-2.log").write_text(failing_log, encoding="utf-8")
        (rd / f"verify-manual-{n}.json").write_text(json.dumps({"ts": iso(5), "status": status, "commands": cmds}),
                                                   encoding="utf-8")

    def collect(self, rows, checks=CHECKS_OK):
        return attention.collect(rows, checks, NOW)

    def kinds(self, rows, checks=CHECKS_OK):
        return [(i["kind"], i["action"]) for i in self.collect(rows, checks)["items"]]


class RuleTests(AttentionCase):
    def test_quiet_room_reports_last_activity(self):
        res = self.collect([self.row(recent=[{"ts": iso(30), "event": "task_accepted", "task": "T-0001"},
                                             {"ts": iso(90), "event": "task_created", "task": "T-0001"}])])
        self.assertEqual(res["items"], [])
        self.assertEqual(res["last_activity"], {"ts": iso(30), "room": "alpha"})
        self.assertEqual(self.collect([])["last_activity"], None)

    def test_awaiting_review_opens_the_review(self):
        row = self.row(open_task={"id": "T-0003", "status": "AWAITING_REVIEW", "rounds": 1},
                       recent=[{"ts": iso(3), "event": "round_recorded", "task": "T-0003"}])
        items = self.collect([row])["items"]
        self.assertEqual([(i["kind"], i["action"], i["task"], i["ts"], i["tone"]) for i in items],
                         [("review", "report", "T-0003", iso(3), "warn")])
        row["status"]["open_task"]["status"] = "REWORK_READY"
        self.assertEqual(self.kinds([row]), [])

    def test_environment_failure_offers_the_docker_start_command(self):
        rd = self.round_dir("alpha", "T-0004")
        self.manual_verify(rd, 1, "FAILED", "x\nError: connect ECONNREFUSED 127.0.0.1:5432\n")
        row = self.row(open_task={"id": "T-0004", "status": "AWAITING_REVIEW", "rounds": 1})
        docker_down = [{"check": "docker", "level": "WARN", "text": "engine is not running"}]
        item = self.collect([row], docker_down)["items"][0]
        self.assertEqual((item["kind"], item["action"], item["tone"], item["vars"]),
                         ("env", "docker", "crit", {"cause": "ECONNREFUSED", "docker": True}))
        self.assertEqual(self.kinds([row]), [("env", "report")])          # Docker fine: open the review instead

    def test_code_failures_and_later_passes_are_plain_reviews(self):
        rd = self.round_dir("alpha", "T-0005")
        self.manual_verify(rd, 1, "FAILED", "AssertionError: expected 2, got 3\n")
        row = self.row(open_task={"id": "T-0005", "status": "AWAITING_REVIEW", "rounds": 1})
        self.assertEqual(self.kinds([row]), [("review", "report")])
        self.manual_verify(rd, 2, "PASSED")                               # the newest record wins
        rd2 = self.round_dir("alpha", "T-0006")
        self.manual_verify(rd2, 1, "FAILED", "ECONNREFUSED")
        self.manual_verify(rd2, 2, "PASSED")
        row2 = self.row(open_task={"id": "T-0006", "status": "AWAITING_REVIEW", "rounds": 1})
        self.assertEqual(self.kinds([row2]), [("review", "report")])

    def test_failure_class_from_run_json_is_read_when_present(self):
        rd = self.round_dir("alpha", "T-0007")
        (rd / "run.json").write_text(json.dumps({"verify": {"status": "FAILED", "failure_class": "environment",
                                                             "commands": []}}), encoding="utf-8")
        row = self.row(open_task={"id": "T-0007", "status": "AWAITING_REVIEW", "rounds": 1})
        self.assertEqual(self.collect([row])["items"][0]["vars"]["cause"], "environment")

    def test_long_round_needs_history_and_twice_the_median(self):
        running = {"task": "T-0009", "round": 1, "started_at": iso(75), "dispatcher_alive": True, "agent_alive": True}
        self.assertEqual(self.kinds([self.row(running=dict(running))]), [])   # no history yet
        self.completed_rounds("alpha", [30, 35, 40])
        item = self.collect([self.row(running=dict(running))])["items"][0]
        self.assertEqual((item["kind"], item["action"], item["vars"]["elapsed_s"], item["vars"]["usual_s"]),
                         ("long", "open", 4500, 2100))
        running["started_at"] = iso(70)
        self.assertEqual(self.kinds([self.row(running=dict(running))]), [])  # exactly 2 x 35 min is not over
        running["likely_stuck"] = True                                       # reported by the executor (1.4)
        self.assertEqual(self.collect([self.row(running=dict(running))])["items"][0]["vars"]["stuck"], True)

    def test_stale_lock_or_gone_dispatcher_copies_stop(self):
        gone = {"task": "T-0010", "round": 1, "started_at": iso(20), "dispatcher_alive": False, "agent_alive": False}
        self.assertEqual(self.kinds([self.row(running=gone)]), [("stale", "stop")])
        self.assertEqual(self.kinds([self.row(lock={"holder": {"pid": 1}, "alive": False})]), [("stale", "stop")])
        self.assertEqual(self.kinds([self.row(lock={"holder": {"pid": 1}, "alive": True})]), [])

    def test_paused_room_and_untested_executor(self):
        row = self.row(paused="waiting for keys", recent=[{"ts": iso(10), "event": "paused"}])
        untested = CHECKS_OK[1:] + [{"check": "agent_version", "level": "WARN",
                                     "text": "agent 1.5.16 (tested with 1.5.14; rerun acceptance tests A1-A2)"}]
        items = self.collect([row], untested)["items"]
        self.assertEqual([(i["kind"], i["action"], i["ts"]) for i in items],
                         [("paused", "unpause", iso(10)), ("version", "acceptance", None)])   # undated last
        self.assertEqual(items[0]["vars"]["reason"], "waiting for keys")
        self.assertEqual(items[1]["vars"], {"installed": "1.5.16", "tested": "1.5.14"})

    def test_newest_first_across_projects_and_broken_rows_are_skipped(self):
        a = self.row("alpha", open_task={"id": "T-0001", "status": "AWAITING_REVIEW", "rounds": 1},
                     recent=[{"ts": iso(40), "event": "round_recorded", "task": "T-0001"}])
        b = self.row("beta", paused="", recent=[{"ts": iso(5), "event": "paused"}])
        broken = {"name": "gamma", "dir": str(self.root / "gamma"), "error": "bad room.toml", "status": None}
        items = self.collect([a, broken, b, "junk"])["items"]
        self.assertEqual([(i["room"], i["kind"]) for i in items], [("beta", "paused"), ("alpha", "review")])

    def test_log_names_cannot_leave_the_round_folder(self):
        rd = self.round_dir("alpha", "T-0002")
        (self.root / "outside.log").write_text("ECONNREFUSED", encoding="utf-8")
        record = {"ts": iso(1), "status": "FAILED",
                  "commands": [{"command": "x", "room_exit_code": 1, "log": "../../../../outside.log"}]}
        (rd / "verify-manual-1.json").write_text(json.dumps(record), encoding="utf-8")
        row = self.row(open_task={"id": "T-0002", "status": "AWAITING_REVIEW", "rounds": 1})
        self.assertEqual(self.kinds([row]), [("review", "report")])


if __name__ == "__main__":
    unittest.main()
