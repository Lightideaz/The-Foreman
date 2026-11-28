"""The lessons ledger: rooms/<room>/LESSONS.md, one known pitfall per line, injected into every prompt.

The manager adds a line when it fixes the same kind of executor mistake twice; the executor then reads
it before it starts. Headings, comments and blank lines are ignored; "- " bullets are optional.
"""
from __future__ import annotations

from pathlib import Path

from . import store
from .errors import UsageError

FILE = "LESSONS.md"
MAX_CHARS = 300
HEADER = ("# Lessons\n\n<!-- One known pitfall per line. The Foreman adds every line to each executor prompt "
          "under \"Known pitfalls\". Keep them short and specific. -->\n\n")


def read(room_dir: Path) -> list[str]:
    path = room_dir / FILE
    if not path.exists():
        return []
    out, in_comment = [], False
    for raw in store.read_text(path).splitlines():
        line = raw.strip()
        if in_comment:
            in_comment = "-->" not in line
            continue
        if line.startswith("<!--"):
            in_comment = "-->" not in line
            continue
        if not line or line.startswith("#"):
            continue
        if line[:2] in ("- ", "* "):
            line = line[2:].strip()
        if line and line not in out:
            out.append(line)
    return out


def add(room_dir: Path, text: str) -> tuple[bool, int]:
    """Append one lesson. Returns (added, count); an existing identical lesson is not added twice."""
    text = " ".join(text.split())
    if not text:
        raise UsageError("the lesson must not be empty")
    if len(text) > MAX_CHARS:
        raise UsageError(f"keep a lesson under {MAX_CHARS} characters (it is {len(text)})")
    existing = read(room_dir)
    if text in existing:
        return False, len(existing)
    path = room_dir / FILE
    current = store.read_text(path) if path.exists() else HEADER
    if current and not current.endswith("\n"):
        current += "\n"
    store.atomic_write_text(path, current + f"- {text}\n")
    return True, len(existing) + 1


def round_failure_lines(run: dict) -> set[str]:
    """Extract distinct normalized failure lines from a round's verify and inner_loop results."""
    lines: set[str] = set()
    for cmd in run.get("verify", {}).get("commands", []):
        ev = cmd.get("failure_evidence")
        if ev and isinstance(ev, str) and ev.strip():
            lines.add(" ".join(ev.split()))
    inner = run.get("inner_loop")
    if isinstance(inner, dict):
        for it in inner.get("iterations", []):
            for cmd in it.get("verify", {}).get("commands", []):
                ev = cmd.get("failure_evidence")
                if ev and isinstance(ev, str) and ev.strip():
                    lines.add(" ".join(ev.split()))
    return lines


def find_candidates(room, current_tid: str, current_round: int, current_run: dict) -> list[str]:
    """Find candidate lessons: failure lines from current_run that appear in >= 2 rounds of the room."""
    current_lines = round_failure_lines(current_run)
    if not current_lines:
        return []

    counts = {line: 1 for line in current_lines}
    for tid in room.task_ids():
        tdir = room.task_dir(tid) / "rounds"
        if not tdir.exists():
            continue
        for rdir in tdir.iterdir():
            if not rdir.is_dir() or not rdir.name.isdigit():
                continue
            r_num = int(rdir.name)
            if tid == current_tid and r_num == current_round:
                continue
            run_file = rdir / "run.json"
            if not run_file.exists():
                continue
            past_run = store.read_json(run_file, default={}) or {}
            past_lines = round_failure_lines(past_run)
            for line in current_lines:
                if line in past_lines:
                    counts[line] += 1

    return sorted(line for line, count in counts.items() if count >= 2)
