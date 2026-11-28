"""Self-review pass: a second executor conversation that reviews a round's diff."""
from __future__ import annotations

import copy
import time
from pathlib import Path
from typing import Any, Callable

from . import agent, gitops, innerloop, rounds, store

BLOCKING = innerloop.BLOCKING
MAX_DIFF_CHARS = 12000
TRIMMED_NOTE = "[diff trimmed]"
SHADOW_DENY_RULES = ("write_file(regex:.*)", "edit_file(regex:.*)")
REVIEW_INSTRUCTION = (
    "Review this diff as a strict senior reviewer against the brief: list each problem "
    "(file:line, why), then fix them in the repository. Do not change scope."
)

Launcher = Callable[[str, float, Path, Path, Path], tuple[int, bool]]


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


def extract_findings(res: dict | None) -> list[str]:
    """Extract finding strings from an agent extract_result() dict."""
    if not isinstance(res, dict) or res.get("status") != "VALID":
        return []
    data = res.get("data")
    if not isinstance(data, dict):
        return []
    issues = [str(x).strip() for x in (data.get("open_issues") or []) if str(x).strip()]
    if issues:
        return issues
    if data.get("files_changed"):
        summary = str(data.get("summary") or "").strip()
        if summary:
            return [summary]
    return []


def _review_diff(repo: Path, base_branch: str, base_sha: str | None) -> str:
    try:
        return gitops.run(repo, "diff", f"{base_branch}...HEAD").stdout
    except gitops.GitError:
        if base_sha:
            try:
                return gitops.run(repo, "diff", base_sha, "HEAD").stdout
            except gitops.GitError:
                return ""
        return ""


def run(room, c: dict, launch: Launcher, brief: str, round_result: dict,
        warnings: list[str], git_part: dict, head_before: str) -> tuple[dict | None, bool]:
    """Run the self-review pass when eligible. Returns (run.json review_pass record or None, files_committed)."""
    if not should_run(room.config, round_result):
        return None, False
    cfg, repo, task, n, rdir = room.config, room.repo, c["task"], c["n"], c["rdir"]
    shadow = "review_pass" in cfg.get("policy", {}).get("shadow", [])
    mode = "shadow" if shadow else "active"
    diff = _review_diff(repo, c["base_branch"], task.get("base_sha"))
    prompt = build_review_prompt(brief, c.get("lessons") or [], diff)
    settings = review_settings(c.get("settings"), shadow)

    sr_dir = rdir / "self-review"
    sr_dir.mkdir(parents=True, exist_ok=True)
    store.atomic_write_text(sr_dir / "prompt.md", prompt)
    settings_path = sr_dir / "agy-settings.json"
    store.write_json(settings_path, settings)
    out_path, err_path = sr_dir / "agy-stdout.jsonl", sr_dir / "agy-stderr.log"

    head_before_sr = gitops.rev(repo)
    marker = room.dir / "STOP_REQUESTED"
    t0 = time.monotonic()
    exit_code, timed_out = launch(prompt, c["timeout_min"], settings_path, out_path, err_path)
    duration_s = round(time.monotonic() - t0, 1)

    parsed = agent.parse_stream(out_path.read_bytes().decode("utf-8", "replace"), repo)
    res = agent.extract_result(parsed)
    envelope = parsed["result"] or {}
    conv_id = envelope.get("conversation_id") or parsed["conversation_id"]
    findings = extract_findings(res)

    if timed_out:
        sr_status = "TIMED_OUT"
    elif marker.exists():
        sr_status = "INTERRUPTED"
    elif exit_code != 0:
        sr_status = "CRASHED"
    elif parsed["aborted_on"]:
        sr_status = "ABORTED_PERMISSION"
    else:
        sr_status = "COMPLETED"

    files_changed: list[str] = []
    committed = False
    if shadow:
        # Shadow must leave the branch untouched. If the deny rules did not hold, keep the writes in a stash
        # (evidence, nothing deleted) and put the branch back where it was.
        leaked = gitops.run(repo, "status", "--porcelain").stdout.strip()
        if leaked or gitops.rev(repo) != head_before_sr:
            if leaked:
                gitops.run(repo, "stash", "push", "-u", "-m", f"{task['id']} self-review shadow leak")
            gitops.run(repo, "reset", "--keep", head_before_sr)  # tree is clean after the stash
            if "SHADOW_WRITE_LEAK" not in warnings:
                warnings.append("SHADOW_WRITE_LEAK")
    else:
        allowed = c["meta"].get("allowed_paths") or []
        sr_git = rounds.capture(room, task, n, head_before_sr, allowed, c["meta"]["title"],
                                sr_status, label="self-review")
        files_changed = [f["path"] for f in sr_git["git"]["files"]]
        committed = (sr_git["git"]["snapshot"] == "COMMITTED"
                     or sr_git["git"]["head_after_agent"] != head_before_sr)
        for path in sr_git["checks"]["sensitive_files"]:
            if path not in git_part["checks"]["sensitive_files"]:
                git_part["checks"]["sensitive_files"].append(path)
        extra_warnings = list(sr_git["warnings"])
        if committed or files_changed:
            extra_warnings += rounds.refresh(room, task, head_before, allowed, git_part)
        for w in extra_warnings:
            if w not in warnings:
                warnings.append(w)

    return record(mode, conv_id, findings, files_changed, duration_s), committed
