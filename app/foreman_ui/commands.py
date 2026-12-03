"""Turn UI actions into `room.py` argument lists. room.py stays the single source of truth.

Every builder validates its inputs and returns a list for subprocess (never a shell string). Free-text
values are passed as `--flag=value` or after `--`, so a value that starts with `-` is never read as a flag.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from connect_room import cli as room_cli, config, proc

TOOL_HOME = Path(__file__).resolve().parent.parent
ROOM_PY = TOOL_HOME / "room.py"
DEFAULT_ROOMS_DIR = TOOL_HOME.parent / "rooms"

ALLOWED = frozenset({"check", "list", "status", "show", "receipt", "doctor", "init", "new", "pause", "unpause", "stop",
                     "verify", "accept", "rework", "rewind", "reject", "answer", "queue"})
ROOM_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
TASK_ID = re.compile(r"^T-\d{4,}$")
BRANCH = re.compile(r"^(?!-)(?!.*\.\.)(?!.*//)[A-Za-z0-9._/-]{1,100}(?<![./])$")
DENY_RULE = re.compile(r"^command\(regex:\^.+\$\)$")
MAX_TEXT = 300


def console_python(executable: str = sys.executable) -> str:
    """python.exe next to pythonw.exe. room.py must run as a console program: under pythonw (no console)
    every git or tasklist it starts would open, and flash, its own console window."""
    path = Path(executable)
    if path.name.lower() == "pythonw.exe":
        sibling = path.with_name("python.exe")
        if sibling.exists():
            return str(sibling)
    return executable


class InvalidInput(ValueError):
    """A UI value that may not reach room.py."""


def room_name(value: str) -> str:
    if not isinstance(value, str) or not ROOM_NAME.match(value):
        raise InvalidInput("project name: use 1-40 lower-case letters, digits and dashes")
    return value


def suggest_room_name(folder: str) -> str:
    name = re.sub(r"[^a-z0-9]+", "-", Path(folder).name.lower()).strip("-")[:40].strip("-")
    return name or "project"


def task_id(value: str) -> str:
    if not isinstance(value, str) or not TASK_ID.match(value):
        raise InvalidInput("task id must look like T-0001")
    return value


def line(value: str, what: str, limit: int = MAX_TEXT, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise InvalidInput(f"{what} must be text")
    value = value.strip()
    if (not value and not allow_empty) or len(value) > limit or any(c in value for c in "\r\n\x00"):
        raise InvalidInput(f"{what}: one line, 1-{limit} characters")
    return value


def text_list(values: object, what: str) -> list[str]:
    if not isinstance(values, list) or len(values) > 30:
        raise InvalidInput(f"{what} must be a list of at most 30 items")
    return [line(v, what) for v in values]


def deny_rules(values: object) -> list[str]:
    rules = text_list(values, "deny rule")
    for rule in rules:
        if not DENY_RULE.match(rule):
            raise InvalidInput(f"deny rule must look like command(regex:^...$): {rule}")
    return rules


def repo_paths(values: object) -> list[str]:
    """Protected paths are relative to the repository: no drive, no leading slash, no `..`."""
    paths = text_list(values, "protected path")
    for path in paths:
        parts = re.split(r"[\\/]", path)
        if re.match(r"^([A-Za-z]:|[\\/])", path) or ".." in parts:
            raise InvalidInput(f"protected path must be relative to the project, without '..': {path}")
    return paths


def branch(value: str) -> str:
    if not isinstance(value, str) or not BRANCH.match(value):
        raise InvalidInput("base branch: letters, digits, '.', '_', '-' and '/' only")
    return value


def repo_folder(value: str) -> Path:
    path = Path(line(value, "project folder", 1000))
    if not path.is_absolute() or not path.is_dir():
        raise InvalidInput("project folder must be an existing absolute folder path")
    return path.resolve()


class Commands:
    """argv builders bound to one rooms folder."""

    def __init__(self, rooms_dir: Path = DEFAULT_ROOMS_DIR, python: str | None = None):
        self.rooms_dir = Path(rooms_dir).resolve()
        self.python = python or console_python()

    def _base(self, command: str) -> list[str]:
        if command not in ALLOWED:
            raise InvalidInput(f"not a UI command: {command}")
        return [self.python, str(ROOM_PY)]

    def room_dir(self, name: str) -> Path:
        return self.rooms_dir / room_name(name)

    def _room(self, name: str, command: str) -> list[str]:
        return self._base(command) + ["--room", str(self.room_dir(name)), command]

    def check(self) -> list[str]:
        return self._base("check") + ["check", "--json"]

    def list(self) -> list[str]:
        return self._base("list") + ["list", "--json", f"--rooms-dir={self.rooms_dir}"]

    def status(self, name: str) -> list[str]:
        return self._room(name, "status") + ["--json"]

    def show(self, name: str, tid: str) -> list[str]:
        return self._room(name, "show") + [task_id(tid), "--json"]

    def receipt(self, name: str, tid: str) -> list[str]:
        return self._room(name, "receipt") + [task_id(tid)]

    def doctor(self, name: str) -> list[str]:
        return self._room(name, "doctor") + ["--json"]

    def new(self, name: str, title: str) -> list[str]:
        return self._room(name, "new") + ["--", line(title, "title")]

    def init(self, name: str, repo: str, base: str, verify: object = None, protect: object = None,
             deny: object = None) -> list[str]:
        argv = self._room(name, "init") + [f"--repo={repo_folder(repo)}", f"--base={branch(base)}"]
        argv += [f"--verify={v}" for v in text_list([] if verify is None else verify, "verify command")]
        argv += [f"--protect={p}" for p in repo_paths([] if protect is None else protect)]
        argv += [f"--deny={d}" for d in deny_rules([] if deny is None else deny)]
        return argv

    def pause(self, name: str, reason: str) -> list[str]:
        return self._room(name, "pause") + ["--", line(reason, "reason", allow_empty=True)]

    def unpause(self, name: str) -> list[str]:
        return self._room(name, "unpause")

    def stop(self, name: str, reason: str = "") -> list[str]:
        return self._room(name, "stop") + [f"--reason={line(reason, 'reason', allow_empty=True)}"]

    def verify(self, name: str, tid: str) -> list[str]:
        return self._room(name, "verify") + [task_id(tid)]

    def accept(self, name: str, tid: str, message: str) -> list[str]:
        return self._room(name, "accept") + [task_id(tid), f"--message={line(message, 'commit message', 500)}"]

    def rework(self, name: str, tid: str) -> list[str]:
        return self._room(name, "rework") + [task_id(tid)]

    def rewind(self, name: str, tid: str, round_no: int) -> list[str]:
        if not isinstance(round_no, int) or isinstance(round_no, bool) or round_no < 1:
            raise InvalidInput("round must be a positive integer")
        return self._room(name, "rewind") + [task_id(tid), "--round", str(round_no)]

    def reject(self, name: str, tid: str, reason: str = "") -> list[str]:
        return self._room(name, "reject") + [task_id(tid), f"--reason={line(reason, 'reason', allow_empty=True)}"]

    def answer(self, name: str, tid: str, answer_file: Path | str) -> list[str]:
        if not isinstance(answer_file, (str, Path)):
            raise InvalidInput("answer file must be a path")
        raw = line(str(answer_file), "answer file", 1000)
        if raw.startswith("-"):
            raise InvalidInput("answer file path must not start with '-'")
        return self._room(name, "answer") + [task_id(tid), "--file", raw]

    def queue_list(self, name: str) -> list[str]:
        return self._room(name, "queue") + ["list", "--json"]

    def queue_add(self, name: str, tid: str) -> list[str]:
        return self._room(name, "queue") + ["add", task_id(tid)]

    def queue_remove(self, name: str, tid: str) -> list[str]:
        return self._room(name, "queue") + ["remove", task_id(tid)]

    def queue_up(self, name: str, tid: str) -> list[str]:
        return self._room(name, "queue") + ["up", task_id(tid)]

    def queue_down(self, name: str, tid: str) -> list[str]:
        return self._room(name, "queue") + ["down", task_id(tid)]

    def queue_auto(self, name: str, enabled: bool) -> list[str]:
        if not isinstance(enabled, bool):
            raise InvalidInput("auto must be true or false")
        return self._room(name, "queue") + ["autorun", "on" if enabled else "off"]

    def dispatch(self, name: str, tid: str) -> list[str]:
        """Build argv for detached `room.py dispatch` (kept separate from synchronous ALLOWED commands)."""
        return [self.python, str(ROOM_PY), "--room", str(self.room_dir(name)), "dispatch", task_id(tid)]


def run(argv: list[str], timeout: float = 120) -> tuple[int, str, str]:
    """Run one room.py command; output is decoded as UTF-8 (room.py writes UTF-8)."""
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    try:
        r = subprocess.run(argv, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
                           cwd=str(TOOL_HOME), env=env, **proc.no_window())
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout:.0f}s"
    except OSError as exc:
        return 127, "", str(exc)
    return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")


def start_detached(argv: list[str], log_path: Path) -> int:
    """Start `room.py dispatch` as a detached process with stdout/stderr redirected to `log_path`."""
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log_fh:
        child = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            cwd=str(TOOL_HOME),
            env=env,
            close_fds=True,
            **proc.detached(),
        )
    return child.pid


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_MODEL_HEADER_WORDS = frozenset({"id", "model", "models", "name", "description", "status", "available", "default", "provider"})


def parse_models_output(text: str) -> list[str]:
    """Extract model IDs from `agy models` stdout (plain lines, tables, bullets, or JSON)."""
    cleaned = _ANSI_RE.sub("", text or "").strip()
    if not cleaned:
        return []
    if cleaned[0] in "[{":
        try:
            data = json.loads(cleaned)
        except ValueError:
            data = None
        if isinstance(data, list):
            out: list[str] = []
            for item in data:
                cand = item if isinstance(item, str) else (
                    item.get("id") or item.get("model") or item.get("name") if isinstance(item, dict) else None
                )
                if isinstance(cand, str):
                    cand = cand.strip()
                    if cand and config._MODEL.match(cand) and cand not in out:
                        out.append(cand)
            if out:
                return out

    out = []
    for raw_line in cleaned.splitlines():
        s = raw_line.strip()
        if not s or set(s) <= set("-=_*|+") or s.endswith(":"):
            continue
        s = re.sub(r"^(?:[-*•]|\d+[.)])\s+", "", s).strip()
        if not s:
            continue
        token = re.split(r"[\s,|]+", s, maxsplit=1)[0].strip()
        if not token or token.lower() in _MODEL_HEADER_WORDS:
            continue
        if config._MODEL.match(token) and token not in out:
            out.append(token)
    return out


def agy_models(timeout: float = 30) -> dict[str, Any]:
    """Run `agy models` without a shell (30 s timeout) and return parsed model IDs."""
    exe = room_cli.resolve_agent(room_cli.DEFAULT_AGENT)
    if not (Path(exe).exists() or shutil.which(exe)):
        return {"ok": False, "models": [], "error": f"agent command not found: {exe}"}
    code, out, err = run([exe, "models"], timeout=timeout)
    if code != 0:
        return {"ok": False, "models": [], "error": err.strip() or out.strip() or f"agy models exited with code {code}"}
    models = parse_models_output(out)
    if not models:
        return {"ok": False, "models": [], "error": "no models returned"}
    return {"ok": True, "models": models, "error": ""}
