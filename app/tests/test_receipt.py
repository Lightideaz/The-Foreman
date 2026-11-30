"""Tests for agent.context_files prompt injection, PR receipts, and the review UI receipt button."""
import http.client
import json
import re
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from helpers import PY, RoomCase, git, make_repo, make_room, run_cli, write_task

from connect_room import agent, config, dispatch, lifecycle, receipt, review, store
from connect_room.errors import ConfigError, NotFound
from connect_room.state import Room
from foreman_ui import commands, server


def _assert_no_abs_paths(test: unittest.TestCase, text: str, *forbidden: Path | str) -> None:
    for item in forbidden:
        s = str(item)
        if s:
            test.assertNotIn(s, text)
            test.assertNotIn(s.replace("\\", "/"), text)
    test.assertIsNone(re.search(r"[A-Za-z]:[/\\]", text), f"found drive-letter path in:\n{text}")
    test.assertNotIn("/home/", text)
    test.assertNotIn("/Users/", text)


class ContextFilesTests(RoomCase):
    def test_context_files_default_and_validation(self):
        cfg = config.load_room_config(self.room / "room.toml")
        self.assertEqual(cfg["agent"]["context_files"], ["AGENTS.md", "GEMINI.md"])

        custom = config.load_room_config(
            self._write_room_toml('context_files = ["docs/GUIDE.md", "AGENTS.md"]')
        )
        self.assertEqual(custom["agent"]["context_files"], ["docs/GUIDE.md", "AGENTS.md"])

        for bad in ('["../secret.md"]', '["/etc/passwd"]', r'["C:\\secret.md"]', '[""]'):
            path = self._write_room_toml(f"context_files = {bad}", name=f"bad_{abs(hash(bad))}.toml")
            with self.assertRaises(ConfigError, msg=bad):
                config.load_room_config(path)

    def _write_room_toml(self, extra_agent_line: str, name: str = "custom.toml") -> Path:
        base = (self.room / "room.toml").read_text(encoding="utf-8")
        updated = base.replace("[agent]\n", f"[agent]\n{extra_agent_line}\n", 1)
        path = self.root / name
        path.write_text(updated, encoding="utf-8")
        return path

    def test_prompt_includes_existing_context_files(self):
        (self.repo / "AGENTS.md").write_text("Follow repo rules.\nUse stdlib only.\n", encoding="utf-8")
        (self.repo / "GEMINI.md").write_text("Keep functions small.\n", encoding="utf-8")
        git(self.repo, "add", "AGENTS.md", "GEMINI.md")
        git(self.repo, "commit", "-q", "-m", "add instructions")

        tid = self.new_task()
        room = Room.open(self.room)
        with mock.patch.object(agent, "agent_version", return_value="1.5.9"):
            ctx = dispatch._prepare(room, tid)
        prompt = ctx["prompt"]
        self.assertIn("## Project instructions (AGENTS.md)\n\nFollow repo rules.\nUse stdlib only.", prompt)
        self.assertIn("## Project instructions (GEMINI.md)\n\nKeep functions small.", prompt)

    def test_prompt_skips_missing_context_files_silently(self):
        (self.repo / "AGENTS.md").write_text("Only AGENTS exists.\n", encoding="utf-8")
        # GEMINI.md is intentionally absent; unsafe paths should also be skipped silently
        items = agent.read_context_files(self.repo, ["AGENTS.md", "GEMINI.md", "../outside.md", "/abs/path.md"])
        self.assertEqual(items, [("AGENTS.md", "Only AGENTS exists.")])

        prompt = agent.build_prompt(
            "Preamble", "T-0001", 1, "room/T-0001", {"allowed_paths": ["src/"]}, "Body",
            [], [], context_files=items,
        )
        self.assertIn("## Project instructions (AGENTS.md)", prompt)
        self.assertNotIn("GEMINI.md", prompt)
        self.assertNotIn("trimmed", prompt.lower())

        # When no context files exist at all, no Project instructions heading is emitted
        empty_items = agent.read_context_files(self.repo, ["MISSING_1.md", "MISSING_2.md"])
        self.assertEqual(empty_items, [])
        prompt_none = agent.build_prompt(
            "Preamble", "T-0001", 1, "room/T-0001", {"allowed_paths": ["src/"]}, "Body",
            [], [], context_files=empty_items,
        )
        self.assertNotIn("## Project instructions", prompt_none)

    def test_prompt_trims_context_files_at_8000_chars(self):
        big_a = "A" * 5000
        big_b = "B" * 5000
        (self.repo / "AGENTS.md").write_text(big_a, encoding="utf-8")
        (self.repo / "GEMINI.md").write_text(big_b, encoding="utf-8")
        items = agent.read_context_files(self.repo, ["AGENTS.md", "GEMINI.md"])
        formatted = agent.format_context_files(items)
        self.assertLessEqual(len(formatted), agent.MAX_CONTEXT_CHARS)
        self.assertIn("## Project instructions (AGENTS.md)", formatted)
        self.assertIn("## Project instructions (GEMINI.md)", formatted)
        self.assertIn("trimmed", formatted.lower())
        self.assertIn("8000", formatted)

        # Single file exceeding 8000 chars is also capped with a note
        single = agent.format_context_files([("AGENTS.md", "Z" * 12000)])
        self.assertLessEqual(len(single), agent.MAX_CONTEXT_CHARS)
        self.assertIn("## Project instructions (AGENTS.md)", single)
        self.assertIn("trimmed", single.lower())

        base_prompt = agent.build_prompt(
            "Preamble", "T-0001", 1, "room/T-0001", {"allowed_paths": ["src/"]}, "Body",
            [], [],
        )
        prompt = agent.build_prompt(
            "Preamble", "T-0001", 1, "room/T-0001", {"allowed_paths": ["src/"]}, "Body",
            [], [], context_files=items,
        )
        self.assertLessEqual(len(prompt) - len(base_prompt), agent.MAX_CONTEXT_CHARS + 2)

    def test_context_files_read_from_base_commit_even_when_tree_differs(self):
        (self.repo / "AGENTS.md").write_text("Original base rules.\n", encoding="utf-8")
        git(self.repo, "add", "AGENTS.md")
        git(self.repo, "commit", "-q", "-m", "add base AGENTS.md")
        base_sha = git(self.repo, "rev-parse", "HEAD")

        # Uncommitted working-tree modification must not affect ref-based reads.
        (self.repo / "AGENTS.md").write_text("Working tree override.\n", encoding="utf-8")
        self.assertEqual(
            agent.read_context_files(self.repo, ["AGENTS.md"], ref=base_sha),
            [("AGENTS.md", "Original base rules.")],
        )
        (self.repo / "AGENTS.md").write_text("Original base rules.\n", encoding="utf-8")

        tid = self.new_task(allowed=("src/", "AGENTS.md"))
        code, _, err = self.dispatch(tid, "edits_context_file")
        self.assertEqual(code, 0, err)
        run1 = json.loads((self.room / "tasks" / tid / "rounds" / "1" / "run.json").read_text(encoding="utf-8"))
        self.assertIn("CONTEXT_FILE_CHANGED (AGENTS.md)", run1["warnings"])
        self.assertIn("CONTEXT_FILE_CHANGED", review.WARNING_TEXT)
        brief1 = (self.room / "tasks" / tid / "rounds" / "1" / "review.md").read_text(encoding="utf-8")
        self.assertIn("CONTEXT_FILE_CHANGED (AGENTS.md)", brief1)

        code, _, err = self.cli("rework", tid)
        self.assertEqual(code, 0, err)
        (self.room / "tasks" / tid / "rounds" / "2" / "feedback.md").write_text(
            "Keep original AGENTS.md.\n", encoding="utf-8",
        )
        state_dir = self.root / "agent-state"
        code, _, err = self.dispatch(tid, "done_ok", FAKE_AGENT_STATE_DIR=state_dir)
        self.assertEqual(code, 0, err)
        prompt2 = json.loads((state_dir / "argv.json").read_text(encoding="utf-8"))["prompt"]
        self.assertIn("Original base rules.", prompt2)
        self.assertNotIn("Injected round-1 rule.", prompt2)

    def test_context_file_changed_warning_not_emitted_when_untouched(self):
        (self.repo / "AGENTS.md").write_text("Original base rules.\n", encoding="utf-8")
        git(self.repo, "add", "AGENTS.md")
        git(self.repo, "commit", "-q", "-m", "add base AGENTS.md")

        tid = self.new_task()
        code, _, err = self.dispatch(tid, "done_ok")
        self.assertEqual(code, 0, err)
        run = json.loads((self.room / "tasks" / tid / "rounds" / "1" / "run.json").read_text(encoding="utf-8"))
        self.assertFalse(any(w.startswith("CONTEXT_FILE_CHANGED") for w in run["warnings"]))


class ReceiptTests(RoomCase):
    verify = ("pytest -q",)
    room_run = "after_review"

    def _seed_task(self, tid: str, title: str, rounds_data: list[dict], status: str = "AWAITING_REVIEW",
                   manual: dict | None = None, accepted_commit: str | None = None) -> tuple[str, str]:
        base_sha = git(self.repo, "rev-parse", "HEAD")
        branch = f"room/{tid}"
        git(self.repo, "checkout", "-q", "-b", branch)
        (self.repo / "src" / "feature.py").write_text(
            "def greet():\n    return 'hi'\n", encoding="utf-8", newline="\n",
        )
        (self.repo / "src" / "greet.js").write_text(
            "module.exports = { ok: true };\n", encoding="utf-8", newline="\n",
        )
        git(self.repo, "add", "src/feature.py", "src/greet.js")
        git(self.repo, "commit", "-q", "-m", "implement feature")
        head_sha = git(self.repo, "rev-parse", "HEAD")

        tdir = self.room / "tasks" / tid
        tdir.mkdir(parents=True, exist_ok=True)
        write_task(self.room, tid, allowed=("src/",), verify=("pytest -q",), title=title)
        for idx, run_obj in enumerate(rounds_data, 1):
            rdir = tdir / "rounds" / str(idx)
            rdir.mkdir(parents=True, exist_ok=True)
            run_obj.setdefault("git", {"branch": branch, "base_sha": base_sha, "snapshot_sha": head_sha})
            store.write_json(rdir / "run.json", run_obj)
        if manual is not None:
            rdir = tdir / "rounds" / str(len(rounds_data))
            store.write_json(rdir / "verify-manual-1.json", manual)

        task_state = {
            "schema": 1, "id": tid, "title": title, "status": status, "rounds": len(rounds_data),
            "branch": branch, "base_sha": base_sha, "created_at": "2026-11-28T10:00:00+00:00",
            "last_conversation_id": None,
            "history": [{"ts": "2026-11-28T10:00:00+00:00", "status": status, "note": "seeded"}],
        }
        if accepted_commit is not None:
            task_state["accepted_commit"] = accepted_commit
        store.write_json(tdir / "task-state.json", task_state)
        return base_sha, head_sha

    def test_receipt_for_accepted_task(self):
        rounds_data = [
            {
                "schema": 1, "task_id": "T-0001", "round": 1, "duration_s": 40.5,
                "agent": {
                    "command": str(Path(PY)), "sandbox": True, "permission_model": "sandbox",
                    "model": "gemini-flash",
                    "attempts": [{"model": "gemini-pro"}, {"model": "gemini-flash"}],
                },
                "warnings": ["CLAIM_MISMATCH"],
                "verify": {"status": "AWAITING_ROOM_RUN", "source": None, "commands": []},
            },
            {
                "schema": 1, "task_id": "T-0001", "round": 2, "duration_s": 82.0,
                "agent": {
                    "command": str(Path(PY)), "sandbox": True, "permission_model": "sandbox",
                    "model": "gemini-flash",
                    "attempts": [{"model": "gemini-flash"}],
                },
                "warnings": [],
                "verify": {
                    "status": "AWAITING_ROOM_RUN", "source": None,
                    "commands": [{"command": "pytest -q", "agent_exit_code": 0}],
                },
            },
        ]
        _, head_sha = self._seed_task("T-0001", "Add greeting endpoint", rounds_data)
        rdir = self.room / "tasks" / "T-0001" / "rounds" / "2"
        store.write_json(rdir / "verify-manual-1.json", {
            "ts": "2026-11-28T10:10:00+00:00",
            "head": head_sha,
            "tree_clean": True,
            "status": "PASSED",
            "commands": [{"command": "pytest -q", "room_exit_code": 0, "timed_out": False, "duration_s": 1.2}],
        })
        code, out, err = self.cli("accept", "T-0001", "-m", "feat: add greeting endpoint")
        self.assertEqual(code, 0, err)

        room = Room.open(self.room)
        task = room.load_task("T-0001")
        squash_sha = task["accepted_commit"]
        self.assertTrue(squash_sha)

        rc, cli_out, cli_err = self.cli("receipt", "T-0001")
        self.assertEqual(rc, 0, cli_err)
        md = receipt.build(room, "T-0001")
        self.assertEqual(cli_out.strip(), md.strip())

        self.assertIn("Add greeting endpoint", md)
        self.assertIn("T-0001", md)
        self.assertIn("ACCEPTED", md)
        self.assertIn("Rounds**: 2", md)
        self.assertIn("gemini-pro, gemini-flash", md)
        self.assertIn("122.5s", md)
        self.assertIn("src/feature.py", md)
        self.assertIn("src/greet.js", md)
        self.assertIn("+3 -1", md)
        self.assertIn("pytest -q", md)
        self.assertIn("PASSED (exit 0)", md)
        self.assertIn(head_sha, md)
        self.assertIn("Warnings**: none", md)
        self.assertIn("enabled (sandbox)", md)
        self.assertIn(squash_sha, md)
        _assert_no_abs_paths(self, md, self.root, self.repo, self.room, PY)

    def test_receipt_for_open_task(self):
        rounds_data = [
            {
                "schema": 1, "task_id": "T-0002", "round": 1, "duration_s": 19.3,
                "agent": {
                    "command": str(Path(PY)), "sandbox": False, "permission_model": "allowlist",
                    "model": None,
                },
                "warnings": ["PROTECTED_PATH"],
                "verify": {
                    "status": "AWAITING_ROOM_RUN",
                    "source": None,
                    "commands": [{"command": "pytest -q", "agent_exit_code": 0}],
                },
            },
        ]
        _, head_sha = self._seed_task("T-0002", "Open refactor task", rounds_data, status="AWAITING_REVIEW")

        room = Room.open(self.room)
        rc, cli_out, cli_err = self.cli("receipt", "T-0002")
        self.assertEqual(rc, 0, cli_err)
        md = receipt.build(room, "T-0002")
        self.assertEqual(cli_out.strip(), md.strip())

        self.assertIn("Open refactor task", md)
        self.assertIn("T-0002", md)
        self.assertIn("AWAITING_REVIEW", md)
        self.assertIn("Rounds**: 1", md)
        self.assertIn("agy default", md)
        self.assertIn("19.3s", md)
        self.assertIn("src/feature.py", md)
        self.assertIn("+3 -1", md)
        self.assertIn("pytest -q", md)
        self.assertIn("AWAITING_ROOM_RUN", md)
        self.assertIn("not run on host (agent exit 0)", md)
        self.assertIn(head_sha, md)
        self.assertIn("Warnings**: PROTECTED_PATH", md)
        self.assertIn("disabled (allowlist)", md)
        self.assertNotIn("Squash commit", md)
        _assert_no_abs_paths(self, md, self.root, self.repo, self.room, PY)

    def test_receipt_edge_cases(self):
        tid = self.new_task(verify=["pytest -q"])
        room = Room.open(self.room)
        md = receipt.build(room, tid)
        self.assertIn("Test task", md)
        self.assertIn("Rounds**: 0", md)
        self.assertIn("Duration**: -", md)
        self.assertIn("Warnings**: none", md)
        _assert_no_abs_paths(self, md, self.root, self.repo, self.room)

        with self.assertRaises(NotFound):
            receipt.build(room, "T-9999")

    def test_receipt_lists_owner_edits_without_abs_paths(self):
        rounds_data = [{
            "schema": 1, "task_id": "T-0003", "round": 1, "duration_s": 12.0,
            "agent": {"command": str(Path(PY)), "sandbox": True, "permission_model": "sandbox"},
            "warnings": [],
            "verify": {"status": "PASSED", "source": "room", "commands": [{"command": "pytest -q", "room_exit_code": 0}]},
        }]
        _, head_sha = self._seed_task("T-0003", "Owner edit receipt", rounds_data)
        room = Room.open(self.room)
        task = room.load_task("T-0003")
        task["owner_edits"] = [{"commit": head_sha, "files": ["src/feature.py"], "why": "fix edge case"}]
        room.save_task(task)

        md = receipt.build(room, "T-0003")
        self.assertIn("### Owner edits", md)
        self.assertIn(head_sha, md)
        self.assertIn("src/feature.py", md)
        self.assertIn("fix edge case", md)
        _assert_no_abs_paths(self, md, self.root, self.repo, self.room, PY)


class ReviewReceiptUiTests(unittest.TestCase):
    STATIC = Path(__file__).resolve().parent.parent / "foreman_ui" / "static"

    def test_review_ui_has_copy_pr_receipt_button_and_fallback(self):
        html = (self.STATIC / "index.html").read_text(encoding="utf-8")
        js = (self.STATIC / "app.js").read_text(encoding="utf-8")
        en = json.loads((self.STATIC / "i18n" / "en.json").read_text(encoding="utf-8"))
        ar = json.loads((self.STATIC / "i18n" / "ar.json").read_text(encoding="utf-8"))

        self.assertIn('id="rv-receipt-btn"', html)
        self.assertIn('data-action="rv-receipt"', html)
        self.assertIn('data-t="rv.btn_receipt"', html)
        self.assertNotIn("innerHTML", js)
        self.assertIn("copyReviewReceipt", js)
        self.assertIn("navigator.clipboard", js)
        self.assertIn('el("textarea"', js)
        self.assertIn(".select()", js)
        for key in ("rv.btn_receipt", "rv.receipt_copied", "rv.receipt_copy_hint"):
            self.assertIn(key, en)
            self.assertIn(key, ar)
            self.assertTrue(ar[key].strip())

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            c = commands.Commands(Path(tmp), python=PY)
            self.assertEqual(c.receipt("app", "T-0001")[-2:], ["receipt", "T-0001"])

    def test_review_api_returns_receipt_markdown(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            rooms = root / "rooms"
            rooms.mkdir()
            work = root / "work"
            work.mkdir()
            repo = make_repo(work)
            room_src = make_room(work, repo, verify=("pytest -q",), room_run="after_review")
            room_dir = rooms / "demo"
            shutil.move(str(room_src), str(room_dir))

            base_sha = git(repo, "rev-parse", "HEAD")
            git(repo, "checkout", "-q", "-b", "room/T-0001")
            (repo / "src" / "greet.js").write_text("module.exports = { v: 2 };\n", encoding="utf-8", newline="\n")
            git(repo, "add", "src/greet.js")
            git(repo, "commit", "-q", "-m", "update greet")
            head_sha = git(repo, "rev-parse", "HEAD")

            tdir = room_dir / "tasks" / "T-0001"
            rdir = tdir / "rounds" / "1"
            rdir.mkdir(parents=True)
            write_task(room_dir, "T-0001", allowed=("src/",), verify=("pytest -q",), title="Update greet")
            store.write_json(tdir / "task-state.json", {
                "schema": 1, "id": "T-0001", "title": "Update greet", "status": "AWAITING_REVIEW",
                "rounds": 1, "branch": "room/T-0001", "base_sha": base_sha,
            })
            store.write_json(rdir / "run.json", {
                "schema": 1, "task_id": "T-0001", "round": 1, "duration_s": 10.0,
                "run_status": "COMPLETED", "agent_status": "DONE", "verdict_hint": "READY_FOR_REVIEW",
                "agent": {"sandbox": True, "permission_model": "sandbox", "model": "gemini-pro"},
                "warnings": [],
                "checks": {"scope_violations": [], "protected_paths_touched": [], "sensitive_files": []},
                "verify": {"status": "AWAITING_ROOM_RUN", "source": None,
                           "commands": [{"command": "pytest -q", "agent_exit_code": 0}]},
                "git": {"branch": "room/T-0001", "base_sha": base_sha, "snapshot_sha": head_sha},
            })

            srv = server.UIServer(rooms, settings_home=root / "home")
            thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=60)
                conn.request("GET", "/api/review?project=demo&task=T-0001",
                             headers={"X-Foreman-Token": srv.token})
                res = conn.getresponse()
                data = json.loads(res.read())
                conn.close()
                self.assertEqual(res.status, 200)
                self.assertIn("Update greet", data["receipt_md"])
                self.assertIn(head_sha, data["receipt_md"])
                _assert_no_abs_paths(self, data["receipt_md"], root, repo, room_dir)

                conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=60)
                conn.request("GET", "/api/review/receipt?project=demo&task=T-0001",
                             headers={"X-Foreman-Token": srv.token})
                res2 = conn.getresponse()
                data2 = json.loads(res2.read())
                conn.close()
                self.assertEqual(res2.status, 200)
                self.assertEqual(data2["receipt_md"], data["receipt_md"])
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
