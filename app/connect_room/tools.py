"""Executor tool pruning: the tools a room never needs (browser, workflows, subagents, ...).

agy 1.5.14 cannot remove a built-in tool: tool-named deny rules match nothing (F27) and settings keys such
as `disabledTools` are rejected as unknown (F28). So pruning is **detection, not prevention**: the round
records which offered tools the room denies, the prompt names them (when the mechanism is active), and any
use of one is warning DENIED_TOOL_USED. The tools the executor needs for its work can never be denied.
"""
from __future__ import annotations

import fnmatch

# Tools the sandbox model relies on: file reading and editing, search, commands and finishing the turn.
ESSENTIAL = ("run_command", "command_status", "send_command_input", "view_file", "read_file", "write_file",
             "write_to_file", "edit_file", "replace_file_content", "multi_replace_file_content", "sed_file",
             "list_dir", "grep_search", "find_by_name", "finish", "ask_permission", "ask_question")


def matches(name: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, p) for p in patterns)


def essential_conflicts(patterns: list[str]) -> list[str]:
    return [t for t in ESSENTIAL if matches(t, patterns)]


def prompt_line(patterns: list[str]) -> str:
    return ("- Tools you must not use in this project: " + ", ".join(patterns)
            + " (using one is reported to Claude)")


def report(offered: list[str], used: list[str], patterns: list[str], mode: str) -> dict:
    """The run.json `tools` record. mode: "active" (prompt names them, use is a warning) or "shadow"."""
    return {"mode": mode, "enforcement": "detect", "denied_patterns": list(patterns),
            "offered": len(offered), "denied_offered": sorted(t for t in offered if matches(t, patterns)),
            "used": sorted(set(used)), "used_denied": sorted({t for t in used if matches(t, patterns)})}
