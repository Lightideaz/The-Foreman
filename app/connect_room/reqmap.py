"""Requirement map: when a task numbers its requirements (R1, R2, ...), the executor maps each one to the
files and the test names that prove it, and The Foreman checks the map against the diff and repo head.

The check is mechanical: every requirement is mapped, every mapped file changed in the task or exists
at head, and every mapped test name appears as `def <name>(` in an added line of the diff or in a
test file at head (with literal fallback for non-Python test descriptions). It does not judge whether
a test is good.
"""
from __future__ import annotations

import posixpath
import re
import subprocess
from pathlib import Path

from . import gitops, proc

_ID = re.compile(r"(?<![A-Za-z0-9])R(\d{1,3})(?![A-Za-z0-9])")
_TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|spec)/|[._-](test|spec)\.[a-z]+$|_test\.[a-z]+$", re.I)
_IDENT_PATH = re.compile(r"^[A-Za-z0-9_./:\\-]+(?:\[[^\]]*\])?(?:\(\))?$")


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


def _is_test_file(path: str) -> bool:
    norm = _norm_path(path)
    base = posixpath.basename(norm).lower()
    return bool(norm and (_TEST_PATH.search(norm) or (base.startswith("test_") and base.endswith(".py"))))


def _read_git_blobs(repo: Path, head: str, paths: list[str]) -> dict[str, str]:
    if not paths:
        return {}
    stdin_bytes = "".join(f"{head}:{p}\n" for p in paths).encode("utf-8")
    cmd = ["git", *gitops._BASE, "-C", str(repo), "cat-file", "--batch"]
    try:
        p = subprocess.run(
            cmd,
            input=stdin_bytes,
            capture_output=True,
            timeout=60,
            **proc.no_window(),
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if p.returncode != 0:
        return {}
    raw = p.stdout
    out: dict[str, str] = {}
    pos = 0
    n = len(raw)
    for path in paths:
        nl = raw.find(b"\n", pos)
        if nl == -1:
            break
        header = raw[pos:nl].decode("utf-8", "replace").strip()
        pos = nl + 1
        parts = header.split()
        if len(parts) >= 3 and parts[1] == "blob" and parts[2].isdigit():
            size = int(parts[2])
            data = raw[pos:pos + size]
            pos += size
            if pos < n and raw[pos:pos + 1] == b"\n":
                pos += 1
            if b"\x00" not in data:
                out[path] = data.decode("utf-8", "replace")
        elif header.endswith(" missing"):
            continue
        elif len(parts) >= 3 and parts[2].isdigit():
            pos += int(parts[2]) + 1
    return out


def _head_inventory(repo: Path, head: str) -> tuple[set[str], dict[str, str]]:
    try:
        ls = gitops.run(repo, "ls-tree", "-r", "--name-only", "-z", head, check=False)
    except (gitops.GitError, OSError):
        return set(), {}
    if ls.returncode != 0:
        return set(), {}
    head_files = {_norm_path(p) for p in ls.stdout.split("\0") if p}
    test_paths = sorted(p for p in head_files if _is_test_file(p))
    return head_files, _read_git_blobs(repo, head, test_paths)


def _test_segment(raw: str) -> tuple[str, bool]:
    """Return (last_segment, require_def) for a cited test name."""
    text = raw.strip()
    if not text or any(ch.isspace() for ch in text) or not _IDENT_PATH.match(text):
        return text, False
    seg = text.rsplit("::", 1)[-1]
    if seg.endswith("()"):
        seg = seg[:-2]
    if "[" in seg and seg.endswith("]"):
        seg = seg[:seg.index("[")]
    if "." in seg:
        seg = seg.rsplit(".", 1)[-1]
    if not re.fullmatch(r"[A-Za-z_]\w*", seg):
        return text, False
    require_def = seg.startswith("test_") or "::" in text or "." in text
    return seg, require_def


def _test_found(raw: str, added_text: str, test_corpus: dict[str, str]) -> bool:
    seg, require_def = _test_segment(raw)
    if not seg:
        return False
    if require_def:
        pat = re.compile(rf"\bdef\s+{re.escape(seg)}\s*\(")
        if pat.search(added_text):
            return True
        return any(pat.search(text) for text in test_corpus.values())
    if seg in added_text:
        return True
    return any(seg in text for text in test_corpus.values())


def check(ids: list[str], claimed: list | None, changed_paths: list[str], added_text: str,
          repo: Path | None = None, head: str | None = None) -> dict:
    """{"ids", "rows": [{id, files, tests, check}], "gaps": [...]}; a gap is one line a reviewer can act on."""
    rows, gaps = [], []
    by_id: dict[str, dict] = {}
    for entry in claimed or []:
        if isinstance(entry, dict):
            by_id.setdefault(_norm_id(entry.get("id", "")), entry)
    changed = {_norm_path(p) for p in changed_paths}
    if repo is not None:
        head_files, test_corpus = _head_inventory(repo, head or "HEAD")
        known_files = head_files | changed
    else:
        known_files = changed
        test_corpus = {}

    for rid in ids:
        entry = by_id.get(rid)
        if entry is None:
            rows.append({"id": rid, "files": [], "tests": [], "check": "not mapped"})
            gaps.append(f"{rid}: not mapped")
            continue
        files = [_norm_path(f) for f in entry.get("files") or [] if _norm_path(f)]
        tests = [str(t).strip() for t in entry.get("tests") or [] if str(t).strip()]
        problems = []
        missing_files = [f for f in files if f not in known_files]
        if missing_files:
            problems.append("files not found: " + ", ".join(missing_files))
        if not tests:
            problems.append("no test named")
        missing_tests = [t for t in tests if not _test_found(t, added_text, test_corpus)]
        if missing_tests:
            problems.append("test names not found in diff or test files: " + ", ".join(missing_tests))
        rows.append({"id": rid, "files": files, "tests": tests, "check": "; ".join(problems) or "ok"})
        gaps += [f"{rid}: {p}" for p in problems]
    extra = [rid for rid in by_id if rid not in ids]
    gaps += [f"{rid}: mapped, but the task has no such requirement" for rid in extra]
    return {"ids": ids, "rows": rows, "gaps": gaps}


def added_lines(repo: Path, a: str, b: str) -> str:
    """The text of every added line in a..b (the place a new test's name must appear)."""
    diff = gitops.run(repo, "diff", "--unified=0", a, b).stdout
    return "\n".join(line[1:] for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++"))
