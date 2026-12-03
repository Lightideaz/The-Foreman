"""Failure classification of verification logs, and failure excerpts short enough to hand back to an agent.

Classes (most to least urgent for the manager):
  environment  the machine or its services, not the code: a refused connection, a missing binary, a
               missing database, no disk space. Fixing the code will not help.
  timeout      the command hit its time limit.
  code         a failure the code is responsible for, as far as the log shows.
  flaky        failed, then passed when run again unchanged.
"""
from __future__ import annotations

import re

CLASSES = ("environment", "timeout", "code", "flaky")

# Exit codes the shells use for "command not found" (sh: 127, cmd.exe: 9009).
_ENV_EXIT_CODES = {127, 9009}
_ENV_PATTERNS = [re.compile(p, re.I) for p in (
    r"\bECONNREFUSED\b", r"\bECONNRESET\b", r"\bENOTFOUND\b", r"\bEAI_AGAIN\b", r"\bEADDRINUSE\b",
    r"\bENOSPC\b", r"\bgetaddrinfo\b", r"connection refused", r"could not connect to (the )?server",
    r"cannot connect to the docker daemon", r"docker daemon is not running",
    r"is not recognized as an internal or external command", r"\bcommand not found\b",
    r"no such file or directory.*(bin|exe|\.cmd)\b", r"database \S+ does not exist",
    r"password authentication failed", r"role \S+ does not exist", r"no space left on device",
    r"redis.*(connection|connect) (refused|error)", r"timeout acquiring a connection",
)]
_FAILURE_LINE = re.compile(
    r"(\bFAIL(ED|URE)?\b|\berror\b|\bErrors?:|\bassert|\bexpected\b|\breceived\b|\bTraceback\b|"
    r"\bException\b|✗|×|✕|●|^\s*at |\bnot ok\b|\bpanic\b|:\d+:\d+)", re.I)


def environment_evidence(text: str) -> str | None:
    for pattern in _ENV_PATTERNS:
        m = pattern.search(text)
        if m:
            start = text.rfind("\n", 0, m.start()) + 1
            end = text.find("\n", m.end())
            return text[start:end if end != -1 else len(text)].strip()[:300]
    return None


def classify(exit_code: int | None, timed_out: bool, log_text: str) -> dict:
    """{"class": one of CLASSES or None (passed), "evidence": the line that decided it}."""
    if timed_out:
        return {"class": "timeout", "evidence": "the command hit its time limit"}
    if exit_code == 0:
        return {"class": None, "evidence": None}
    if exit_code in _ENV_EXIT_CODES:
        return {"class": "environment", "evidence": f"exit code {exit_code}: the shell could not find the command"}
    evidence = environment_evidence(log_text)
    if evidence:
        return {"class": "environment", "evidence": evidence}
    return {"class": "code", "evidence": first_failure_line(log_text)}


def first_failure_line(text: str) -> str | None:
    for line in text.splitlines():
        if _FAILURE_LINE.search(line):
            return line.strip()[:300]
    return None


def failure_excerpt(text: str, max_lines: int = 80, context: int = 2) -> str:
    """The failing lines of a log with a little context, at most max_lines; the tail when nothing matches."""
    lines = text.splitlines()
    keep: set[int] = set()
    for i, line in enumerate(lines):
        if _FAILURE_LINE.search(line):
            keep.update(range(max(0, i - context), min(len(lines), i + context + 1)))
    if not keep:
        return "\n".join(lines[-max_lines:] if max_lines > 0 else [])
    out, last = [], -2
    for i in sorted(keep):
        if i != last + 1:
            out.append("...")
        out.append(lines[i][:400])
        last = i
        if len(out) >= max_lines:
            if max_lines > 0:
                out[-1] = "... (trimmed)"
            break
    return "\n".join(out)


OUTPUT_CAP = 8000      # chars of one command's output sent to the executor (agy spills ~8.8 KB to a file)
_TAIL_SHARE = 0.3
_TAIL_LINES = 40


def capped_output(text: str, max_chars: int = OUTPUT_CAP) -> str:
    """Command output for the executor: whole when it fits; else the failing lines from the first root
    cause on (with context), then the final lines (the summary), with the middle folded."""
    text = text or ""
    if len(text) <= max_chars:
        return text
    lines = [line[:400] for line in text.splitlines()]
    tail: list[str] = []
    size = 0
    for line in reversed(lines):
        if len(tail) >= _TAIL_LINES or size + len(line) + 1 > max_chars * _TAIL_SHARE:
            break
        tail.insert(0, line)
        size += len(line) + 1
    rest = lines[:len(lines) - len(tail)]
    if any(_FAILURE_LINE.search(line) for line in rest):
        head_lines = failure_excerpt("\n".join(rest), max_lines=len(rest)).splitlines()
    else:
        head_lines = rest
    budget = max_chars - size - 80
    head: list[str] = []
    for line in head_lines:
        if len("\n".join(head)) + len(line) + 1 > budget:
            break
        head.append(line)
    folded = len(lines) - len(tail) - sum(1 for x in head if x != "...")
    return "\n".join([*head, f"... ({max(folded, 0)} lines folded) ...", *tail])


def dominant(classes: list[str | None]) -> str | None:
    present = [c for c in classes if c]
    return next((c for c in CLASSES if c in present), None)
