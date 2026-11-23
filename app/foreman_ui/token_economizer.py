"""Read-only bridge to TokenEconomizer, an optional Claude Code plugin for the manager.

https://github.com/microsoft/TokenEconomizer (MIT). The Foreman never installs, configures or updates it.
It only notices that it is there and reads its numbers for a project, through the plugin's own
`status --json` command and the launcher the plugin writes (`<state>/bin/te.json`). Any failure means
"nothing to show". Status makes no model calls.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Callable

URL = "https://github.com/microsoft/TokenEconomizer"
HOME_ENV = "TOKENECONOMIZER_HOME"
STATUS_TIMEOUT = 30
LIST_TIMEOUT = 10
WORD = re.compile(r"^[a-z][a-z_-]{0,19}$")

Runner = Callable[[list[str], float], "str | None"]


def state_dir() -> Path:
    raw = os.environ.get(HOME_ENV)
    return Path(raw) if raw else Path.home() / ".tokeneconomizer"


def run_quiet(argv: list[str], timeout: float) -> str | None:
    """stdout of a successful run, else None. No console window on Windows; stdin closed."""
    kwargs: dict = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    try:
        r = subprocess.run(argv, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
                           env=dict(os.environ, PYTHONUTF8="1"), **kwargs)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None


def detect(state: Path | None = None, which: Callable[[str], str | None] = shutil.which,
           runner: Runner = run_quiet) -> bool:
    """Installed when its state folder exists (made by the first session) or Claude Code lists the plugin."""
    if (state or state_dir()).is_dir():
        return True
    claude = which("claude")
    if not claude:
        return False
    out = runner([claude, "plugin", "list"], LIST_TIMEOUT)
    return bool(out) and "tokeneconomizer" in out.lower()


def launcher(state: Path) -> tuple[str, str] | None:
    """(python, bootstrap script) from the plugin's own te.json, when both files exist."""
    try:
        data = json.loads((state / "bin" / "te.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    python, boot = data.get("python"), data.get("bootstrap")
    if not (isinstance(python, str) and isinstance(boot, str)):
        return None
    if not (Path(python).is_file() and Path(boot).is_file() and Path(boot).suffix == ".py"):
        return None
    return python, boot


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _word(value: object) -> str:
    return value if isinstance(value, str) and WORD.match(value) else "unknown"


def _part(raw: dict, key: str) -> dict:
    value = raw.get(key)
    return value if isinstance(value, dict) else {}


def summarize(raw: object) -> dict | None:
    """The numbers the Reports page shows, from `status --json`; unknown shapes give zeros, not errors."""
    if not isinstance(raw, dict):
        return None
    ledger, guard, prune, skills = (_part(raw, k) for k in ("ledger", "loopguard", "toolprune", "microskills"))
    frac = ledger.get("overhead_frac")
    frac = float(frac) if isinstance(frac, (int, float)) and not isinstance(frac, bool) and 0 <= frac <= 1 else 0.0
    applied = prune.get("applied")
    repo = raw.get("repo")
    return {
        "repo": repo[:200] if isinstance(repo, str) else "",
        "sessions": _count(ledger.get("sessions")),
        "imported_sessions": _count(ledger.get("imported_sessions")),
        "effective_tokens": _count(ledger.get("effective_tokens")),
        "overhead_tokens": _count(ledger.get("overhead_tokens")),
        "overhead_frac": round(frac, 4),
        "turns": _count(ledger.get("turns")),
        "nudges": _count(ledger.get("nudges")),
        "aborts": _count(ledger.get("aborts")),
        "loopguard": _word(guard.get("mode")),
        "toolprune": _word(prune.get("mode")),
        "tools_pruned": len([a for a in applied if isinstance(a, str)]) if isinstance(applied, list) else 0,
        "microskills": _word(skills.get("profile")),
        "facts": _count(skills.get("injected_lines")),
    }


def status(repo: Path, state: Path | None = None, runner: Runner = run_quiet) -> dict | None:
    """TokenEconomizer's numbers for one repository as Claude Code sees them, or None."""
    state = state or state_dir()
    if not state.is_dir() or not repo.is_dir():
        return None
    found = launcher(state)
    if not found:
        return None
    python, boot = found
    out = runner([python, "-X", "utf8", boot, "cli", "status", "--host", "claude", "--cwd", str(repo), "--json"],
                 STATUS_TIMEOUT)
    if out is None:
        return None
    try:
        return summarize(json.loads(out))
    except ValueError:
        return None
