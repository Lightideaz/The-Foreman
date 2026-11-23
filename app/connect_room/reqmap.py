"""Requirement map: when a task numbers its requirements (R1, R2, ...), the executor maps each one to the
files and the test names that prove it, and The Foreman checks the map against the diff.

The check is mechanical: every requirement is mapped, every mapped file changed in the task, and every
mapped test name appears in an added line of the task's diff. It does not judge whether a test is good.
"""
from __future__ import annotations

import re
from pathlib import Path

from . import gitops

_ID = re.compile(r"(?<![A-Za-z0-9])R(\d{1,3})(?![A-Za-z0-9])")


def requirement_ids(body: str) -> list[str]:
    """R-numbers in the task's ## Requirements section (or the whole body when it has none), in order."""
    section, inside, found_section = [], False, False
    for line in body.splitlines():
        if line.startswith("## "):
            inside = line[3:].strip().lower() == "requirements"
            found_section = found_section or inside
            continue
        if inside:
            section.append(line)
    text = "\n".join(section) if found_section else body
    ids: list[str] = []
    for m in _ID.finditer(text):
        rid = f"R{int(m.group(1))}"
        if rid not in ids:
            ids.append(rid)
    return ids


def prompt_line(ids: list[str]) -> str:
    return ("- Requirement map: in requirement_map, give one entry per requirement (" + ", ".join(ids)
            + ") with the files that implement it and the exact names of the tests that prove it")


def _norm_path(value) -> str:
    path = str(value).strip().replace(chr(92), "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def _norm_id(value: str) -> str:
    m = _ID.search(str(value).strip().upper())
    return f"R{int(m.group(1))}" if m else str(value).strip()


def check(ids: list[str], claimed: list | None, changed_paths: list[str], added_text: str) -> dict:
    """{"ids", "rows": [{id, files, tests, check}], "gaps": [...]}; a gap is one line a reviewer can act on."""
    rows, gaps = [], []
    by_id: dict[str, dict] = {}
    for entry in claimed or []:
        if isinstance(entry, dict):
            by_id.setdefault(_norm_id(entry.get("id", "")), entry)
    changed = {p.replace("\\", "/") for p in changed_paths}
    for rid in ids:
        entry = by_id.get(rid)
        if entry is None:
            rows.append({"id": rid, "files": [], "tests": [], "check": "not mapped"})
            gaps.append(f"{rid}: not mapped")
            continue
        files = [_norm_path(f) for f in entry.get("files") or []]
        tests = [str(t).strip() for t in entry.get("tests") or [] if str(t).strip()]
        problems = []
        missing_files = [f for f in files if f not in changed]
        if missing_files:
            problems.append("files not changed in this task: " + ", ".join(missing_files))
        if not tests:
            problems.append("no test named")
        missing_tests = [t for t in tests if t not in added_text]
        if missing_tests:
            problems.append("test names not found in the diff: " + ", ".join(missing_tests))
        rows.append({"id": rid, "files": files, "tests": tests, "check": "; ".join(problems) or "ok"})
        gaps += [f"{rid}: {p}" for p in problems]
    extra = [rid for rid in by_id if rid not in ids]
    gaps += [f"{rid}: mapped, but the task has no such requirement" for rid in extra]
    return {"ids": ids, "rows": rows, "gaps": gaps}


def added_lines(repo: Path, a: str, b: str) -> str:
    """The text of every added line in a..b (the place a new test's name must appear)."""
    diff = gitops.run(repo, "diff", "--unified=0", a, b).stdout
    return "\n".join(line[1:] for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++"))
