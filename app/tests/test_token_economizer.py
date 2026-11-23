"""TokenEconomizer bridge: detection and read-only status, with fake runners (the real plugin is never run)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from foreman_ui import token_economizer as te

STATUS = {
    "repo": "owner/project", "host": "claude",
    "microskills": {"profile": "off", "injected_lines": 2},
    "toolprune": {"mode": "auto", "applied": ["WebFetch", "NotebookEdit", 7]},
    "loopguard": {"mode": "nudge", "envelope": None},
    "ledger": {"sessions": 4, "imported_sessions": 1, "effective_tokens": 120500, "overhead_tokens": 2100,
               "overhead_frac": 0.0174, "turns": 30, "nudges": 2, "aborts": 0},
}


class Runner:
    def __init__(self, out):
        self.out, self.calls = out, []

    def __call__(self, argv, timeout):
        self.calls.append((argv, timeout))
        return self.out


class TokenEconomizerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.state = self.root / ".tokeneconomizer"
        self.repo = self.root / "repo"
        self.repo.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def install(self, python=sys.executable, boot_name="te_bootstrap.py"):
        (self.state / "bin").mkdir(parents=True)
        boot = self.root / boot_name
        boot.write_text("", encoding="utf-8")
        (self.state / "bin" / "te.json").write_text(json.dumps({"python": python, "bootstrap": str(boot)}),
                                                     encoding="utf-8")
        return boot

    def test_detect_by_state_folder_or_plugin_list(self):
        none = Runner(None)
        self.assertFalse(te.detect(self.state, which=lambda name: None, runner=none))
        self.assertFalse(te.detect(self.state, which=lambda name: "claude", runner=Runner("other@market  1.0")))
        listed = Runner("tokeneconomizer@tokeneconomizer  0.4.0  enabled")
        self.assertTrue(te.detect(self.state, which=lambda name: "claude", runner=listed))
        self.assertEqual(listed.calls[0][0], ["claude", "plugin", "list"])
        self.state.mkdir()
        self.assertTrue(te.detect(self.state, which=lambda name: None, runner=none))
        self.assertEqual(none.calls, [])   # the folder is enough: nothing is run

    def test_status_runs_the_plugins_own_launcher_read_only(self):
        boot = self.install()
        runner = Runner(json.dumps(STATUS))
        s = te.status(self.repo, self.state, runner)
        argv, timeout = runner.calls[0]
        self.assertEqual(argv, [sys.executable, "-X", "utf8", str(boot), "cli", "status", "--host", "claude",
                                "--cwd", str(self.repo), "--json"])
        self.assertEqual(timeout, te.STATUS_TIMEOUT)
        self.assertEqual(s, {"repo": "owner/project", "sessions": 4, "imported_sessions": 1, "effective_tokens": 120500,
                             "overhead_tokens": 2100, "overhead_frac": 0.0174, "turns": 30, "nudges": 2, "aborts": 0,
                             "loopguard": "nudge", "toolprune": "auto", "tools_pruned": 2, "microskills": "off",
                             "facts": 2})

    def test_fails_quietly(self):
        self.assertIsNone(te.status(self.repo, self.state, Runner("{}")))            # not installed
        self.install()
        self.assertIsNone(te.status(self.root / "missing", self.state, Runner("{}")))  # no repository
        self.assertIsNone(te.status(self.repo, self.state, Runner(None)))              # command failed
        self.assertIsNone(te.status(self.repo, self.state, Runner("not json")))
        self.assertIsNone(te.status(self.repo, self.state, Runner("[1, 2]")))

    def test_launcher_must_point_at_real_files(self):
        self.install(python=str(self.root / "no-python.exe"))
        self.assertIsNone(te.launcher(self.state))
        (self.state / "bin" / "te.json").write_text("[]", encoding="utf-8")
        self.assertIsNone(te.launcher(self.state))

    def test_odd_values_become_zeros_or_unknown(self):
        s = te.summarize({"ledger": {"sessions": -3, "turns": True, "overhead_frac": 7},
                          "loopguard": {"mode": "<b>x</b>"}, "toolprune": "auto"})
        self.assertEqual((s["sessions"], s["turns"], s["overhead_frac"], s["loopguard"], s["toolprune"], s["repo"]),
                         (0, 0, 0.0, "unknown", "unknown", ""))


if __name__ == "__main__":
    unittest.main()
