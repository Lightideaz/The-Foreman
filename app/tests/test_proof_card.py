"""Tests for proof_card.py, GET /api/proof-card, ui.sounds default, and UI polish touches."""
import http.client
import json
import shutil
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from helpers import OK_CMD, TOOL_HOME, git, make_repo, make_room, write_task  # noqa: F401 - puts app/ on sys.path

from connect_room import store
from foreman_ui import proof_card, server, settings_store


def _seed_task(
    room_dir: Path,
    repo: Path,
    tid: str = "T-0001",
    title: str = "Add feature",
    status: str = "ACCEPTED",
    rounds_data: list[dict] | None = None,
    manual_verify: dict | None = None,
    accepted_commit: str | None = None,
) -> tuple[str, str]:
    base_sha = git(repo, "rev-parse", "HEAD")
    branch = f"room/{tid}"
    git(repo, "checkout", "-q", "-b", branch)
    fn = tid.lower().replace("-", "_")
    (repo / "src" / f"feature_{fn}.py").write_text(
        f"def hello_{fn}():\n    return '{tid}'\n", encoding="utf-8", newline="\n"
    )
    git(repo, "add", f"src/feature_{fn}.py")
    git(repo, "commit", "-q", "-m", f"add feature {tid}")
    head_sha = git(repo, "rev-parse", "HEAD")

    tdir = room_dir / "tasks" / tid
    tdir.mkdir(parents=True, exist_ok=True)
    write_task(room_dir, tid, allowed=("src/",), verify=(OK_CMD,), title=title)

    rounds = rounds_data if rounds_data is not None else []
    for idx, r_obj in enumerate(rounds, 1):
        rdir = tdir / "rounds" / str(idx)
        rdir.mkdir(parents=True, exist_ok=True)
        r_obj.setdefault("git", {"branch": branch, "base_sha": base_sha, "snapshot_sha": head_sha})
        store.write_json(rdir / "run.json", r_obj)
    if manual_verify is not None and rounds:
        rdir = tdir / "rounds" / str(len(rounds))
        store.write_json(rdir / "verify-manual-1.json", manual_verify)

    task_state = {
        "schema": 1,
        "id": tid,
        "title": title,
        "status": status,
        "rounds": len(rounds),
        "branch": branch,
        "base_sha": base_sha,
        "created_at": "2026-11-28T10:00:00+00:00",
        "last_conversation_id": None,
        "history": [{"ts": "2026-11-28T10:00:00+00:00", "status": status, "note": "seeded"}],
    }
    if accepted_commit is not None:
        task_state["accepted_commit"] = accepted_commit
    store.write_json(tdir / "task-state.json", task_state)
    return base_sha, head_sha


class ProofCardTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.rooms = self.root / "rooms"
        self.rooms.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _make_project(self, name: str = "demo") -> tuple[Path, Path]:
        work = Path(tempfile.mkdtemp(dir=self.root))
        repo = make_repo(work)
        room = make_room(work, repo, verify=(OK_CMD,), room_run="after_review")
        dest = self.rooms / name
        shutil.move(str(room), str(dest))
        return dest, repo

    def test_svg_escapes_text_and_contains_numbers(self):
        room_dir, repo = self._make_project("demo")
        evil_title = 'Fix <script>alert(1)</script> & "quotes" \'single\''
        rounds_data = [
            {
                "schema": 1,
                "task_id": "T-0001",
                "round": 1,
                "duration_s": 40.0,
                "agent": {"sandbox": True, "permission_model": "sandbox"},
                "warnings": ["CLAIM_MISMATCH"],
                "verify": {"status": "FAILED", "source": "room", "commands": []},
            },
            {
                "schema": 1,
                "task_id": "T-0001",
                "round": 2,
                "duration_s": 85.0,
                "agent": {"sandbox": True, "permission_model": "sandbox"},
                "warnings": [],
                "verify": {"status": "AWAITING_ROOM_RUN", "source": None, "commands": []},
            },
        ]
        head_sha_placeholder = "0123456789abcdef"
        _, head_sha = _seed_task(
            room_dir,
            repo,
            tid="T-0001",
            title=evil_title,
            status="ACCEPTED",
            rounds_data=rounds_data,
            manual_verify={
                "ts": "2026-11-28T10:10:00+00:00",
                "head": head_sha_placeholder,
                "tree_clean": True,
                "status": "PASSED",
                "commands": [
                    {"command": "python -m unittest", "room_exit_code": 0, "timed_out": False},
                    {"command": "ruff check", "room_exit_code": 0, "timed_out": False},
                ],
            },
            accepted_commit=head_sha_placeholder,
        )
        svg = proof_card.build_svg(room_dir, "T-0001")

        # Must parse as valid XML and not contain raw unescaped tags.
        root = ET.fromstring(svg)
        self.assertTrue(root.tag.endswith("svg"))
        self.assertNotIn("<script>", svg)
        self.assertIn("&lt;script&gt;", svg)
        self.assertIn("&amp;", svg)
        self.assertIn("&quot;quotes&quot;", svg)
        self.assertIn("&#x27;single&#x27;", svg)

        # Must contain all proof-card numbers and status indicators.
        self.assertIn(">2<", svg)          # rounds: 2
        self.assertIn(">Kept<", svg)       # sandbox kept
        self.assertIn(">2/2<", svg)        # tests passed on the host
        self.assertIn(">0<", svg)          # warnings 0
        self.assertIn(">2m 05s<", svg)     # total duration: 40 + 85 = 125s
        self.assertIn("ACCEPTED", svg)
        self.assertIn(head_sha_placeholder[:7], svg)
        self.assertTrue(head_sha)

    def test_svg_handles_empty_rounds_and_warnings(self):
        room_dir, repo = self._make_project("demo")
        _seed_task(
            room_dir,
            repo,
            tid="T-0002",
            title="Pending task",
            status="DRAFT",
            rounds_data=[],
        )
        svg = proof_card.build_svg(room_dir, "T-0002")
        ET.fromstring(svg)
        self.assertIn(">0<", svg)
        self.assertIn(">0/0<", svg)
        self.assertIn(">-<", svg)

        # With round warnings and sandbox disabled
        _seed_task(
            room_dir,
            repo,
            tid="T-0003",
            title="Warned task",
            status="AWAITING_REVIEW",
            rounds_data=[{
                "schema": 1,
                "task_id": "T-0003",
                "round": 1,
                "duration_s": 12.5,
                "agent": {"sandbox": False, "permission_model": "allowlist"},
                "warnings": ["PROTECTED_PATH", "SENSITIVE_FILE"],
                "verify": {"status": "FAILED", "source": "room", "commands": [
                    {"command": "pytest", "room_exit_code": 1, "timed_out": False},
                ]},
            }],
        )
        svg3 = proof_card.build_svg(room_dir, "T-0003")
        ET.fromstring(svg3)
        self.assertIn(">1<", svg3)
        self.assertIn(">Disabled<", svg3)
        self.assertIn(">0/1<", svg3)
        self.assertIn(">2<", svg3)         # 2 warnings
        self.assertIn(">12.5s<", svg3)

    def test_api_proof_card_endpoint_and_guards(self):
        room_dir, repo = self._make_project("demo")
        _, head_sha = _seed_task(
            room_dir,
            repo,
            tid="T-0001",
            title="Build <card> & verify",
            status="ACCEPTED",
            rounds_data=[{
                "schema": 1,
                "task_id": "T-0001",
                "round": 1,
                "duration_s": 30.0,
                "agent": {"sandbox": True},
                "warnings": [],
                "verify": {"status": "PASSED", "source": "room", "commands": [
                    {"command": OK_CMD, "room_exit_code": 0, "timed_out": False},
                ]},
            }],
            accepted_commit=None,
        )
        # Update accepted_commit to real head_sha
        tstate_path = room_dir / "tasks" / "T-0001" / "task-state.json"
        tstate = json.loads(tstate_path.read_text(encoding="utf-8"))
        tstate["accepted_commit"] = head_sha
        tstate_path.write_text(json.dumps(tstate), encoding="utf-8")

        srv = server.UIServer(self.rooms, settings_home=self.home)
        thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        thread.start()
        try:
            def req(path, token=True):
                conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=30)
                headers = {"X-Foreman-Token": srv.token} if token else {}
                conn.request("GET", path, headers=headers)
                r = conn.getresponse()
                body = r.read()
                conn.close()
                return r, body

            r_no_tok, payload = req("/api/proof-card?project=demo&task=T-0001", token=False)
            self.assertEqual((r_no_tok.status, payload), (403, b""))

            for bad_q in ("", "project=nope&task=T-0001", "project=demo&task=bad", "project=demo&task=T-9999"):
                r_bad, _ = req(f"/api/proof-card?{bad_q}")
                self.assertEqual(r_bad.status, 400, bad_q)

            r_ok, svg_bytes = req("/api/proof-card?project=demo&task=T-0001")
            self.assertEqual(r_ok.status, 200)
            self.assertEqual(r_ok.getheader("Content-Type"), "image/svg+xml; charset=utf-8")
            svg_text = svg_bytes.decode("utf-8")
            ET.fromstring(svg_text)
            self.assertIn("&lt;card&gt; &amp; verify", svg_text)
            self.assertIn(">1/1<", svg_text)
            self.assertIn(">30s<", svg_text)
            self.assertIn(">0<", svg_text)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_api_review_tree_clean_stamp_flag(self):
        room_dir, repo = self._make_project("demo")
        base_sha, head_sha = _seed_task(
            room_dir,
            repo,
            tid="T-0001",
            title="Verified head task",
            status="AWAITING_REVIEW",
            rounds_data=[{
                "schema": 1,
                "task_id": "T-0001",
                "round": 1,
                "duration_s": 10.0,
                "agent": {"sandbox": True},
                "warnings": [],
                "verify": {"status": "AWAITING_ROOM_RUN", "source": None, "commands": []},
            }],
        )
        store.write_json(room_dir / "tasks" / "T-0001" / "rounds" / "1" / "verify-manual-1.json", {
            "ts": "2026-11-28T10:05:00+00:00",
            "head": head_sha,
            "tree_clean": True,
            "status": "PASSED",
            "commands": [{"command": OK_CMD, "room_exit_code": 0, "timed_out": False}],
        })

        srv = server.UIServer(self.rooms, settings_home=self.home)
        thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        thread.start()
        try:
            def get_review():
                conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=30)
                conn.request("GET", "/api/review?project=demo&task=T-0001", headers={"X-Foreman-Token": srv.token})
                r = conn.getresponse()
                data = json.loads(r.read())
                conn.close()
                return r.status, data

            code, data = get_review()
            self.assertEqual(code, 200)
            self.assertTrue(data["verify_passed_on_head"])
            self.assertTrue(data["tree_clean"])
            self.assertEqual(data["head"], head_sha)

            # Dirty working tree flips tree_clean to False
            (repo / "src" / "untracked.txt").write_text("dirty\n", encoding="utf-8")
            code2, data2 = get_review()
            self.assertEqual(code2, 200)
            self.assertTrue(data2["verify_passed_on_head"])
            self.assertFalse(data2["tree_clean"])
            self.assertTrue(base_sha)
        finally:
            srv.shutdown()
            srv.server_close()


class SettingsSoundsDefaultTests(unittest.TestCase):
    def test_settings_default_for_sounds_is_false_and_strict_bool(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            home = Path(tmp)
            loaded = settings_store.load(home)
            self.assertIn("ui", loaded)
            self.assertIs(loaded["ui"]["sounds"], False)

            # Corrupt or non-bool values fall back to False
            settings_path = home / ".foreman" / "settings.json"
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            for raw_ui in ("bad", {"sounds": 1}, {"sounds": "true"}, {"sounds": None}):
                settings_path.write_text(json.dumps({"ui": raw_ui}), encoding="utf-8")
                self.assertIs(settings_store.load(home)["ui"]["sounds"], False)

            # Saving True persists True, and non-bool raises ValueError
            saved = settings_store.save(home, ui={"sounds": True})
            self.assertIs(saved["ui"]["sounds"], True)
            self.assertIs(settings_store.load(home)["ui"]["sounds"], True)

            for bad in ({"sounds": 1}, {"sounds": "yes"}, {"sounds": None}, "true"):
                with self.assertRaises(ValueError):
                    settings_store.save(home, ui=bad)


class UiPolishMarkupTests(unittest.TestCase):
    STATIC = TOOL_HOME / "foreman_ui" / "static"

    def test_tabular_nums_and_reduced_motion_rules(self):
        css = (self.STATIC / "app.css").read_text(encoding="utf-8")
        self.assertIn("font-variant-numeric: tabular-nums", css)
        for selector in (
            "#live-time-text",
            ".run-time",
            ".live-counter b",
            ".rv-file-stat",
            "#rv-diff-stats",
            ".stat-value",
            ".mini b",
        ):
            self.assertIn(selector, css)
        self.assertIn("@media (prefers-reduced-motion: reduce)", css)

    def test_live_pulse_canvas_and_focus_mode_markup(self):
        html = (self.STATIC / "index.html").read_text(encoding="utf-8")
        js = (self.STATIC / "app.js").read_text(encoding="utf-8")
        css = (self.STATIC / "app.css").read_text(encoding="utf-8")
        en = json.loads((self.STATIC / "i18n" / "en.json").read_text(encoding="utf-8"))
        ar = json.loads((self.STATIC / "i18n" / "ar.json").read_text(encoding="utf-8"))

        self.assertIn('id="live-pulse"', html)
        self.assertIn("<canvas", html)
        self.assertIn('id="live-focus-btn"', html)
        self.assertIn('data-action="live-focus"', html)

        self.assertIn("drawLivePulse", js)
        self.assertIn("1.5 * dpr", js)
        self.assertIn("endRoomLive", js)
        self.assertIn("toggleFocusMode", js)
        self.assertIn("prefersReducedMotion", js)
        self.assertIn("body.focus-mode", css)

        for key in ("live.focus", "live.focus_exit", "live.pulse_aria"):
            self.assertIn(key, en)
            self.assertIn(key, ar)
            self.assertTrue(ar[key].strip())

    def test_review_stamp_and_download_card_and_sound_markup(self):
        html = (self.STATIC / "index.html").read_text(encoding="utf-8")
        js = (self.STATIC / "app.js").read_text(encoding="utf-8")
        css = (self.STATIC / "app.css").read_text(encoding="utf-8")
        en = json.loads((self.STATIC / "i18n" / "en.json").read_text(encoding="utf-8"))
        ar = json.loads((self.STATIC / "i18n" / "ar.json").read_text(encoding="utf-8"))

        self.assertNotIn("innerHTML", js)
        self.assertIn('id="rv-stamp"', html)
        self.assertIn('id="rv-card-btn"', html)
        self.assertIn('data-action="rv-card"', html)
        self.assertIn('id="settings-ui-sounds"', html)
        self.assertIn(".rv-stamp", css)

        for token in (
            "rv.verified_stamp",
            "downloadProofCard",
            "/api/proof-card",
            "playSoftClick",
            "AudioContext",
            "0.012",
            "notifyRoundEnded",
        ):
            self.assertIn(token, js)

        self.assertEqual(en["rv.verified_stamp"], "VERIFIED HEAD · CLEAN TREE · {sha}")
        self.assertEqual(en["rv.btn_card"], "Download card")
        for key in ("rv.verified_stamp", "rv.btn_card", "settings.ui_title", "settings.ui_sounds"):
            self.assertIn(key, en)
            self.assertIn(key, ar)
            self.assertTrue(ar[key].strip())


if __name__ == "__main__":
    unittest.main()
