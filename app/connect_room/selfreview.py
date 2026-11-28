"""Self-review pass: a second executor conversation that reviews a round's diff."""
from __future__ import annotations

import copy
from typing import Any

from . import innerloop

BLOCKING = innerloop.BLOCKING
MAX_DIFF_CHARS = 12000
TRIMMED_NOTE = "[diff trimmed]"
SHADOW_DENY_RULES = ("write_file(regex:.*)", "edit_file(regex:.*)")
REVIEW_INSTRUCTION = (
    "Review this diff as a strict senior reviewer against the brief: list each problem "
    "(file:line, why), then fix them in the repository. Do not change scope."
)


def should_run(cfg: dict | None, round_result: dict | None) -> bool:
    """Return True when self-review is enabled, the round completed DONE with a committed snapshot,
    and no blocking warning is present."""
    if not isinstance(cfg, dict) or not isinstance(round_result, dict):
        return False
    verify_cfg = cfg.get("verify")
    if not isinstance(verify_cfg, dict) or verify_cfg.get("review_pass") is not True:
        return False
    run_status = round_result.get("run_status")
    if run_status is not None and run_status != "COMPLETED":
        return False
    agent_status = round_result.get("agent_status")
    if agent_status is None and "status" in round_result:
        agent_status = round_result.get("status")
    if agent_status != "DONE":
        return False
    git_info = round_result.get("git")
    if not isinstance(git_info, dict) or git_info.get("snapshot") != "COMMITTED":
        return False
    warnings = round_result.get("warnings")
    if isinstance(warnings, (list, tuple)) and any(
        isinstance(w, str) and w.split(" ", 1)[0] in BLOCKING for w in warnings
    ):
        return False
    return True


def build_review_prompt(brief: str | None, lessons: list[str] | str | None, diff: str | None) -> str:
    """Build the self-review prompt from the review brief, known lessons and diff (trimmed to 12000 chars)."""
    parts: list[str] = []
    brief_text = str(brief).strip() if brief is not None else ""
    if brief_text:
        parts.append("## Brief\n\n" + brief_text)
    if isinstance(lessons, str):
        lesson_items = [lessons] if lessons.strip() else []
    else:
        lesson_items = [str(item) for item in (lessons or []) if str(item).strip()]
    if lesson_items:
        parts.append("## Known pitfalls in this project (from earlier tasks; avoid them)\n\n"
                     + "\n".join(f"- {item}" for item in lesson_items))
    diff_text = diff or ""
    if len(diff_text) > MAX_DIFF_CHARS:
        diff_body = diff_text[:MAX_DIFF_CHARS]
        diff_section = f"## Diff\n\n```diff\n{diff_body}\n```\n\n{TRIMMED_NOTE}"
    else:
        diff_section = f"## Diff\n\n```diff\n{diff_text}\n```"
    parts.append(diff_section)
    parts.append(REVIEW_INSTRUCTION)
    return "\n\n".join(parts)


def review_settings(base_settings: dict | None, shadow: bool) -> dict:
    """Return a copy of the round's settings; under shadow add deny rules for write_file and edit_file."""
    settings = copy.deepcopy(base_settings) if isinstance(base_settings, dict) else {}
    if not shadow:
        return settings
    perms = settings.get("permissions")
    if not isinstance(perms, dict):
        perms = {}
        settings["permissions"] = perms
    deny = perms.get("deny")
    if not isinstance(deny, list):
        deny = []
        perms["deny"] = deny
    for rule in SHADOW_DENY_RULES:
        if rule not in deny:
            deny.append(rule)
    return settings


def record(mode: str, conversation: str | None, findings: Any, files_changed: Any, duration_s: float) -> dict:
    """Return the run.json self-review record with the exact expected keys."""
    return {
        "mode": mode,
        "conversation": conversation,
        "findings": list(findings) if isinstance(findings, (list, tuple)) else ([] if findings is None else findings),
        "files_changed": (list(files_changed) if isinstance(files_changed, (list, tuple))
                          else ([] if files_changed is None else files_changed)),
        "duration_s": duration_s,
    }
