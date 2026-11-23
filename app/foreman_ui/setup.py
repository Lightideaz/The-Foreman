"""The "Get started" page: step catalog, status from probe results, and saved marks. Pure, so it is tested.

Install commands were checked against the winget catalog on 2026-11-21.
"""
from __future__ import annotations

import re
from pathlib import Path

# PowerShell, run beside the clone: Claude Code wants the clone's absolute path, with forward slashes on Windows.
TE_MARKET = ('claude plugin marketplace add "$((Resolve-Path .\\TokenEconomizer).Path'
             " -replace '\\\\','/')\"")

STEPS: list[dict] = [
    {"id": 1, "key": "python", "logo": "python.svg", "probe": "python", "winget": "Python.Python.3.13",
     "url": "https://www.python.org/downloads/windows/"},
    {"id": 2, "key": "git", "logo": "git.svg", "probe": "git", "winget": "Git.Git",
     "url": "https://git-scm.com/downloads/win"},
    {"id": 3, "key": "docker", "logo": "docker.svg", "probe": "docker", "optional": True,
     "winget": "Docker.DockerDesktop", "url": "https://docs.docker.com/desktop/setup/install/windows-install/"},
    {"id": 4, "key": "agy", "logo": "terminal.svg", "probe": "agent", "signin": True,
     "winget": "Google.AntigravityCLI", "url": "https://antigravity.google/"},
    {"id": 5, "key": "manager"},
    # Ids are stable keys for saved marks; the page numbers steps by position. Step 9 is the conversational
    # alternative to step 6 and turns green the same way (a project exists).
    {"id": 9, "key": "manage", "probe": "rooms", "optional": True},
    {"id": 6, "key": "project", "probe": "rooms"},
    {"id": 7, "key": "task", "probe": "rounds"},
    # Optional and for the manager only; the page shows the plugin's own install commands and never runs them.
    {"id": 8, "key": "tokens", "probe": "tokeneconomizer", "optional": True,
     "url": "https://github.com/microsoft/TokenEconomizer",
     # From the plugin's README (checked 2026-11-22); on Windows the marketplace path needs forward slashes.
     "commands": [["gs.tokens.clone", "git clone https://github.com/microsoft/TokenEconomizer.git"],
                  ["gs.tokens.market", TE_MARKET],
                  ["gs.tokens.install", "claude plugin install tokeneconomizer@tokeneconomizer"]],
     "check_command": "/tokeneconomizer:status"},
]
STEP_IDS = {s["id"] for s in STEPS}
MARKS = ("marked", "skipped")
WINGET_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+-]*\.[A-Za-z0-9.+-]+$")
DISPATCHED = ("RUNNING", "AWAITING_REVIEW", "REWORK_READY", "ACCEPTED", "REJECTED")


def install_command(step: dict) -> str | None:
    return f"winget install --id {step['winget']} -e" if step.get("winget") else None


def catalog() -> list[dict]:
    """What the page needs to draw each step (text comes from the string catalogs by key)."""
    return [{k: v for k, v in s.items() if k != "winget"} | {"command": install_command(s)} for s in STEPS]


def clean_marks(raw: object) -> dict[str, str]:
    """Saved marks, keeping only known steps and values; "skipped" only for optional steps."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for key, value in raw.items():
        try:
            sid = int(key)
        except (TypeError, ValueError):
            continue
        step = next((s for s in STEPS if s["id"] == sid), None)
        if step is None or value not in MARKS or (value == "skipped" and not step.get("optional")):
            continue
        out[str(sid)] = value
    return out


def apply_mark(marks: dict[str, str], step_id: object, mark: object) -> dict[str, str]:
    """A new marks dict with one step marked, skipped or cleared (mark None)."""
    if not isinstance(step_id, int) or step_id not in STEP_IDS:
        raise ValueError("unknown step")
    if mark is not None and mark not in MARKS:
        raise ValueError("mark must be marked, skipped or null")
    if mark == "skipped" and not next(s for s in STEPS if s["id"] == step_id).get("optional"):
        raise ValueError("only optional steps can be skipped")
    new = dict(marks)
    if mark is None:
        new.pop(str(step_id), None)
    else:
        new[str(step_id)] = mark
    return new


def _version(text: str) -> str:
    m = re.search(r"(\d+\.\d+(?:\.\d+)?)", text or "")
    return m.group(1) if m else ""


def probe_state(step: dict, checks: list[dict], rooms: list[dict]) -> tuple[str, str]:
    """(state, detail) for a step's automatic check. state: pass, fail, stopped, none (no probe), unknown."""
    probe = step.get("probe")
    by = {r.get("check"): r for r in checks}
    if probe in ("python", "git"):
        r = by.get(probe)
        if not r:
            return "unknown", ""
        return ("pass", _version(r.get("text", ""))) if r.get("level") in ("OK", "WARN") else ("fail", "")
    if probe == "docker":
        r = by.get("docker")
        if not r:
            return "unknown", ""
        if r.get("level") == "OK":
            return "pass", _version(r.get("text", ""))
        return ("stopped", "") if r.get("level") == "WARN" else ("fail", "")
    if probe == "agent":
        r = by.get("agent_version")
        if r:
            return "pass", _version(r.get("text", ""))
        return ("fail", "") if by.get("agent") else ("unknown", "")
    if probe == "tokeneconomizer":
        r = by.get("tokeneconomizer")
        if not r:
            return "unknown", ""
        return ("pass", "") if r.get("level") == "OK" else ("fail", "")
    good_rooms = [r for r in rooms if not r.get("error") and r.get("status")]
    if probe == "rooms":
        return ("pass", str(len(good_rooms))) if good_rooms else ("fail", "")
    if probe == "rounds":
        dispatched = sum(n for r in good_rooms for status, n in (r["status"].get("tasks") or {}).items()
                         if status in DISPATCHED)
        return ("pass", str(dispatched)) if dispatched else ("fail", "")
    return "none", ""


def step_status(step: dict, checks: list[dict], rooms: list[dict], marks: dict[str, str]) -> dict:
    """done: verified / marked / skipped / None; chip: what the status chip says."""
    state, detail = probe_state(step, checks, rooms)
    mark = marks.get(str(step["id"]))
    if step.get("signin"):
        # Installed is checked; sign-in can only be confirmed by the user.
        if state == "fail":
            done, chip = ("marked", "checkfail") if mark else (None, "missing")
        else:
            done, chip = ("marked", "ready") if mark else (None, "signin")
    elif state == "pass":
        done, chip = "verified", "ready"
    elif mark == "skipped":
        done, chip = "skipped", "skipped"
    elif mark == "marked":
        done, chip = "marked", ("checkfail" if state in ("fail", "stopped") and step["probe"] in ("python", "git", "docker", "agent") else "ready")
    elif state == "stopped":
        done, chip = None, "notrunning"
    elif state == "fail" and step.get("probe") in ("python", "git", "agent"):
        done, chip = None, "missing"
    elif step.get("optional"):
        done, chip = None, "optional"
    else:
        done, chip = None, "todo"
    return {"id": step["id"], "done": done, "chip": chip, "detail": detail}


def statuses(checks: list[dict], rooms: list[dict], marks: dict[str, str]) -> dict:
    steps = [step_status(s, checks, rooms, marks) for s in STEPS]
    current = next((s["id"] for s in steps if not s["done"]), None)
    return {"steps": steps, "current": current, "done": sum(1 for s in steps if s["done"]), "total": len(STEPS)}


def illustrations(folder: Path) -> dict[int, str]:
    """Step illustrations that exist: {step id: file name}, from step-<n>.png or step-<n>.webp."""
    found: dict[int, str] = {}
    for step in STEPS:
        for ext in ("webp", "png"):
            name = f"step-{step['id']}.{ext}"
            if (folder / name).is_file():
                found[step["id"]] = name
                break
    return found
