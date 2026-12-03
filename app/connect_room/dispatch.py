"""One dispatch round (DESIGN.md §8): preflight, launch agy, parse its stream, snapshot, check,
verify, record. Claude runs it as a background command; it blocks until the round is recorded."""
from __future__ import annotations

import contextlib
import os
import re
import statistics
import subprocess
import sys
import time
import traceback
from pathlib import Path

from . import (__version__, agent, autoaccept, canary, checks, config, gitops, guards, history, innerloop, lessons,
               lifecycle, proc, render, reqmap, review, rounds, selfreview, startup, store, tools, verify)
from .errors import ConfigError, Refused, UsageError
from .state import Room, transition

SCHEMA_PATH = store.TOOL_HOME / "templates" / "result.schema.json"
PREAMBLE_PATH = store.TOOL_HOME / "prompts" / "gemini-preamble.md"
_MENTIONED_SECTIONS = ("goal", "context", "requirements")
_BACKTICK_RE = re.compile(r"`+([^`\r\n]+?)`+")


def _mentioned_section_lines(body: str) -> list[str]:
    out: list[str] = []
    inside = False
    in_fence = False
    for line in body.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if line.startswith("## "):
            inside = line[3:].strip().lower() in _MENTIONED_SECTIONS
            continue
        if inside:
            out.append(line)
    return out


def extract_mentioned_paths(repo: Path, body: str) -> list[str]:
    """Collect repo-relative existing file paths written in backticks in Goal/Context/Requirements."""
    if not repo.is_dir():
        return []
    repo_root = repo.resolve()
    found: list[str] = []
    seen: set[str] = set()
    for line in _mentioned_section_lines(body):
        for m in _BACKTICK_RE.finditer(line):
            raw = m.group(1).strip()
            if not raw or any(ch in raw for ch in ("\r", "\n", "\x00")):
                continue
            norm = raw.replace("\\", "/")
            if norm.endswith("/"):
                continue
            while norm.startswith("./"):
                norm = norm[2:]
            if not norm or norm.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", norm) or "://" in norm:
                continue
            parts = [p for p in norm.split("/") if p]
            if not parts or "." in parts or ".." in parts or parts[0] == ".git":
                continue
            if any(ch in norm for ch in "*?[]"):
                continue
            try:
                candidate = (repo_root / norm).resolve()
                candidate.relative_to(repo_root)
            except (OSError, ValueError):
                continue
            if not candidate.is_file():
                continue
            if norm not in seen:
                seen.add(norm)
                found.append(norm)
    return found


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    i, n = 0, len(pattern)
    parts = ["^"]
    while i < n:
        if pattern.startswith("**/", i):
            parts.append("(?:.+/)?")
            i += 3
        elif pattern.startswith("**", i):
            parts.append(".*")
            i += 2
        elif pattern[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            parts.append("[^/]")
            i += 1
        elif pattern[i] == "[":
            j = i + 1
            if j < n and pattern[j] in ("!", "^"):
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                parts.append(re.escape("["))
                i += 1
            else:
                stuff = pattern[i + 1:j]
                if stuff.startswith("!"):
                    stuff = "^" + stuff[1:]
                parts.append(f"[{stuff}]")
                i = j + 1
        else:
            parts.append(re.escape(pattern[i]))
            i += 1
    parts.append("$")
    return re.compile("".join(parts))


def is_path_allowed(path: str, allowed_paths: list[str]) -> bool:
    """Return True if repo-relative `path` is covered by `allowed_paths` (prefix or glob rules)."""
    if not allowed_paths:
        return True
    norm = config._norm_path(path)
    for raw in allowed_paths:
        pat = config._norm_path(raw)
        if not pat:
            continue
        if any(ch in pat for ch in "*?["):
            if _glob_to_regex(pat).match(norm):
                return True
        elif pat == "." or checks._under(norm, pat):
            return True
    return False


def check_mentioned_paths(room: Room, meta: dict, body: str) -> tuple[list[str], list[str]]:
    """Return (addable, not_addable) repo files mentioned in task.md outside allowed_paths."""
    allowed = meta.get("allowed_paths") or []
    if not allowed:
        return [], []
    mentioned = extract_mentioned_paths(room.repo, body)
    uncovered = [p for p in mentioned if not is_path_allowed(p, allowed)]
    if not uncovered:
        return [], []
    policy = room.config["policy"]
    fake_files = [{"path": p, "status": "M"} for p in uncovered]
    protected = set(checks.protected_touched(fake_files, policy["protected_paths"]))
    sensitive = set(checks.sensitive_files(fake_files, policy["sensitive_patterns"], policy["sensitive_exceptions"]))
    addable = [p for p in uncovered if p not in protected and p not in sensitive]
    not_addable = [p for p in uncovered if p in protected or p in sensitive]
    return addable, not_addable


def _skip_toml_string(text: str, pos: int) -> int:
    n = len(text)
    if text.startswith('"""', pos) or text.startswith("'''", pos):
        delim = text[pos:pos + 3]
        pos += 3
        while pos < n:
            if delim == '"""' and text[pos] == "\\" and pos + 1 < n:
                pos += 2
                continue
            if text.startswith(delim, pos):
                return pos + 3
            pos += 1
        return n
    quote = text[pos]
    pos += 1
    while pos < n:
        ch = text[pos]
        if quote == '"' and ch == "\\" and pos + 1 < n:
            pos += 2
            continue
        if ch == quote:
            return pos + 1
        if ch in ("\r", "\n"):
            return pos
        pos += 1
    return n


def _scan_toml_value(text: str, pos: int) -> int:
    n = len(text)
    if pos >= n:
        return pos
    if text[pos] in ('"', "'"):
        return _skip_toml_string(text, pos)
    if text[pos] in ("[", "{"):
        depth = 0
        while pos < n:
            ch = text[pos]
            if ch in ('"', "'"):
                pos = _skip_toml_string(text, pos)
            elif ch == "#":
                while pos < n and text[pos] not in ("\r", "\n"):
                    pos += 1
            elif ch in ("[", "{"):
                depth += 1
                pos += 1
            elif ch in ("]", "}"):
                depth -= 1
                pos += 1
                if depth == 0:
                    return pos
            else:
                pos += 1
        return pos
    while pos < n and text[pos] not in (" ", "\t", "\r", "\n", "#"):
        pos += 1
    return pos


def _find_front_key_value_span(front: str, target_key: str) -> tuple[int, int] | None:
    pos, n = 0, len(front)
    while pos < n:
        while pos < n and front[pos] in (" ", "\t"):
            pos += 1
        if pos >= n:
            break
        if front[pos] in ("\r", "\n", "#"):
            nl = front.find("\n", pos)
            pos = nl + 1 if nl != -1 else n
            continue
        m = re.match(r"[A-Za-z0-9_-]+", front[pos:])
        if not m:
            nl = front.find("\n", pos)
            pos = nl + 1 if nl != -1 else n
            continue
        key = m.group(0)
        kp = pos + m.end()
        while kp < n and front[kp] in (" ", "\t"):
            kp += 1
        if kp >= n or front[kp] != "=":
            nl = front.find("\n", kp)
            pos = nl + 1 if nl != -1 else n
            continue
        vp = kp + 1
        while vp < n and front[vp] in (" ", "\t"):
            vp += 1
        val_start = vp
        val_end = _scan_toml_value(front, val_start)
        if key == target_key:
            return val_start, val_end
        nl = front.find("\n", val_end)
        pos = nl + 1 if nl != -1 else n
    return None


def add_allowed_paths(task_path: Path, new_paths: list[str]) -> list[str]:
    """Append `new_paths` to allowed_paths in `task_path` front matter, preserving formatting."""
    raw = store.read_text(task_path)
    meta, _ = config.parse_task(raw)
    existing = list(meta.get("allowed_paths") or [])
    to_add = [config._norm_path(p) for p in new_paths if config._norm_path(p) and config._norm_path(p) not in existing]
    if not to_add:
        return existing
    updated = existing + to_add
    rendered = "[" + ", ".join(config.toml_str(p) for p in updated) + "]"

    bom = "\ufeff" if raw.startswith("\ufeff") else ""
    body_text = raw.lstrip("\ufeff")
    nl = "\r\n" if "\r\n" in body_text else "\n"
    lines = body_text.splitlines(keepends=True)
    close_idx = next(i for i in range(1, len(lines)) if lines[i].strip() == "+++")
    front = "".join(lines[1:close_idx])
    span = _find_front_key_value_span(front, "allowed_paths")
    if span is not None:
        new_front = front[:span[0]] + rendered + front[span[1]:]
    else:
        sep = "" if (not front or front.endswith("\n")) else nl
        new_front = front + f"{sep}allowed_paths = {rendered}{nl}"
    new_text = bom + lines[0] + new_front + "".join(lines[close_idx:])
    config.parse_task(new_text)
    store.atomic_write_text(task_path, new_text)
    return updated


_SIZE_MIN_SAMPLES = 5
_SIZE_MAX_SAMPLES = 50
_SIZE_TIMEOUT_RATIO = 0.70


def _task_size_score(n_reqs: int, n_paths: int, body_len: int, n_verify: int) -> int:
    """A rough scalar capturing task size, for comparing with historical rounds."""
    return n_reqs * 100 + n_paths * 20 + body_len + n_verify * 30


def _score_from_task_md(room, tid: str) -> int | None:
    """Compute a historical task's size score from its task.md when run.json lacks task_size."""
    if not (room.task_dir(tid) / "task.md").is_file():
        return None
    try:
        meta, body = room.task_meta(tid)
    except (ConfigError, OSError, ValueError):
        return None
    req_ids = reqmap.requirement_ids(body)
    allowed_paths = meta.get("allowed_paths") or []
    verify_cmds = config.verify_commands(room.config, meta)
    return _task_size_score(len(req_ids), len(allowed_paths), len(body), len(verify_cmds))


def _similar_durations(room, current_score: int, exclude_tid: str | None = None) -> list[float]:
    """Collect durations of accepted rounds whose size score was within 50 % of *current_score*."""
    low = current_score * 0.5
    high = current_score * 1.5 if current_score > 0 else 1
    durations: list[float] = []
    for tid in reversed(room.task_ids()):
        if exclude_tid and tid == exclude_tid:
            continue
        task_state = store.read_json(room.task_dir(tid) / "task-state.json", default={}) or {}
        rounds_no = task_state.get("rounds")
        if (task_state.get("status") != "ACCEPTED"
                or not isinstance(rounds_no, int) or isinstance(rounds_no, bool) or rounds_no <= 0):
            continue
        run = store.read_json(room.round_dir(tid, rounds_no) / "run.json", default={}) or {}
        dur = run.get("duration_s")
        if run.get("run_status") != "COMPLETED" or not isinstance(dur, (int, float)) or isinstance(dur, bool) or dur < 0:
            continue
        ts = run.get("task_size")
        score = ts.get("score") if isinstance(ts, dict) else None
        if not isinstance(score, (int, float)) or isinstance(score, bool):
            score = _score_from_task_md(room, tid)
        if score is None:
            continue
        if low <= score <= high:
            durations.append(float(dur))
        if len(durations) >= _SIZE_MAX_SAMPLES:
            break
    return durations


def estimate_task_size(room, req_ids: list[str] | None, allowed_paths: list[str] | None, body: str | None,
                       verify_cmds: list[str] | None, timeout_min: float,
                       exclude_tid: str | None = None) -> dict:
    """Return a size estimation dict (always); notice is TASK_LOOKS_BIG (...) when the task looks big."""
    req_ids = req_ids or []
    allowed_paths = allowed_paths or []
    verify_cmds = verify_cmds or []
    body = body or ""
    n_reqs = len(req_ids)
    n_paths = len(allowed_paths)
    n_verify = len(verify_cmds)
    body_len = len(body)
    score = _task_size_score(n_reqs, n_paths, body_len, n_verify)
    reasons: list[str] = []
    if n_reqs > 6:
        reasons.append(f"{n_reqs} requirements (limit 6)")
    if n_paths > 15:
        reasons.append(f"{n_paths} allowed_paths (limit 15)")

    # History-based estimate
    median_s = None
    samples = 0
    durations = _similar_durations(room, score, exclude_tid=exclude_tid)
    if len(durations) >= _SIZE_MIN_SAMPLES:
        median_s = statistics.median(durations)
        samples = len(durations)
        if timeout_min and timeout_min > 0:
            timeout_s = timeout_min * 60
            if median_s > timeout_s * _SIZE_TIMEOUT_RATIO:
                reasons.append(f"history median {median_s:.0f}s exceeds {_SIZE_TIMEOUT_RATIO:.0%} of timeout {timeout_s:.0f}s")

    notice = None
    advice = "split it"
    if reasons:
        notice = f"TASK_LOOKS_BIG ({'; '.join(reasons)} — {advice})"

    return {
        "score": score,
        "n_requirements": n_reqs,
        "n_allowed_paths": n_paths,
        "body_length": body_len,
        "n_verify_commands": n_verify,
        "history_median_s": round(median_s, 1) if median_s is not None else None,
        "history_samples": samples,
        "notice": notice,
    }


def dispatch(room: Room, tid: str, allow_mentioned: bool = False, ignore_mentioned: bool = False) -> list[str]:
    if allow_mentioned and ignore_mentioned:
        raise UsageError("cannot use both --allow-mentioned and --ignore-mentioned")
    with lifecycle.locked(room, f"dispatch {tid}"):
        ctx = _prepare(room, tid, allow_mentioned=allow_mentioned, ignore_mentioned=ignore_mentioned)
        lines = _run_round(room, ctx)
    return lines + autoaccept.after_round(room, tid, ctx["n"])


def _prepare(room: Room, tid: str, allow_mentioned: bool = False, ignore_mentioned: bool = False) -> dict:
    cfg, repo = room.config, room.repo
    if room.paused is not None:
        raise Refused("room is paused" + (f": {room.paused}" if room.paused else "") + " (run `unpause`)")
    task = room.load_task(tid)
    open_task = room.load_state().get("open_task")
    if open_task not in (None, tid):
        raise Refused(f"task {open_task} is open; accept or reject it first")
    last_run = (store.read_json(room.round_dir(tid, task["rounds"]) / "run.json", default=None)
                if task["rounds"] >= 1 else None)
    retry_empty = lifecycle.is_empty_round(last_run)
    if task["status"] not in ("DRAFT", "REWORK_READY") and not (task["status"] == "AWAITING_REVIEW" and retry_empty):
        raise Refused(f"{tid} is {task['status']}; dispatch needs DRAFT or REWORK_READY")
    meta, body = room.task_meta(tid)
    n = task["rounds"] + 1
    max_rounds = meta.get("max_rounds", cfg["policy"]["max_rounds"])
    used = lifecycle.used_rounds(room, task)
    pending = task.get("continuation") or {}
    answering = pending.get("kind") == "answer" and pending.get("round") == n  # a question round's answer is free
    if not answering and used + 1 > max_rounds and task.get("round_cap_override", 0) < used + 1:
        raise Refused(f"{tid} reached its {max_rounds}-round cap (see `rework --override-cap`)")

    if not repo.is_dir() or not gitops.is_repo(repo):
        raise ConfigError(f"repo is not a git repository: {repo}")
    if not Path(cfg["agent"]["command"]).exists():
        raise ConfigError(f"agent command not found: {cfg['agent']['command']}")
    version = agent.agent_version(cfg["agent"])
    notices = []
    tested = cfg["agent"]["tested_version"]
    st = room.load_state()
    notify_version = None
    if tested and version and version != tested and st.get("notified_agent_version") != version:
        notices.append(f"AGENT_VERSION_CHANGED ({version}; tested {tested})")
        notify_version = version
    if proc.antigravity_ide_running():
        notices.append("ANTIGRAVITY_IDE_RUNNING")
    if cfg["agent"]["isolate_home"]:
        found = agent.extensions(agent.executor_home(room.dir) / ".gemini")
        if found:
            raise Refused("the executor's agy home has extensions that would run in the round: "
                          + ", ".join(found) + f". Remove them from {agent.executor_home(room.dir)} first")

    gitops.settle_stat_dirty(repo)
    dirty = gitops.dirty_entries(repo)
    if dirty:
        raise Refused("working tree is not clean: " + "; ".join(dirty[:10]) + (" ..." if len(dirty) > 10 else ""))
    operation = gitops.operation_in_progress(repo)
    if operation:
        raise Refused(f"a git {operation} is in progress in the repo")
    branch = cfg["project"]["branch_prefix"] + tid
    base_branch = cfg["project"]["base_branch"]
    if n == 1:
        if not gitops.branch_exists(repo, base_branch):
            raise ConfigError(f"base branch {base_branch} not found")
        if gitops.branch_exists(repo, branch):
            raise Refused(f"branch {branch} already exists")
    elif gitops.current_branch(repo) != branch:
        raise Refused(f"HEAD must be on {branch} for round {n}")

    if not ignore_mentioned:
        addable, not_addable = check_mentioned_paths(room, meta, body)
        if addable or not_addable:
            if not allow_mentioned:
                listed = [f"  - {p}" for p in addable]
                listed += [f"  - {p} (not addable: protected or sensitive)" for p in not_addable]
                raise Refused(
                    "task.md mentions repo file(s) outside allowed_paths:\n"
                    + "\n".join(listed)
                    + f"\nre-run with `dispatch {tid} --allow-mentioned` "
                    + "(adds addable paths to task.md allowed_paths and dispatches) "
                    + f"or `dispatch {tid} --ignore-mentioned` (dispatch unchanged)"
                )
            if addable:
                meta["allowed_paths"] = add_allowed_paths(room.task_dir(tid) / "task.md", addable)
                room.event(
                    "mentioned_paths_allowed",
                    tid,
                    n,
                    paths=addable,
                    **({"not_addable": not_addable} if not_addable else {}),
                )

    locked_files = meta.get("locked") or []
    if locked_files:
        absent = guards.locked_missing(repo, task.get("base_sha") or gitops.rev(repo, base_branch), locked_files)
        if absent:
            raise Refused("locked file(s) not found at the task's base commit (commit them first): "
                          + ", ".join(absent))
    verify_cmds = config.verify_commands(cfg, meta)
    model = cfg["agent"]["permission_model"]
    settings = agent.build_settings(store.read_text(room.dir / cfg["agent"]["settings_file"]), repo,
                                    verify_cmds, meta.get("extra_allow", []), model, locked=locked_files)
    denied_checks = [cmd for cmd, _ in agent.denied_commands(
        settings["permissions"]["deny"], config.acceptance_commands(meta) + verify_cmds)]
    for cmd in denied_checks:
        notices.append(f"CHECK_DENIED_TO_EXECUTOR ({cmd}: a deny rule refuses it; only The Foreman can run it)")
    rdir = room.round_dir(tid, n)
    feedback = previous = answers = None
    if answering:
        answers_path = rdir / "answers.md"
        answers = store.read_text(answers_path) if answers_path.exists() else ""
        if not answers.strip():
            raise Refused(f"{answers_path} is missing or empty; run `answer {tid} \"<text>\"` again")
    elif n > 1:
        template_fb = store.read_text(lifecycle.FEEDBACK_TEMPLATE).strip()
        fb = rdir / "feedback.md"
        raw_fb = store.read_text(fb) if fb.exists() else ""
        if raw_fb.strip() and raw_fb.strip() != template_fb:
            feedback = raw_fb
        elif retry_empty:
            for prev_r in range(n - 1, 1, -1):
                prev_run = store.read_json(room.round_dir(tid, prev_r) / "run.json", default=None)
                if not lifecycle.is_empty_round(prev_run):
                    break
                prev_fb_path = room.round_dir(tid, prev_r) / "feedback.md"
                if prev_fb_path.exists():
                    prev_raw = store.read_text(prev_fb_path)
                    if prev_raw.strip() and prev_raw.strip() != template_fb:
                        feedback = prev_raw
                        break
        else:
            raise Refused(f"write the feedback in {fb} before dispatching round {n}")
        previous = _previous_summary(room, tid, n - 1)
    known_pitfalls = lessons.read(room.dir)
    base_sha = task.get("base_sha") or gitops.rev(repo, base_branch)
    context_files = agent.read_context_files(repo, cfg["agent"]["context_files"], ref=base_sha)
    req_ids = reqmap.requirement_ids(body)
    timeout_min = meta.get("timeout_minutes", cfg["agent"]["timeout_minutes"])
    task_size = estimate_task_size(room, req_ids, meta.get("allowed_paths") or [],
                                   body, verify_cmds, timeout_min, exclude_tid=tid)
    if task_size["notice"]:
        notices.append(task_size["notice"])
    continuation = task.get("continuation") if (task.get("continuation") or {}).get("round") == n else None
    questions_left = cfg["agent"]["max_question_rounds"] - lifecycle.question_rounds(room, task)
    prompt = agent.build_prompt(store.read_text(PREAMBLE_PATH), tid, n, branch, meta, body, verify_cmds,
                                settings["permissions"]["allow"], feedback, previous, model,
                                fan_out=cfg["agent"]["fan_out"], continuation=continuation,
                                lessons=known_pitfalls, requirement_ids=req_ids,
                                denied_tools=cfg["agent"]["denied_tools"],
                                context_files=context_files,
                                self_verify_minutes=cfg["agent"]["self_verify_minutes"],
                                answers=answers, task_title=meta.get("title", ""),
                                questions_enabled=questions_left > 0, locked=locked_files,
                                denied_checks=denied_checks,
                                startup_snapshot=(startup.build(repo, base_sha, meta.get("allowed_paths") or [])
                                                  if cfg["agent"]["startup_snapshot"] and not continuation else ""))
    limit = cfg["agent"]["max_prompt_chars"]
    if len(prompt) > limit:
        raise Refused(f"the prompt is {len(prompt)} characters; the limit is {limit}. "
                      "Shorten the task or point to repo files instead of pasting them")
    model_source = "task" if meta.get("model") else ("room" if cfg["agent"]["model"] else "default")
    ladder = task.get("ladder") if (task.get("ladder") or {}).get("round") == n else None
    round_model = meta.get("model") or cfg["agent"]["model"]
    if ladder:
        round_model, model_source = ladder["to"], "ladder"
        notices.append(f"MODEL_LADDER ({ladder['from'] or 'agy default'} -> {ladder['to']}: {ladder['reason']})")
    return {"task": task, "meta": meta, "n": n, "branch": branch, "base_branch": base_branch, "base_sha": base_sha,
            "continuation": continuation, "questions_allowed": questions_left > 0, "lessons": known_pitfalls, "requirement_ids": req_ids,
            "conversation": continuation["conversation_id"] if continuation else None,
            "model": round_model, "model_source": model_source, "ladder": ladder,
            "effort": meta.get("effort") or cfg["agent"]["effort"],
            "verify_cmds": verify_cmds, "settings": settings, "prompt": prompt, "rdir": rdir,
            "timeout_min": timeout_min, "task_size": task_size,
            "version": version, "notices": notices, "notify_agent_version": notify_version}


def _previous_summary(room: Room, tid: str, n: int) -> str:
    run = store.read_json(room.round_dir(tid, n) / "run.json", default={}) or {}
    res = store.read_json(room.round_dir(tid, n) / "result.json", default={}) or {}
    verify_part = run.get("verify") or {}
    lines = [f"Round {n}: run {run.get('run_status')}, your status {run.get('agent_status')}, "
             f"verify {verify_part.get('status')}, warnings: {', '.join(run.get('warnings') or []) or 'none'}"]
    if isinstance(res, dict) and res.get("summary"):
        lines.append(f"Your summary then: {res['summary']}")
    for c in verify_part.get("commands") or []:
        lines.append(f"- `{c['command']}`: your run exit {c.get('agent_exit_code')}, "
                     f"The Foreman run exit {c.get('room_exit_code')}")
    aborted = (run.get("activity") or {}).get("aborted_on")
    if aborted:
        lines.append(f"That round ended because this was not allowed: {aborted['tool']} {aborted['target']}")
    return "\n".join(lines)


def _check_req_map(repo: Path, task: dict, req_ids: list[str], data: dict | None) -> tuple[dict | None, bool]:
    if not req_ids:
        return None, False
    if data is None:
        return {"ids": req_ids, "rows": [], "gaps": ["no valid result, so no map"]}, False
    base_sha, head_now = task.get("base_sha"), gitops.rev(repo)
    added = reqmap.added_lines(repo, base_sha, head_now) if base_sha else ""
    changed = ([f["path"] for f in gitops.changed_files(repo, base_sha) if f.get("status") != "D"]
               if base_sha else [])
    checked = reqmap.check(req_ids, data.get("requirement_map"), changed, added, repo=repo, head=head_now)
    return checked, bool(checked["gaps"])


def _elided_warning(repo: Path, base_sha: str | None, head_now: str) -> str | None:
    if not base_sha:
        return None
    try:
        diff_text = gitops.run(repo, "diff", "-M", base_sha, head_now).stdout
        elided = review.elided_lines(diff_text, repo=repo, base_sha=base_sha, head_sha=head_now)
        if elided:
            entries = [f"{f}:{line}" for f, line, _ in elided[:10]]
            return f"ELIDED_CODE ({', '.join(entries)})"
    except gitops.GitError:
        pass
    return None


def _stash_round_leftovers(repo: Path, tid: str, n: int, snapshot_outcome: str | None) -> tuple[dict | None, str | None]:
    """Stash any non-ignored dirty changes remaining after a snapshot commit."""
    if snapshot_outcome in ("SKIPPED_SENSITIVE", "FAILED_HOOK"):
        return None, None
    gitops.settle_stat_dirty(repo)
    dirty = gitops.dirty_entries(repo)
    if not dirty:
        return None, None
    files = [entry[3:].replace("\\", "/") for entry in dirty]
    stash_ref = gitops.stash_leftovers(repo, f"{tid} round {n} leftovers")
    shown = ", ".join(files[:10]) + (" ..." if len(files) > 10 else "")
    return {"stash_ref": stash_ref, "files": files}, f"DIRTY_AFTER_ROUND ({shown})"


def _merge_leftovers(existing: dict | None, new: dict | None) -> dict | None:
    if not new:
        return existing
    if not existing:
        return new
    merged = existing["files"] + [f for f in new["files"] if f not in existing["files"]]
    return {"stash_ref": new["stash_ref"] or existing["stash_ref"], "files": merged}


def _context_file_warnings(repo: Path, base_sha: str | None, context_paths: list[str] | None) -> list[str]:
    """Warn CONTEXT_FILE_CHANGED (<path>) for any configured context file changed in the round's diff."""
    if not base_sha or not context_paths:
        return []
    targets: list[str] = []
    for raw in context_paths:
        if isinstance(raw, str):
            rel = agent._norm_rel_path(raw)
            if rel and rel not in targets:
                targets.append(rel)
    if not targets:
        return []
    try:
        changed = gitops.changed_files(repo, base_sha)
    except gitops.GitError:
        return []
    touched: set[str] = set()
    for entry in changed:
        p = agent._norm_rel_path(str(entry.get("path") or ""))
        if p:
            touched.add(p)
        old_p = entry.get("old_path")
        if old_p:
            touched.add(agent._norm_rel_path(str(old_p)))
    return [f"CONTEXT_FILE_CHANGED ({p})" for p in targets if p in touched]


def _locked_warnings(repo: Path, base_sha: str | None, locked: list[str]) -> list[str]:
    try:
        return guards.locked_file_warnings(repo, base_sha, "HEAD", locked)
    except gitops.GitError:
        return []


def _run_guards(repo: Path, base_sha: str | None, head_now: str, allowed_paths: list[str],
                req_map: dict | None) -> tuple[list[dict], list[str], list[str]]:
    if not base_sha:
        return [], [], []
    try:
        findings = guards.check(repo, base_sha, head_now, allowed_paths, requirement_map=req_map)
    except gitops.GitError:
        return [], [], []
    guard_warnings: list[str] = []
    guard_notices: list[str] = []
    for f in findings:
        name = f.get("guard")
        if not name:
            continue
        target = guard_notices if name in guards.NOTICE_GUARDS else guard_warnings
        if name not in target:
            target.append(name)
    return findings, guard_warnings, guard_notices


def _compute_verify(c: dict, repo: Path, rdir: Path, cfg: dict, evidence: dict,
                    eligible: bool, inner: dict | None) -> dict:
    room_run = cfg["verify"]["room_run"]
    runs_now = eligible and room_run == "after_round"
    acceptance = config.acceptance_commands(c["meta"])
    acc_results = []
    if acceptance and runs_now:  # the manager's acceptance commands always run before the task's own list
        acc_results = verify.run_room(acceptance, repo, cfg["verify"]["timeout_minutes"], rdir,
                                      prefix="acceptance", rerun_failed=cfg["verify"]["rerun_failed"])
    room_results = []
    if runs_now and c["verify_cmds"]:
        room_results = verify.run_room(c["verify_cmds"], repo, cfg["verify"]["timeout_minutes"], rdir,
                                       rerun_failed=cfg["verify"]["rerun_failed"])
    verify_part = verify.combine(c["verify_cmds"], evidence, room_results, eligible, room_run)
    verify.attach_acceptance(verify_part, acceptance, acc_results, eligible)
    verify_part["head"] = gitops.rev(repo)
    if inner and inner.get("final"):
        verify_part["container"] = inner["final"]  # evidence only: the accept gate still needs a host pass
    return verify_part


def _run_round(room: Room, c: dict) -> list[str]:
    repo, task, n, rdir = room.repo, c["task"], c["n"], c["rdir"]
    tid = task["id"]
    rdir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileNotFoundError):
        (room.dir / lifecycle.STOP_MARKER).unlink()
    if n == 1:
        task["base_sha"] = c.get("base_sha") or gitops.rev(repo, c["base_branch"])
        gitops.create_branch(repo, c["branch"], c["base_branch"])
        task["branch"] = c["branch"]
    head_before = gitops.rev(repo)
    store.atomic_write_text(rdir / "prompt.md", c["prompt"])
    settings_path = rdir / "agy-settings.json"
    store.write_json(settings_path, c["settings"])
    task["rounds"] = n
    transition(task, "RUNNING", f"round {n}")
    room.save_task(task)
    st = room.load_state()
    st["open_task"] = tid
    if c.get("notify_agent_version"):
        st["notified_agent_version"] = c["notify_agent_version"]
    st["running"] = {"task": tid, "round": n, "dispatcher_pid": os.getpid(),
                     "dispatcher_image": sys.executable, "agent_pid": None,
                     "agent_image": room.config["agent"]["command"], "started_at": store.now_iso(),
                     "head_before": head_before}
    room.save_state(st)
    room.event("dispatch_started", tid, n, branch=c["branch"], head_before=head_before)
    try:
        return _launch_and_record(room, c, head_before, settings_path)
    except BaseException as exc:
        _fail_round(room, c, exc)
        raise


def _launch_and_record(room: Room, c: dict, head_before: str, settings_path: Path) -> list[str]:
    cfg, repo, task, n, rdir = room.config, room.repo, c["task"], c["n"], c["rdir"]
    tid, acfg = task["id"], cfg["agent"]
    conversation = c.get("conversation")
    if conversation is None and n > 1:
        conversation = task.get("last_conversation_id")
    env = agent.agent_env(dict(os.environ), acfg["env_scrub"], acfg["env_passthrough"])
    if acfg["isolate_home"]:
        env = agent.isolated_env(env, agent.executor_home(room.dir))
    canary_name, canary_value = canary.make()
    env[canary_name] = canary_value
    canary_meta = canary.record(canary_name, canary_value)
    out_path, err_path = rdir / "agy-stdout.jsonl", rdir / "agy-stderr.log"
    marker = room.dir / lifecycle.STOP_MARKER
    started_at, t0 = store.now_iso(), time.monotonic()
    timeout_s = c["timeout_min"] * 60
    deadline = t0 + timeout_s + min(90.0, 0.25 * timeout_s)  # agy's own --print-timeout should fire first
    usual = history.usual_round(room)
    watch = {"t0": t0, "flagged_at_s": None, **(usual or {"median_s": None, "samples": 0, "threshold_s": None})}
    model, effort = c["model"], c["effort"]
    prompt, attempts, fallback = c["prompt"], [], None
    attempt_streams, attempt_stderrs, attempt_results = [], [], []
    auth_req = False
    flag_errors: list[dict | None] = []
    while True:
        minutes = c["timeout_min"] if not attempts else max(1.0, round((deadline - time.monotonic()) / 60, 1))
        argv = agent.build_argv({**acfg, "model": model, "effort": effort}, prompt, SCHEMA_PATH, settings_path,
                                minutes, conversation)
        auth_out: dict[str, bool] = {}
        exit_code, timed_out = _attempt(room, tid, n, argv, env, out_path, err_path, marker, deadline, watch,
                                        auth_out=auth_out)
        out_text = out_path.read_bytes().decode("utf-8", "replace")
        parsed = agent.parse_stream(out_text, repo)
        stderr_text = err_path.read_bytes().decode("utf-8", "replace")
        attempt_streams.append(out_text)
        attempt_stderrs.append(stderr_text)
        attempt_results.append(parsed.get("result"))
        auth_req = bool(auth_out.get("detected")) or agent.auth_required(stderr_text)
        quota = None if auth_req else agent.quota_exhausted(parsed, stderr_text, exit_code)
        att_usage = render.normalize_usage((parsed.get("result") or {}).get("usage"))
        flag = None if auth_req else agent.flag_error(stderr_text, parsed, exit_code)
        flag_errors.append({"flag": flag, "model": model or None} if flag else None)
        attempts.append({"model": model or None, "effort": agent.argv_effort(model, effort) or None,
                         "exit_code": exit_code,
                         "timed_out": timed_out, "quota_exhausted": quota,
                         "conversation_id": parsed["conversation_id"], "files_written": parsed["files_written"],
                         "usage": att_usage})
        if auth_req:
            break
        fallback_target = acfg["fallback_model"] or acfg["model"]
        if (quota and fallback is None and not timed_out and not marker.exists() and model != fallback_target
                and deadline - time.monotonic() > 180):
            # the round's model ran out of quota: keep this attempt's evidence and fall back
            k = len(attempts)
            os.replace(out_path, rdir / f"agy-stdout.attempt-{k}.jsonl")
            os.replace(err_path, rdir / f"agy-stderr.attempt-{k}.log")
            fallback = {"from": model or None, "to": fallback_target or None, "reason": quota}
            room.event("model_fallback", tid, n, **fallback)
            model, effort = fallback_target, acfg["effort"]
            if gitops.dirty_entries(repo):
                prompt = c["prompt"] + ("\n## Note from The Foreman\n\nAn earlier attempt of this round stopped "
                                        "because its model ran out of quota. The files it changed are still in the "
                                        "working tree: check them, then finish the task.\n")
            continue
        break
    stop_reason = None
    if marker.exists():
        stop_reason = store.read_text(marker).strip() or "stop requested"
        marker.unlink()
    duration = round(time.monotonic() - t0, 1)
    res = agent.extract_result(parsed)
    if timed_out:
        run_status = "TIMED_OUT"
    elif stop_reason is not None:
        run_status = "INTERRUPTED"
    elif auth_req:
        run_status = "AUTH_REQUIRED"
    elif flag_errors and flag_errors[-1]:
        run_status = "CONFIG_ERROR"
    elif exit_code != 0:
        run_status = "CRASHED"
    elif parsed["aborted_on"]:
        run_status = "ABORTED_PERMISSION"
    else:
        run_status = "COMPLETED"

    warnings: list[str] = []
    notices = list(c["notices"])
    if run_status == "AUTH_REQUIRED":
        notices.append("AUTH_REQUIRED (open Antigravity or run `agy` and sign in)")
    if run_status == "CONFIG_ERROR":
        notices.append(f"CONFIG_ERROR (agy rejected {flag_errors[-1]['flag']} for model "
                       f"{flag_errors[-1]['model'] or 'agy default'}; change the model or effort, then dispatch again)")
    if "--settings must be" in stderr_text:
        warnings.append("AGENT_SETTINGS_REJECTED")
    if quota:
        warnings.append("QUOTA_EXHAUSTED")
    if watch["flagged_at_s"] is not None:
        notices.append(f"LIKELY_STUCK (ran past {watch['threshold_s']:g}s, {history.STUCK_FACTOR:g}x the usual "
                       f"{watch['median_s']:g}s)")
    if fallback:
        notices.append(f"MODEL_FALLBACK ({fallback['from'] or 'agy default'} -> {fallback['to'] or 'agy default'})")
    envelope = parsed["result"] or {}
    if run_status == "COMPLETED" and (parsed["result"] is None or envelope.get("error")
                                      or envelope.get("status") not in (None, "SUCCESS")):
        warnings.append("AGENT_ERROR")
    if parsed["bad_lines"]:
        notices.append(f"STREAM_BAD_LINES ({parsed['bad_lines']})")
    if any(r["kind"] == "rule" for r in parsed["refused"]):
        warnings.append("DENIED_BY_RULE")
    if parsed["fan_out"]:
        # workers' actions are missing from the stream (F20): only git shows what they changed
        (notices if acfg["fan_out"] else warnings).append("FAN_OUT_USED")
    data = res["data"] if res["status"] == "VALID" else None
    agent_status = None if run_status in ("AUTH_REQUIRED", "CONFIG_ERROR") else (data.get("status") if data else None)
    if agent_status == "NEEDS_INPUT" and not c["questions_allowed"]:
        agent_status = "BLOCKED"  # the room does not allow (more) question rounds: treat it as a blocked round
        warnings.append("QUESTIONS_NOT_ALLOWED")

    git_part = rounds.capture(room, task, n, head_before, c["meta"].get("allowed_paths") or [],
                              c["meta"]["title"], run_status)
    warnings += git_part["warnings"]
    leftovers, leftover_warn = _stash_round_leftovers(repo, tid, n, git_part["git"]["snapshot"])
    if leftover_warn:
        warnings.append(leftover_warn)
    mismatches = verify.claim_mismatches(data.get("commands_run", []) if data else [], parsed["commands"])
    if mismatches:
        warnings.append("CLAIM_MISMATCH")
    base_sha = task.get("base_sha") or head_before
    canary_warn = canary.scan_round(
        canary_value, repo, base_sha, gitops.rev(repo), git_part["git"]["snapshot"],
        attempt_streams, attempt_stderrs, attempt_results,
    )
    if canary_warn:
        warnings.append(canary_warn)
    eligible = (run_status == "COMPLETED" and agent_status == "DONE"
                and git_part["git"]["snapshot"] in ("COMMITTED", "NO_CHANGES"))
    inner = None
    if cfg["verify"]["inner_loop"] and innerloop.loop_commands(c["meta"], c["verify_cmds"]):
        last_conv = envelope.get("conversation_id") or parsed["conversation_id"] or conversation

        def launch(fix_prompt, conv, minutes, out_p, err_p):
            argv = agent.build_argv({**acfg, "model": model, "effort": effort}, fix_prompt, SCHEMA_PATH,
                                    settings_path, minutes, conv)
            return _attempt(room, tid, n, argv, env, out_p, err_p, marker,
                            time.monotonic() + minutes * 60 + min(90.0, 15.0 * minutes))

        inner, last = innerloop.run(room, c, launch, last_conv, warnings, eligible, canary_value=canary_value)
        if isinstance(inner, dict):
            inner_usages = []
            for it in inner.get("iterations") or []:
                if isinstance(it, dict) and isinstance(it.get("agent"), dict):
                    it["agent"]["usage"] = render.normalize_usage(it["agent"].get("usage"))
                    inner_usages.append(it["agent"]["usage"])
            inner["usage"] = render.sum_usages(inner_usages)
        if last:  # the round's answer and evidence are now the last fix iteration's
            parsed, res = last["parsed"], last["res"]
            envelope = parsed["result"] or {}
            data = res["data"] if res["status"] == "VALID" else None
            agent_status = data.get("status") if data else None
            mismatches = verify.claim_mismatches(data.get("commands_run", []) if data else [], parsed["commands"])
            warnings += [w for w in last["warnings"] + rounds.refresh(room, task, head_before,
                         c["meta"].get("allowed_paths") or [], git_part) if w not in warnings]
            eligible = eligible and agent_status == "DONE"
            in_leftovers, in_warn = _stash_round_leftovers(repo, tid, n, git_part["git"]["snapshot"])
            leftovers = _merge_leftovers(leftovers, in_leftovers)
            if in_warn and in_warn not in warnings:
                warnings.append(in_warn)
        if inner.get("final", {}).get("status") == "FAILED" and inner.get("mode") != "shadow":
            warnings.append("CONTAINER_VERIFY_FAILED")
        if marker.exists() and inner.get("stopped_because") == "stopped":
            stop_reason = store.read_text(marker).strip() or "stop requested"
            marker.unlink()
    tools_part = tools.report((parsed["init"] or {}).get("tools") or [], parsed["tools_used"],
                              acfg["denied_tools"], "active")
    if [x for x in tools_part["used_denied"] if x not in agent.FAN_OUT_TOOLS]:  # fan-out has its own warning
        warnings.append("DENIED_TOOL_USED")
    asking = agent_status == "NEEDS_INPUT" and run_status == "COMPLETED"
    req_map, has_req_gaps = _check_req_map(repo, task, c["requirement_ids"], None if asking else data)
    if has_req_gaps:
        warnings.append("REQUIREMENT_MAP_GAPS")
    head_now = gitops.rev(repo)
    elided_warn = _elided_warning(repo, base_sha, head_now)
    if elided_warn:
        warnings.append(elided_warn)
    for w in _context_file_warnings(repo, base_sha, acfg["context_files"]):
        if w not in warnings:
            warnings.append(w)
    for w in _locked_warnings(repo, base_sha, c["meta"].get("locked") or []):
        if w not in warnings:
            warnings.append(w)
    allowed_paths = c["meta"].get("allowed_paths") or []
    guard_findings, guard_warnings, guard_notices = _run_guards(repo, base_sha, head_now, allowed_paths, req_map)
    for w in guard_warnings:
        if w not in warnings:
            warnings.append(w)
    for notice in guard_notices:
        if notice not in notices:
            notices.append(notice)
    evidence = verify.agent_evidence(c["verify_cmds"], parsed)
    verify_part = _compute_verify(c, repo, rdir, cfg, evidence, eligible, inner)
    if not c["verify_cmds"] and not config.acceptance_commands(c["meta"]):
        warnings.append("VERIFY_SKIPPED")
    if verify_part.get("failure_classes", {}).get("flaky"):
        warnings.append("FLAKY_VERIFY")
    ready = (run_status == "COMPLETED" and res["status"] == "VALID" and agent_status == "DONE"
             and git_part["git"]["snapshot"] in ("COMMITTED", "NO_CHANGES")
             and verify_part["status"] in ("PASSED", "AWAITING_ROOM_RUN") and not warnings)

    # Candidate lessons are recorded only. The manager confirms each one with `lesson add`; nothing is
    # written to LESSONS.md automatically (a bad line would reach every later prompt).
    candidates = [cand[:300] for cand in lessons.find_candidates(room, tid, n, {"verify": verify_part, "inner_loop": inner})]
    main_usage = render.sum_usages(att.get("usage") for att in attempts)
    inner_usage = inner.get("usage") if isinstance(inner, dict) else None
    round_usage = render.sum_usages([main_usage, inner_usage])

    run = {
        "schema": 1, "task_id": tid, "round": n, "room_version": __version__, "title": c["meta"]["title"],
        "base_branch": c["base_branch"], "started_at": started_at, "ended_at": store.now_iso(),
        "duration_s": duration,
        "usage": round_usage,
        "agent": {
            "command": acfg["command"], "version": c["version"],
            "version_matches_tested": not acfg["tested_version"] or c["version"] == acfg["tested_version"],
            "mode": acfg["mode"], "sandbox": acfg["sandbox"], "permission_model": acfg["permission_model"],
            "home": "isolated" if acfg["isolate_home"] else "user",
            "model": model or None, "effort": agent.argv_effort(model, effort) or None,
            "model_requested": c["model"] or None, "model_source": c["model_source"],
            "model_fallback": fallback, "attempts": attempts,
            "exit_code": exit_code, "conversation_id": envelope.get("conversation_id") or parsed["conversation_id"],
            "status": envelope.get("status"), "error": envelope.get("error"),
            "denied_actions": parsed["denied_actions"], "usage": main_usage, "stop_reason": stop_reason,
            "slash_commands": acfg["slash_commands"], "fan_out_allowed": acfg["fan_out"],
        },
        "run_status": run_status, "result_status": res["status"], "result_problems": res["problems"],
        "agent_status": agent_status,
        "activity": {"commands": parsed["commands"], "files_written": parsed["files_written"],
                     "refused": parsed["refused"], "aborted_on": parsed["aborted_on"],
                     "fan_out": parsed["fan_out"]},
        "git": git_part["git"], "leftovers": leftovers, "checks": git_part["checks"],
        "guards": guard_findings, "verify": verify_part,
        "canary": canary_meta,
        "claim_mismatches": mismatches, "warnings": warnings, "notices": notices,
        "continuation": c["continuation"], "ladder": ({k: c["ladder"][k] for k in ("from", "to", "reason")} if c.get("ladder") else None), "inner_loop": inner, "lessons_count": len(c["lessons"]),
        "lessons": {"candidates": candidates},
        "requirement_map": req_map, "tools": tools_part,
        "stuck_watch": {k: watch[k] for k in ("median_s", "samples", "threshold_s", "flagged_at_s")},
        "task_size": c["task_size"],
        "result_summary": (data or {}).get("summary", ""),
        "open_issues_count": len((data or {}).get("open_issues", [])),
        "questions_count": len((data or {}).get("questions", [])),
        "questions": list((data or {}).get("questions") or []) if agent_status == "NEEDS_INPUT" else [],
        "verdict_hint": "NEEDS_ANSWER" if asking else ("READY_FOR_REVIEW" if ready else "NEEDS_ATTENTION"),
    }
    store.write_json(rdir / "result.json", res["data"] if res["status"] == "VALID" else {"raw": res["raw"]})
    store.atomic_write_text(rdir / "report.md", render.report_md(tid, n, res, run))
    problem = review.write(room, tid, n, run)
    if problem:
        run["notices"].append(f"REVIEW_BRIEF_FAILED ({problem[:120]})")
    brief = store.read_text(rdir / "review.md") if not problem else ""

    def review_launch(review_prompt, minutes, sr_settings_path, out_p, err_p):
        argv = agent.build_argv({**acfg, "model": model, "effort": effort}, review_prompt, SCHEMA_PATH,
                                sr_settings_path, minutes, None)
        return _attempt(room, tid, n, argv, env, out_p, err_p, marker,
                        time.monotonic() + minutes * 60 + min(90.0, 0.25 * minutes * 60))

    warnings_before_sr = list(warnings)
    review_pass, sr_committed = selfreview.run(room, c, review_launch, brief, run, warnings, git_part, head_before)
    if marker.exists():
        stop_reason = store.read_text(marker).strip() or "stop requested"
        marker.unlink()
        run["agent"]["stop_reason"] = stop_reason
    if sr_committed:
        sr_leftovers, sr_leftover_warn = _stash_round_leftovers(repo, tid, n, git_part["git"]["snapshot"])
        leftovers = _merge_leftovers(leftovers, sr_leftovers)
        run["leftovers"] = leftovers
        if sr_leftover_warn and sr_leftover_warn not in warnings:
            warnings.append(sr_leftover_warn)
        warnings[:] = [w for w in warnings if w not in ("REQUIREMENT_MAP_GAPS", "FLAKY_VERIFY")
                       and w not in guards.WARNING_GUARDS
                       and not w.startswith(("ELIDED_CODE", "CONTEXT_FILE_CHANGED", "LOCKED_FILE_CHANGED"))]
        notices[:] = [x for x in notices if x not in guards.NOTICE_GUARDS]
        req_map, has_req_gaps = _check_req_map(repo, task, c["requirement_ids"], None if asking else data)
        if has_req_gaps:
            warnings.append("REQUIREMENT_MAP_GAPS")
        head_after_sr = gitops.rev(repo)
        elided_warn = _elided_warning(repo, base_sha, head_after_sr)
        if elided_warn:
            warnings.append(elided_warn)
        for w in _context_file_warnings(repo, base_sha, acfg["context_files"]):
            if w not in warnings:
                warnings.append(w)
        for w in _locked_warnings(repo, base_sha, c["meta"].get("locked") or []):
            if w not in warnings:
                warnings.append(w)
        guard_findings, guard_warnings, guard_notices = _run_guards(
            repo, base_sha, head_after_sr, allowed_paths, req_map)
        for w in guard_warnings:
            if w not in warnings:
                warnings.append(w)
        for notice in guard_notices:
            if notice not in notices:
                notices.append(notice)
        verify_part = _compute_verify(c, repo, rdir, cfg, evidence, eligible, inner)
        if verify_part.get("failure_classes", {}).get("flaky"):
            warnings.append("FLAKY_VERIFY")
        candidates = [cand[:300] for cand in lessons.find_candidates(
            room, tid, n, {"verify": verify_part, "inner_loop": inner})]
        run["verify"] = verify_part
        run["requirement_map"] = req_map
        run["guards"] = guard_findings
        run["lessons"] = {"candidates": candidates}
    sr_usage = None
    if review_pass is not None:
        sr_out_path = rdir / "self-review" / "agy-stdout.jsonl"
        sr_err_path = rdir / "self-review" / "agy-stderr.log"
        sr_out = sr_out_path.read_bytes().decode("utf-8", "replace") if sr_out_path.exists() else ""
        sr_err = sr_err_path.read_bytes().decode("utf-8", "replace") if sr_err_path.exists() else ""
        sr_parsed = agent.parse_stream(sr_out, repo)
        sr_usage = render.normalize_usage((sr_parsed.get("result") or {}).get("usage"))
        review_pass["usage"] = sr_usage
        review_pass["model"] = model or None
        run["review_pass"] = review_pass
        run["usage"] = render.sum_usages([main_usage, inner_usage, sr_usage])
        if not any(w.startswith("CANARY_TOUCHED") for w in warnings):
            sr_canary = canary.scan_round(
                canary_value, repo, base_sha, gitops.rev(repo), git_part["git"]["snapshot"],
                [sr_out], [sr_err], [sr_parsed.get("result")],
            )
            if sr_canary:
                warnings.append(sr_canary)
    if sr_committed or warnings != warnings_before_sr or review_pass is not None:
        ready = (run_status == "COMPLETED" and res["status"] == "VALID" and agent_status == "DONE"
                 and git_part["git"]["snapshot"] in ("COMMITTED", "NO_CHANGES")
                 and verify_part["status"] in ("PASSED", "AWAITING_ROOM_RUN") and not warnings)
        run["git"] = git_part["git"]
        run["checks"] = git_part["checks"]
        run["verdict_hint"] = "NEEDS_ANSWER" if asking else ("READY_FOR_REVIEW" if ready else "NEEDS_ATTENTION")
        problem = review.write(room, tid, n, run)
        if problem:
            run["notices"].append(f"REVIEW_BRIEF_FAILED ({problem[:120]})")
    run["review_pass"] = review_pass
    run["review"] = None if problem else "review.md"
    store.write_json(rdir / "run.json", run)
    task["last_conversation_id"] = run["agent"]["conversation_id"] or task.get("last_conversation_id")
    transition(task, "AWAITING_REVIEW", f"round {n}: {run_status}")
    room.save_task(task)
    st = room.load_state()
    st["running"] = None
    room.save_state(st)
    room.event("round_recorded", tid, n, run_status=run_status, verdict=run["verdict_hint"])
    return render.summary(run, str(rdir))


def _check_stderr_auth(err_path: Path, err_pos: int) -> tuple[bool, int]:
    """Read newly appended stderr bytes (with a 256-byte overlap) and check for an auth prompt."""
    chunk_start = max(0, err_pos - 256)
    try:
        with open(err_path, "rb") as fh:
            fh.seek(chunk_start)
            chunk = fh.read()
    except OSError:
        return False, err_pos
    if not chunk:
        return False, err_pos
    new_pos = chunk_start + len(chunk)
    return agent.auth_required(chunk.decode("utf-8", "replace")), new_pos


def _kill_process_tree(p: subprocess.Popen) -> None:
    """Kill the process tree via taskkill/kill; fall back to p.kill() if tree kill fails."""
    if not proc.kill_tree(p.pid) and p.poll() is None:
        p.kill()


def _attempt(room: Room, tid: str, n: int, argv: list[str], env: dict, out_path: Path, err_path: Path,
             marker: Path, deadline: float, watch: dict | None = None,
             auth_out: dict | None = None) -> tuple[int, bool]:
    """Run agy once; returns (exit code, timed out). A stop request, auth prompt, or the deadline kills its tree.
    With `watch`, a round running past the room's usual time is flagged once as likely stuck (never killed)."""
    timed_out = False
    err_pos = 0
    with open(out_path, "wb") as out, open(err_path, "wb") as err:
        p = subprocess.Popen(argv, cwd=room.repo, stdout=out, stderr=err, stdin=subprocess.DEVNULL, env=env,
                             **proc.popen_kwargs())
        try:
            st = room.load_state()
            st["running"]["agent_pid"] = p.pid
            room.save_state(st)
            room.event("agent_started", tid, n, pid=p.pid)
            while p.poll() is None:
                if marker.exists():
                    _kill_process_tree(p)
                    break
                auth_seen, err_pos = _check_stderr_auth(err_path, err_pos)
                if auth_seen:
                    if auth_out is not None:
                        auth_out["detected"] = True
                    _kill_process_tree(p)
                    break
                if time.monotonic() > deadline:
                    timed_out = True
                    _kill_process_tree(p)
                    break
                if watch and watch.get("threshold_s") and watch.get("flagged_at_s") is None:
                    elapsed = time.monotonic() - watch["t0"]
                    if elapsed > watch["threshold_s"]:
                        _flag_likely_stuck(room, tid, n, watch, elapsed)
                time.sleep(0.25)
            exit_code = p.wait()
        finally:
            if p.poll() is None:
                _kill_process_tree(p)
                p.wait()
    return exit_code, timed_out


def _flag_likely_stuck(room: Room, tid: str, n: int, watch: dict, elapsed: float) -> None:
    watch["flagged_at_s"] = round(elapsed, 1)
    note = {"at": store.now_iso(), "elapsed_s": watch["flagged_at_s"], "median_s": watch["median_s"],
            "threshold_s": watch["threshold_s"], "samples": watch["samples"]}
    st = room.load_state()
    if st.get("running"):
        st["running"]["likely_stuck"] = note
        room.save_state(st)
    room.event("round_likely_stuck", tid, n, **note)


def _fail_round(room: Room, c: dict, exc: BaseException) -> None:
    """Leave a consistent state when room.py itself fails mid-round (the round becomes reviewable)."""
    tid, n = c["task"]["id"], c["n"]
    with contextlib.suppress(Exception):
        running = room.load_state().get("running") or {}
        if proc.is_alive(running.get("agent_pid"), running.get("agent_image")):
            proc.kill_tree(running["agent_pid"])
    run = {"schema": 1, "task_id": tid, "round": n, "room_version": __version__, "run_status": "ROOM_ERROR",
           "error": f"{type(exc).__name__}: {exc}", "traceback": traceback.format_exc()[-4000:],
           "result_status": "MISSING", "agent_status": None, "warnings": ["ROOM_ERROR"], "notices": [],
           "verdict_hint": "NEEDS_ATTENTION"}
    with contextlib.suppress(Exception):
        store.write_json(c["rdir"] / "run.json", run)
    with contextlib.suppress(Exception):
        task = room.load_task(tid)
        if task["status"] == "RUNNING":
            transition(task, "AWAITING_REVIEW", f"round {n}: room error")
            room.save_task(task)
        st = room.load_state()
        st["running"] = None
        room.save_state(st)
        room.event("round_failed", tid, n, error=str(exc)[:500])
