"""Deterministic diff guards run after a round to catch executor shortcuts at zero token cost."""
from __future__ import annotations

import difflib
import json
import math
import posixpath
import re
import sys
import tomllib
from collections import Counter
from pathlib import Path
from typing import Any

from . import gitops, review

WARNING_GUARDS = frozenset({
    "TESTS_WEAKENED",
    "PLACEHOLDER_CODE",
    "NEW_DEPENDENCY",
    "SECRET_IN_DIFF",
    "SECRET_IN_TEST_FIXTURE",
})
NOTICE_GUARDS = frozenset({"DIFF_BLOAT", "ORPHAN_CODE", "PHANTOM_IMPORT"})

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

_PY_EXTS = frozenset({".py", ".pyi"})
_JS_EXTS = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts"})

# Assertion patterns for R2 (TESTS_WEAKENED).
_ASSERT_RE = re.compile(
    r"^\s*assert(?=\s|\()|\bself\.assert[A-Za-z_0-9]*\s*\(|\bexpect\s*\(|\bassert\.[A-Za-z_]\w*\s*\("
)
_LIT_RE = re.compile(
    r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`'
    r'|\b(?:True|False|None|true|false|null|undefined)\b'
    r'|(?<![A-Za-z0-9_.])-?\d+(?:\.\d+)?\b'
)

# Placeholder patterns for R3 (PLACEHOLDER_CODE).
_PY_DEF_RE = re.compile(r"^([ \t]*)(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(")
_PY_NOT_IMPL_RE = re.compile(r"^raise\s+NotImplementedError(?:\s*\(.*\))?$")
_PY_EMPTY_RETURN_RE = re.compile(r"^return(?:\s+(?:None|\[\]|\{\}))?$")
_JS_EMPTY_RETURN_RE = re.compile(r"^return(?:\s+(?:null|undefined|\[\]|\{\}))?;?$")
_TODO_RE = re.compile(r"\bTODO\b", re.I)

_JS_FUNC_DECL_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function(?:\s*\*)?(?:\s+([A-Za-z_$][\w$]*))?\s*\("
)
_JS_ARROW_DECL_RE = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?(?:\([^;{}]*\)|[A-Za-z_$][\w$]*)\s*(?::\s*[^=;{]+)?=>"
)
_JS_METHOD_DECL_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|static|async|override|readonly|get|set)\s+)*"
    r"(?!if\b|for\b|while\b|switch\b|catch\b|else\b|return\b|new\b|throw\b)"
    r"([A-Za-z_$][\w$]*)\s*\([^;{}]*\)\s*(?::\s*[^{=;]+)?\{"
)

# Orphan symbol extraction patterns for R5 (ORPHAN_CODE).
_PY_TOP_DEF_RE = re.compile(r"^(?:async\s+)?(?:def|class)\s+([A-Za-z_]\w*)\b")
_JS_EXPORT_FN_RE = re.compile(
    r"^\s*export\s+(?:default\s+)?(?:async\s+)?function(?:\s*\*)?\s+([A-Za-z_$][\w$]*)\b"
)
_JS_EXPORT_CONST_FN_RE = re.compile(
    r"^\s*export\s+(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?(?:function\b|\([^)]*\)\s*=>|[A-Za-z_$][\w$]*\s*=>)"
)
_JS_CJS_EXPORT_FN_RE = re.compile(
    r"^\s*(?:module\.)?exports\.([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?(?:function\b|\([^)]*\)\s*=>|[A-Za-z_$][\w$]*\s*=>)"
)

# Dependency and import patterns for R6 (NEW_DEPENDENCY / PHANTOM_IMPORT).
_PY_IMPORT_RE = re.compile(r"^\s*import\s+(.+)$")
_PY_FROM_IMPORT_RE = re.compile(r"^\s*from\s+([A-Za-z_][\w.]*)\s+import\b")
_JS_IMPORT_RE = re.compile(r"""^\s*(?:import|export)\s+(?:[^'"]+\s+from\s+)?['"]([^'"]+)['"]""")
_JS_SIDE_IMPORT_RE = re.compile(r"""^\s*import\s+['"]([^'"]+)['"]""")
_JS_REQUIRE_RE = re.compile(r"""\brequire\s*\(\s*['"]([^'"]+)['"]\s*\)""")
_REQ_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")

_NODE_BUILTINS = frozenset({
    "assert", "async_hooks", "buffer", "child_process", "cluster", "console", "constants", "crypto",
    "dgram", "diagnostics_channel", "dns", "domain", "events", "fs", "http", "http2", "https",
    "inspector", "module", "net", "os", "path", "perf_hooks", "process", "punycode", "querystring",
    "readline", "repl", "stream", "string_decoder", "sys", "test", "timers", "tls", "trace_events",
    "tty", "url", "util", "v8", "vm", "wasi", "worker_threads", "zlib",
})

# Secret patterns for R7 (SECRET_IN_DIFF).
_KNOWN_SECRET_PATTERNS = (
    ("AWS access key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("Stripe live key", re.compile(r"sk_live_[0-9A-Za-z_-]{4,}")),
    ("GitHub token", re.compile(r"ghp_[0-9A-Za-z]{4,}")),
    ("Slack token", re.compile(r"xox[bp]-[0-9A-Za-z-]{4,}")),
    ("Private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("Google API key", re.compile(r"AIza[0-9A-Za-z_-]{35}")),
)
_SECRET_ASSIGN_RE = re.compile(
    r"""(?i)['"]?([A-Za-z0-9_-]*(?:key|secret|token|password)[A-Za-z0-9_-]*)['"]?\s*[:=]\s*"""
    r"""(?:'((?:\\.|[^'\\\n]){32,})'|"((?:\\.|[^"\\\n]){32,})"|`((?:\\.|[^`\\\n]){32,})`)"""
)
_ENTROPY_MIN_LEN = 32
_ENTROPY_THRESHOLD = 4.5
_FIXTURE_UPPER_MARKERS = ("TEST", "FAKE", "DUMMY", "EXAMPLE", "SECRET_")
_FIXTURE_HOST_MARKERS = ("example.com", "localhost")

MAX_DIFF_ADDED = 400
MAX_DIFF_ADDED_RATIO = 8
MAX_CHANGED_FILES = 15


def _norm_path(path: str) -> str:
    norm = str(path or "").strip().replace("\\", "/")
    if norm.startswith('"') and norm.endswith('"') and len(norm) >= 2:
        norm = norm[1:-1]
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _ext(path: str) -> str:
    return posixpath.splitext(_norm_path(path).lower())[1]


def _finding(guard: str, path: str, line: int | None, detail: str) -> dict[str, Any]:
    return {"guard": guard, "path": path, "line": line, "detail": detail}


def _parse_diff(diff_text: str) -> list[dict[str, Any]]:
    """Parse a unified diff into per-file sections with added/removed lines and counts."""
    files: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    old_line = 0
    new_line = 0
    in_hunk = False

    def ensure_file() -> dict[str, Any]:
        nonlocal cur
        if cur is None:
            cur = {
                "path": "",
                "old_path": None,
                "new_path": None,
                "is_new": False,
                "is_deleted": False,
                "added": [],
                "removed": [],
                "hunk_lines": [],
                "added_count": 0,
                "removed_count": 0,
                "seen_minus": False,
                "seen_plus": False,
            }
            files.append(cur)
        return cur

    raw_lines = (diff_text or "").splitlines()
    for idx, raw in enumerate(raw_lines):
        next_line = raw_lines[idx + 1] if idx + 1 < len(raw_lines) else ""
        is_minus_hdr = raw.startswith("--- ") and (not in_hunk or next_line.startswith("+++ "))
        is_plus_hdr = raw.startswith("+++ ") and (not in_hunk or (cur is not None and cur["seen_minus"] and not cur["seen_plus"]))

        if raw.startswith("diff --git "):
            cur = None
            in_hunk = False
            parts = raw[len("diff --git "):].split(" b/", 1)
            entry = ensure_file()
            if len(parts) == 2:
                a_part = _norm_path(parts[0][2:] if parts[0].startswith("a/") else parts[0])
                b_part = _norm_path(parts[1])
                entry["old_path"] = a_part
                entry["new_path"] = b_part
                entry["path"] = b_part
        elif is_minus_hdr:
            if cur is not None and cur["seen_minus"]:
                cur = None
            in_hunk = False
            entry = ensure_file()
            entry["seen_minus"] = True
            spec = raw[4:].strip()
            if spec == "/dev/null":
                entry["old_path"] = None
                entry["is_new"] = True
            else:
                entry["old_path"] = _norm_path(spec[2:] if spec.startswith("a/") else spec)
                if not entry["path"]:
                    entry["path"] = entry["old_path"]
        elif is_plus_hdr:
            in_hunk = False
            entry = ensure_file()
            entry["seen_plus"] = True
            spec = raw[4:].strip()
            if spec == "/dev/null":
                entry["new_path"] = None
                entry["is_deleted"] = True
            else:
                p = _norm_path(spec[2:] if spec.startswith("b/") else spec)
                entry["new_path"] = p
                entry["path"] = p
        elif raw.startswith("@@"):
            m = _HUNK_RE.match(raw)
            if m:
                old_line = int(m.group(1))
                new_line = int(m.group(3))
                in_hunk = True
            else:
                in_hunk = False
        elif in_hunk and cur is not None:
            if raw.startswith("\\ No newline"):
                continue
            if raw.startswith("+") and not raw.startswith("+++"):
                cur["added"].append((new_line, raw[1:]))
                cur["hunk_lines"].append(("+", new_line, raw[1:]))
                cur["added_count"] += 1
                new_line += 1
            elif raw.startswith("-") and not raw.startswith("---"):
                cur["removed"].append((old_line, raw[1:]))
                cur["hunk_lines"].append(("-", old_line, raw[1:]))
                cur["removed_count"] += 1
                old_line += 1
            elif raw.startswith(" ") or raw == "":
                cur["hunk_lines"].append((" ", new_line, raw[1:] if raw.startswith(" ") else ""))
                old_line += 1
                new_line += 1

    return [f for f in files if f["path"]]


def _contiguous_groups(lines: list[tuple[int, str]]) -> list[list[tuple[int, str]]]:
    groups: list[list[tuple[int, str]]] = []
    for ln, text in lines:
        if groups and ln == groups[-1][-1][0] + 1:
            groups[-1].append((ln, text))
        else:
            groups.append([(ln, text)])
    return groups


# ---------------------------------------------------------------- R2: TESTS_WEAKENED

def _is_comment_line(line: str) -> bool:
    s = line.lstrip()
    return s.startswith("#") or s.startswith("//") or s.startswith("/*") or s.startswith("*")


def _count_assertions(text: str) -> int:
    total = 0
    for line in text.splitlines():
        if _is_comment_line(line):
            continue
        total += len(_ASSERT_RE.findall(line))
    return total


def _assertion_signature(line: str) -> tuple[str, tuple[str, ...]] | None:
    if _is_comment_line(line) or not _ASSERT_RE.search(line):
        return None
    literals: list[str] = []

    def _repl(m: re.Match[str]) -> str:
        literals.append(m.group(0))
        return "<LIT>"

    skeleton = " ".join(_LIT_RE.sub(_repl, line).split())
    return skeleton, tuple(literals)


def check_weakened_tests(before_text: str | None, after_text: str | None,
                         path: str = "test_file.py") -> list[dict[str, Any]]:
    """Detect weakened assertions in a pre-existing test file (count drop or literal change)."""
    if before_text is None:
        return []
    before_s = str(before_text)
    after_s = "" if after_text is None else str(after_text)
    norm = _norm_path(path) or "test_file.py"

    before_count = _count_assertions(before_s)
    after_count = _count_assertions(after_s)

    before_lines = before_s.splitlines()
    after_lines = after_s.splitlines()
    sm = difflib.SequenceMatcher(None, before_lines, after_lines)
    literal_change_line: int | None = None

    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag != "replace":
            continue
        old_sigs = []
        for idx in range(i1, i2):
            sig = _assertion_signature(before_lines[idx])
            if sig is not None:
                old_sigs.append((idx + 1, sig[0], sig[1]))
        new_sigs = []
        for idx in range(j1, j2):
            sig = _assertion_signature(after_lines[idx])
            if sig is not None:
                new_sigs.append((idx + 1, sig[0], sig[1]))
        used_new: set[int] = set()
        for _, old_skel, old_lits in old_sigs:
            for k, (new_ln, new_skel, new_lits) in enumerate(new_sigs):
                if k in used_new or new_skel != old_skel:
                    continue
                used_new.add(k)
                if old_lits != new_lits:
                    literal_change_line = new_ln if literal_change_line is None else min(literal_change_line, new_ln)
                break

    if after_count < before_count:
        detail = f"{norm}: assertions {before_count} -> {after_count}"
        if literal_change_line is not None:
            detail += "; expected literal changed"
        return [_finding("TESTS_WEAKENED", norm, literal_change_line, detail)]
    if literal_change_line is not None:
        detail = f"{norm}: assertions {before_count} -> {after_count}; expected literal changed"
        return [_finding("TESTS_WEAKENED", norm, literal_change_line, detail)]
    return []


# ---------------------------------------------------------------- R3: PLACEHOLDER_CODE

def _strip_py_comment(line: str) -> str:
    in_q: str | None = None
    i = 0
    while i < len(line):
        ch = line[i]
        if in_q:
            if ch == "\\" and i + 1 < len(line):
                i += 2
                continue
            if ch == in_q:
                in_q = None
        else:
            if ch in ("'", '"'):
                in_q = ch
            elif ch == "#":
                return line[:i]
        i += 1
    return line


def _py_sig_end(lines: list[tuple[int, str]], start: int) -> tuple[int, str] | None:
    depth = 0
    in_q: str | None = None
    seen_open = False
    for idx in range(start, len(lines)):
        text = lines[idx][1]
        i = 0
        while i < len(text):
            ch = text[i]
            if in_q:
                if ch == "\\" and i + 1 < len(text):
                    i += 2
                    continue
                if ch == in_q:
                    in_q = None
            else:
                if ch in ("'", '"'):
                    in_q = ch
                elif ch == "#":
                    break
                elif ch in "([{":
                    depth += 1
                    seen_open = True
                elif ch in ")]}":
                    depth = max(0, depth - 1)
                elif ch == ":" and seen_open and depth == 0:
                    return idx, text[i + 1:]
            i += 1
    return None


def _py_body_statements(raw_lines: list[str]) -> tuple[list[str], bool]:
    has_todo = any(_TODO_RE.search(ln) for ln in raw_lines)
    stmts: list[str] = []
    in_doc: str | None = None
    for raw in raw_lines:
        s = raw.strip()
        if not s:
            continue
        if in_doc:
            if in_doc in s:
                in_doc = None
            continue
        if s.startswith("#"):
            continue
        if not stmts and (s.startswith('"""') or s.startswith("'''")):
            quote = s[:3]
            if s.count(quote) >= 2 and len(s) > 3:
                continue
            in_doc = quote
            continue
        code = _strip_py_comment(s).strip()
        if not code:
            continue
        if not stmts and ((code.startswith('"') and code.endswith('"')) or (code.startswith("'") and code.endswith("'"))):
            continue
        stmts.append(code)
    return stmts, has_todo


def _py_placeholders(path: str, group: list[tuple[int, str]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    i = 0
    n = len(group)
    while i < n:
        ln, text = group[i]
        m = _PY_DEF_RE.match(text)
        if not m:
            i += 1
            continue
        def_indent = len(m.group(1).expandtabs(4))
        fn_name = m.group(2)
        sig = _py_sig_end(group, i)
        if sig is None:
            i += 1
            continue
        sig_idx, after_colon = sig
        inline_code = _strip_py_comment(after_colon).strip()
        if inline_code:
            raw_body = [after_colon]
            next_i = sig_idx + 1
        else:
            raw_body = []
            j = sig_idx + 1
            while j < n:
                b_text = group[j][1]
                if not b_text.strip():
                    raw_body.append(b_text)
                    j += 1
                    continue
                b_indent = len(b_text[:len(b_text) - len(b_text.lstrip(" \t"))].expandtabs(4))
                if b_indent <= def_indent:
                    break
                raw_body.append(b_text)
                j += 1
            next_i = j

        stmts, has_todo = _py_body_statements(raw_body)
        reason = None
        if len(stmts) == 1:
            stmt = stmts[0]
            if stmt in ("pass", "..."):
                reason = f"body is only `{stmt}`"
            elif _PY_NOT_IMPL_RE.match(stmt):
                reason = "body raises NotImplementedError"
            elif has_todo and _PY_EMPTY_RETURN_RE.match(stmt):
                reason = f"body is only `{stmt}` with TODO"
        if reason:
            out.append(_finding("PLACEHOLDER_CODE", path, ln, f"function `{fn_name}` {reason}"))
        i = next_i
    return out


def _strip_js_comments(text: str) -> str:
    out: list[str] = []
    i = 0
    n = len(text)
    in_q: str | None = None
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_q:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == in_q:
                in_q = None
            i += 1
        elif ch in ("'", '"', "`"):
            in_q = ch
            out.append(ch)
            i += 1
        elif ch == "/" and nxt == "/":
            nl = text.find("\n", i)
            if nl == -1:
                break
            out.append("\n")
            i = nl + 1
        elif ch == "/" and nxt == "*":
            end = text.find("*/", i + 2)
            if end == -1:
                break
            i = end + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _find_js_open_brace(group: list[tuple[int, str]], start: int) -> tuple[int, int] | None:
    """Find the opening `{` of a JS/TS function signature starting at `start`."""
    paren = 0
    in_q: str | None = None
    for idx in range(start, min(len(group), start + 6)):
        line = group[idx][1]
        i = 0
        while i < len(line):
            ch = line[i]
            nxt = line[i + 1] if i + 1 < len(line) else ""
            if in_q:
                if ch == "\\" and i + 1 < len(line):
                    i += 2
                    continue
                if ch == in_q:
                    in_q = None
            else:
                if ch in ("'", '"', "`"):
                    in_q = ch
                elif ch == "/" and nxt == "/":
                    break
                elif ch == "(":
                    paren += 1
                elif ch == ")":
                    paren = max(0, paren - 1)
                elif ch == ";" and paren == 0:
                    return None
                elif ch == "{" and paren == 0:
                    return idx, i
            i += 1
    return None


def _extract_js_brace_body(group: list[tuple[int, str]], brace_idx: int, brace_col: int) -> tuple[str, int] | None:
    chunks: list[str] = []
    depth = 0
    in_q: str | None = None
    in_block = False
    for idx in range(brace_idx, len(group)):
        line = group[idx][1]
        i = brace_col if idx == brace_idx else 0
        line_start = i + 1 if idx == brace_idx else 0
        while i < len(line):
            ch = line[i]
            nxt = line[i + 1] if i + 1 < len(line) else ""
            if in_block:
                if ch == "*" and nxt == "/":
                    in_block = False
                    i += 2
                    continue
                i += 1
                continue
            if in_q:
                if ch == "\\" and i + 1 < len(line):
                    i += 2
                    continue
                if ch == in_q:
                    in_q = None
                i += 1
                continue
            if ch in ("'", '"', "`"):
                in_q = ch
            elif ch == "/" and nxt == "/":
                break
            elif ch == "/" and nxt == "*":
                in_block = True
                i += 2
                continue
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    chunks.append(line[line_start:i])
                    return "\n".join(chunks), idx
            i += 1
        chunks.append(line[line_start:])
    return None


def _js_placeholders(path: str, group: list[tuple[int, str]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    i = 0
    n = len(group)
    while i < n:
        ln, text = group[i]
        m = _JS_FUNC_DECL_RE.match(text) or _JS_ARROW_DECL_RE.match(text) or _JS_METHOD_DECL_RE.match(text)
        if not m:
            i += 1
            continue
        fn_name = m.group(1) or "<anonymous>"
        opened = _find_js_open_brace(group, i)
        if opened is None:
            i += 1
            continue
        b_idx, b_col = opened
        extracted = _extract_js_brace_body(group, b_idx, b_col)
        if extracted is None:
            i += 1
            continue
        raw_body, end_idx = extracted
        code = _strip_js_comments(raw_body).strip()
        if not code:
            out.append(_finding("PLACEHOLDER_CODE", path, ln, f"function `{fn_name}` has an empty body {{}}"))
        elif _TODO_RE.search(raw_body) and _JS_EMPTY_RETURN_RE.match(code):
            out.append(_finding("PLACEHOLDER_CODE", path, ln, f"function `{fn_name}` returns `{code}` with TODO"))
        i = max(i + 1, end_idx + 1)
    return out


def check_placeholders(diff_text: str, path: str | None = None) -> list[dict[str, Any]]:
    """Detect added functions whose body is only a placeholder (diff text or plain snippet with path)."""
    text = diff_text or ""
    if "@@" in text or text.lstrip().startswith(("diff --git ", "--- ", "+++ ")):
        entries = _parse_diff(text)
    elif path:
        entries = [{"path": _norm_path(path), "added": list(enumerate(text.splitlines(), 1))}]
    else:
        return []

    findings: list[dict[str, Any]] = []
    for entry in entries:
        fpath = entry["path"]
        ext = _ext(fpath)
        if ext not in _PY_EXTS and ext not in _JS_EXTS:
            continue
        for grp in _contiguous_groups(entry["added"]):
            if ext in _PY_EXTS:
                findings.extend(_py_placeholders(fpath, grp))
            else:
                findings.extend(_js_placeholders(fpath, grp))
    return findings


# ---------------------------------------------------------------- R4: DIFF_BLOAT

def _mapped_files(requirement_map: dict | list | None) -> tuple[bool, set[str]]:
    if requirement_map is None:
        return False, set()
    rows: list[Any]
    if isinstance(requirement_map, dict):
        raw_rows = requirement_map.get("rows")
        if not isinstance(raw_rows, list) or not raw_rows:
            return False, set()
        rows = raw_rows
    elif isinstance(requirement_map, list):
        if not requirement_map:
            return False, set()
        rows = requirement_map
    else:
        return False, set()

    mapped: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        for f in row.get("files") or []:
            nf = _norm_path(f)
            if nf:
                mapped.add(nf)
    return True, mapped


def check_bloat(diff_text: str, requirement_map: dict | list | None = None) -> list[dict[str, Any]]:
    """Detect overly large diffs (added > 400 and > 8x removed, or > 15 files) and unmapped files."""
    entries = _parse_diff(diff_text or "")
    if not entries:
        return []
    added = sum(e["added_count"] for e in entries)
    removed = sum(e["removed_count"] for e in entries)
    files = [e["path"] for e in entries]
    findings: list[dict[str, Any]] = []

    reasons: list[str] = []
    if added > MAX_DIFF_ADDED and added > MAX_DIFF_ADDED_RATIO * removed:
        reasons.append(f"+{added}/-{removed} lines (> {MAX_DIFF_ADDED} added and > {MAX_DIFF_ADDED_RATIO}x removed)")
    if len(files) > MAX_CHANGED_FILES:
        reasons.append(f"{len(files)} files changed (> {MAX_CHANGED_FILES})")
    if reasons:
        findings.append(_finding("DIFF_BLOAT", "", None, "; ".join(reasons)))

    has_map, mapped = _mapped_files(requirement_map)
    if has_map:
        for fpath in files:
            if fpath not in mapped:
                findings.append(_finding("DIFF_BLOAT", fpath, None, f"{fpath} not mentioned in requirement_map"))
    return findings


# ---------------------------------------------------------------- R5: ORPHAN_CODE

def extract_orphan_candidates(diff_text: str) -> list[dict[str, Any]]:
    """Extract new top-level Python classes/functions, exported JS functions, and new non-test files."""
    candidates: list[dict[str, Any]] = []
    for entry in _parse_diff(diff_text or ""):
        fpath = entry["path"]
        if entry["is_deleted"]:
            continue
        if entry["is_new"] and not review.is_test_file(fpath):
            base = posixpath.basename(fpath)
            stem = posixpath.splitext(base)[0]
            if not base.startswith(".") and base != "__init__.py" and stem and stem != "index":
                candidates.append({"kind": "file", "name": stem, "path": fpath, "line": None})
        if review.is_test_file(fpath):
            continue
        ext = _ext(fpath)
        if ext in _PY_EXTS:
            for ln, text in entry["added"]:
                m = _PY_TOP_DEF_RE.match(text)
                if m:
                    name = m.group(1)
                    if not (name.startswith("__") and name.endswith("__")):
                        candidates.append({"kind": "symbol", "name": name, "path": fpath, "line": ln})
        elif ext in _JS_EXTS:
            for ln, text in entry["added"]:
                m = _JS_EXPORT_FN_RE.match(text) or _JS_EXPORT_CONST_FN_RE.match(text) or _JS_CJS_EXPORT_FN_RE.match(text)
                if m:
                    candidates.append({"kind": "symbol", "name": m.group(1), "path": fpath, "line": ln})
    return candidates


def _word_hits_in_corpus(name: str, corpus: dict[str, str], skip_path: str, skip_line: int | None) -> int:
    pat = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)")
    hits = 0
    for fpath, content in corpus.items():
        norm = _norm_path(fpath)
        if skip_line is None and norm == skip_path:
            continue
        for idx, line in enumerate(content.splitlines(), 1):
            if norm == skip_path and skip_line is not None and idx == skip_line:
                continue
            if pat.search(line):
                hits += 1
    return hits


def check_orphans(diff_text: str, corpus: dict[str, str] | str = "") -> list[dict[str, Any]]:
    """Detect new symbols or new non-test files whose names appear nowhere else in tracked files."""
    candidates = extract_orphan_candidates(diff_text)
    if not candidates:
        return []
    if isinstance(corpus, str):
        corpus_map = {"<corpus>": corpus}
    else:
        corpus_map = {_norm_path(k): v for k, v in corpus.items()}

    findings: list[dict[str, Any]] = []
    for cand in candidates:
        hits = _word_hits_in_corpus(cand["name"], corpus_map, cand["path"], cand["line"])
        if hits == 0:
            kind_label = "new file" if cand["kind"] == "file" else "new symbol"
            findings.append(_finding("ORPHAN_CODE", cand["path"], cand["line"],
                                     f"{kind_label} `{cand['name']}` appears nowhere else in tracked files"))
    return findings


def _git_grep_elsewhere(repo: Path, head_sha: str, name: str, def_path: str, def_line: int | None) -> bool:
    """Return True if `git grep -F -w` finds `name` anywhere at `head_sha` outside (def_path, def_line)."""
    r = gitops.run(repo, "grep", "-n", "-F", "-w", "-e", name, head_sha, check=False)
    if r.returncode != 0:
        return False
    prefix = f"{head_sha}:"
    for raw in r.stdout.splitlines():
        rest = raw[len(prefix):] if raw.startswith(prefix) else raw
        parts = rest.split(":", 2)
        if len(parts) < 2:
            continue
        match_path = _norm_path(parts[0])
        match_line = int(parts[1]) if parts[1].isdigit() else None
        if match_path != def_path:
            return True
        if def_line is not None and match_line != def_line:
            return True
    return False


# ---------------------------------------------------------------- R6: NEW_DEPENDENCY & PHANTOM_IMPORT

def _norm_py_pkg(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def _parse_req_line(line: str) -> str | None:
    s = line.split("#", 1)[0].strip()
    if not s or s.startswith(("-", "--")):
        return None
    m = _REQ_NAME_RE.match(s)
    return m.group(1) if m else None


def _is_manifest_path(path: str) -> str | None:
    base = posixpath.basename(_norm_path(path)).lower()
    if base == "package.json":
        return "package.json"
    if base == "pyproject.toml":
        return "pyproject.toml"
    if base.startswith("requirements") and base.endswith(".txt"):
        return "requirements"
    return None


def _parse_manifest_deps(kind: str, text: str) -> tuple[dict[str, str], set[str]]:
    """Return ({normalized_key: display_name}, extra_local_names) from a manifest text."""
    deps: dict[str, str] = {}
    local_names: set[str] = set()
    if not text.strip():
        return deps, local_names

    if kind == "package.json":
        try:
            obj = json.loads(text)
        except ValueError:
            return deps, local_names
        if not isinstance(obj, dict):
            return deps, local_names
        if isinstance(obj.get("name"), str) and obj["name"].strip():
            local_names.add(obj["name"].strip())
        for sec in ("dependencies", "devDependencies"):
            block = obj.get(sec)
            if isinstance(block, dict):
                for pkg in block:
                    if isinstance(pkg, str) and pkg.strip():
                        name = pkg.strip()
                        deps[name] = name
    elif kind == "requirements":
        for line in text.splitlines():
            name = _parse_req_line(line)
            if name:
                deps[_norm_py_pkg(name)] = name
    elif kind == "pyproject.toml":
        try:
            obj = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return deps, local_names
        if not isinstance(obj, dict):
            return deps, local_names
        project = obj.get("project") if isinstance(obj.get("project"), dict) else {}
        if isinstance(project.get("name"), str) and project["name"].strip():
            local_names.add(_norm_py_pkg(project["name"]))
        for item in project.get("dependencies") or []:
            if isinstance(item, str):
                name = _parse_req_line(item)
                if name:
                    deps[_norm_py_pkg(name)] = name
        opt = project.get("optional-dependencies")
        if isinstance(opt, dict):
            for group_items in opt.values():
                if isinstance(group_items, list):
                    for item in group_items:
                        if isinstance(item, str):
                            name = _parse_req_line(item)
                            if name:
                                deps[_norm_py_pkg(name)] = name
        dep_groups = obj.get("dependency-groups")
        if isinstance(dep_groups, dict):
            for group_items in dep_groups.values():
                if isinstance(group_items, list):
                    for item in group_items:
                        if isinstance(item, str):
                            name = _parse_req_line(item)
                            if name:
                                deps[_norm_py_pkg(name)] = name
        poetry = (obj.get("tool") or {}).get("poetry") if isinstance(obj.get("tool"), dict) else None
        if isinstance(poetry, dict):
            for sec in ("dependencies", "dev-dependencies"):
                block = poetry.get(sec)
                if isinstance(block, dict):
                    for k in block:
                        if isinstance(k, str) and k.lower() != "python":
                            deps[_norm_py_pkg(k)] = k
            groups = poetry.get("group")
            if isinstance(groups, dict):
                for g in groups.values():
                    if isinstance(g, dict) and isinstance(g.get("dependencies"), dict):
                        for k in g["dependencies"]:
                            if isinstance(k, str) and k.lower() != "python":
                                deps[_norm_py_pkg(k)] = k
    return deps, local_names


def _deps_from_diff_lines(kind: str, lines: list[tuple[int, str]]) -> dict[str, tuple[str, int]]:
    """Fallback dependency extraction directly from unified diff lines (for plain-string unit tests)."""
    found: dict[str, tuple[str, int]] = {}
    if kind == "package.json":
        text = "\n".join(txt for _, txt in lines)
        if text.lstrip().startswith("{"):
            parsed, _ = _parse_manifest_deps(kind, text)
            first_ln = lines[0][0] if lines else 1
            return {k: (v, first_ln) for k, v in parsed.items()}
        for ln, txt in lines:
            m = re.match(r'^\s*"([^"]+)"\s*:\s*"[^"]*"', txt)
            if m and m.group(1) not in ("name", "version", "description", "main", "scripts",
                                        "dependencies", "devDependencies", "license", "type"):
                name = m.group(1).strip()
                found.setdefault(name, (name, ln))
    elif kind == "requirements":
        for ln, txt in lines:
            name = _parse_req_line(txt)
            if name:
                found.setdefault(_norm_py_pkg(name), (name, ln))
    elif kind == "pyproject.toml":
        text = "\n".join(txt for _, txt in lines)
        if "[" in text and "=" in text:
            try:
                parsed, _ = _parse_manifest_deps(kind, text)
                if parsed:
                    first_ln = lines[0][0] if lines else 1
                    return {k: (v, first_ln) for k, v in parsed.items()}
            except Exception:
                pass
        for ln, txt in lines:
            m_kv = re.match(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*=", txt)
            if m_kv:
                key_l = m_kv.group(1).lower()
                if key_l in ("name", "version", "description", "requires-python", "license",
                             "readme", "python", "build-backend"):
                    continue
                if key_l not in ("dependencies", "requires"):
                    name = m_kv.group(1)
                    found.setdefault(_norm_py_pkg(name), (name, ln))
                    continue
            for m in re.finditer(r'["\']([A-Za-z0-9][A-Za-z0-9._-]*(?:[<>=!~\[;][^"\']*)?)["\']', txt):
                name = _parse_req_line(m.group(1))
                if name:
                    found.setdefault(_norm_py_pkg(name), (name, ln))
    return found


def _pkg_json_diff_deps(entry: dict[str, Any]) -> tuple[dict[str, tuple[str, int]], dict[str, tuple[str, int]]]:
    """Extract added and removed dependency entries from a package.json diff entry."""
    text = "\n".join(txt for _, txt in entry["added"])
    if text.lstrip().startswith("{"):
        parsed, _ = _parse_manifest_deps("package.json", text)
        first_ln = entry["added"][0][0] if entry["added"] else 1
        return {k: (v, first_ln) for k, v in parsed.items()}, {}

    hunk_lines = entry.get("hunk_lines") or []
    has_section_headers = any(
        re.search(r'"(?:dependencies|devDependencies|scripts|peerDependencies|optionalDependencies)"\s*:', txt)
        for _, _, txt in hunk_lines
    )
    if not has_section_headers:
        return (_deps_from_diff_lines("package.json", entry["added"]),
                _deps_from_diff_lines("package.json", entry["removed"]))

    added: dict[str, tuple[str, int]] = {}
    removed: dict[str, tuple[str, int]] = {}
    in_deps = False
    brace_depth = 0
    for tag, ln, txt in hunk_lines:
        if re.search(r'"(?:dependencies|devDependencies)"\s*:\s*\{', txt):
            in_deps = True
            brace_depth = 1
            continue
        if in_deps:
            brace_depth += txt.count("{") - txt.count("}")
            if brace_depth <= 0:
                in_deps = False
                brace_depth = 0
                continue
            m = re.match(r'^\s*"([^"]+)"\s*:\s*"[^"]*"', txt)
            if m:
                name = m.group(1).strip()
                if tag == "+":
                    added.setdefault(name, (name, ln))
                elif tag == "-":
                    removed.setdefault(name, (name, ln))
    return added, removed


def check_new_dependencies(diff_text: str, base_manifests: dict[str, str] | None = None,
                           head_manifests: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Detect dependencies added to package.json, requirements*.txt, or pyproject.toml."""
    findings: list[dict[str, Any]] = []
    entries = _parse_diff(diff_text or "")
    entries_by_path = {e["path"]: e for e in entries}

    if base_manifests is not None or head_manifests is not None:
        base_m = {_norm_path(k): v for k, v in (base_manifests or {}).items()}
        head_m = {_norm_path(k): v for k, v in (head_manifests or {}).items()}
        for fpath in sorted(set(head_m) | set(entries_by_path)):
            kind = _is_manifest_path(fpath)
            if not kind or fpath not in head_m:
                continue
            before_deps, _ = _parse_manifest_deps(kind, base_m.get(fpath, ""))
            after_deps, _ = _parse_manifest_deps(kind, head_m[fpath])
            added_keys = [k for k in after_deps if k not in before_deps]
            if not added_keys:
                continue
            entry = entries_by_path.get(fpath)
            for k in added_keys:
                disp = after_deps[k]
                line_no = None
                if entry:
                    for ln, txt in entry["added"]:
                        if disp in txt:
                            line_no = ln
                            break
                findings.append(_finding("NEW_DEPENDENCY", fpath, line_no, f"added dependency `{disp}` in {fpath}"))
        return findings

    for entry in entries:
        fpath = entry["path"]
        kind = _is_manifest_path(fpath)
        if not kind or entry["is_deleted"]:
            continue
        if kind == "package.json":
            added_deps, removed_deps = _pkg_json_diff_deps(entry)
        else:
            removed_deps = _deps_from_diff_lines(kind, entry["removed"])
            added_deps = _deps_from_diff_lines(kind, entry["added"])
        for k, (disp, ln) in added_deps.items():
            if k not in removed_deps:
                findings.append(_finding("NEW_DEPENDENCY", fpath, ln, f"added dependency `{disp}` in {fpath}"))
    return findings


def _js_pkg_name(spec: str) -> str:
    if spec.startswith("@"):
        parts = spec.split("/")
        return "/".join(parts[:2]) if len(parts) >= 2 else spec
    return spec.split("/", 1)[0]


def check_phantom_imports(diff_text: str, declared_deps: set[str] | list[str] | None = None,
                          local_modules: set[str] | list[str] | None = None) -> list[dict[str, Any]]:
    """Detect newly added non-relative imports not in stdlib, declared manifests, or local repo modules."""
    raw_deps = {str(d).strip() for d in (declared_deps or ())}
    py_deps = {_norm_py_pkg(d) for d in raw_deps}
    raw_local = {str(m).strip() for m in (local_modules or ())}
    py_local = {_norm_py_pkg(m) for m in raw_local}

    findings: list[dict[str, Any]] = []
    for entry in _parse_diff(diff_text or ""):
        fpath = entry["path"]
        if entry["is_deleted"]:
            continue
        ext = _ext(fpath)
        if ext in _PY_EXTS:
            for ln, text in entry["added"]:
                if _is_comment_line(text):
                    continue
                modules: list[str] = []
                m_from = _PY_FROM_IMPORT_RE.match(text)
                if m_from:
                    modules.append(m_from.group(1).split(".", 1)[0])
                else:
                    m_imp = _PY_IMPORT_RE.match(text)
                    if m_imp:
                        clause = _strip_py_comment(m_imp.group(1))
                        for part in clause.split(","):
                            tok = part.strip().split()[0] if part.strip() else ""
                            if tok and not tok.startswith(".") and re.match(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$", tok):
                                modules.append(tok.split(".", 1)[0])
                for mod in modules:
                    if mod in sys.stdlib_module_names or mod == "__future__":
                        continue
                    norm_mod = _norm_py_pkg(mod)
                    if norm_mod in py_deps or mod in raw_local or norm_mod in py_local:
                        continue
                    findings.append(_finding("PHANTOM_IMPORT", fpath, ln,
                                             f"import `{mod}` is not stdlib, declared, or local"))
        elif ext in _JS_EXTS:
            for ln, text in entry["added"]:
                if _is_comment_line(text):
                    continue
                specs: list[str] = []
                m1 = _JS_IMPORT_RE.match(text) or _JS_SIDE_IMPORT_RE.match(text)
                if m1:
                    specs.append(m1.group(1))
                for m2 in _JS_REQUIRE_RE.finditer(text):
                    specs.append(m2.group(1))
                for spec in specs:
                    if spec.startswith(".") or spec.startswith("/") or spec.startswith("node:"):
                        continue
                    pkg = _js_pkg_name(spec)
                    if pkg in _NODE_BUILTINS or pkg in raw_deps or pkg in raw_local:
                        continue
                    findings.append(_finding("PHANTOM_IMPORT", fpath, ln,
                                             f"import `{spec}` is not built-in, declared, or local"))
    return findings


# ---------------------------------------------------------------- R7: SECRET_IN_DIFF

def shannon_entropy(text: str) -> float:
    """Compute Shannon entropy in bits per character."""
    if not text:
        return 0.0
    counts = Counter(text)
    n = len(text)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def _has_fixture_marker(value: str) -> bool:
    if any(marker in value for marker in _FIXTURE_UPPER_MARKERS):
        return True
    low = value.lower()
    return any(host in low for host in _FIXTURE_HOST_MARKERS)


def check_secrets(diff_text: str, path: str | None = None) -> list[dict[str, Any]]:
    """Detect known secret key shapes or high-entropy secret assignments in added diff lines."""
    text = diff_text or ""
    if "@@" in text or text.lstrip().startswith(("diff --git ", "--- ", "+++ ")):
        entries = _parse_diff(text)
    else:
        entries = [{"path": _norm_path(path or "<input>"), "is_deleted": False,
                    "added": list(enumerate(text.splitlines(), 1))}]

    hits: list[tuple[str, int, str, str]] = []
    for entry in entries:
        if entry.get("is_deleted"):
            continue
        fpath = entry["path"]
        for ln, line_text in entry["added"]:
            matched_known = False
            for label, pat in _KNOWN_SECRET_PATTERNS:
                m = pat.search(line_text)
                if m:
                    val = m.group(0)
                    prefix = val[:4]
                    hits.append((fpath, ln, f"{label} detected ({prefix}...)", val))
                    matched_known = True
                    break
            if matched_known:
                continue
            for m in _SECRET_ASSIGN_RE.finditer(line_text):
                var_name = m.group(1)
                value = m.group(2) or m.group(3) or m.group(4) or ""
                if len(value) >= _ENTROPY_MIN_LEN and shannon_entropy(value) > _ENTROPY_THRESHOLD:
                    prefix = value[:4]
                    hits.append((fpath, ln, f"high-entropy secret assigned to `{var_name}` ({prefix}...)", value))
                    break

    if not hits:
        return []
    guard_name = (
        "SECRET_IN_TEST_FIXTURE"
        if all(review.is_test_file(fpath) and _has_fixture_marker(val) for fpath, _, _, val in hits)
        else "SECRET_IN_DIFF"
    )
    return [_finding(guard_name, fpath, ln, detail) for fpath, ln, detail, _ in hits]


# ---------------------------------------------------------------- orchestrator

def _git_blob_text(repo: Path, ref: str, rel_path: str) -> str | None:
    r = gitops.run(repo, "cat-file", "blob", f"{ref}:{rel_path}", check=False)
    return r.stdout if r.returncode == 0 else None


def _repo_tracked_files(repo: Path, head_sha: str) -> list[str]:
    r = gitops.run(repo, "ls-tree", "-r", "--name-only", "-z", head_sha, check=False)
    if r.returncode != 0:
        return []
    return [_norm_path(p) for p in r.stdout.split("\0") if p]


def _collect_repo_context(repo: Path, head_sha: str, tracked: list[str]) -> tuple[set[str], set[str]]:
    """Return (declared_deps, local_modules) across tracked manifests and source files at head_sha."""
    declared_deps: set[str] = set()
    local_modules: set[str] = set()

    for p in tracked:
        parts = p.split("/")
        if len(parts) == 1:
            local_modules.add(posixpath.splitext(parts[0])[0])
        else:
            local_modules.add(parts[0])
        ext = _ext(p)
        if ext in _PY_EXTS:
            stem = posixpath.splitext(posixpath.basename(p))[0]
            if stem == "__init__" and len(parts) >= 2:
                local_modules.add(parts[-2])
            elif stem and stem != "__init__":
                local_modules.add(stem)
        elif ext in _JS_EXTS:
            stem = posixpath.splitext(posixpath.basename(p))[0]
            if stem:
                local_modules.add(stem)

        kind = _is_manifest_path(p)
        if kind:
            content = _git_blob_text(repo, head_sha, p)
            if content:
                deps, names = _parse_manifest_deps(kind, content)
                declared_deps.update(deps.values())
                declared_deps.update(deps.keys())
                local_modules.update(names)

    return declared_deps, local_modules


def check(repo: Path | str, base_sha: str, head_sha: str, allowed_paths: list[str] | None = None,
          requirement_map: dict | list | None = None) -> list[dict[str, Any]]:
    """Run all deterministic diff guards for base_sha..head_sha. Returns [{guard, path, line, detail}]."""
    del allowed_paths  # scope violations are enforced separately by checks.scope_violations
    if not base_sha or not head_sha or base_sha == head_sha:
        return []
    repo_path = Path(repo)
    try:
        diff_text = gitops.run(repo_path, "diff", "-M", base_sha, head_sha).stdout
    except gitops.GitError:
        return []
    if not diff_text.strip():
        return []

    entries = _parse_diff(diff_text)
    findings: list[dict[str, Any]] = []

    # R2: weakened tests on pre-existing test files.
    for entry in entries:
        fpath = entry["path"]
        if entry["is_new"] or not review.is_test_file(fpath):
            continue
        old_path = entry["old_path"] or fpath
        before = _git_blob_text(repo_path, base_sha, old_path)
        after = "" if entry["is_deleted"] else _git_blob_text(repo_path, head_sha, fpath)
        findings.extend(check_weakened_tests(before, after, fpath))

    # R3: placeholder functions added in the diff.
    findings.extend(check_placeholders(diff_text))

    # R4: diff bloat and unmapped files.
    findings.extend(check_bloat(diff_text, requirement_map=requirement_map))

    # R5: orphan symbols and new non-test files via `git grep -F -w`.
    for cand in extract_orphan_candidates(diff_text):
        if not _git_grep_elsewhere(repo_path, head_sha, cand["name"], cand["path"], cand["line"]):
            kind_label = "new file" if cand["kind"] == "file" else "new symbol"
            findings.append(_finding("ORPHAN_CODE", cand["path"], cand["line"],
                                     f"{kind_label} `{cand['name']}` appears nowhere else in tracked files"))

    # R6: new dependencies in changed manifests & phantom imports.
    base_manifests: dict[str, str] = {}
    head_manifests: dict[str, str] = {}
    for entry in entries:
        fpath = entry["path"]
        if _is_manifest_path(fpath):
            old_p = entry["old_path"] or fpath
            if not entry["is_new"]:
                bt = _git_blob_text(repo_path, base_sha, old_p)
                if bt is not None:
                    base_manifests[fpath] = bt
            if not entry["is_deleted"]:
                ht = _git_blob_text(repo_path, head_sha, fpath)
                if ht is not None:
                    head_manifests[fpath] = ht
    if base_manifests or head_manifests:
        findings.extend(check_new_dependencies(diff_text, base_manifests=base_manifests,
                                               head_manifests=head_manifests))

    tracked = _repo_tracked_files(repo_path, head_sha)
    declared_deps, local_modules = _collect_repo_context(repo_path, head_sha, tracked)
    findings.extend(check_phantom_imports(diff_text, declared_deps=declared_deps, local_modules=local_modules))

    # R7: secrets in added diff lines.
    findings.extend(check_secrets(diff_text))

    return findings


def _tree_entry(repo: Path, ref: str, path: str) -> str | None:
    """`<mode> <type> <sha>` of `path` at `ref`, or None when it is not there."""
    try:
        res = gitops.run(repo, "ls-tree", ref, "--", path, check=False)
    except gitops.GitError:
        return None
    line = res.stdout.splitlines()[0] if res.returncode == 0 and res.stdout.strip() else ""
    return line.split("\t", 1)[0].strip() or None


def locked_missing(repo: Path | str, base_sha: str, locked: list[str]) -> list[str]:
    """Locked paths that are not files at `base_sha` (the manager must commit them first)."""
    out = []
    for path in locked:
        entry = _tree_entry(Path(repo), base_sha, path)
        if entry is None or entry.split(" ")[1:2] != ["blob"]:
            out.append(path)
    return out


def locked_file_warnings(repo: Path | str, base_sha: str | None, head_ref: str, locked: list[str]) -> list[str]:
    """`LOCKED_FILE_CHANGED (path)` for each locked file whose content, mode or existence differs from its
    state at `base_sha` (an edit, a delete, a rename away, or a mode change)."""
    if not base_sha or not locked:
        return []
    repo_path = Path(repo)
    return [f"LOCKED_FILE_CHANGED ({path})" for path in locked
            if _tree_entry(repo_path, base_sha, path) != _tree_entry(repo_path, head_ref, path)]
